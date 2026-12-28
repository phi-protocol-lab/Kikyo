"""
coach_core/usecases.py
What-If / Analyze / 1局感想戦 / 1手パス検証 / 短PV補完 のユースケースオーケストレーション層。
EngineEvaluator ポートのみに依存し、USI具象実装には依存しない。
"""

from __future__ import annotations

from typing import Sequence

from coach_core import shogi
from coach_core.evaluation import (
    augment_horizon_breakthrough_records,
    classify_eval_gap,
    classify_null_move_threat,
    compute_mover_loss_cp,
    format_null_move_threat_line,
    is_desperate_spite_check_pv,
    is_mover_missed_mate,
    is_threat_linked_to_last_move,
    pick_review_highlight_plies,
    score_to_winrate,
)
from coach_core.models import (
    EngineEvaluator,
    KifMoveEntry,
    NullMoveThreat,
    ReviewScanRecord,
    UsiEvalResult,
    VerifiedReviewBranch,
)
from coach_core.moves import apply_move_sequence, candidate_to_usi, resolve_any_move, usi_to_candidate
from coach_core.prompts import (
    MARKER_DESPERATE_DELAY,
    MARKER_DESPERATE_SPITE_CHECK,
    REPORT_LEGEND_LINE,
    REPORT_TITLE_PREFIX,
    format_protocol_block,
)
from coach_core.resonance import extract_pv_resonance_highlights, format_pv_resonance_line
from coach_core.topology import (
    _build_branch_two_point_diff,
    detect_pv_transpositions,
    detect_review_branch_insertion_merge,
    format_branch_comparison_summary,
    format_compact_position_summary,
    format_king_escape_absolute,
    format_played_refutation_line,
    summarize_interval_between_plies,
)


def probe_null_move_threat(
    state_after_move: shogi.BoardState,
    evaluator: EngineEvaluator,
    normal_eval: UsiEvalResult | None = None,
    movetime_ms: int = 200,
) -> NullMoveThreat | None:
    """着手直後局面で相手が1手パス(手抜き)した場合の本命脅威手を抽出する（王手時は安全に None）"""
    if shogi.is_in_check(state_after_move):
        return None
    null_st = shogi.BoardState(
        board=state_after_move.board,
        hands=state_after_move.hands,
        turn=shogi.opposite_turn(state_after_move.turn),
        ply=state_after_move.ply,
        last_dest=state_after_move.last_dest,
        history=state_after_move.history,
    )
    if shogi.is_in_check(null_st):
        return None

    mt = max(80, min(300, int(movetime_ms)))
    try:
        if normal_eval is None:
            norm_list = evaluator.evaluate(shogi.to_sfen(state_after_move), movetime_ms=mt, multipv=1)
            normal_eval = norm_list[0] if norm_list else UsiEvalResult(None, None, ())
        null_list = evaluator.evaluate(shogi.to_sfen(null_st), movetime_ms=mt, multipv=1)
    except Exception:
        return None
    if not null_list or not null_list[0].pv_usi:
        return None

    null_ev = null_list[0]
    pv_res = apply_move_sequence(null_st, null_ev.pv_usi[:4])
    pv_jp = tuple(pv_res.value[1]) if isinstance(pv_res, shogi.Ok) else tuple(null_ev.pv_usi[:4])
    label, gain_cp = classify_null_move_threat(null_st.turn, normal_eval, null_ev)
    is_linked = True
    r_nc = usi_to_candidate(null_st, null_ev.pv_usi[0])
    if isinstance(r_nc, shogi.Ok):
        is_linked = is_threat_linked_to_last_move(state_after_move, r_nc.value)
    return NullMoveThreat(
        label=label,
        null_eval=null_ev,
        pv_jp=pv_jp,
        mover_gain_cp=gain_cp,
        is_linked_to_last_move=is_linked,
    )


def extend_pv_if_short(
    base_state: shogi.BoardState,
    pv_usi: Sequence[str],
    evaluator: EngineEvaluator,
    movetime_ms: int = 500,
    min_len: int = 4,
    max_len: int = 10,
) -> tuple[str, ...]:
    """置換表ヒット等でPVが短く途切れた場合（3手以下）、末端局面から1回だけ短い補助探索でPVを補完する"""
    seq = list(pv_usi[:max_len])
    if not seq or len(seq) >= min_len:
        return tuple(seq)
    applied = apply_move_sequence(base_state, seq)
    if isinstance(applied, shogi.Err):
        return tuple(seq)
    end_state = applied.value[0]
    if not shogi.generate_legal_candidates(end_state):
        return tuple(seq)
    ext_mt = min(200, max(80, movetime_ms // 3))
    try:
        ext_list = evaluator.evaluate(shogi.to_sfen(end_state), movetime_ms=ext_mt, multipv=1)
    except Exception:
        return tuple(seq)
    if not ext_list or not ext_list[0].pv_usi:
        return tuple(seq)
    cur = end_state
    for u in ext_list[0].pv_usi:
        if len(seq) >= max_len:
            break
        r_mv = usi_to_candidate(cur, u)
        if isinstance(r_mv, shogi.Err):
            break
        seq.append(u)
        cur = shogi.apply_candidate_move(cur, r_mv.value)
    return tuple(seq)


def run_what_if(
    base_state: shogi.BoardState,
    ask_moves: Sequence[str],
    vs_moves: Sequence[str],
    evaluator: EngineEvaluator,
    movetime_ms: int = 500,
    include_ascii: bool = True,
    include_protocol: bool = True,
    use_resonance: bool = True,
    include_null_move: bool = True,
) -> str:
    """what-if 比較レポートを生成する"""
    persp = base_state.turn
    res_ask = apply_move_sequence(base_state, ask_moves)
    if isinstance(res_ask, shogi.Err):
        raise ValueError(f"--ask 手順エラー: {res_ask.error}")
    ask_st, ask_jp, ask_usi = res_ask.value
    is_best_match = False

    if vs_moves:
        eval_ask_list = evaluator.evaluate(shogi.to_sfen(ask_st), movetime_ms=movetime_ms, multipv=1)
        eval_ask = eval_ask_list[0] if eval_ask_list else UsiEvalResult(None, None, ())
        res_vs = apply_move_sequence(base_state, vs_moves)
        if isinstance(res_vs, shogi.Err):
            raise ValueError(f"--vs 手順エラー: {res_vs.error}")
        vs_st, vs_jp, vs_usi = res_vs.value
        eval_vs_list = evaluator.evaluate(shogi.to_sfen(vs_st), movetime_ms=movetime_ms, multipv=1)
        eval_vs = eval_vs_list[0] if eval_vs_list else UsiEvalResult(None, None, ())
        ask_full_moves = list(ask_usi) + list(eval_ask.pv_usi[:8])
        vs_full_moves = list(vs_usi) + list(eval_vs.pv_usi[:8])
    else:
        base_evals = evaluator.evaluate(shogi.to_sfen(base_state), movetime_ms=movetime_ms, multipv=2)
        top1 = base_evals[0] if base_evals else UsiEvalResult(None, None, ())
        top2 = base_evals[1] if len(base_evals) >= 2 else None
        if len(ask_usi) == 1 and top1.pv_usi and ask_usi[0] == top1.pv_usi[0]:
            is_best_match = True
            eval_ask = top1
            ask_full_moves = list(top1.pv_usi[:10])
            if top2 is not None and top2.pv_usi:
                eval_vs = top2
                vs_full_moves = list(top2.pv_usi[:10])
                res_vs_pv = apply_move_sequence(base_state, vs_full_moves[:1])
                vs_jp = res_vs_pv.value[1] if isinstance(res_vs_pv, shogi.Ok) else []
            else:
                eval_vs = top1
                vs_full_moves = []
                vs_jp = []
        else:
            eval_ask_list = evaluator.evaluate(shogi.to_sfen(ask_st), movetime_ms=movetime_ms, multipv=1)
            eval_ask = eval_ask_list[0] if eval_ask_list else UsiEvalResult(None, None, ())
            ask_full_moves = list(ask_usi) + list(eval_ask.pv_usi[:8])
            eval_vs = top1
            vs_full_moves = list(eval_vs.pv_usi[:10])
            res_vs_pv = apply_move_sequence(base_state, vs_full_moves[:1])
            vs_jp = res_vs_pv.value[1] if isinstance(res_vs_pv, shogi.Ok) else []

    ask_pv_res = apply_move_sequence(base_state, ask_full_moves[:10])
    ask_pv_jp = ask_pv_res.value[1] if isinstance(ask_pv_res, shogi.Ok) else ask_jp
    vs_pv_res = apply_move_sequence(base_state, vs_full_moves[:10]) if vs_full_moves else shogi.Ok((base_state, [], []))
    vs_pv_jp = vs_pv_res.value[1] if isinstance(vs_pv_res, shogi.Ok) else vs_jp

    has_mate = (eval_ask.mate_sente_plies is not None) != (eval_vs.mate_sente_plies is not None)
    ask_num = eval_ask.numeric_sente_score()
    vs_num = eval_vs.numeric_sente_score()
    gap = abs(ask_num - vs_num)
    wr_delta_pct = round(abs(score_to_winrate(ask_num) - score_to_winrate(vs_num)) * 100.0, 1)
    if is_best_match:
        verdict = "✨最善手一致！(次善手候補#2との比較)" if vs_full_moves else "✨最善手一致！(唯一の有力手)"
    else:
        verdict = classify_eval_gap(gap, has_mate_swing=has_mate, wr_delta_pct=wr_delta_pct)

    turn_jp = "先手(▲)" if persp == shogi.SENTE else "後手(△)"
    engine_name = getattr(evaluator, "engine_name", "") or "USIエンジン"
    ask_hits, _ = extract_pv_resonance_highlights(base_state, ask_full_moves[:10]) if use_resonance else ([], None)
    vs_hits, _ = extract_pv_resonance_highlights(base_state, vs_full_moves[:10]) if use_resonance else ([], None)
    ask_d2 = len(ask_full_moves[:10]) if len(ask_full_moves) > len(ask_usi) else None
    vs_d2 = len(vs_full_moves[:10]) if len(vs_full_moves) > (len(vs_usi) if vs_moves else 1) else None

    ask_label = "ask/最善" if is_best_match else "ask"
    vs_label = "vs/次善 " if is_best_match else "vs "
    lines = [
        f"=== {REPORT_TITLE_PREFIX}: What-If 構造比較 ({base_state.ply + 1}手目・{turn_jp}番) ===",
        f"エンジン: {engine_name}",
        f"SFEN: {shogi.to_sfen(base_state)}",
        f"判定: {verdict} (Δ勝率 {wr_delta_pct:.1f}% | 評価値差: {gap:,} cp)",
        REPORT_LEGEND_LINE,
        f"  - [{ask_label}] {' ➔ '.join(ask_jp)} : 評価値 {eval_ask.format_score()} (depth={eval_ask.depth}, nps={eval_ask.nps:,})",
        f"      最善応手PV: {' ➔ '.join(ask_pv_jp)}",
    ]
    if ask_hits:
        lines.append("    " + format_pv_resonance_line(ask_hits))
    if vs_full_moves:
        lines += [
            f"  - [{vs_label}] {' ➔ '.join(vs_jp)} : 評価値 {eval_vs.format_score()} (depth={eval_vs.depth}, nps={eval_vs.nps:,})",
            f"      最善応手PV: {' ➔ '.join(vs_pv_jp)}",
        ]
        if vs_hits:
            lines.append("    " + format_pv_resonance_line(vs_hits))
    lines += [
        "",
        format_king_escape_absolute(base_state),
        "",
        "--- Git風 1Dトポロジー差分 ---",
        _build_branch_two_point_diff(base_state, persp, ask_full_moves, ask_label, first_depth=len(ask_usi), second_depth=ask_d2, is_virtual=True),
    ]
    if vs_full_moves:
        lines += [
            "",
            _build_branch_two_point_diff(base_state, persp, vs_full_moves, vs_label.strip(), first_depth=len(vs_usi) if vs_moves else 1, second_depth=vs_d2, is_virtual=True),
        ]
        if include_null_move:
            null_mt = max(100, min(250, movetime_ms // 3))
            th_ask = probe_null_move_threat(ask_st, evaluator, normal_eval=eval_ask, movetime_ms=null_mt)
            if th_ask is not None:
                ask_end_ply = base_state.ply + len(ask_jp)
                lines.append(format_null_move_threat_line(f"{ask_label}(仮想{ask_end_ply}手目) {ask_jp[-1] if ask_jp else ''}".strip(), th_ask))
            vs_check_seq = list(vs_usi) if vs_moves else list(vs_full_moves[:1])
            vs_st_res = apply_move_sequence(base_state, vs_check_seq)
            if isinstance(vs_st_res, shogi.Ok):
                th_vs = probe_null_move_threat(vs_st_res.value[0], evaluator, normal_eval=eval_vs, movetime_ms=null_mt)
                if th_vs is not None:
                    vs_end_ply = base_state.ply + len(vs_check_seq)
                    lines.append(format_null_move_threat_line(f"{vs_label.strip()}(仮想{vs_end_ply}手目) {vs_jp[-1] if vs_jp else ''}".strip(), th_vs))
        comp_block = format_branch_comparison_summary(
            base_state,
            ask_full_moves,
            vs_full_moves,
            ask_label,
            vs_label.strip(),
            eval_ask,
            eval_vs,
            max_plies=10,
            is_virtual_a=True,
            is_virtual_b=True,
        )
        if comp_block:
            lines += ["", comp_block]
    if include_ascii:
        lines += ["", "@Board_ASCII (基準局面)", shogi.format_board_ascii(base_state)]
    if include_protocol:
        lines += ["", format_protocol_block("\n".join(lines))]
    return "\n".join(lines)


def run_analyze(
    base_state: shogi.BoardState,
    evaluator: EngineEvaluator,
    multipv: int = 3,
    movetime_ms: int = 500,
    include_ascii: bool = True,
    include_protocol: bool = True,
    use_resonance: bool = True,
    extend_short_pv: bool = False,
) -> str:
    """1局面の MultiPV 上位候補を同時比較する"""
    persp = base_state.turn
    results = evaluator.evaluate(shogi.to_sfen(base_state), movetime_ms=movetime_ms, multipv=multipv)
    turn_jp = "先手(▲)" if persp == shogi.SENTE else "後手(△)"
    engine_name = getattr(evaluator, "engine_name", "") or "USIエンジン"
    lines = [
        f"=== {REPORT_TITLE_PREFIX}: MultiPV 構造比較 ({base_state.ply + 1}手目・{turn_jp}番 / Top {len(results)}) ===",
        f"エンジン: {engine_name}",
        f"SFEN: {shogi.to_sfen(base_state)}",
        REPORT_LEGEND_LINE,
        format_king_escape_absolute(base_state),
        "",
    ]
    resolved_pvs: list[tuple[UsiEvalResult, tuple[str, ...]]] = []
    for r in results:
        pv_usi = (
            extend_pv_if_short(base_state, r.pv_usi, evaluator, movetime_ms=movetime_ms)
            if extend_short_pv
            else tuple(r.pv_usi[:10])
        )
        resolved_pvs.append((r, pv_usi))

    trans_notes = detect_pv_transpositions(base_state, [(r.multipv, pv) for r, pv in resolved_pvs])
    if trans_notes:
        lines.append("※手順前後メモ:")
        for tn in trans_notes:
            lines.append(f"  - {tn}")
        lines.append("")

    top_res = resolved_pvs[0][0] if resolved_pvs else None
    for r, pv_usi in resolved_pvs:
        pv_res = apply_move_sequence(base_state, pv_usi[:10])
        pv_jp = pv_res.value[1] if isinstance(pv_res, shogi.Ok) else list(pv_usi[:10])
        gap_note = ""
        if top_res is not None and r.multipv > 1 and r.format_score() != "不明" and top_res.format_score() != "不明":
            has_mate_sw = (
                (r.mate_sente_plies is not None) != (top_res.mate_sente_plies is not None)
                or (
                    r.mate_sente_plies is not None
                    and top_res.mate_sente_plies is not None
                    and (r.mate_sente_plies > 0) != (top_res.mate_sente_plies > 0)
                )
            )
            r_num = r.numeric_sente_score()
            t_num = top_res.numeric_sente_score()
            gap_cp = abs(r_num - t_num)
            wr_delta = round(abs(score_to_winrate(r_num) - score_to_winrate(t_num)) * 100.0, 1)
            verdict = classify_eval_gap(gap_cp, has_mate_swing=has_mate_sw, wr_delta_pct=wr_delta)
            if has_mate_sw:
                gap_note = f" (#1比 詰み絡み / Δ勝率{wr_delta:.1f}%:{verdict})"
            else:
                gap_note = f" (#1比 {gap_cp:,}cp差 / Δ勝率{wr_delta:.1f}%:{verdict})"
        lines.append(
            f"### 候補#{r.multipv}: {pv_jp[0] if pv_jp else '?'} | 評価値(先手視点): {r.format_score()}{gap_note} (depth={r.depth}, nps={r.nps:,})"
        )
        lines.append(f"  PV: {' ➔ '.join(pv_jp)}")
        res_hits, _ = extract_pv_resonance_highlights(base_state, pv_usi[:10]) if use_resonance else ([], None)
        if res_hits:
            lines.append(format_pv_resonance_line(res_hits))
        d2 = len(pv_usi[:10]) if len(pv_usi) > 1 else 1
        lines.append(_build_branch_two_point_diff(base_state, persp, pv_usi[:10], f"rank#{r.multipv}", second_depth=d2, is_virtual=True))
        lines.append("")
    if include_ascii:
        lines += ["@Board_ASCII (基準局面)", shogi.format_board_ascii(base_state)]
    if include_protocol:
        lines += ["", format_protocol_block("\n".join(lines))]
    return "\n".join(lines)


def collect_verified_review_branches(
    entries: Sequence[KifMoveEntry],
    states: Sequence[shogi.BoardState],
    evaluator: EngineEvaluator,
    top_n: int = 5,
    movetime_ms: int = 400,
    scan_movetime_ms: int = 120,
    use_kif_scores: bool = True,
    extend_short_pv: bool = True,
    include_null_move: bool = True,
) -> tuple[list[VerifiedReviewBranch], dict[int, int]]:
    """
    1局感想戦の2段階検証パイプライン:
      Stage 1: 方向付き損失・同手除外・適応しきい値(200cp→80cp)で広めの候補プールを抽出
      Stage 2: 各候補を movetime_ms で本解析し、同一手と逆損失/浅スキャン幻影を除外した上で
               本解析Δ勝率で再ランキングして真の TOP N を返す。
    """
    if not entries or len(states) < 2:
        return [], {}

    records: list[ReviewScanRecord] = []
    scan_scores: dict[int, int] = {}

    has_kif_scores = use_kif_scores and any(
        e.kif_played_score is not None and e.kif_rec_score is not None for e in entries
    )

    if has_kif_scores:
        for e in entries:
            if e.kif_played_score is not None:
                scan_scores[e.ply] = e.kif_played_score
            if e.kif_played_score is not None and e.kif_rec_score is not None:
                base_st = states[e.ply - 1]
                r_mv = resolve_any_move(base_st, e.move_raw)
                played_usi = candidate_to_usi(r_mv.value) if isinstance(r_mv, shogi.Ok) else ""
                records.append(
                    ReviewScanRecord(
                        ply=e.ply,
                        turn=base_st.turn,
                        played_cp=e.kif_played_score,
                        rec_cp=e.kif_rec_score,
                        played_usi=played_usi,
                    )
                )
    else:
        ev0_list = evaluator.evaluate(shogi.to_sfen(states[0]), movetime_ms=scan_movetime_ms, multipv=1)
        prev_score = ev0_list[0].numeric_sente_score() if ev0_list else 0
        prev_best = ev0_list[0].pv_usi[0] if (ev0_list and ev0_list[0].pv_usi) else ""
        for e in entries:
            base_st = states[e.ply - 1]
            st_after = states[e.ply]
            r_mv = resolve_any_move(base_st, e.move_raw)
            played_usi = candidate_to_usi(r_mv.value) if isinstance(r_mv, shogi.Ok) else ""
            ev_list = evaluator.evaluate(shogi.to_sfen(st_after), movetime_ms=scan_movetime_ms, multipv=1)
            cur_score = ev_list[0].numeric_sente_score() if ev_list else prev_score
            cur_best = ev_list[0].pv_usi[0] if (ev_list and ev_list[0].pv_usi) else ""
            scan_scores[e.ply] = cur_score
            records.append(
                ReviewScanRecord(
                    ply=e.ply,
                    turn=base_st.turn,
                    played_cp=cur_score,
                    rec_cp=prev_score,
                    played_usi=played_usi,
                    scan_best_usi=prev_best,
                )
            )
            prev_score = cur_score
            prev_best = cur_best
        records = augment_horizon_breakthrough_records(records)

    if movetime_ms >= 1500:
        pool_n = min(len(entries), top_n + 3)
    else:
        pool_n = min(len(entries), max(top_n + 4, top_n * 2))
    candidate_plies = pick_review_highlight_plies(
        records, top_n=pool_n, min_cp_gap=200, fallback_min_cp_gap=80
    )

    verified_map: dict[int, VerifiedReviewBranch] = {}
    deep_records: list[ReviewScanRecord] = []

    for ply in candidate_plies:
        base_st = states[ply - 1]
        played_st = states[ply]
        e = entries[ply - 1]
        r_mv = resolve_any_move(base_st, e.move_raw)
        played_usi = candidate_to_usi(r_mv.value) if isinstance(r_mv, shogi.Ok) else ""

        ev_best_list = evaluator.evaluate(shogi.to_sfen(base_st), movetime_ms=movetime_ms, multipv=1)
        ev_best = ev_best_list[0] if ev_best_list else UsiEvalResult(None, None, ())
        best_usi = ev_best.pv_usi[0] if ev_best.pv_usi else ""

        if best_usi and played_usi and best_usi == played_usi:
            continue

        ev_played_list = evaluator.evaluate(shogi.to_sfen(played_st), movetime_ms=movetime_ms, multipv=1)
        ev_played = ev_played_list[0] if ev_played_list else UsiEvalResult(None, None, ())

        has_mate = (
            (ev_played.mate_sente_plies is not None) != (ev_best.mate_sente_plies is not None)
            or (
                ev_played.mate_sente_plies is not None
                and ev_best.mate_sente_plies is not None
                and (ev_played.mate_sente_plies > 0) != (ev_best.mate_sente_plies > 0)
            )
        )
        played_num = ev_played.numeric_sente_score()
        best_num = ev_best.numeric_sente_score()
        mover_loss = compute_mover_loss_cp(base_st.turn, played_num, best_num)

        if mover_loss < 0:
            continue
        if not has_mate and not has_kif_scores and mover_loss < 50:
            continue

        played_res = apply_move_sequence(base_st, [e.move_raw])
        played_jp = (
            played_res.value[1][0]
            if isinstance(played_res, shogi.Ok) and played_res.value[1]
            else e.move_raw
        )
        best_seq_usi = tuple(ev_best.pv_usi[:10])
        best_pv_res = apply_move_sequence(base_st, best_seq_usi)
        best_pv_jp = tuple(best_pv_res.value[1]) if isinstance(best_pv_res, shogi.Ok) else best_seq_usi

        wr_delta_pct = round(
            abs(score_to_winrate(best_num) - score_to_winrate(played_num)) * 100.0, 1
        )
        effective_gap = max(0, mover_loss)
        desperate_spite = is_desperate_spite_check_pv(base_st, ev_best, ev_played)
        mover_best_cp = best_num if base_st.turn == shogi.SENTE else -best_num
        played_is_mover_mated = (
            ev_played.mate_sente_plies is not None
            and ((ev_played.mate_sente_plies < 0) if base_st.turn == shogi.SENTE else (ev_played.mate_sente_plies > 0))
        )
        already_decided_delay = (
            not desperate_spite
            and ev_best.mate_sente_plies is None
            and played_is_mover_mated
            and mover_best_cp <= -2085
        )
        is_desperate_any = desperate_spite or already_decided_delay
        if desperate_spite:
            verdict = "⏳敗勢時の延命王手(大勢は変わらず)"
        elif already_decided_delay:
            verdict = "⏳敗勢時の延命(大勢は変わらず)"
        else:
            missed_mate = is_mover_missed_mate(base_st.turn, played_num, best_num)
            verdict = classify_eval_gap(
                effective_gap,
                has_mate_swing=has_mate,
                wr_delta_pct=wr_delta_pct,
                is_missed_mate=missed_mate,
            )

        verified_map[ply] = VerifiedReviewBranch(
            ply=ply,
            turn=base_st.turn,
            played_usi=played_usi,
            played_jp=played_jp,
            ev_best=ev_best,
            ev_played=ev_played,
            best_pv_usi=best_seq_usi,
            best_pv_jp=best_pv_jp,
            mover_loss_cp=effective_gap,
            wr_delta_pct=wr_delta_pct,
            has_mate_swing=has_mate,
            verdict=verdict,
            is_desperate_check=is_desperate_any,
        )
        deep_records.append(
            ReviewScanRecord(
                ply=ply,
                turn=base_st.turn,
                played_cp=played_num,
                rec_cp=best_num,
                deprioritize=is_desperate_any,
            )
        )

    effective_top_n = top_n
    if not has_kif_scores and deep_records:
        primary_records = [
            r for r in deep_records
            if verified_map[r.ply].has_mate_swing or verified_map[r.ply].wr_delta_pct >= 5.0
        ]
        if primary_records:
            deep_records = primary_records
        else:
            deep_records = [r for r in deep_records if verified_map[r.ply].wr_delta_pct >= 3.0]
            effective_top_n = min(top_n, 2)

    final_plies = pick_review_highlight_plies(deep_records, top_n=effective_top_n, min_cp_gap=0)
    final_branches: list[VerifiedReviewBranch] = []
    for p in final_plies:
        br = verified_map.get(p)
        if br is None:
            continue
        if (
            extend_short_pv
            and br.ev_best.mate_sente_plies is None
            and 0 < len(br.best_pv_usi) < 4
        ):
            base_st = states[br.ply - 1]
            ext_pv = extend_pv_if_short(base_st, br.best_pv_usi, evaluator, movetime_ms=movetime_ms)
            if len(ext_pv) > len(br.best_pv_usi):
                ext_jp_res = apply_move_sequence(base_st, ext_pv)
                ext_jp = tuple(ext_jp_res.value[1]) if isinstance(ext_jp_res, shogi.Ok) else ext_pv
                ext_ev_best = UsiEvalResult(
                    score_sente_cp=br.ev_best.score_sente_cp,
                    mate_sente_plies=br.ev_best.mate_sente_plies,
                    pv_usi=ext_pv,
                    depth=br.ev_best.depth,
                    nodes=br.ev_best.nodes,
                    nps=br.ev_best.nps,
                    multipv=br.ev_best.multipv,
                )
                br = VerifiedReviewBranch(
                    ply=br.ply,
                    turn=br.turn,
                    played_usi=br.played_usi,
                    played_jp=br.played_jp,
                    ev_best=ext_ev_best,
                    ev_played=br.ev_played,
                    best_pv_usi=ext_pv,
                    best_pv_jp=ext_jp,
                    mover_loss_cp=br.mover_loss_cp,
                    wr_delta_pct=br.wr_delta_pct,
                    has_mate_swing=br.has_mate_swing,
                    verdict=br.verdict,
                    is_desperate_check=br.is_desperate_check,
                    threat_notes=br.threat_notes,
                )
        if include_null_move:
            base_st = states[br.ply - 1]
            null_mt = max(120, min(250, movetime_ms // 3))
            notes: list[str] = []
            th_m1 = probe_null_move_threat(states[br.ply], evaluator, normal_eval=br.ev_played, movetime_ms=null_mt)
            if th_m1 is not None:
                notes.append(format_null_move_threat_line(f"本譜{br.ply}手目 {br.played_jp}", th_m1))
            if br.best_pv_usi:
                r_b1 = apply_move_sequence(base_st, br.best_pv_usi[:1])
                if isinstance(r_b1, shogi.Ok):
                    th_b1 = probe_null_move_threat(r_b1.value[0], evaluator, normal_eval=br.ev_best, movetime_ms=null_mt)
                    if th_b1 is not None:
                        b1_lbl = br.best_pv_jp[0] if br.best_pv_jp else br.best_pv_usi[0]
                        notes.append(format_null_move_threat_line(f"仮想{br.ply}手目 {b1_lbl}", th_b1))
            th_m2: NullMoveThreat | None = None
            if br.ply < len(entries) and br.ply + 1 < len(states):
                r_m2 = apply_move_sequence(states[br.ply], [entries[br.ply].move_raw])
                if isinstance(r_m2, shogi.Ok) and r_m2.value[1]:
                    m2_norm = (
                        br.ev_played
                        if (br.ev_played.pv_usi and r_m2.value[2] and br.ev_played.pv_usi[0] == r_m2.value[2][0])
                        else None
                    )
                    th_m2 = probe_null_move_threat(states[br.ply + 1], evaluator, normal_eval=m2_norm, movetime_ms=null_mt)
                    if th_m2 is not None:
                        notes.append(format_null_move_threat_line(f"本譜{br.ply + 1}手目 {r_m2.value[1][0]}", th_m2))
            if (
                (th_m2 is None or ("詰めろ" not in th_m2.label and "放置厳禁" not in th_m2.label))
                and br.ply + 2 < len(entries)
                and br.ply + 3 < len(states)
            ):
                r_c4 = resolve_any_move(states[br.ply + 2], entries[br.ply + 2].move_raw)
                if isinstance(r_c4, shogi.Ok) and (
                    r_c4.value.piece_kind in ("HI", "KA", "RY", "UM", "TO", "NY", "NK", "NG")
                    or r_c4.value.is_promote
                ):
                    r_m4 = apply_move_sequence(states[br.ply + 2], [entries[br.ply + 2].move_raw])
                    if isinstance(r_m4, shogi.Ok) and r_m4.value[1]:
                        th_m4 = probe_null_move_threat(states[br.ply + 3], evaluator, movetime_ms=null_mt)
                        if th_m4 is not None:
                            notes.append(format_null_move_threat_line(f"本譜{br.ply + 3}手目 {r_m4.value[1][0]}", th_m4))
            if len(br.best_pv_usi) >= 2:
                r_b2 = apply_move_sequence(base_st, br.best_pv_usi[:2])
                if isinstance(r_b2, shogi.Ok) and len(r_b2.value[1]) >= 2:
                    th_b2 = probe_null_move_threat(r_b2.value[0], evaluator, normal_eval=br.ev_best, movetime_ms=null_mt)
                    if th_b2 is not None:
                        notes.append(format_null_move_threat_line(f"仮想{br.ply + 1}手目 {r_b2.value[1][1]}", th_b2))
            if notes:
                br = VerifiedReviewBranch(
                    ply=br.ply,
                    turn=br.turn,
                    played_usi=br.played_usi,
                    played_jp=br.played_jp,
                    ev_best=br.ev_best,
                    ev_played=br.ev_played,
                    best_pv_usi=br.best_pv_usi,
                    best_pv_jp=br.best_pv_jp,
                    mover_loss_cp=br.mover_loss_cp,
                    wr_delta_pct=br.wr_delta_pct,
                    has_mate_swing=br.has_mate_swing,
                    verdict=br.verdict,
                    is_desperate_check=br.is_desperate_check,
                    threat_notes=tuple(notes),
                )
        final_branches.append(br)
    return final_branches, scan_scores


def format_review_report(
    entries: Sequence[KifMoveEntry],
    states: Sequence[shogi.BoardState],
    branches: Sequence[VerifiedReviewBranch],
    engine_name: str = "USIエンジン",
    include_protocol: bool = True,
) -> str:
    """検証済み VerifiedReviewBranch リストから 1局ハイライト感想戦レポートを整形する純粋関数"""
    lines = [
        f"=== {REPORT_TITLE_PREFIX}: 1局ハイライト感想戦レポート (全{len(entries)}手 / 抽出{len(branches)}分岐) ===",
        f"※各分岐とも {engine_name} で再解析済み。",
        REPORT_LEGEND_LINE,
        "",
    ]
    if not branches:
        lines.append("※本局では明確な疑問手・評価値急変（最善手と異なる損失手）は検出されませんでした。")
        lines.append("")

    prev_ply = 0
    for br in branches:
        base_st = states[br.ply - 1]
        persp = br.turn
        turn_jp = "先手(▲)" if persp == shogi.SENTE else "後手(△)"
        actual_kif_seq = [ent.move_raw for ent in entries[br.ply - 1 : br.ply + 4]]

        interval_line = summarize_interval_between_plies(entries, states, prev_ply, br.ply)
        if interval_line:
            lines.append(interval_line)

        lines.append(
            f"## 分岐 {br.ply}手目 ({turn_jp}) | {br.verdict} (Δ勝率 {br.wr_delta_pct:.1f}% | Δ{br.mover_loss_cp:,} cp)"
        )
        lines.append(format_compact_position_summary(base_st))
        lines.append(f"  - 本譜 `{br.played_jp}`: 評価値 {br.ev_played.format_score()}")
        actual_reply_raw = entries[br.ply].move_raw if br.ply < len(entries) else None
        refute_note = format_played_refutation_line(
            states[br.ply], actual_reply_raw, br.ev_played, base_st.ply
        )
        if refute_note:
            lines.append(refute_note)
        lines.append(
            f"  - 推奨 `{br.best_pv_jp[0] if br.best_pv_jp else '?'}`: 評価値 {br.ev_best.format_score()} | PV: {' ➔ '.join(br.best_pv_jp)}"
        )
        merge_note = detect_review_branch_insertion_merge(
            base_st.ply, br.played_usi, br.played_jp, br.best_pv_usi, br.best_pv_jp
        )
        if merge_note:
            lines.append(merge_note)
        if br.is_desperate_check:
            lines.append("  " + (MARKER_DESPERATE_SPITE_CHECK if "延命王手" in br.verdict else MARKER_DESPERATE_DELAY))
        lines.append(_build_branch_two_point_diff(base_st, persp, actual_kif_seq, "main(実戦)", is_virtual=False))
        lines.append(_build_branch_two_point_diff(base_st, persp, br.best_pv_usi[:5], "if_best(推奨)", is_virtual=True))
        if br.threat_notes:
            lines.extend(br.threat_notes)
        comp_block = format_branch_comparison_summary(
            base_st, actual_kif_seq, br.best_pv_usi[:5], "main(実戦)", "if_best(推奨)", br.ev_played, br.ev_best, max_plies=5
        )
        if comp_block:
            lines.append(comp_block)
        lines.append("")
        prev_ply = br.ply

    if include_protocol:
        lines.append(format_protocol_block("\n".join(lines)))
    return "\n".join(lines)


def run_review(
    entries: Sequence[KifMoveEntry],
    states: Sequence[shogi.BoardState],
    evaluator: EngineEvaluator,
    top_n: int = 5,
    movetime_ms: int = 400,
    scan_movetime_ms: int = 120,
    use_kif_scores: bool = True,
    include_protocol: bool = True,
) -> str:
    """1局のハイライト分岐 TOP N を抽出し、本譜 vs 推奨の 1Dトポロジー差分レポートを生成する"""
    branches, _ = collect_verified_review_branches(
        entries=entries,
        states=states,
        evaluator=evaluator,
        top_n=top_n,
        movetime_ms=movetime_ms,
        scan_movetime_ms=scan_movetime_ms,
        use_kif_scores=use_kif_scores,
    )
    engine_name = getattr(evaluator, "engine_name", "") or "USIエンジン"
    return format_review_report(
        entries=entries,
        states=states,
        branches=branches,
        engine_name=engine_name,
        include_protocol=include_protocol,
    )
