"""
coach_core/shogi/state.py
Result契約・将棋基本定数・不変ドメイン値オブジェクト・SFEN相互変換・ASCII盤面描画（外部依存ゼロ・純粋層）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Generic, TypeVar, Union

Square = tuple[int, int]

_T = TypeVar("_T")
_U = TypeVar("_U")
_E = TypeVar("_E")


@dataclass(frozen=True)
class Ok(Generic[_T]):
    """成功値を保持する不変Result型。"""

    value: _T

    def is_ok(self) -> bool:
        return True

    def is_err(self) -> bool:
        return False

    def map(self, fn: Callable[[_T], _U]) -> Result[_U, _E]:
        return Ok(fn(self.value))


@dataclass(frozen=True)
class Err(Generic[_E]):
    """失敗理由を保持する不変Result型。"""

    error: _E

    def is_ok(self) -> bool:
        return False

    def is_err(self) -> bool:
        return True

    def map(self, fn: Callable[[_T], _U]) -> Result[_U, _E]:
        return self


Result = Union[Ok[_T], Err[_E]]

SENTE: str = "Sente"
GOTE: str = "Gote"

ZENKAKU_DIGITS: dict[str, str] = {
    "1": "１", "2": "２", "3": "３", "4": "４", "5": "５",
    "6": "６", "7": "７", "8": "８", "9": "９",
}
KANJI_RANKS: dict[str, str] = {
    "1": "一", "2": "二", "3": "三", "4": "四", "5": "五",
    "6": "六", "7": "七", "8": "八", "9": "九",
}
HANKAKU_FROM_ZENKAKU: dict[str, str] = {
    **{v: k for k, v in ZENKAKU_DIGITS.items()},
    **{v: k for k, v in KANJI_RANKS.items()},
    **{str(i): str(i) for i in range(1, 10)},
}

PIECE_KANJI: dict[str, str] = {
    "FU": "歩",
    "KY": "香",
    "KE": "桂",
    "GI": "銀",
    "KI": "金",
    "KA": "角",
    "HI": "飛",
    "OU": "玉",
    "TO": "と",
    "NY": "成香",
    "NK": "成桂",
    "NG": "成銀",
    "UM": "馬",
    "RY": "竜",
}

PROMOTE_MAP: dict[str, str] = {
    "FU": "TO",
    "KY": "NY",
    "KE": "NK",
    "GI": "NG",
    "KA": "UM",
    "HI": "RY",
}

UNPROMOTE_MAP: dict[str, str] = {
    "TO": "FU",
    "NY": "KY",
    "NK": "KE",
    "NG": "GI",
    "UM": "KA",
    "RY": "HI",
}

HAND_PIECE_ORDER: tuple[str, ...] = ("HI", "KA", "KI", "GI", "KE", "KY", "FU")

START_SFEN: str = "lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b - 1"

SFEN_PIECE_MAP: dict[str, str] = {
    "p": "FU", "l": "KY", "n": "KE", "s": "GI", "g": "KI", "b": "KA", "r": "HI", "k": "OU",
    "+p": "TO", "+l": "NY", "+n": "NK", "+s": "NG", "+b": "UM", "+r": "RY",
}

PIECE_TO_SFEN_CHAR: dict[str, str] = {
    "FU": "p", "KY": "l", "KE": "n", "GI": "s", "KI": "g", "KA": "b", "HI": "r", "OU": "k",
    "TO": "+p", "NY": "+l", "NK": "+n", "NG": "+s", "UM": "+b", "RY": "+r",
}

_MAX_SFEN_LENGTH: int = 512
_MAX_HAND_PER_KIND: int = 18
_MAX_SFEN_PLY: int = 100000
_HAND_KIND_SET: frozenset[str] = frozenset(HAND_PIECE_ORDER)


@dataclass(frozen=True)
class Piece:
    """盤上の1駒を表す不変値オブジェクト。"""

    owner: str
    kind: str


@dataclass(frozen=True)
class CandidateMove:
    """構造化された1手の合法手情報。"""

    token: str
    src: Square | None
    dst: Square
    piece_kind: str
    is_promote: bool
    is_drop: bool
    is_capture: bool
    is_same_sq: bool


@dataclass(frozen=True)
class BoardState:
    """9x9盤面・持駒・手番・手数・直前移動先・指し手履歴を保持する不変局面状態。"""

    board: dict[Square, Piece]
    hands: dict[str, dict[str, int]]
    turn: str
    ply: int
    last_dest: Square | None
    history: tuple[str, ...]


def opposite_turn(turn: str) -> str:
    """相手手番を返す純粋関数。"""
    return GOTE if turn == SENTE else SENTE


def turn_symbol(turn: str) -> str:
    """手番記号（▲ / △）を返す純粋関数。"""
    return "▲" if turn == SENTE else "△"


def format_coord_jp(col: int, row: int) -> str:
    """(7, 6) -> '７六'"""
    return f"{ZENKAKU_DIGITS[str(col)]}{KANJI_RANKS[str(row)]}"


def to_sfen_position_key(state: BoardState) -> str:
    """盤面・手番・持駒から同一局面判定用正規化キー（手数除外）を生成する純粋関数。"""
    rows: list[str] = []
    for r in range(1, 10):
        row_str = ""
        empty_cnt = 0
        for c in range(9, 0, -1):
            piece = state.board.get((c, r))
            if piece is None:
                empty_cnt += 1
            else:
                if empty_cnt > 0:
                    row_str += str(empty_cnt)
                    empty_cnt = 0
                sfen_char = PIECE_TO_SFEN_CHAR.get(piece.kind, "")
                row_str += sfen_char.upper() if piece.owner == SENTE else sfen_char.lower()
        if empty_cnt > 0:
            row_str += str(empty_cnt)
        rows.append(row_str)
    board_sfen = "/".join(rows)

    turn_char = "b" if state.turn == SENTE else "w"

    hand_parts: list[str] = []
    sente_hand = state.hands.get(SENTE, {})
    for k in HAND_PIECE_ORDER:
        cnt = sente_hand.get(k, 0)
        if cnt > 0:
            c_char = PIECE_TO_SFEN_CHAR[k].upper()
            hand_parts.append(f"{cnt}{c_char}" if cnt > 1 else c_char)

    gote_hand = state.hands.get(GOTE, {})
    for k in HAND_PIECE_ORDER:
        cnt = gote_hand.get(k, 0)
        if cnt > 0:
            c_char = PIECE_TO_SFEN_CHAR[k].lower()
            hand_parts.append(f"{cnt}{c_char}" if cnt > 1 else c_char)

    hands_sfen = "".join(hand_parts) if hand_parts else "-"
    return f"{board_sfen} {turn_char} {hands_sfen}"


def to_sfen(state: BoardState) -> str:
    """BoardState を完全な SFEN 文字列 ('{pos_key} {ply+1}') へ変換する純粋関数。"""
    return f"{to_sfen_position_key(state)} {state.ply + 1}"


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def parse_sfen(sfen: str) -> BoardState:
    """SFEN 文字列から BoardState を復元する純粋関数（不正入力は ValueError）。"""
    if not isinstance(sfen, str):
        raise ValueError("SFENは文字列で指定してください")

    cleaned = sfen.strip()
    if cleaned == "startpos" or cleaned.startswith("startpos moves"):
        cleaned = START_SFEN

    if not cleaned:
        raise ValueError("SFENが空です")
    if len(cleaned) > _MAX_SFEN_LENGTH:
        raise ValueError(f"SFENが長すぎます（上限 {_MAX_SFEN_LENGTH} 文字）")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("SFENに不正な制御文字が含まれています")

    parts = cleaned.split()
    if not (1 <= len(parts) <= 4):
        raise ValueError(f"SFENのフィールド数が不正です: {len(parts)}")

    board_part = parts[0]
    turn_part = parts[1] if len(parts) > 1 else "b"
    hand_part = parts[2] if len(parts) > 2 else "-"
    ply_part = parts[3] if len(parts) > 3 else "1"

    rows = board_part.split("/")
    if len(rows) != 9:
        raise ValueError(f"SFEN盤面の段数が9段ではありません: {len(rows)}")

    board: dict[Square, Piece] = {}
    for r_idx, row_str in enumerate(rows, start=1):
        col = 9
        idx = 0
        row_len = len(row_str)
        while idx < row_len:
            ch = row_str[idx]
            if "1" <= ch <= "9":
                col -= int(ch)
                if col < 0:
                    raise ValueError(f"SFEN盤面 {r_idx}段目のマス数が9を超過しています")
                idx += 1
                continue
            is_promoted = False
            if ch == "+":
                if idx + 1 >= row_len:
                    raise ValueError(f"SFEN盤面 {r_idx}段目の末尾に単独の '+' があります")
                is_promoted = True
                idx += 1
                ch = row_str[idx]
            if not ch.isascii() or not ch.isalpha():
                raise ValueError(f"SFEN盤面に不正な文字があります: {ch!r}")
            p_char = ("+" + ch.lower()) if is_promoted else ch.lower()
            kind = SFEN_PIECE_MAP.get(p_char)
            if not kind:
                raise ValueError(f"未知のSFEN駒表記: {p_char!r}")
            if col < 1:
                raise ValueError(f"SFEN盤面 {r_idx}段目のマス数が9を超過しています")
            owner = SENTE if ch.isupper() else GOTE
            board[(col, r_idx)] = Piece(owner, kind)
            col -= 1
            idx += 1
        if col != 0:
            raise ValueError(f"SFEN盤面 {r_idx}段目のマス数が9と一致しません")

    turn_low = turn_part.lower()
    if turn_low == "b":
        turn = SENTE
    elif turn_low == "w":
        turn = GOTE
    else:
        raise ValueError(f"SFENの手番表記が不正です: {turn_part!r}")

    hands: dict[str, dict[str, int]] = {SENTE: {}, GOTE: {}}
    if hand_part != "-":
        cnt_buf = ""
        for ch in hand_part:
            if _is_ascii_digit(ch):
                cnt_buf += ch
                if len(cnt_buf) > 3:
                    raise ValueError("SFEN持駒枚数が過大です")
                continue
            if not ch.isascii() or not ch.isalpha():
                raise ValueError(f"SFEN持駒に不正な文字があります: {ch!r}")
            cnt = int(cnt_buf) if cnt_buf else 1
            cnt_buf = ""
            if cnt <= 0 or cnt > _MAX_HAND_PER_KIND:
                raise ValueError(f"SFEN持駒枚数が範囲外です: {cnt}")
            kind = SFEN_PIECE_MAP.get(ch.lower())
            if kind is None or kind not in _HAND_KIND_SET:
                raise ValueError(f"SFEN持駒に指定できない駒種です: {ch!r}")
            owner = SENTE if ch.isupper() else GOTE
            new_total = hands[owner].get(kind, 0) + cnt
            if new_total > _MAX_HAND_PER_KIND:
                raise ValueError(f"SFEN持駒の合計枚数が上限を超過しています: {kind}={new_total}")
            hands[owner][kind] = new_total
        if cnt_buf:
            raise ValueError("SFEN持駒の末尾に駒記号のない数字があります")

    if not ply_part or not all(_is_ascii_digit(ch) for ch in ply_part):
        raise ValueError(f"SFENの手数表記が不正です: {ply_part!r}")
    ply_num = int(ply_part)
    if ply_num < 1 or ply_num > _MAX_SFEN_PLY:
        raise ValueError(f"SFENの手数が範囲外です: {ply_num}")

    return BoardState(
        board=board,
        hands=hands,
        turn=turn,
        ply=ply_num - 1,
        last_dest=None,
        history=(),
    )


def try_parse_sfen(sfen: str) -> Result[BoardState, str]:
    """parse_sfen の Result[BoardState, str] ラッパー。"""
    try:
        return Ok(parse_sfen(sfen))
    except ValueError as exc:
        return Err(str(exc))


def initial_board_state() -> BoardState:
    """平手初期配置の BoardState を生成する純粋関数。"""
    board: dict[Square, Piece] = {}
    back_rank = {
        1: "KY", 2: "KE", 3: "GI", 4: "KI", 5: "OU",
        6: "KI", 7: "GI", 8: "KE", 9: "KY",
    }
    for col, kind in back_rank.items():
        board[(col, 1)] = Piece(GOTE, kind)
        board[(col, 9)] = Piece(SENTE, kind)

    for col in range(1, 10):
        board[(col, 3)] = Piece(GOTE, "FU")
        board[(col, 7)] = Piece(SENTE, "FU")

    board[(8, 2)] = Piece(GOTE, "HI")
    board[(2, 2)] = Piece(GOTE, "KA")
    board[(2, 8)] = Piece(SENTE, "HI")
    board[(8, 8)] = Piece(SENTE, "KA")

    return BoardState(
        board=board,
        hands={SENTE: {}, GOTE: {}},
        turn=SENTE,
        ply=0,
        last_dest=None,
        history=(),
    )


def format_board_ascii(state: BoardState) -> str:
    """現局面をKIF風のテキスト盤面として描画する純粋関数。"""
    def _fmt_hand(side: str) -> str:
        h = state.hands.get(side, {})
        parts = [
            f"{PIECE_KANJI[k]}{h[k] if h[k] > 1 else ''}"
            for k in HAND_PIECE_ORDER
            if h.get(k, 0) > 0
        ]
        return " ".join(parts) if parts else "なし"

    lines: list[str] = [
        f"  後手の持駒：{_fmt_hand(GOTE)}",
        "    ９ ８ ７ ６ ５ ４ ３ ２ １",
        "  +---------------------------+",
    ]
    for row in range(1, 10):
        cells: list[str] = []
        for col in range(9, 0, -1):
            p = state.board.get((col, row))
            if p is None:
                cells.append(" ・")
            else:
                k_str = PIECE_KANJI[p.kind]
                short_k = {"成香": "杏", "成桂": "圭", "成銀": "全"}.get(k_str, k_str)
                prefix = "v" if p.owner == GOTE else " "
                cells.append(f"{prefix}{short_k}")
        rank_kanji = KANJI_RANKS[str(row)]
        lines.append(f"  |{''.join(cells)}|{rank_kanji}")
    lines.append("  +---------------------------+")
    lines.append(f"  先手の持駒：{_fmt_hand(SENTE)}")
    return "\n".join(lines)


__all__ = [
    "BoardState",
    "CandidateMove",
    "Err",
    "GOTE",
    "HAND_PIECE_ORDER",
    "HANKAKU_FROM_ZENKAKU",
    "KANJI_RANKS",
    "Ok",
    "PIECE_KANJI",
    "PIECE_TO_SFEN_CHAR",
    "PROMOTE_MAP",
    "Piece",
    "Result",
    "SENTE",
    "SFEN_PIECE_MAP",
    "START_SFEN",
    "Square",
    "UNPROMOTE_MAP",
    "ZENKAKU_DIGITS",
    "format_board_ascii",
    "format_coord_jp",
    "initial_board_state",
    "opposite_turn",
    "parse_sfen",
    "to_sfen",
    "to_sfen_position_key",
    "try_parse_sfen",
    "turn_symbol",
]
