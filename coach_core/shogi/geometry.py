"""
coach_core/shogi/geometry.py
単一局面の1D幾何解析（玉の安全退路・長距離レーザー射線抽出）（純粋層）。
"""

from __future__ import annotations

from dataclasses import dataclass

from coach_core.shogi.rules import (
    _is_promotion_zone,
    find_king,
    get_attackers,
    in_board,
    is_square_attacked,
    slide_directions,
)
from coach_core.shogi.state import (
    BoardState,
    GOTE,
    HAND_PIECE_ORDER,
    PIECE_KANJI,
    PROMOTE_MAP,
    Piece,
    SENTE,
    Square,
    opposite_turn,
)


@dataclass(frozen=True)
class KingEscapeMetrics:
    """玉の安全退路および周囲3x3への敵利き接触数を保持する不変値オブジェクト。"""

    king_sq: Square | None
    safe_escapes: tuple[Square, ...]
    zone_pressure_count: int
    opp_hand_kinds: tuple[str, ...]


@dataclass(frozen=True)
class Ray1DRecord:
    """1方向の射線・遮蔽・第1/第2衝突点を表す不変値オブジェクト。"""

    ray_id: str
    owner: str
    src_sq: Square
    src_piece: Piece
    dir_name: str
    empty_path: tuple[Square, ...]
    first_hit: tuple[Square, Piece] | None
    second_hit: tuple[Square, Piece] | None
    text_line: str


def _piece_str_raw(sq: Square, p: Piece, perspective_turn: str | None = None) -> str:
    c, r = sq
    mark = "▲" if p.owner == SENTE else "△"
    k_str = PIECE_KANJI.get(p.kind, p.kind)
    prom_star = ""
    if perspective_turn is not None and p.kind in PROMOTE_MAP:
        if _is_promotion_zone(perspective_turn, r):
            prom_star = "*"
    return f"{mark}{c}{r}{k_str}{prom_star}"


def _can_promote_move(owner: str, kind: str, src_row: int | None, dst_row: int) -> bool:
    if kind not in PROMOTE_MAP:
        return False
    return _is_promotion_zone(owner, dst_row) or (
        src_row is not None and _is_promotion_zone(owner, src_row)
    )


def _promo_star(owner: str, kind: str, src_row: int | None, dst_row: int) -> str:
    return "*" if _can_promote_move(owner, kind, src_row, dst_row) else ""


def _sq_label_with_promo(sq: Square, owner: str, kind: str, src_row: int | None) -> str:
    c, r = sq
    return f"{c}{r}{_promo_star(owner, kind, src_row, r)}"


def _dir_compass_raw(dc: int, dr: int) -> str:
    if dc == 0 and dr == -1:
        return "↑北"
    if dc == 0 and dr == 1:
        return "↓南"
    if dc == -1 and dr == 0:
        return "←東"
    if dc == 1 and dr == 0:
        return "→西"
    if dc == -1 and dr == -1:
        return "↗北東"
    if dc == 1 and dr == -1:
        return "↖北西"
    if dc == -1 and dr == 1:
        return "↘南東"
    if dc == 1 and dr == 1:
        return "↙南西"
    return "跳躍"


def analyze_king_escape(state: BoardState, king_owner: str) -> KingEscapeMetrics:
    """指定手番の玉の安全退路（レーザー貫通除外済み）と周囲3x3への敵利き接触数を算出する純粋関数。"""
    board = state.board
    opp = opposite_turn(king_owner)
    opp_hands = state.hands.get(opp, {})
    opp_hand_kinds = tuple(
        PIECE_KANJI[k] for k in HAND_PIECE_ORDER if opp_hands.get(k, 0) > 0
    )
    king_sq = find_king(board, king_owner)
    if king_sq is None:
        return KingEscapeMetrics(None, (), 0, opp_hand_kinds)

    king_piece = board[king_sq]
    kc, kr = king_sq
    safe_list: list[Square] = []
    pressure_count = 0

    for dc in (-1, 0, 1):
        for dr in (-1, 0, 1):
            nc, nr = kc + dc, kr + dr
            if not in_board(nc, nr):
                continue
            sq = (nc, nr)
            if get_attackers(board, sq, opp):
                pressure_count += 1
            if dc == 0 and dr == 0:
                continue
            occ = board.get(sq)
            if occ is not None and occ.owner == king_owner:
                continue
            hypo_board = dict(board)
            hypo_board.pop(king_sq, None)
            hypo_board[sq] = king_piece
            if not is_square_attacked(hypo_board, sq, opp):
                safe_list.append(sq)

    safe_list.sort(key=lambda s: (s[0], s[1]))
    return KingEscapeMetrics(king_sq, tuple(safe_list), pressure_count, opp_hand_kinds)


def extract_1d_lasers_raw(state: BoardState) -> tuple[str, tuple[Ray1DRecord, ...]]:
    """長距離駒・桂馬の1D射線テキストと Ray1DRecord タプルを抽出する純粋関数。"""
    board = state.board
    turn = state.turn
    opp = opposite_turn(turn)

    e_idx = 1
    s_idx = 1

    def _process_owner_rays(target_owner: str, prefix: str) -> list[Ray1DRecord]:
        nonlocal e_idx, s_idx
        recs: list[Ray1DRecord] = []
        for (sc, sr), p in sorted(board.items()):
            if p.owner != target_owner or p.kind not in ("HI", "RY", "KA", "UM", "KY"):
                continue
            p_label = _piece_str_raw((sc, sr), p)
            for dc, dr in slide_directions(p.owner, p.kind):
                cc, cr = sc + dc, sr + dr
                if not in_board(cc, cr):
                    continue
                empty_path: list[Square] = []
                first_hit: tuple[Square, Piece] | None = None
                second_hit: tuple[Square, Piece] | None = None

                while in_board(cc, cr):
                    occ = board.get((cc, cr))
                    if occ is not None:
                        if first_hit is None:
                            first_hit = ((cc, cr), occ)
                        elif second_hit is None:
                            second_hit = ((cc, cr), occ)
                            break
                    else:
                        if first_hit is None:
                            empty_path.append((cc, cr))
                    cc += dc
                    cr += dr

                if (
                    p.kind == "KY"
                    and sc in (1, 9)
                    and first_hit
                    and first_hit[1].owner == p.owner
                    and first_hit[1].kind == "FU"
                ):
                    continue
                if first_hit is None and len(empty_path) <= 1:
                    continue

                d_name = _dir_compass_raw(dc, dr)
                idx = e_idx if target_owner == opp else s_idx
                r_id = f"{prefix}{idx}"
                if target_owner == opp:
                    e_idx += 1
                else:
                    s_idx += 1

                path_str = (
                    f"({', '.join(_sq_label_with_promo((c, r), p.owner, p.kind, sr) for c, r in empty_path)}:空)"
                    if empty_path
                    else "(空なし)"
                )
                if first_hit is None:
                    hit_str = "[盤端]"
                else:
                    fh_sq, fh_p = first_hit
                    if fh_p.owner == p.owner:
                        hit_str = f"[{_piece_str_raw(fh_sq, fh_p)}(防衛連結)]"
                    else:
                        fh_star = _promo_star(p.owner, p.kind, sr, fh_sq[1])
                        hit_str = f"[{_piece_str_raw(fh_sq, fh_p)}(敵ターゲット{fh_star})]"

                sh_str = f"[{_piece_str_raw(second_hit[0], second_hit[1])}]" if second_hit else "[なし]"

                opt_note = ""
                if first_hit and second_hit:
                    fh_sq, fh_p = first_hit
                    sh_sq, sh_p = second_hit
                    if target_owner == opp and fh_p.owner == turn and sh_p.owner == turn and sh_p.kind == "OU":
                        opt_note = f" ‹※[{_piece_str_raw(fh_sq, fh_p)}]は絶対盾(ピン): 射線外への移動は王手放置反則›"
                    elif target_owner == opp and fh_p.owner == turn and sh_p.owner == turn:
                        opt_note = f" ‹※[{_piece_str_raw(fh_sq, fh_p)}]が退くと影の奥[{_piece_str_raw(sh_sq, sh_p)}]へレーザー貫通›"
                    elif target_owner == turn and fh_p.owner == opp and sh_p.owner == opp:
                        opt_note = f" ‹※敵壁[{_piece_str_raw(fh_sq, fh_p)}]の奥[{_piece_str_raw(sh_sq, sh_p)}]までX線貫通›"
                    elif target_owner == turn and fh_p.owner == turn and sh_p.owner == opp:
                        opt_note = f" ‹※味方壁[{_piece_str_raw(fh_sq, fh_p)}]が動くと影の奥[{_piece_str_raw(sh_sq, sh_p)}]へ射線開通›"

                line = f"  - [{r_id}] {p_label}({d_name}): [{p_label}] ══> {path_str} ──> {hit_str} ￤ 影の奥:{sh_str}{opt_note}"
                recs.append(
                    Ray1DRecord(
                        ray_id=r_id,
                        owner=target_owner,
                        src_sq=(sc, sr),
                        src_piece=p,
                        dir_name=d_name,
                        empty_path=tuple(empty_path),
                        first_hit=first_hit,
                        second_hit=second_hit,
                        text_line=line,
                    )
                )

        for (sc, sr), p in sorted(board.items()):
            if p.owner != target_owner or p.kind != "KE":
                continue
            fwd = -1 if p.owner == SENTE else 1
            jump_items: list[str] = []
            jump_empties: list[Square] = []
            first_enemy: tuple[Square, Piece] | None = None
            is_active_ke = (p.owner == SENTE and sr <= 7) or (p.owner == GOTE and sr >= 3)

            for dc in (-1, 1):
                tc, tr = sc + dc, sr + fwd * 2
                if in_board(tc, tr):
                    occ = board.get((tc, tr))
                    star = _promo_star(p.owner, p.kind, sr, tr)
                    if occ is None:
                        jump_items.append(f"({tc}{tr}{star}:空)")
                        jump_empties.append((tc, tr))
                    elif occ.owner == p.owner:
                        jump_items.append(f"[{_piece_str_raw((tc, tr), occ)}(防衛連結)]")
                    else:
                        jump_items.append(f"[{_piece_str_raw((tc, tr), occ)}(敵ターゲット{star})]")
                        is_active_ke = True
                        if first_enemy is None:
                            first_enemy = ((tc, tr), occ)

            if is_active_ke and jump_items:
                idx = e_idx if target_owner == opp else s_idx
                r_id = f"{prefix}{idx}"
                if target_owner == opp:
                    e_idx += 1
                else:
                    s_idx += 1
                p_label = _piece_str_raw((sc, sr), p)
                line = f"  - [{r_id}] {p_label}(跳躍): [{p_label}] ──> [{', '.join(jump_items)}]"
                recs.append(
                    Ray1DRecord(
                        ray_id=r_id,
                        owner=target_owner,
                        src_sq=(sc, sr),
                        src_piece=p,
                        dir_name="跳躍",
                        empty_path=tuple(jump_empties),
                        first_hit=first_enemy,
                        second_hit=None,
                        text_line=line,
                    )
                )
        return recs

    enemy_records = _process_owner_rays(opp, "Ray-E")
    ally_records = _process_owner_rays(turn, "Ray-S")

    opp_label = "後手(△)" if opp == GOTE else "先手(▲)"
    turn_label = "先手(▲)" if turn == SENTE else "後手(△)"

    lines: list[str] = [
        "## 第2層A：@1D_Lasers (長距離駒・桂馬の射線ベクトルと第1衝突点・第2衝突点)",
        "  # 記法: [起点駒] ══> (通過空マス) ──> [第1衝突点(直射対象)] ￤ 影の奥:[第2衝突点] ‹※光学的ピン/貫通構造›",
        "  # 物理法則: レーザーは「(通過空マス)の座標そのもの」に駒(物質)を置かない限り絶対に遮断されない。座標・駒の「*」は成可ゾーン(先手1〜3段/後手7〜9段)を示す。",
        "",
        f"  【{opp_label}の射線】",
    ]
    if enemy_records:
        lines.extend(r.text_line for r in enemy_records)
    else:
        lines.append("  - (なし)")

    lines.append("")
    lines.append(f"  【{turn_label}の射線】")
    if ally_records:
        lines.extend(r.text_line for r in ally_records)
    else:
        lines.append("  - (なし)")

    return "\n".join(lines), tuple(enemy_records + ally_records)


__all__ = [
    "KingEscapeMetrics",
    "Ray1DRecord",
    "analyze_king_escape",
    "extract_1d_lasers_raw",
]
