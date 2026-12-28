"""
coach_core/shogi/rules.py
将棋ルール審判・利きプリミティブ・王手/絶対ピン判定・不変盤面遷移・厳密合法手生成（純粋層）。
"""

from __future__ import annotations

from dataclasses import replace

from coach_core.shogi.state import (
    BoardState,
    CandidateMove,
    GOTE,
    HAND_PIECE_ORDER,
    PIECE_KANJI,
    PROMOTE_MAP,
    Piece,
    SENTE,
    Square,
    UNPROMOTE_MAP,
    format_coord_jp,
    opposite_turn,
    turn_symbol,
)


def in_board(col: int, row: int) -> bool:
    """座標が9x9盤面内かを判定する純粋関数。"""
    return 1 <= col <= 9 and 1 <= row <= 9


def step_vectors(owner: str, kind: str) -> tuple[tuple[int, int], ...]:
    """1マス移動可能な相対ベクトル (d_col, d_row) を返す純粋関数。"""
    fwd = -1 if owner == SENTE else 1
    bwd = -fwd

    gold_moves = (
        (0, fwd), (-1, fwd), (1, fwd),
        (-1, 0), (1, 0),
        (0, bwd),
    )

    if kind == "FU":
        return ((0, fwd),)
    if kind == "KE":
        return ((-1, fwd * 2), (1, fwd * 2))
    if kind == "GI":
        return ((0, fwd), (-1, fwd), (1, fwd), (-1, bwd), (1, bwd))
    if kind in ("KI", "TO", "NY", "NK", "NG"):
        return gold_moves
    if kind == "OU":
        return (
            (0, fwd), (-1, fwd), (1, fwd),
            (-1, 0), (1, 0),
            (0, bwd), (-1, bwd), (1, bwd),
        )
    if kind == "UM":
        return ((0, -1), (0, 1), (-1, 0), (1, 0))
    if kind == "RY":
        return ((-1, -1), (1, -1), (-1, 1), (1, 1))
    return ()


def slide_directions(owner: str, kind: str) -> tuple[tuple[int, int], ...]:
    """直線移動（飛び駒）の方向ベクトル (d_col, d_row) を返す純粋関数。"""
    fwd = -1 if owner == SENTE else 1
    if kind == "KY":
        return ((0, fwd),)
    if kind in ("KA", "UM"):
        return ((-1, -1), (1, -1), (-1, 1), (1, 1))
    if kind in ("HI", "RY"):
        return ((0, -1), (0, 1), (-1, 0), (1, 0))
    return ()


def _is_promotion_zone(owner: str, row: int) -> bool:
    return (1 <= row <= 3) if owner == SENTE else (7 <= row <= 9)


def _must_promote(owner: str, kind: str, dst_row: int) -> bool:
    """行き所のない駒を防ぐ強制成り判定。"""
    if kind in ("FU", "KY"):
        return (dst_row == 1) if owner == SENTE else (dst_row == 9)
    if kind == "KE":
        return (dst_row in (1, 2)) if owner == SENTE else (dst_row in (8, 9))
    return False


def find_king(board: dict[Square, Piece], owner: str) -> Square | None:
    """指定手番の玉の座標を返す純粋関数。"""
    for coord, piece in board.items():
        if piece.owner == owner and piece.kind == "OU":
            return coord
    return None


def get_attackers(
    board: dict[Square, Piece],
    target_sq: Square,
    attacker_owner: str,
) -> list[tuple[Square, Piece]]:
    """target_sq に利いている attacker_owner 側の [((col, row), Piece), ...] リストを返す純粋関数。"""
    tc, tr = target_sq
    attackers: list[tuple[Square, Piece]] = []

    for (sc, sr), piece in board.items():
        if piece.owner != attacker_owner:
            continue

        for dc, dr in step_vectors(attacker_owner, piece.kind):
            if sc + dc == tc and sr + dr == tr:
                attackers.append(((sc, sr), piece))
                break

        for dc, dr in slide_directions(attacker_owner, piece.kind):
            cc, cr = sc + dc, sr + dr
            hit = False
            while in_board(cc, cr):
                if (cc, cr) == (tc, tr):
                    attackers.append(((sc, sr), piece))
                    hit = True
                    break
                if (cc, cr) in board:
                    break
                cc += dc
                cr += dr
            if hit:
                break

    return attackers


def is_square_attacked(
    board: dict[Square, Piece],
    target_sq: Square,
    attacker_owner: str,
) -> bool:
    """target_sq に attacker_owner 側の駒の利きがあるかを判定する純粋関数。"""
    return len(get_attackers(board, target_sq, attacker_owner)) > 0


def is_in_check(state: BoardState, side: str | None = None) -> bool:
    """指定手番（デフォルトは現手番）の玉に王手がかかっているか判定する純粋関数。"""
    target_side = side if side is not None else state.turn
    king_sq = find_king(state.board, target_side)
    if king_sq is None:
        return False
    return is_square_attacked(state.board, king_sq, opposite_turn(target_side))


def is_piece_pinned_off_target(
    board: dict[Square, Piece],
    src: Square,
    target_sq: Square,
    owner: str,
) -> bool:
    """指定駒 (src) が target_sq へ移動または捕獲した際に自玉への王手放置反則となるかを判定する純粋関数。"""
    p = board.get(src)
    if not p or p.owner != owner:
        return False
    opp = opposite_turn(owner)
    occ = board.get(target_sq)

    # 玉(OU)による味方駒の「取り返し」は、攻撃元の敵駒が target_sq へ移動して取った後の盤面で判定する
    if p.kind == "OU" and occ is not None and occ.owner == owner:
        opp_atks = get_attackers(board, target_sq, opp)
        if not opp_atks:
            return False
        for e_sq, _ in opp_atks:
            hypo_board = dict(board)
            hypo_board.pop(src, None)
            hypo_board.pop(e_sq, None)
            hypo_board[target_sq] = p
            if not is_square_attacked(hypo_board, target_sq, opp):
                return False
        return True

    hypo_board = dict(board)
    hypo_board.pop(src, None)
    hypo_board[target_sq] = p
    king_sq = find_king(hypo_board, owner)
    if king_sq is None:
        return False
    return is_square_attacked(hypo_board, king_sq, opp)


def classify_pin_or_check_restriction(
    board: dict[Square, Piece],
    src: Square,
    target_sq: Square,
    owner: str,
) -> str:
    """
    駒(src)が target_sq へ移動/捕獲できない王手放置制約の種別を返す純粋関数。
    返り値: "" (制約なし) / "king_danger" (玉進入不可) / "pin" (絶対ピン) / "unresolved_check" (王手放置不可)
    """
    if not is_piece_pinned_off_target(board, src, target_sq, owner):
        return ""
    p = board.get(src)
    if p is not None and p.kind == "OU":
        return "king_danger"
    king_sq = find_king(board, owner)
    if king_sq is None:
        return "pin"
    opp = opposite_turn(owner)
    before_checkers = {s for s, _ in get_attackers(board, king_sq, opp)}
    if not before_checkers:
        return "pin"
    hypo_board = dict(board)
    hypo_board.pop(src, None)
    if p is not None:
        hypo_board[target_sq] = p
    after_checkers = {s for s, _ in get_attackers(hypo_board, king_sq, opp)}
    if after_checkers - before_checkers:
        return "pin"
    return "unresolved_check"


def _format_candidate_token(
    turn: str,
    src: Square | None,
    dst: Square,
    piece_kind: str,
    is_promote: bool,
    is_drop: bool,
    last_dest: Square | None,
) -> str:
    """CandidateMove から標準トークン文字列を生成する純粋関数。"""
    mark = turn_symbol(turn)
    dest_jp = format_coord_jp(dst[0], dst[1])
    piece_jp = PIECE_KANJI[piece_kind]

    if is_drop:
        return f"{mark}{dest_jp}{piece_jp}打"

    is_same = (last_dest is not None) and (dst == last_dest)
    dest_prefix = f"{dest_jp}同" if is_same else dest_jp
    prom_str = "成" if is_promote else ""
    src_str = f"({src[0]}{src[1]})" if src is not None else ""
    return f"{mark}{dest_prefix}{piece_jp}{prom_str}{src_str}"


def apply_candidate_move(state: BoardState, move: CandidateMove) -> BoardState:
    """1手の CandidateMove を適用した新しい BoardState を返す純粋関数。"""
    new_board = dict(state.board)
    new_hands = {
        SENTE: dict(state.hands.get(SENTE, {})),
        GOTE: dict(state.hands.get(GOTE, {})),
    }
    turn = state.turn

    if move.is_drop:
        cur_cnt = new_hands[turn].get(move.piece_kind, 0)
        if cur_cnt <= 1:
            new_hands[turn].pop(move.piece_kind, None)
        else:
            new_hands[turn][move.piece_kind] = cur_cnt - 1
        new_board[move.dst] = Piece(turn, move.piece_kind)
    else:
        assert move.src is not None
        new_board.pop(move.src, None)
        captured = new_board.get(move.dst)
        if captured is not None and captured.kind != "OU":
            base_kind = UNPROMOTE_MAP.get(captured.kind, captured.kind)
            new_hands[turn][base_kind] = new_hands[turn].get(base_kind, 0) + 1

        final_kind = PROMOTE_MAP[move.piece_kind] if move.is_promote else move.piece_kind
        new_board[move.dst] = Piece(turn, final_kind)

    return replace(
        state,
        board=new_board,
        hands=new_hands,
        turn=opposite_turn(turn),
        ply=state.ply + 1,
        last_dest=move.dst,
        history=state.history + (move.token,),
    )


def _generate_pseudo_legal_moves(state: BoardState) -> list[CandidateMove]:
    """王手放置・打ち歩詰めチェック前の擬似合法手をすべて列挙する純粋関数。"""
    turn = state.turn
    board = state.board
    candidates: list[CandidateMove] = []

    for (sc, sr), piece in sorted(board.items()):
        if piece.owner != turn:
            continue

        dest_squares: list[Square] = []
        for dc, dr in step_vectors(turn, piece.kind):
            tc, tr = sc + dc, sr + dr
            if in_board(tc, tr):
                occ = board.get((tc, tr))
                if occ is None or occ.owner != turn:
                    dest_squares.append((tc, tr))

        for dc, dr in slide_directions(turn, piece.kind):
            tc, tr = sc + dc, sr + dr
            while in_board(tc, tr):
                occ = board.get((tc, tr))
                if occ is None:
                    dest_squares.append((tc, tr))
                elif occ.owner != turn:
                    dest_squares.append((tc, tr))
                    break
                else:
                    break
                tc += dc
                tr += dr

        can_promote_piece = piece.kind in PROMOTE_MAP
        for tc, tr in dest_squares:
            is_cap = (tc, tr) in board
            is_same = (state.last_dest is not None) and ((tc, tr) == state.last_dest)
            in_zone = _is_promotion_zone(turn, sr) or _is_promotion_zone(turn, tr)
            must_prom = _must_promote(turn, piece.kind, tr)

            if not must_prom:
                tok = _format_candidate_token(
                    turn, (sc, sr), (tc, tr), piece.kind, False, False, state.last_dest
                )
                candidates.append(
                    CandidateMove(
                        token=tok,
                        src=(sc, sr),
                        dst=(tc, tr),
                        piece_kind=piece.kind,
                        is_promote=False,
                        is_drop=False,
                        is_capture=is_cap,
                        is_same_sq=is_same,
                    )
                )

            if can_promote_piece and in_zone:
                tok_p = _format_candidate_token(
                    turn, (sc, sr), (tc, tr), piece.kind, True, False, state.last_dest
                )
                candidates.append(
                    CandidateMove(
                        token=tok_p,
                        src=(sc, sr),
                        dst=(tc, tr),
                        piece_kind=piece.kind,
                        is_promote=True,
                        is_drop=False,
                        is_capture=is_cap,
                        is_same_sq=is_same,
                    )
                )

    hand = state.hands.get(turn, {})
    if hand:
        pawn_cols = {
            c for (c, _), p in board.items() if p.owner == turn and p.kind == "FU"
        }
        empty_squares = [
            (c, r)
            for c in range(1, 10)
            for r in range(1, 10)
            if (c, r) not in board
        ]

        for kind in HAND_PIECE_ORDER:
            if hand.get(kind, 0) <= 0:
                continue
            for tc, tr in empty_squares:
                if _must_promote(turn, kind, tr):
                    continue
                if kind == "FU" and tc in pawn_cols:
                    continue

                tok_d = _format_candidate_token(
                    turn, None, (tc, tr), kind, False, True, state.last_dest
                )
                candidates.append(
                    CandidateMove(
                        token=tok_d,
                        src=None,
                        dst=(tc, tr),
                        piece_kind=kind,
                        is_promote=False,
                        is_drop=True,
                        is_capture=False,
                        is_same_sq=False,
                    )
                )

    return candidates


def generate_legal_candidates(
    state: BoardState,
    check_uchifuzume: bool = True,
) -> list[CandidateMove]:
    """
    王手放置反則・二歩・行き所のない駒・打ち歩詰めをすべて除外した
    厳密な合法手 CandidateMove リストを返す純粋関数。
    ※ 打ち歩詰めは「歩打」による王手のみ除外し、盤上の歩を進める「突き歩詰め」は合法として通す。
    """
    turn = state.turn
    opp = opposite_turn(turn)
    opp_king_sq = find_king(state.board, opp)
    fwd_row_delta = -1 if turn == SENTE else 1

    legal: list[CandidateMove] = []
    for cand in _generate_pseudo_legal_moves(state):
        next_state = apply_candidate_move(state, cand)

        if is_in_check(next_state, side=turn):
            continue

        if (
            check_uchifuzume
            and cand.is_drop
            and cand.piece_kind == "FU"
            and opp_king_sq is not None
        ):
            if (cand.dst[0], cand.dst[1] + fwd_row_delta) == opp_king_sq:
                opp_responses = generate_legal_candidates(
                    next_state, check_uchifuzume=False
                )
                if len(opp_responses) == 0:
                    continue

        legal.append(cand)

    return legal


__all__ = [
    "apply_candidate_move",
    "classify_pin_or_check_restriction",
    "find_king",
    "generate_legal_candidates",
    "get_attackers",
    "in_board",
    "is_in_check",
    "is_piece_pinned_off_target",
    "is_square_attacked",
    "slide_directions",
    "step_vectors",
]
