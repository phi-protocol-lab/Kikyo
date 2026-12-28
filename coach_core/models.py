"""
coach_core/models.py
不変ドメイン値オブジェクト・定数マップ・USIエンジンポート定義（純粋層）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from coach_core import shogi


USI_ROW_TO_INT: dict[str, int] = {ch: idx for idx, ch in enumerate("abcdefghi", 1)}
INT_TO_USI_ROW: dict[int, str] = {v: k for k, v in USI_ROW_TO_INT.items()}
USI_DROP_TO_KIND: dict[str, str] = {
    "P": "FU", "L": "KY", "N": "KE", "S": "GI", "G": "KI", "B": "KA", "R": "HI",
}
KIND_TO_USI_DROP: dict[str, str] = {v: k for k, v in USI_DROP_TO_KIND.items()}

KANJI_NUM_MAP: dict[str, int] = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
ZEN_TO_HAN = str.maketrans("１２３４５６７８９", "123456789")
KIF_PIECE_TO_KIND: dict[str, str] = {
    "歩": "FU", "香": "KY", "桂": "KE", "銀": "GI", "金": "KI",
    "角": "KA", "飛": "HI", "玉": "OU", "王": "OU",
    "と": "TO", "成香": "NY", "杏": "NY", "成桂": "NK", "圭": "NK",
    "成銀": "NG", "全": "NG", "馬": "UM", "竜": "RY", "龍": "RY",
}
_PIECE_VALUE_MAP: dict[str, int] = {
    "FU": 1, "KY": 3, "KE": 4, "GI": 5, "KI": 6,
    "TO": 6, "NY": 6, "NK": 6, "NG": 6,
    "KA": 8, "HI": 10, "UM": 11, "RY": 13, "OU": 0,
}


@dataclass(frozen=True)
class UsiEvalResult:
    """USI 探索結果（評価値は常に先手視点 ▲+ / △- に正規化済み）"""

    score_sente_cp: int | None
    mate_sente_plies: int | None
    pv_usi: tuple[str, ...]
    depth: int = 0
    nodes: int = 0
    nps: int = 0
    multipv: int = 1

    def format_score(self) -> str:
        if self.mate_sente_plies is not None:
            if self.mate_sente_plies > 0:
                return f"+詰({self.mate_sente_plies}手)"
            if self.mate_sente_plies < 0:
                return f"-詰({abs(self.mate_sente_plies)}手)"
            return "詰み"
        if self.score_sente_cp is not None:
            return f"{self.score_sente_cp:+d}"
        return "不明"

    def numeric_sente_score(self) -> int:
        if self.mate_sente_plies is not None:
            return (
                30000 - abs(self.mate_sente_plies)
                if self.mate_sente_plies > 0
                else -(30000 - abs(self.mate_sente_plies))
            )
        return self.score_sente_cp if self.score_sente_cp is not None else 0


@dataclass(frozen=True)
class KifMoveEntry:
    """KIF ファイルから抽出した1手分のレコード"""

    ply: int
    move_raw: str
    kif_played_score: int | None = None
    kif_rec_score: int | None = None
    kif_rec_pv: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewScanRecord:
    """1局感想戦 Stage 1 スキャン用の不変レコード（評価値はすべて先手視点 ▲+ / △-）"""

    ply: int
    turn: str
    played_cp: int
    rec_cp: int
    played_usi: str = ""
    scan_best_usi: str = ""
    deprioritize: bool = False


@dataclass(frozen=True)
class VerifiedReviewBranch:
    """1局感想戦 Stage 2 本解析で検証・確定した重要分岐レコード"""

    ply: int
    turn: str
    played_usi: str
    played_jp: str
    ev_best: UsiEvalResult
    ev_played: UsiEvalResult
    best_pv_usi: tuple[str, ...]
    best_pv_jp: tuple[str, ...]
    mover_loss_cp: int
    wr_delta_pct: float
    has_mate_swing: bool
    verdict: str
    is_desperate_check: bool = False
    threat_notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class KingSpaceMetrics:
    """玉の安全度3指標（1手先退路数・2手先安全脱出空間・上部方向安全マス数）"""

    adj_safe: int
    space_d2: int
    upper_space: int


@dataclass(frozen=True)
class NullMoveThreat:
    """1手パス（Null Move）検証で抽出した本命の脅威と役割ラベル"""

    label: str
    null_eval: UsiEvalResult
    pv_jp: tuple[str, ...]
    mover_gain_cp: int
    is_linked_to_last_move: bool = True


@dataclass(frozen=True)
class TopologySnapshot:
    """1局面の1Dトポロジー構造スナップショット（すべて ▲先手 / △後手 の絶対主語）"""

    sente_king: tuple[tuple[int, int] | None, tuple[tuple[int, int], ...], int]
    gote_king: tuple[tuple[int, int] | None, tuple[tuple[int, int], ...], int]
    hands: tuple[str, str]  # (▲先手持駒, △後手持駒)
    rays: frozenset[str]
    contested_balances: dict[str, str]
    major_mobility: dict[str, int]
    in_check: bool
    perspective: str = shogi.SENTE
    absolute_pins: frozenset[str] = frozenset()
    major_mobility_detail: dict[str, str] = field(default_factory=dict)
    piece_keys: frozenset[str] = frozenset()
    sente_king_space: tuple[int, int, int] = (0, 0, 0)
    gote_king_space: tuple[int, int, int] = (0, 0, 0)
    losing_attack_keys: frozenset[str] = frozenset()

    @property
    def ally_king(self) -> tuple[tuple[int, int] | None, tuple[tuple[int, int], ...], int]:
        """後方互換プロパティ (formula_2027 等向け)"""
        return self.sente_king if self.perspective == shogi.SENTE else self.gote_king

    @property
    def enemy_king(self) -> tuple[tuple[int, int] | None, tuple[tuple[int, int], ...], int]:
        """後方互換プロパティ (formula_2027 等向け)"""
        return self.gote_king if self.perspective == shogi.SENTE else self.sente_king


@dataclass(frozen=True)
class StepChangeAttribution:
    """複数手手順の中で各変化が初発した手目を保持する不変オブジェクト"""

    sente_open: dict[tuple[int, int], str] = field(default_factory=dict)
    sente_close: dict[tuple[int, int], str] = field(default_factory=dict)
    gote_open: dict[tuple[int, int], str] = field(default_factory=dict)
    gote_close: dict[tuple[int, int], str] = field(default_factory=dict)
    pin_added: dict[str, str] = field(default_factory=dict)
    focus_squares: frozenset[tuple[int, int]] = frozenset()
    major_evades: tuple[str, ...] = ()


class EngineEvaluator(Protocol):
    """USI 探索評価器のポート定義"""

    def evaluate(
        self,
        sfen: str,
        movetime_ms: int = 500,
        multipv: int = 1,
    ) -> list[UsiEvalResult]:
        ...
