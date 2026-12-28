"""
coach_core/topology.py
1Dトポロジー抽出・射線/絶対ピン判定・玉空間指標・Git風Diff・PV合流・とがめ筋出力（純粋層）。
"""

from __future__ import annotations

import re
from collections import deque
from typing import Sequence

from coach_core import shogi
from coach_core.models import (
    KingSpaceMetrics,
    KifMoveEntry,
    StepChangeAttribution,
    TopologySnapshot,
    UsiEvalResult,
    _PIECE_VALUE_MAP,
)
from coach_core.moves import (
    apply_move_sequence,
    candidate_to_usi,
    format_move_with_direction,
    resolve_any_move,
    summarize_hand_events,
)
from coach_core.prompts import MARKER_VALUE_REVERSAL


_CONTACT_KEY_RE = re.compile(r"^\[[▲△]([1-9])([1-9])(.+)\]$")


def _format_side_balance_summary(
    board: dict[tuple[int, int], shogi.Piece],
    sq: tuple[int, int],
    side: str,
    label: str,
) -> str:
    """1マスに対する片側の利き数・利き駒名リスト・制約内訳(玉/ピン駒名/王手放置)をフォーマットする純粋関数"""
    atks = shogi.get_attackers(board, sq, side)
    if not atks:
        return f"{label}0"
    eff = 0
    king_cnt = 0
    pinned_names: list[str] = []
    check_cnt = 0
    attacker_names: list[str] = []
    mk = "▲" if side == shogi.SENTE else "△"
    for s, p in sorted(atks, key=lambda x: x[0]):
        attacker_names.append(f"{s[0]}{s[1]}{shogi.PIECE_KANJI[p.kind]}")
        rk = shogi.classify_pin_or_check_restriction(board, s, sq, side)
        if not rk or rk == "unresolved_check":
            eff += 1
        elif rk == "king_danger":
            king_cnt += 1
        elif rk == "pin":
            pinned_names.append(f"{mk}{s[0]}{s[1]}{shogi.PIECE_KANJI[p.kind]}")
        else:
            check_cnt += 1
    names_tag = f"[{','.join(attacker_names)}]"
    if eff == len(atks):
        return f"{label}{len(atks)}{names_tag}"
    details: list[str] = []
    if king_cnt:
        details.append(f"玉{king_cnt}")
    if pinned_names:
        details.append(f"{','.join(pinned_names)}ピン")
    if check_cnt:
        details.append(f"王手放置{check_cnt}")
    return f"{label}{len(atks)}{names_tag}(実効{eff}:{','.join(details)})"


def describe_ray_board_direction(
    src_sq: tuple[int, int],
    dst_sq: tuple[int, int],
    fallback_dir: str = "",
) -> str:
    """射線の向きを視点非依存の軸表記（N筋縦・N段横・斜め・跳躍）へ変換する純粋関数"""
    dc = dst_sq[0] - src_sq[0]
    dr = dst_sq[1] - src_sq[1]
    if dc == 0 and dr != 0:
        return f"{src_sq[0]}筋縦"
    if dr == 0 and dc != 0:
        return f"{src_sq[1]}段横"
    if abs(dc) == abs(dr) and dc != 0:
        return "斜め"
    if abs(dc) == 1 and abs(dr) == 2:
        return "跳躍"
    return fallback_dir or "直線"


def classify_ray_pin_restriction(
    board: dict[tuple[int, int], shogi.Piece],
    pinner_sq: tuple[int, int],
    pinned_sq: tuple[int, int],
    king_sq: tuple[int, int],
) -> str:
    """
    射線 pinner_sq -> pinned_sq -> king_sq において、pinned_sq の駒が実際に移動・利き制限を受けるか判定する純粋関数。
    返り値: "" (偽ピン) / "full" (完全不動) / "partial" (軸外へ移動不可)
    """
    p = board.get(pinned_sq)
    if p is None:
        return ""

    px, py = pinner_sq
    kx, ky = king_sq
    dc = kx - px
    dr = ky - py
    if (dc == 0 and dr == 0) or (dc != 0 and dr != 0 and abs(dc) != abs(dr)):
        return ""
    ux = 0 if dc == 0 else (1 if dc > 0 else -1)
    uy = 0 if dr == 0 else (1 if dr > 0 else -1)

    ray_line: set[tuple[int, int]] = set()
    cx, cy = px, py
    while shogi.in_board(cx, cy) and (cx, cy) != (kx, ky):
        ray_line.add((cx, cy))
        cx += ux
        cy += uy

    reach: set[tuple[int, int]] = set()
    sc, sr = pinned_sq
    for vdc, vdr in shogi.step_vectors(p.owner, p.kind):
        nc, nr = sc + vdc, sr + vdr
        if shogi.in_board(nc, nr):
            reach.add((nc, nr))
    for sdc, sdr in shogi.slide_directions(p.owner, p.kind):
        nc, nr = sc + sdc, sr + sdr
        while shogi.in_board(nc, nr):
            reach.add((nc, nr))
            if (nc, nr) in board:
                break
            nc += sdc
            nr += sdr

    reach.discard(king_sq)
    if not reach:
        return ""

    on_ray = sum(1 for sq in reach if sq in ray_line)
    off_ray = len(reach) - on_ray
    if off_ray == 0:
        return ""
    return "full" if on_ray == 0 else "partial"


def analyze_king_space(state: shogi.BoardState, side: str) -> KingSpaceMetrics:
    """玉の安全度3指標（1手先退路数・BFS深さ2安全脱出空間・上部方向安全マス数）を算出する純粋関数"""
    opp = shogi.opposite_turn(side)
    km = shogi.analyze_king_escape(state, side)
    if km.king_sq is None:
        return KingSpaceMetrics(0, 0, 0)

    kx, ky = km.king_sq
    board_without_king = {sq: p for sq, p in state.board.items() if sq != km.king_sq}

    def _is_safe_step(sq: tuple[int, int]) -> bool:
        if not shogi.in_board(sq[0], sq[1]):
            return False
        occ = state.board.get(sq)
        if occ is not None and occ.owner == side:
            return False
        hypo = dict(board_without_king)
        hypo[sq] = shogi.Piece(side, "OU")
        return not shogi.is_square_attacked(hypo, sq, opp)

    visited: set[tuple[int, int]] = {km.king_sq}
    safe_d2: set[tuple[int, int]] = set()
    q: deque[tuple[tuple[int, int], int]] = deque([(km.king_sq, 0)])
    while q:
        (cx, cy), dist = q.popleft()
        if dist >= 2:
            continue
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if dx == 0 and dy == 0:
                    continue
                nsq = (cx + dx, cy + dy)
                if nsq in visited:
                    continue
                if _is_safe_step(nsq):
                    visited.add(nsq)
                    safe_d2.add(nsq)
                    q.append((nsq, dist + 1))

    forward_dr = -1 if side == shogi.SENTE else 1
    upper_cnt = sum(1 for _, ry in safe_d2 if (ry - ky) * forward_dr > 0)
    return KingSpaceMetrics(len(km.safe_escapes), len(safe_d2), upper_cnt)


def format_king_escape_absolute(state: shogi.BoardState) -> str:
    """両玉の安全退路（および基準局面に真の絶対ピンがあれば @Absolute_Pins）を絶対主語でフォーマットする純粋関数"""
    sm = shogi.analyze_king_escape(state, shogi.SENTE)
    gm = shogi.analyze_king_escape(state, shogi.GOTE)
    sp_s = analyze_king_space(state, shogi.SENTE)
    sp_g = analyze_king_space(state, shogi.GOTE)

    def _fmt_king(
        label: str, opp_label: str, m: shogi.KingEscapeMetrics, sp: KingSpaceMetrics, opp_side: str
    ) -> str:
        ksq = f"{m.king_sq[0]}{m.king_sq[1]}" if m.king_sq is not None else "なし"
        escs = ", ".join(f"({c}{r})" for c, r in m.safe_escapes)
        opp_hand = state.hands.get(opp_side, {})
        hand_list = ", ".join(
            shogi.PIECE_KANJI[k] for k in ("HI", "KA", "KI", "GI", "KE", "KY", "FU") if opp_hand.get(k, 0) > 0
        ) or "なし"
        return (
            f"  - {label}[{('▲' if opp_side == shogi.GOTE else '△')}{ksq}玉]: "
            f"安全退路 {len(m.safe_escapes)}マス [{escs}] / 玉の懐(広がり){sp.space_d2}マス(上部{sp.upper_space}) "
            f"(玉周囲への{opp_label}利き接触: {m.zone_pressure_count}マス / {opp_label}持駒: {hand_list})"
        )

    lines = [
        "@King_Escape (両玉の安全退路: 相手利きなしの移動可能マス)",
        _fmt_king("▲先手玉", "△後手", sm, sp_s, shogi.GOTE),
        _fmt_king("△後手玉", "▲先手", gm, sp_g, shogi.SENTE),
    ]
    snap = compute_topology_snapshot(state)
    if snap.absolute_pins:
        lines.append("@Absolute_Pins (基準局面の絶対ピン: 動くと王手になる制約)")
        for pin_desc in sorted(snap.absolute_pins):
            lines.append(f"  - {pin_desc}")
    return "\n".join(lines)


def compute_topology_snapshot(state: shogi.BoardState, perspective: str = shogi.SENTE) -> TopologySnapshot:
    """1局面の1Dトポロジー要点（玉退路・持駒・射線・接触天秤・大駒可動域）を絶対主語(▲/△)で抽出する純粋関数"""
    _ = perspective
    _, rays = shogi.extract_1d_lasers_raw(state)
    sm = shogi.analyze_king_escape(state, shogi.SENTE)
    gm = shogi.analyze_king_escape(state, shogi.GOTE)

    def _hand_summary(side: str) -> str:
        h = state.hands.get(side, {})
        items = [f"{shogi.PIECE_KANJI[k]}{h[k]}" for k in ("HI", "KA", "KI", "GI", "KE", "KY", "FU") if h.get(k, 0) > 0]
        return ",".join(items) if items else "なし"

    ray_set: set[str] = set()
    pin_set: set[str] = set()
    for rr in rays:
        mk = "▲" if rr.owner == shogi.SENTE else "△"
        src_lbl = f"{mk}{rr.src_sq[0]}{rr.src_sq[1]}{shogi.PIECE_KANJI[rr.src_piece.kind]}"
        ep = ",".join(f"{x}{y}" for x, y in rr.empty_path)
        if rr.first_hit is not None:
            dir_vis = describe_ray_board_direction(rr.src_sq, rr.first_hit[0], rr.dir_name)
            fmk = "▲" if rr.first_hit[1].owner == shogi.SENTE else "△"
            fh = f"{fmk}{rr.first_hit[0][0]}{rr.first_hit[0][1]}{shogi.PIECE_KANJI[rr.first_hit[1].kind]}"
            fh_role = "味方支え" if rr.first_hit[1].owner == rr.owner else "敵狙い"
            sh = ""
            if rr.second_hit is not None:
                smk = "▲" if rr.second_hit[1].owner == shogi.SENTE else "△"
                sh_lbl = f"{smk}{rr.second_hit[0][0]}{rr.second_hit[0][1]}{shogi.PIECE_KANJI[rr.second_hit[1].kind]}"
                pin_tag = ""
                if (
                    rr.first_hit[1].owner != rr.owner
                    and rr.second_hit[1].owner != rr.owner
                    and rr.second_hit[1].kind == "OU"
                ):
                    pin_mode = classify_ray_pin_restriction(
                        state.board, rr.src_sq, rr.first_hit[0], rr.second_hit[0]
                    )
                    if pin_mode:
                        pin_tag = " ‹※絶対ピン!›"
                        mode_jp = "完全不動" if pin_mode == "full" else "軸外へ移動不可"
                        pin_set.add(f"[{fh}]は[{src_lbl}]により{mode_jp}(動くと{sh_lbl}に王手)")
                sh = f" ￤ 影:[{sh_lbl}]{pin_tag}"
            ray_set.add(f"[{src_lbl}]({dir_vis}:空{ep or '0'})─{fh_role}→[{fh}]{sh}")

    bal_map: dict[str, str] = {}
    losing_atks: set[str] = set()
    for sq, p in state.board.items():
        sa = shogi.get_attackers(state.board, sq, shogi.SENTE)
        ga = shogi.get_attackers(state.board, sq, shogi.GOTE)
        if (p.owner == shogi.SENTE and ga) or (p.owner == shogi.GOTE and sa):
            mk = "▲" if p.owner == shogi.SENTE else "△"
            s_str = _format_side_balance_summary(state.board, sq, shogi.SENTE, "▲利き")
            g_str = _format_side_balance_summary(state.board, sq, shogi.GOTE, "△利き")
            key_lbl = f"[{mk}{sq[0]}{sq[1]}{shogi.PIECE_KANJI[p.kind]}]"
            bal_map[key_lbl] = f"{s_str} vs {g_str}"

            ally_atks = sa if p.owner == shogi.SENTE else ga
            opp_atks = ga if p.owner == shogi.SENTE else sa
            opp_side = shogi.opposite_turn(p.owner)
            has_ally_def = any(
                shogi.classify_pin_or_check_restriction(state.board, s, sq, p.owner) in ("", "unresolved_check")
                for s, _ in ally_atks
            )
            eff_opp_vals = [
                _PIECE_VALUE_MAP.get(op.kind, 0)
                for s, op in opp_atks
                if shogi.classify_pin_or_check_restriction(state.board, s, sq, opp_side) in ("", "unresolved_check")
                and op.kind != "OU"
            ]
            p_val = _PIECE_VALUE_MAP.get(p.kind, 0)
            if has_ally_def and eff_opp_vals and p_val > 0 and min(eff_opp_vals) > p_val:
                losing_atks.add(key_lbl)

    mob: dict[str, int] = {}
    mob_detail: dict[str, str] = {}
    for sq, p in sorted(state.board.items()):
        if p.kind in ("HI", "KA", "RY", "UM"):
            mk = "▲" if p.owner == shogi.SENTE else "△"
            opp_side = shogi.opposite_turn(p.owner)
            opp_mk = "△" if p.owner == shogi.SENTE else "▲"
            probe_st = shogi.BoardState(
                board=state.board, hands=state.hands, turn=p.owner,
                ply=state.ply, last_dest=state.last_dest, history=state.history,
            )
            dsts = {c.dst for c in shogi.generate_legal_candidates(probe_st) if c.src == sq}
            safe_cnt = 0
            for dst in dsts:
                hypo_board = dict(state.board)
                hypo_board.pop(sq, None)
                hypo_board[dst] = p
                opp_atks = shogi.get_attackers(hypo_board, dst, opp_side)
                has_eff_opp = any(
                    not shogi.classify_pin_or_check_restriction(hypo_board, s, dst, opp_side)
                    for s, _ in opp_atks
                )
                if not has_eff_opp:
                    safe_cnt += 1
            cur_opp_atks = shogi.get_attackers(state.board, sq, opp_side)
            under_attack = any(
                not shogi.classify_pin_or_check_restriction(state.board, s, sq, opp_side)
                for s, _ in cur_opp_atks
            )
            lbl = f"{mk}{sq[0]}{sq[1]}{shogi.PIECE_KANJI[p.kind]}"
            mob[lbl] = len(dsts)
            atk_tag = f"({opp_mk}当たり)" if under_attack else ""
            mob_detail[lbl] = f"安全{safe_cnt}/全{len(dsts)}{atk_tag}"

    all_piece_keys = frozenset(
        f"[{'▲' if p.owner == shogi.SENTE else '△'}{sq[0]}{sq[1]}{shogi.PIECE_KANJI[p.kind]}]"
        for sq, p in state.board.items()
    )
    sp_s = analyze_king_space(state, shogi.SENTE)
    sp_g = analyze_king_space(state, shogi.GOTE)
    return TopologySnapshot(
        sente_king=(sm.king_sq, sm.safe_escapes, sm.zone_pressure_count),
        gote_king=(gm.king_sq, gm.safe_escapes, gm.zone_pressure_count),
        hands=(_hand_summary(shogi.SENTE), _hand_summary(shogi.GOTE)),
        rays=frozenset(ray_set),
        contested_balances=bal_map,
        major_mobility=mob,
        in_check=shogi.is_in_check(state),
        perspective=perspective,
        absolute_pins=frozenset(pin_set),
        major_mobility_detail=mob_detail,
        piece_keys=all_piece_keys,
        sente_king_space=(sp_s.adj_safe, sp_s.space_d2, sp_s.upper_space),
        gote_king_space=(sp_g.adj_safe, sp_g.space_d2, sp_g.upper_space),
        losing_attack_keys=frozenset(losing_atks),
    )


def _compact_move_label(turn: str, cand: shogi.CandidateMove) -> str:
    """発生手目タグ用の簡潔な指し手ラベル (例: ▲５九角 / △６六飛打)"""
    mk = "▲" if turn == shogi.SENTE else "△"
    dc, dr = cand.dst
    kanji = shogi.PIECE_KANJI[cand.piece_kind]
    prom = "成" if cand.is_promote else ""
    drop = "打" if cand.is_drop else ""
    return f"{mk}{dc}{dr}{kanji}{prom}{drop}"


def _collect_step_change_attribution(
    base_state: shogi.BoardState,
    move_tokens: Sequence[str],
    is_virtual: bool = False,
) -> StepChangeAttribution:
    """手順を1手ずつ進め、玉退路の開通/閉鎖・絶対ピン発生が起きた通算手数と注目マスを収集する純粋関数"""
    cur = base_state
    prev_snap = compute_topology_snapshot(base_state)
    sente_open: dict[tuple[int, int], str] = {}
    sente_close: dict[tuple[int, int], str] = {}
    gote_open: dict[tuple[int, int], str] = {}
    gote_close: dict[tuple[int, int], str] = {}
    pin_added: dict[str, str] = {}
    focus: set[tuple[int, int]] = set()
    major_evades: list[str] = []
    prev_board: dict[tuple[int, int], shogi.Piece] | None = None

    step_idx = 0
    for raw_tok in move_tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        res = resolve_any_move(cur, tok)
        if isinstance(res, shogi.Err):
            break
        step_idx += 1
        cand = res.value
        focus.add(cand.dst)
        if cand.src is not None:
            focus.add(cand.src)
        abs_ply = base_state.ply + step_idx
        ply_prefix = f"仮想{abs_ply}手目" if is_virtual else f"{abs_ply}手目"
        tag = f"{ply_prefix}{_compact_move_label(cur.turn, cand)}"
        nxt = shogi.apply_candidate_move(cur, cand)
        nxt_snap = compute_topology_snapshot(nxt)

        if (
            step_idx >= 2
            and not cand.is_drop
            and cand.src is not None
            and cand.piece_kind in ("HI", "KA", "RY", "UM")
            and cur.board.get(cand.dst) is None
        ):
            opp = shogi.opposite_turn(cur.turn)
            opp_mk = "△" if opp == shogi.GOTE else "▲"
            cur_atks = shogi.get_attackers(cur.board, cand.src, opp)
            prev_atk_sqs = (
                {s for s, _ in shogi.get_attackers(prev_board, cand.src, opp)}
                if prev_board is not None
                else set()
            )
            new_atks = [(s, p) for s, p in sorted(cur_atks, key=lambda x: x[0]) if s not in prev_atk_sqs]
            if new_atks and not shogi.is_square_attacked(nxt.board, cand.dst, opp):
                atk_lbl = "・".join(f"{opp_mk}{s[0]}{s[1]}{shogi.PIECE_KANJI[p.kind]}" for s, p in new_atks)
                major_evades.append(f"{tag}({cand.src[0]}{cand.src[1]})（{atk_lbl}の当たりを回避）")

        if prev_snap.sente_king[0] == nxt_snap.sente_king[0]:
            p_set, n_set = set(prev_snap.sente_king[1]), set(nxt_snap.sente_king[1])
            for sq in n_set - p_set:
                sente_open[sq] = tag
            for sq in p_set - n_set:
                sente_close[sq] = tag
        if prev_snap.gote_king[0] == nxt_snap.gote_king[0]:
            p_set, n_set = set(prev_snap.gote_king[1]), set(nxt_snap.gote_king[1])
            for sq in n_set - p_set:
                gote_open[sq] = tag
            for sq in p_set - n_set:
                gote_close[sq] = tag
        for p_desc in nxt_snap.absolute_pins - prev_snap.absolute_pins:
            pin_added[p_desc] = tag

        prev_board = cur.board
        cur = nxt
        prev_snap = nxt_snap

    return StepChangeAttribution(
        sente_open=sente_open,
        sente_close=sente_close,
        gote_open=gote_open,
        gote_close=gote_close,
        pin_added=pin_added,
        focus_squares=frozenset(focus),
        major_evades=tuple(major_evades),
    )


def _format_escape_delta_note(
    base_king: tuple[tuple[int, int] | None, tuple[tuple[int, int], ...], int],
    after_king: tuple[tuple[int, int] | None, tuple[tuple[int, int], ...], int],
    open_steps: dict[tuple[int, int], str] | None = None,
    close_steps: dict[tuple[int, int], str] | None = None,
) -> str:
    """玉位置が同一で安全退路マス集合が変わった場合のみ (開通:.. / 閉鎖:..) を返す純粋関数"""
    if base_king[0] is None or base_king[0] != after_king[0]:
        return ""
    b_set = set(base_king[1])
    a_set = set(after_king[1])
    if b_set == a_set:
        return ""
    opened = sorted(a_set - b_set)
    closed = sorted(b_set - a_set)

    def _fmt_sq(sq: tuple[int, int], step_map: dict[tuple[int, int], str] | None) -> str:
        base_lbl = f"{sq[0]}{sq[1]}"
        if step_map and sq in step_map:
            return f"{base_lbl}({step_map[sq]})"
        return base_lbl

    parts: list[str] = []
    if opened:
        parts.append("開通:" + ",".join(_fmt_sq(sq, open_steps) for sq in opened))
    if closed:
        parts.append("閉鎖:" + ",".join(_fmt_sq(sq, close_steps) for sq in closed))
    return f" ({' / '.join(parts)})" if parts else ""


def _contact_change_priority(
    key: str,
    change_kind: str,
    base_snap: TopologySnapshot,
    after_snap: TopologySnapshot,
    focus_squares: frozenset[tuple[int, int]],
) -> int:
    """接触変化エントリの重要度スコアを算出する純粋関数（着手関連・玉周囲・大駒を優先）"""
    m = _CONTACT_KEY_RE.match(key)
    if not m:
        return 0
    sq = (int(m.group(1)), int(m.group(2)))
    piece_lbl = m.group(3)
    score = 0
    if sq in focus_squares:
        score += 100
    for k_sq in (base_snap.sente_king[0], after_snap.sente_king[0], base_snap.gote_king[0], after_snap.gote_king[0]):
        if k_sq is not None and max(abs(sq[0] - k_sq[0]), abs(sq[1] - k_sq[1])) <= 1:
            score += 80
            break
    if piece_lbl in ("飛", "角", "竜", "馬"):
        score += 60
    elif piece_lbl in ("金", "銀", "と", "成香", "成桂", "成銀"):
        score += 40
    elif piece_lbl in ("桂", "香"):
        score += 20
    else:
        score += 10
    if change_kind in ("new", "changed"):
        score += 5
    if key in after_snap.losing_attack_keys and sq not in focus_squares:
        score -= 50
    return score


def format_topology_diff(
    base_snap: TopologySnapshot,
    after_snap: TopologySnapshot,
    branch_label: str,
    seq_jp: Sequence[str],
    max_rays: int = 5,
    hand_events: Sequence[str] = (),
    max_contacts: int = 8,
    focus_squares: frozenset[tuple[int, int]] = frozenset(),
    step_attribution: StepChangeAttribution | None = None,
    base_ply: int | None = None,
    is_virtual: bool = False,
) -> str:
    """2つの TopologySnapshot 間の Git風構造差分（+ / - / ~）を絶対主語(▲/△)で生成する純粋関数"""
    seq_str = " ➔ ".join(seq_jp) if seq_jp else "(移動なし)"
    if seq_jp and base_ply is not None:
        start_p = base_ply + 1
        end_p = base_ply + len(seq_jp)
        v_pfx = "仮想" if is_virtual else ""
        ply_range = f"{v_pfx}{start_p}手目" if len(seq_jp) == 1 else f"{v_pfx}{start_p}〜{end_p}手目"
        depth_note = f" ({ply_range}終了時点の差分)"
    else:
        depth_note = f" ({len(seq_jp)}手終了時点の差分)" if seq_jp else ""
    lines = [f"  [Branch: {branch_label}{depth_note} | {seq_str}]"]

    if after_snap.in_check:
        lines.append("    ※状態: 手番側玉に王手がかかっている局面")

    if base_snap.sente_king != after_snap.sente_king:
        b_cnt, b_p = len(base_snap.sente_king[1]), base_snap.sente_king[2]
        a_cnt, a_p = len(after_snap.sente_king[1]), after_snap.sente_king[2]
        a_sqs = ",".join(f"{c}{r}" for c, r in after_snap.sente_king[1]) or "なし"
        delta_note = _format_escape_delta_note(
            base_snap.sente_king,
            after_snap.sente_king,
            open_steps=step_attribution.sente_open if step_attribution else None,
            close_steps=step_attribution.sente_close if step_attribution else None,
        )
        lines.append(f"    Δ▲先手玉退路: {b_cnt}マス(△接触{b_p}) ➔ {a_cnt}マス[{a_sqs}](△接触{a_p}){delta_note}")

    if base_snap.gote_king != after_snap.gote_king:
        b_cnt, b_p = len(base_snap.gote_king[1]), base_snap.gote_king[2]
        a_cnt, a_p = len(after_snap.gote_king[1]), after_snap.gote_king[2]
        a_sqs = ",".join(f"{c}{r}" for c, r in after_snap.gote_king[1]) or "なし"
        delta_note = _format_escape_delta_note(
            base_snap.gote_king,
            after_snap.gote_king,
            open_steps=step_attribution.gote_open if step_attribution else None,
            close_steps=step_attribution.gote_close if step_attribution else None,
        )
        lines.append(f"    Δ△後手玉退路: {b_cnt}マス(▲接触{b_p}) ➔ {a_cnt}マス[{a_sqs}](▲接触{a_p}){delta_note}")

    if base_snap.hands != after_snap.hands:
        lines.append(
            f"    Δ持駒: ▲先手[{base_snap.hands[0]} ➔ {after_snap.hands[0]}] / △後手[{base_snap.hands[1]} ➔ {after_snap.hands[1]}]"
        )
    if hand_events:
        lines.append(f"    途中収支: {' ➔ '.join(hand_events)}")
    if step_attribution and step_attribution.major_evades:
        lines.append(f"    ※大駒回避: {', '.join(step_attribution.major_evades)}")

    base_mob = base_snap.major_mobility_detail or base_snap.major_mobility
    after_mob = after_snap.major_mobility_detail or after_snap.major_mobility
    if base_mob != after_mob:
        mob_s = ", ".join(f"{k}:{v}" for k, v in after_mob.items()) or "なし"
        lines.append(f"    大駒可動域: {mob_s}")

    for p_desc in sorted(after_snap.absolute_pins - base_snap.absolute_pins):
        pin_step = step_attribution.pin_added.get(p_desc, "") if step_attribution else ""
        step_sfx = f" ({pin_step})" if pin_step else ""
        lines.append(f"    +絶対ピン発生: {p_desc}{step_sfx}")
    for p_desc in sorted(base_snap.absolute_pins - after_snap.absolute_pins):
        lines.append(f"    -絶対ピン解消: {p_desc}")

    for r in sorted(after_snap.rays - base_snap.rays)[:max_rays]:
        lines.append(f"    +射線: {r}")
    for r in sorted(base_snap.rays - after_snap.rays)[:max_rays]:
        lines.append(f"    -射線: {r}")

    eff_focus = focus_squares | (step_attribution.focus_squares if step_attribution else frozenset())
    contact_items: list[tuple[int, str, str]] = []
    for k in sorted(set(base_snap.contested_balances) | set(after_snap.contested_balances)):
        bv = base_snap.contested_balances.get(k)
        av = after_snap.contested_balances.get(k)
        if bv == av:
            continue
        if bv is None:
            prio = _contact_change_priority(k, "new", base_snap, after_snap, eff_focus)
            contact_items.append((prio, k, f"    +新規接触 {k}: {av}"))
        elif av is None:
            if after_snap.piece_keys and k not in after_snap.piece_keys:
                prio = _contact_change_priority(k, "removed", base_snap, after_snap, eff_focus)
                contact_items.append((prio, k, f"    -盤上消滅(移動/捕獲) {k} (旧: {bv})"))
            else:
                prio = _contact_change_priority(k, "cleared", base_snap, after_snap, eff_focus)
                contact_items.append((prio, k, f"    -接触消滅 {k} (旧: {bv})"))
        else:
            prio = _contact_change_priority(k, "changed", base_snap, after_snap, eff_focus)
            contact_items.append((prio, k, f"    ~天秤変化 {k}: {bv} ➔ {av}"))

    contact_items.sort(key=lambda item: (-item[0], item[1]))
    shown_contacts = contact_items[:max_contacts] if max_contacts > 0 else contact_items
    for _, _, line in shown_contacts:
        lines.append(line)
    omitted = len(contact_items) - len(shown_contacts)
    if omitted > 0:
        lines.append(f"    (他 {omitted}件の遠方・軽微な接触変化を省略)")

    return "\n".join(lines)


def describe_immediate_refutation(
    base_state: shogi.BoardState,
    move1_tok: str,
    move2_tok: str,
) -> str:
    """
    1手目の直後に相手が応じた2手目による「直後の捕獲・大駒への新規当たり」を1行要約する純粋関数。
    該当イベントがない場合は空文字を返す。
    """
    r1 = resolve_any_move(base_state, move1_tok)
    if isinstance(r1, shogi.Err):
        return ""
    c1 = r1.value
    st1 = shogi.apply_candidate_move(base_state, c1)
    r2 = resolve_any_move(st1, move2_tok)
    if isinstance(r2, shogi.Err):
        return ""
    c2 = r2.value
    st2 = shogi.apply_candidate_move(st1, c2)
    mv2_disp = format_move_with_direction(st1.turn, c2, is_check=shogi.is_in_check(st2))

    notes: list[str] = []
    if not c2.is_drop and c2.dst in st1.board:
        cap_p = st1.board[c2.dst]
        base_kind = shogi.UNPROMOTE_MAP.get(cap_p.kind, cap_p.kind)
        notes.append(f"+{shogi.PIECE_KANJI[base_kind]}")

    mover1_side = base_state.turn
    mover2_side = st1.turn
    m1_mk = "▲" if mover1_side == shogi.SENTE else "△"
    for sq, p in sorted(st2.board.items()):
        if p.owner == mover1_side and p.kind in ("HI", "KA", "RY", "UM"):
            was_atk = any(
                not shogi.classify_pin_or_check_restriction(st1.board, s, sq, mover2_side)
                for s, _ in shogi.get_attackers(st1.board, sq, mover2_side)
            )
            now_atk = any(
                not shogi.classify_pin_or_check_restriction(st2.board, s, sq, mover2_side)
                for s, _ in shogi.get_attackers(st2.board, sq, mover2_side)
            )
            if now_atk and not was_atk:
                notes.append(f"{m1_mk}{sq[0]}{sq[1]}{shogi.PIECE_KANJI[p.kind]}へ当たり")

    if not notes:
        return ""
    return f"    ※直後のとがめ(2手目): {mv2_disp} ({' / '.join(notes)})"


def _compute_sente_material_balance(state: shogi.BoardState) -> int:
    """盤上＋持駒の概算駒価値バランス（先手視点: ▲+ / △-）を算出する純粋関数"""
    total = 0
    for p in state.board.values():
        val = _PIECE_VALUE_MAP.get(p.kind, 0)
        total += val if p.owner == shogi.SENTE else -val
    for kind, cnt in state.hands.get(shogi.SENTE, {}).items():
        total += _PIECE_VALUE_MAP.get(kind, 0) * cnt
    for kind, cnt in state.hands.get(shogi.GOTE, {}).items():
        total -= _PIECE_VALUE_MAP.get(kind, 0) * cnt
    return total


def format_branch_comparison_summary(
    base_state: shogi.BoardState,
    moves_a: Sequence[str],
    moves_b: Sequence[str],
    label_a: str,
    label_b: str,
    eval_a: UsiEvalResult,
    eval_b: UsiEvalResult,
    max_plies: int = 5,
    is_virtual_a: bool = False,
    is_virtual_b: bool = True,
) -> str:
    """2つの分岐の同一手数到達局面を直接比較する3〜4行サマリ（Diff of Diffs）を生成する純粋関数"""
    common_len = min(len(moves_a), len(moves_b), max_plies)
    if common_len <= 0:
        return ""
    seq_a = list(moves_a[:common_len])
    seq_b = list(moves_b[:common_len])
    res_a = apply_move_sequence(base_state, seq_a)
    res_b = apply_move_sequence(base_state, seq_b)
    if isinstance(res_a, shogi.Err) or isinstance(res_b, shogi.Err):
        return ""
    st_a, jp_a, _ = res_a.value
    st_b, jp_b, _ = res_b.value
    snap_a = compute_topology_snapshot(st_a)
    snap_b = compute_topology_snapshot(st_b)

    end_a = base_state.ply + len(jp_a)
    end_b = base_state.ply + len(jp_b)
    pfx_a = "仮想" if is_virtual_a else ""
    pfx_b = "仮想" if is_virtual_b else ""
    lines = [
        f"  [直接比較: {label_a}({pfx_a}{end_a}手目/{len(jp_a)}手後) vs {label_b}({pfx_b}{end_b}手目/{len(jp_b)}手後)]"
    ]

    if snap_a.hands != snap_b.hands:
        h_parts: list[str] = []
        if snap_a.hands[0] != snap_b.hands[0]:
            h_parts.append(f"▲先手[{label_a}:{snap_a.hands[0]} vs {label_b}:{snap_b.hands[0]}]")
        if snap_a.hands[1] != snap_b.hands[1]:
            h_parts.append(f"△後手[{label_a}:{snap_a.hands[1]} vs {label_b}:{snap_b.hands[1]}]")
        if h_parts:
            lines.append("    - 持駒差: " + " / ".join(h_parts))

    k_parts: list[str] = []
    for k_lbl, ka, kb, spa, spb, opp_mk in (
        ("▲先手玉", snap_a.sente_king, snap_b.sente_king, snap_a.sente_king_space, snap_b.sente_king_space, "△"),
        ("△後手玉", snap_a.gote_king, snap_b.gote_king, snap_a.gote_king_space, snap_b.gote_king_space, "▲"),
    ):
        if ka != kb or spa != spb:
            sq_a = f"{ka[0][0]}{ka[0][1]}" if ka[0] else "?"
            sq_b = f"{kb[0][0]}{kb[0][1]}" if kb[0] else "?"
            same_cnt_diff_sqs = ka[0] == kb[0] and len(ka[1]) == len(kb[1]) and ka[2] == kb[2] and ka[1] != kb[1]
            sqs_a = "[" + ",".join(f"{c}{r}" for c, r in ka[1]) + "]" if same_cnt_diff_sqs else ""
            sqs_b = "[" + ",".join(f"{c}{r}" for c, r in kb[1]) + "]" if same_cnt_diff_sqs else ""
            k_parts.append(
                f"{k_lbl}[{label_a}:{sq_a}退路{len(ka[1])}{sqs_a}(広がり{spa[1]}/上部{spa[2]})/{opp_mk}接触{ka[2]} "
                f"vs {label_b}:{sq_b}退路{len(kb[1])}{sqs_b}(広がり{spb[1]}/上部{spb[2]})/{opp_mk}接触{kb[2]}]"
            )
    if k_parts:
        lines.append("    - 玉安全度: " + " / ".join(k_parts))

    mob_a = snap_a.major_mobility_detail
    mob_b = snap_b.major_mobility_detail
    only_a = [f"{k}({mob_a[k]})" for k in sorted(mob_a) if k not in mob_b or mob_a[k] != mob_b[k]]
    only_b = [f"{k}({mob_b[k]})" for k in sorted(mob_b) if k not in mob_a or mob_b[k] != mob_a[k]]
    diff_parts: list[str] = []
    if only_a or only_b:
        diff_parts.append(
            f"大駒[{label_a}:{','.join(only_a[:3]) or '同一'} vs {label_b}:{','.join(only_b[:3]) or '同一'}]"
        )

    def _gold_silver_set(st: shogi.BoardState) -> set[str]:
        return {
            f"{'▲' if p.owner == shogi.SENTE else '△'}{sq[0]}{sq[1]}{shogi.PIECE_KANJI[p.kind]}"
            for sq, p in st.board.items()
            if p.kind in ("KI", "GI")
        }

    gs_a = _gold_silver_set(st_a)
    gs_b = _gold_silver_set(st_b)
    gs_only_a = sorted(gs_a - gs_b)[:3]
    gs_only_b = sorted(gs_b - gs_a)[:3]
    if gs_only_a or gs_only_b:
        diff_parts.append(
            f"金銀位置[{label_a}:{','.join(gs_only_a) or 'なし'} vs {label_b}:{','.join(gs_only_b) or 'なし'}]"
        )
    if diff_parts:
        lines.append("    - 大駒/主力差: " + " / ".join(diff_parts))

    if eval_a.format_score() != "不明" and eval_b.format_score() != "不明":
        mat_diff = _compute_sente_material_balance(st_a) - _compute_sente_material_balance(st_b)
        eval_diff = eval_a.numeric_sente_score() - eval_b.numeric_sente_score()
        if abs(eval_diff) >= 250 and abs(mat_diff) >= 3 and (eval_diff * mat_diff < 0):
            lines.append(f"    {MARKER_VALUE_REVERSAL}")

    return "\n".join(lines) if len(lines) > 1 else ""


def format_compact_position_summary(state: shogi.BoardState) -> str:
    """1局面の玉形（周囲3×3守り駒・2手空間・上部）・大駒位置・持駒を3行で要約する純粋関数"""
    sm = shogi.analyze_king_escape(state, shogi.SENTE)
    gm = shogi.analyze_king_escape(state, shogi.GOTE)
    sp_s = analyze_king_space(state, shogi.SENTE)
    sp_g = analyze_king_space(state, shogi.GOTE)

    def _king_guard_summary(side: str, m: shogi.KingEscapeMetrics, sp: KingSpaceMetrics, opp_mk: str) -> str:
        mk = "▲" if side == shogi.SENTE else "△"
        if m.king_sq is None:
            return f"{mk}玉なし"
        kx, ky = m.king_sq
        guards: list[str] = []
        for (c, r), p in sorted(state.board.items()):
            if (
                p.owner == side
                and p.kind in ("KI", "GI", "TO", "NY", "NK", "NG")
                and max(abs(c - kx), abs(r - ky)) <= 1
                and (c, r) != (kx, ky)
            ):
                guards.append(f"{mk}{c}{r}{shogi.PIECE_KANJI[p.kind]}")
        g_str = ",".join(guards) if guards else "なし"
        return (
            f"{mk}{kx}{ky}玉(退路{len(m.safe_escapes)}/広がり{sp.space_d2}/上部{sp.upper_space}"
            f"/{opp_mk}接触{m.zone_pressure_count}/周囲守り:{g_str})"
        )

    s_majors = [
        f"▲{c}{r}{shogi.PIECE_KANJI[p.kind]}"
        for (c, r), p in sorted(state.board.items())
        if p.owner == shogi.SENTE and p.kind in ("HI", "KA", "RY", "UM")
    ]
    g_majors = [
        f"△{c}{r}{shogi.PIECE_KANJI[p.kind]}"
        for (c, r), p in sorted(state.board.items())
        if p.owner == shogi.GOTE and p.kind in ("HI", "KA", "RY", "UM")
    ]

    def _hand_str(side: str) -> str:
        h = state.hands.get(side, {})
        items = [f"{shogi.PIECE_KANJI[k]}{h[k]}" for k in ("HI", "KA", "KI", "GI", "KE", "KY", "FU") if h.get(k, 0) > 0]
        return ",".join(items) if items else "なし"

    lines = [
        f"  基準局面 玉形: {_king_guard_summary(shogi.SENTE, sm, sp_s, '△')} / {_king_guard_summary(shogi.GOTE, gm, sp_g, '▲')}",
        f"  基準局面 大駒: {', '.join(s_majors) or '盤上なし'} / {', '.join(g_majors) or '盤上なし'}",
        f"  基準局面 持駒: ▲先手[{_hand_str(shogi.SENTE)}] / △後手[{_hand_str(shogi.GOTE)}]",
    ]
    return "\n".join(lines)


def summarize_interval_between_plies(
    entries: Sequence[KifMoveEntry],
    states: Sequence[shogi.BoardState],
    prev_ply: int,
    target_ply: int,
) -> str:
    """前回分岐(prev_ply)の次手から今回分岐直前(target_ply-1)までの経過を1行要約する純粋関数"""
    start_ply = prev_ply + 1
    end_ply = target_ply - 1
    if start_ply > end_ply or start_ply < 1 or end_ply >= len(states) or end_ply > len(entries):
        return ""

    sente_caps: dict[str, int] = {}
    gote_caps: dict[str, int] = {}
    cap_sq_counts: dict[tuple[int, int], int] = {}

    for ply in range(start_ply, end_ply + 1):
        st_before = states[ply - 1]
        ent = entries[ply - 1]
        r_mv = resolve_any_move(st_before, ent.move_raw)
        if isinstance(r_mv, shogi.Err):
            continue
        cand = r_mv.value
        if not cand.is_drop and cand.dst in st_before.board:
            cap_p = st_before.board[cand.dst]
            base_k = shogi.UNPROMOTE_MAP.get(cap_p.kind, cap_p.kind)
            bucket = sente_caps if st_before.turn == shogi.SENTE else gote_caps
            bucket[base_k] = bucket.get(base_k, 0) + 1
            cap_sq_counts[cand.dst] = cap_sq_counts.get(cand.dst, 0) + 1

    parts: list[str] = []
    if sente_caps or gote_caps:
        def _fmt_caps(d: dict[str, int]) -> str:
            return ",".join(
                f"+{shogi.PIECE_KANJI[k]}{d[k]}" for k in ("HI", "KA", "KI", "GI", "KE", "KY", "FU") if d.get(k, 0) > 0
            ) or "なし"

        hotspot = ""
        if cap_sq_counts:
            top_sq, top_cnt = max(cap_sq_counts.items(), key=lambda x: x[1])
            if top_cnt >= 2:
                hotspot = f"{top_sq[0]}{top_sq[1]}付近で"
        parts.append(f"{hotspot}駒交換(▲{_fmt_caps(sente_caps)} / △{_fmt_caps(gote_caps)})")

    st_start = states[start_ply - 1]
    st_end = states[end_ply]
    start_majors = {
        (p.owner, p.kind, sq)
        for sq, p in st_start.board.items()
        if p.kind in ("HI", "KA", "RY", "UM")
    }
    moved_majors: list[str] = []
    for sq, p in sorted(st_end.board.items()):
        if p.kind in ("HI", "KA", "RY", "UM") and (p.owner, p.kind, sq) not in start_majors:
            mk = "▲" if p.owner == shogi.SENTE else "△"
            moved_majors.append(f"{mk}{shogi.PIECE_KANJI[p.kind]}→{sq[0]}{sq[1]}")
    if moved_majors:
        parts.append("大駒移動: " + ",".join(moved_majors[:4]))

    if not parts:
        return f"  [前回からの経過 ({start_ply}〜{end_ply}手目): 駒組・間合いのやり取り]"
    return f"  [前回からの経過 ({start_ply}〜{end_ply}手目): {' / '.join(parts)}]"


def _build_branch_two_point_diff(
    base_state: shogi.BoardState,
    perspective: str,
    full_moves: Sequence[str],
    branch_label: str,
    first_depth: int = 1,
    second_depth: int | None = None,
    is_virtual: bool = False,
) -> str:
    """分岐前 ➔ 第1スナップショット(既定Depth 1) ＆ 第2スナップショット(既定Depth 5〜8) の Git風 1Dトポロジー差分を構築する"""
    base_snap = compute_topology_snapshot(base_state, perspective)
    parts: list[str] = []
    d1 = max(1, min(first_depth, len(full_moves))) if full_moves else 1

    res1 = apply_move_sequence(base_state, full_moves[:d1])
    if isinstance(res1, shogi.Ok):
        st1, jp1, _ = res1.value
        snap1 = compute_topology_snapshot(st1, perspective)
        ev1 = summarize_hand_events(base_state, full_moves[:d1])
        attr1 = _collect_step_change_attribution(base_state, full_moves[:d1], is_virtual=is_virtual)
        block1 = format_topology_diff(
            base_snap,
            snap1,
            f"{branch_label} / Depth {len(jp1)}",
            jp1,
            max_rays=4,
            hand_events=ev1,
            focus_squares=attr1.focus_squares,
            step_attribution=attr1 if len(jp1) > 1 else None,
            base_ply=base_state.ply,
            is_virtual=is_virtual,
        )
        if d1 == 1 and len(full_moves) >= 2:
            ref_line = describe_immediate_refutation(base_state, full_moves[0], full_moves[1])
            if ref_line:
                block1 = block1 + "\n" + ref_line
        parts.append(block1)

    if second_depth is not None:
        d2 = max(d1 + 1, min(10, second_depth))
    else:
        d2 = max(5, d1 + 3)
    if len(full_moves) > d1:
        res2 = apply_move_sequence(base_state, full_moves[:d2])
        if isinstance(res2, shogi.Ok):
            st2, jp2, _ = res2.value
            if len(jp2) > d1:
                snap2 = compute_topology_snapshot(st2, perspective)
                ev2 = summarize_hand_events(base_state, full_moves[:d2])
                attr2 = _collect_step_change_attribution(base_state, full_moves[:d2], is_virtual=is_virtual)
                parts.append(
                    format_topology_diff(
                        base_snap,
                        snap2,
                        f"{branch_label} / Depth {len(jp2)}",
                        jp2,
                        max_rays=5,
                        hand_events=ev2,
                        focus_squares=attr2.focus_squares,
                        step_attribution=attr2,
                        base_ply=base_state.ply,
                        is_virtual=is_virtual,
                    )
                )

    return "\n".join(parts)


def detect_pv_transpositions(
    base_state: shogi.BoardState,
    candidate_pvs: Sequence[tuple[int, Sequence[str]]],
    max_plies: int = 8,
) -> list[str]:
    """
    MultiPV の複数候補間で「完全同一局面への合流」および「他候補の初手がPV 3/5手目に登場する手順前後」を
    追加USI探索ゼロ（純粋関数）で検出し、人間・LLM向けの要約行リストを返す。
    """
    if len(candidate_pvs) < 2:
        return []

    expanded: list[tuple[int, tuple[str, ...], str, list[tuple[int, str]]]] = []
    for rank, pv_usi in candidate_pvs:
        seq = tuple(pv_usi[:max_plies])
        if not seq:
            continue
        cur = base_state
        first_jp = seq[0]
        pos_list: list[tuple[int, str]] = []
        for idx, u in enumerate(seq, start=1):
            r_mv = resolve_any_move(cur, u)
            if isinstance(r_mv, shogi.Err):
                break
            cand = r_mv.value
            next_cur = shogi.apply_candidate_move(cur, cand)
            if idx == 1:
                first_jp = format_move_with_direction(cur.turn, cand, is_check=shogi.is_in_check(next_cur))
            cur = next_cur
            pos_list.append((idx, shogi.to_sfen_position_key(cur)))
        expanded.append((rank, seq, first_jp, pos_list))

    notes: list[str] = []
    exact_pairs: set[tuple[int, int]] = set()

    for i in range(len(expanded)):
        r1, _, _, pos1 = expanded[i]
        map1: dict[str, int] = {}
        for p_idx, p_key in pos1:
            if p_idx >= 2 and p_key not in map1:
                map1[p_key] = p_idx
        for j in range(i + 1, len(expanded)):
            r2, _, _, pos2 = expanded[j]
            for p_idx2, p_key2 in pos2:
                if p_idx2 >= 2 and p_key2 in map1:
                    p_idx1 = map1[p_key2]
                    notes.append(f"候補#{r1}({p_idx1}手目) と 候補#{r2}({p_idx2}手目) は完全同一局面へ合流（手順前後の関係）")
                    exact_pairs.add((min(r1, r2), max(r1, r2)))
                    break

    for i in range(len(expanded)):
        r1, seq1, _, _ = expanded[i]
        for j in range(len(expanded)):
            if i == j:
                continue
            r2, seq2, first_jp2, _ = expanded[j]
            pair_key = (min(r1, r2), max(r1, r2))
            if pair_key in exact_pairs or not seq2:
                continue
            first_u2 = seq2[0]
            for idx1 in (2, 4):
                if idx1 < len(seq1) and seq1[idx1] == first_u2:
                    notes.append(f"候補#{r1}の{idx1 + 1}手目に候補#{r2}の初手({first_jp2})が登場（相手応手次第で手順前後に合流）")
                    exact_pairs.add(pair_key)
                    break

    return notes


def detect_review_branch_insertion_merge(
    base_ply: int,
    played_usi: str,
    played_jp: str,
    best_pv_usi: Sequence[str],
    best_pv_jp: Sequence[str],
) -> str:
    """推奨PVの3手目以降(同一手番)に本譜初手がそのまま登場する『1手間挟み合流』を検出する純粋関数"""
    if not played_usi:
        return ""
    for idx in range(2, len(best_pv_usi), 2):
        if best_pv_usi[idx] == played_usi:
            prep_tokens = best_pv_jp[:idx] if len(best_pv_jp) >= idx else best_pv_usi[:idx]
            prep = " ➔ ".join(prep_tokens)
            merge_ply = base_ply + idx + 1
            return (
                f"  ※1手間挟み合流: 推奨手順の仮想{merge_ply}手目に本譜初手({played_jp})が登場"
                f"（先に {prep} を挟む手順前後）"
            )
    return ""


def format_played_refutation_line(
    state_after_played: shogi.BoardState,
    actual_reply_raw: str | None,
    ev_played: UsiEvalResult,
    base_ply: int,
    max_plies: int = 6,
) -> str:
    """本譜1手目に対する相手最善のとがめPVが実戦2手目と異なる場合のみ1行補足する純粋関数"""
    if not ev_played.pv_usi:
        return ""
    if actual_reply_raw:
        r_act = resolve_any_move(state_after_played, actual_reply_raw)
        if isinstance(r_act, shogi.Ok) and candidate_to_usi(r_act.value) == ev_played.pv_usi[0]:
            return ""
    pv_res = apply_move_sequence(state_after_played, ev_played.pv_usi[:max_plies])
    pv_jp = pv_res.value[1] if isinstance(pv_res, shogi.Ok) and pv_res.value[1] else list(ev_played.pv_usi[:max_plies])
    if actual_reply_raw:
        return f"  ※相手最善のとがめ(本譜{base_ply + 2}手目と別手): {' ➔ '.join(pv_jp)}"
    return f"  ※相手最善のとがめ: {' ➔ '.join(pv_jp)}"
