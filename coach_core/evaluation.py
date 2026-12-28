"""
coach_core/evaluation.py
勝率換算・感想戦分水嶺選定・1手パス脅威分類＆空間連関・延命王手判定（純粋層）。
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Sequence

from coach_core import shogi
from coach_core.models import NullMoveThreat, ReviewScanRecord, UsiEvalResult
from coach_core.moves import usi_to_candidate


def is_mover_missed_mate(turn: str, played_cp: int, rec_cp: int) -> bool:
    """手番側に勝ちの詰みがあったのに実戦で非詰みへ逃したか判定する純粋関数"""
    return (turn == shogi.SENTE and rec_cp >= 29000 and played_cp < 29000) or (
        turn == shogi.GOTE and rec_cp <= -29000 and played_cp > -29000
    )


def classify_eval_gap(
    gap_cp: int,
    has_mate_swing: bool = False,
    wr_delta_pct: float | None = None,
    is_missed_mate: bool = False,
) -> str:
    """評価値差（および Δ勝率）を人間・LLM向けの直感ラベルへ分類する純粋関数"""
    if wr_delta_pct is not None:
        if has_mate_swing:
            if is_missed_mate and wr_delta_pct >= 5.0:
                return "🚨勝敗直結(詰み逃し)"
            return "🚨勝敗直結(詰み絡み)" if wr_delta_pct >= 10.0 else "⏳詰み絡み(大勢は優勢帯)"
        if wr_delta_pct >= 15.0:
            return "⚠️大差(最大の分水嶺)"
        if wr_delta_pct >= 10.0:
            return "⚠️明確な分水嶺"
        if wr_delta_pct >= 5.0:
            return "⚡有力なポイント(やや疑問)"
        if gap_cp <= 50:
            return "ほぼ互角(棋風の好み)"
        if gap_cp < 150:
            return "ほぼ互角(方針の違い)"
        return "優勢内の精度差(方針の違い)"
    if has_mate_swing:
        return "🚨勝敗直結(詰み絡み)"
    if gap_cp <= 50:
        return "ほぼ互角(棋風の好み)"
    if gap_cp <= 200:
        return "微差(やや疑問)"
    if gap_cp <= 500:
        return "明確な差(疑問手)"
    return "⚠️大差(悪手)"


def score_to_winrate(score_cp: int) -> float:
    """先手視点評価値(cp)を Ponanza/やねうら王標準シグモイド勝率 [0.0, 1.0] へ変換する純粋関数"""
    if score_cp >= 29000:
        return 1.0
    if score_cp <= -29000:
        return 0.0
    clamped = max(-10000, min(10000, int(score_cp)))
    return 1.0 / (1.0 + math.exp(-clamped / 600.0))


def compute_mover_loss_cp(turn: str, played_cp: int, rec_cp: int) -> int:
    """手番視点の損失(cp)を返す純粋関数（正=手番側の損失、負=手番側に有利化・地平線上昇）"""
    return (rec_cp - played_cp) if turn == shogi.SENTE else (played_cp - rec_cp)


def derive_review_scan_movetime_ms(movetime_ms: int) -> int:
    """1局感想戦の本解析時間(movetime_ms)に応じて全手スキャン時間(scan_movetime_ms)を自動算出する純粋関数"""
    mt = max(50, int(movetime_ms))
    if mt <= 500:
        return 120
    if mt <= 1000:
        return 250
    if mt <= 2000:
        return 400
    if mt <= 3000:
        return 500
    return 800


def augment_horizon_breakthrough_records(
    records: Sequence[ReviewScanRecord],
    threshold_cp: int = 180,
) -> list[ReviewScanRecord]:
    """
    生KIFの浅スキャン(Stage 1)で、次手(ply+1)に相手が浅読み予想を +threshold_cp 以上上回る
    水平線突破の好手・妙手を指した場合、その直前手(ply)を真の疑問手候補として遡及補正する純粋関数。
    追加のUSI探索コストはゼロで、最終採否は Stage 2 本解析が厳密に判定する。
    """
    out = list(records)
    n = len(out)
    for i in range(1, n):
        prev_rec = out[i - 1]
        cur_rec = out[i]
        if cur_rec.ply != prev_rec.ply + 1 or cur_rec.turn == prev_rec.turn:
            continue
        cur_loss = compute_mover_loss_cp(cur_rec.turn, cur_rec.played_cp, cur_rec.rec_cp)
        if cur_loss > -threshold_cp:
            continue

        # prev_rec.turn にとって最も悪化したスコア (ply, ply+1, ply+2) を採用
        candidates = [prev_rec.played_cp, cur_rec.played_cp]
        if i + 1 < n and out[i + 1].ply == cur_rec.ply + 1:
            candidates.append(out[i + 1].played_cp)
        worst_cp = min(candidates) if prev_rec.turn == shogi.SENTE else max(candidates)
        orig_loss = compute_mover_loss_cp(prev_rec.turn, prev_rec.played_cp, prev_rec.rec_cp)
        new_loss = compute_mover_loss_cp(prev_rec.turn, worst_cp, prev_rec.rec_cp)
        if new_loss > orig_loss:
            out[i - 1] = replace(prev_rec, played_cp=worst_cp, scan_best_usi="")
    return out


def pick_review_highlight_plies(
    records: Sequence[tuple[int, int, int] | ReviewScanRecord],
    top_n: int = 5,
    min_cp_gap: int = 200,
    *,
    fallback_min_cp_gap: int | None = None,
) -> list[int]:
    """
    ReviewScanRecord または (ply, played_score_cp, rec_score_cp) の配列から、
    手番方向付き損失・勝率変動(Δ勝率)・逆転優先で1局のターニングポイント TOP N を抽出する純粋関数。
    """
    normalized: list[ReviewScanRecord] = []
    for rec in records:
        if isinstance(rec, ReviewScanRecord):
            normalized.append(rec)
        else:
            ply, played_cp, rec_cp = rec
            inferred_turn = shogi.SENTE if (ply % 2 == 1) else shogi.GOTE
            normalized.append(ReviewScanRecord(ply=ply, turn=inferred_turn, played_cp=played_cp, rec_cp=rec_cp))

    def _score_with_threshold(thresh: int) -> list[tuple[float, int, int]]:
        scored_list: list[tuple[float, int, int]] = []
        for r in normalized:
            if r.scan_best_usi and r.played_usi and r.scan_best_usi == r.played_usi:
                continue
            loss_cp = compute_mover_loss_cp(r.turn, r.played_cp, r.rec_cp)
            if loss_cp < thresh:
                continue
            wr_p = score_to_winrate(r.played_cp)
            wr_r = score_to_winrate(r.rec_cp)
            wr_delta = abs(wr_r - wr_p)

            already_decided = (wr_p >= 0.97 and wr_r >= 0.97) or (wr_p <= 0.03 and wr_r <= 0.03)
            if already_decided or r.deprioritize:
                priority = wr_delta * 0.1
            else:
                is_flip = (wr_p - 0.5) * (wr_r - 0.5) < 0 and loss_cp >= 500
                missed_mate = is_mover_missed_mate(r.turn, r.played_cp, r.rec_cp) and wr_delta >= 0.05
                is_mate_swing = (abs(r.played_cp) >= 29000) != (abs(r.rec_cp) >= 29000)
                mate_bonus = 0.25 if missed_mate else (0.10 if is_mate_swing else 0.0)
                priority = wr_delta + (0.10 if is_flip else 0.0) + mate_bonus
            scored_list.append((priority, loss_cp, r.ply))
        scored_list.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return scored_list

    scored = _score_with_threshold(min_cp_gap)
    if fallback_min_cp_gap is not None and len(scored) < top_n and fallback_min_cp_gap < min_cp_gap:
        scored = _score_with_threshold(fallback_min_cp_gap)

    picked: list[int] = []
    for _, _, ply in scored:
        if len(picked) >= top_n:
            break
        if any(abs(ply - p) <= 1 for p in picked):
            continue
        picked.append(ply)

    if len(picked) < top_n:
        for _, _, ply in scored:
            if len(picked) >= top_n:
                break
            if ply not in picked:
                picked.append(ply)

    picked.sort()
    return picked


def classify_null_move_threat(
    mover_side: str,
    normal_eval: UsiEvalResult,
    null_eval: UsiEvalResult,
) -> tuple[str, int]:
    """通常評価と1手パス後評価から、直前着手側の本命脅威を役割ラベルへ分類する純粋関数"""
    n_sc = normal_eval.numeric_sente_score()
    u_sc = null_eval.numeric_sente_score()
    gain_cp = (u_sc - n_sc) if mover_side == shogi.SENTE else (n_sc - u_sc)

    mate = null_eval.mate_sente_plies
    if mate is not None and ((mover_side == shogi.SENTE and mate > 0) or (mover_side == shogi.GOTE and mate < 0)):
        return f"【詰めろ(放置で{abs(mate)}手詰み)】", gain_cp

    wr_n = score_to_winrate(n_sc) if mover_side == shogi.SENTE else (1.0 - score_to_winrate(n_sc))
    wr_u = score_to_winrate(u_sc) if mover_side == shogi.SENTE else (1.0 - score_to_winrate(u_sc))
    wr_gain = wr_u - wr_n

    if (wr_n < 0.55 and wr_u >= 0.70) or wr_gain >= 0.20 or gain_cp >= 800:
        return "【放置厳禁(受け必須)】", gain_cp
    if gain_cp >= 200 or wr_gain >= 0.08:
        return "【継続の狙い】", gain_cp
    if (
        normal_eval.score_sente_cp is not None
        and null_eval.score_sente_cp is not None
        and abs(n_sc) <= 300
        and gain_cp <= 30
    ):
        return "【手待ち・間合い局面(手番渡し歓迎)】", gain_cp
    return "【緩やかな狙い】", gain_cp


def is_threat_linked_to_last_move(
    state_after_move: shogi.BoardState,
    null_cand: shogi.CandidateMove,
) -> bool:
    """1手パス最善初手が直前手(last_dest)と盤上で空間連関しているか判定する純粋関数"""
    last_dest = state_after_move.last_dest
    if last_dest is None:
        return True

    if not null_cand.is_drop and null_cand.src == last_dest:
        return True

    targets: set[tuple[int, int]] = {null_cand.dst}
    if null_cand.src is not None:
        targets.add(null_cand.src)
    if any(max(abs(t[0] - last_dest[0]), abs(t[1] - last_dest[1])) <= 2 for t in targets):
        return True

    influence: set[tuple[int, int]] = set()
    prev_p = state_after_move.board.get(last_dest)
    if prev_p is not None:
        lc, lr = last_dest
        for dc, dr in shogi.step_vectors(prev_p.owner, prev_p.kind):
            nc, nr = lc + dc, lr + dr
            if shogi.in_board(nc, nr):
                influence.add((nc, nr))
        for dc, dr in shogi.slide_directions(prev_p.owner, prev_p.kind):
            nc, nr = lc + dc, lr + dr
            hits = 0
            while shogi.in_board(nc, nr):
                influence.add((nc, nr))
                if (nc, nr) in state_after_move.board:
                    hits += 1
                    if hits >= 2:
                        break
                nc += dc
                nr += dr
        if any(t in influence for t in targets):
            return True

    opp_king_sq = shogi.find_king(state_after_move.board, state_after_move.turn)
    if opp_king_sq is not None:
        null_st = shogi.BoardState(
            board=state_after_move.board,
            hands=state_after_move.hands,
            turn=shogi.opposite_turn(state_after_move.turn),
            ply=state_after_move.ply,
            last_dest=state_after_move.last_dest,
            history=state_after_move.history,
        )
        after_null = shogi.apply_candidate_move(null_st, null_cand)
        if shogi.is_in_check(after_null):
            if opp_king_sq in influence or max(
                abs(opp_king_sq[0] - last_dest[0]), abs(opp_king_sq[1] - last_dest[1])
            ) <= 2:
                return True

    return False


def format_null_move_threat_line(tag: str, threat: NullMoveThreat) -> str:
    """NullMoveThreat を役割ラベル付き1行テキストへ整形する純粋関数"""
    pv_s = " ➔ ".join(threat.pv_jp)
    disp_label = threat.label
    if not threat.is_linked_to_last_move and disp_label.startswith("【") and "手待ち・間合い局面" not in disp_label:
        disp_label = "【別方面の" + disp_label[1:]
    if "詰めろ" in disp_label:
        return f"  [1手パス検証/{tag}] {disp_label}: {pv_s}"
    return f"  [1手パス検証/{tag}] {disp_label}(放置時評価 {threat.null_eval.format_score()}): {pv_s}"


def is_desperate_spite_check_pv(
    base_state: shogi.BoardState,
    ev_best: UsiEvalResult,
    ev_played: UsiEvalResult,
) -> bool:
    """
    すでに大差で敗勢(-1500cp以下)かつ本譜のみ被詰みの局面で、
    推奨手が「自玉の即詰みを先延ばしにするための駒捨て延命王手(Spite Check)」かどうかを判定する純粋関数。
    """
    if not ev_best.pv_usi:
        return False
    turn = base_state.turn
    if ev_best.mate_sente_plies is not None:
        return False
    mover_best_cp = ev_best.numeric_sente_score() if turn == shogi.SENTE else -ev_best.numeric_sente_score()
    if mover_best_cp > -1500:
        return False

    if ev_played.mate_sente_plies is None:
        return False
    played_is_mover_mated = (ev_played.mate_sente_plies < 0) if turn == shogi.SENTE else (ev_played.mate_sente_plies > 0)
    if not played_is_mover_mated:
        return False

    r1 = usi_to_candidate(base_state, ev_best.pv_usi[0])
    if isinstance(r1, shogi.Err):
        return False
    c1 = r1.value
    st1 = shogi.apply_candidate_move(base_state, c1)
    if not shogi.is_in_check(st1):
        return False

    if len(ev_best.pv_usi) < 2:
        return False
    r2 = usi_to_candidate(st1, ev_best.pv_usi[1])
    if isinstance(r2, shogi.Err):
        return False
    c2 = r2.value
    if not c2.is_drop and c2.dst == c1.dst:
        return True
    if len(ev_best.pv_usi) >= 3:
        st2 = shogi.apply_candidate_move(st1, c2)
        r3 = usi_to_candidate(st2, ev_best.pv_usi[2])
        if isinstance(r3, shogi.Ok):
            st3 = shogi.apply_candidate_move(st2, r3.value)
            if shogi.is_in_check(st3):
                return True
    return False
