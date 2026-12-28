"""
coach_core/resonance.py
Floodgate 統計シグネチャ共鳴評価・PV内急所手筋ハイライト（純粋評価コア＋遅延DB読込アダプタ）。
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from coach_core import shogi
from coach_core.moves import format_move_with_direction, resolve_any_move
from coach_core.runtime_paths import get_resource_dir, get_user_data_dir

DEFAULT_DB_PATH = "floodgate_signatures.json"
DEFAULT_TACTICAL_THRESHOLD = 0.36

_RESONANCE_DB_CACHE: dict[str, Any] | None = None
_RESONANCE_LOADED: bool = False


@dataclass(frozen=True)
class AtkIndex:
    """盤面81マスの利きインデックス（不変幾何キャッシュ）。"""

    sente_atks: Mapping[shogi.Square, tuple[tuple[shogi.Square, shogi.Piece], ...]]
    gote_atks: Mapping[shogi.Square, tuple[tuple[shogi.Square, shogi.Piece], ...]]
    kings: Mapping[str, shogi.Square]

    def is_king_in_check(self, side: str) -> bool:
        king_sq = self.kings.get(side)
        if king_sq is None:
            return False
        opp_atks = self.gote_atks if side == shogi.SENTE else self.sente_atks
        return bool(opp_atks.get(king_sq, ()))


@dataclass(frozen=True)
class MoveSignature:
    """絶対座標を剥離した着手マスの関係性骨格（シグネチャ）。"""

    key: str
    act_type: str
    balance: str
    capture: str
    king_relation: str
    impacts: str


@dataclass(frozen=True)
class MoveResonance:
    """1手に対する共鳴スコア・手筋ラベル・シグネチャキー。"""

    score: float
    label: str
    signature_key: str


def build_atk_index(board: Mapping[shogi.Square, shogi.Piece]) -> AtkIndex:
    """盤面上の全駒の利きと玉位置を1パスで構築する純粋関数。"""
    sente_atks: dict[shogi.Square, list[tuple[shogi.Square, shogi.Piece]]] = defaultdict(list)
    gote_atks: dict[shogi.Square, list[tuple[shogi.Square, shogi.Piece]]] = defaultdict(list)
    kings: dict[str, shogi.Square] = {}

    for sq, piece in board.items():
        if piece.kind == "OU":
            kings[piece.owner] = sq
        target_map = sente_atks if piece.owner == shogi.SENTE else gote_atks
        c, r = sq
        for dc, dr in shogi.step_vectors(piece.owner, piece.kind):
            nc, nr = c + dc, r + dr
            if shogi.in_board(nc, nr):
                target_map[(nc, nr)].append((sq, piece))
        for dc, dr in shogi.slide_directions(piece.owner, piece.kind):
            nc, nr = c + dc, r + dr
            while shogi.in_board(nc, nr):
                target_map[(nc, nr)].append((sq, piece))
                if (nc, nr) in board:
                    break
                nc += dc
                nr += dr

    return AtkIndex(
        sente_atks={sq: tuple(items) for sq, items in sente_atks.items()},
        gote_atks={sq: tuple(items) for sq, items in gote_atks.items()},
        kings=kings,
    )


def extract_move_signature(
    state: shogi.BoardState,
    mv: shogi.CandidateMove,
    atk_idx: AtkIndex,
    next_state: shogi.BoardState | None = None,
) -> MoveSignature:
    """絶対座標を剥離し、着手マスの関係性骨格（シグネチャ）を抽出する純粋関数。"""
    side = state.turn
    enemy = shogi.opposite_turn(side)
    dst = mv.dst

    if mv.is_drop:
        act_type = f"DROP_{mv.piece_kind}"
    else:
        promo = "_PROMO" if mv.is_promote else ""
        act_type = f"MOVE_{mv.piece_kind}{promo}"

    my_atks = atk_idx.sente_atks.get(dst, ()) if side == shogi.SENTE else atk_idx.gote_atks.get(dst, ())
    enemy_atks = atk_idx.gote_atks.get(dst, ()) if side == shogi.SENTE else atk_idx.sente_atks.get(dst, ())

    my_cnt = len(my_atks)
    enemy_cnt = len(enemy_atks)
    if not mv.is_drop:
        my_cnt = max(0, my_cnt - 1)

    if enemy_cnt == 0:
        balance = "SAFE_SUPPORTED" if my_cnt > 0 else "SAFE_ALONE"
    elif my_cnt > enemy_cnt:
        balance = "FAVORABLE_CONTEST"
    elif my_cnt == enemy_cnt:
        balance = "EQUAL_EXCHANGE"
    else:
        balance = "SACRIFICE_OR_DANGER"

    enemy_king_sq = atk_idx.kings.get(enemy)
    king_relation = "DISTANT"
    if enemy_king_sq is not None:
        dc = abs(dst[0] - enemy_king_sq[0])
        dr = abs(dst[1] - enemy_king_sq[1])
        if dc <= 1 and dr <= 1:
            king_relation = "KING_ADJACENT"
        elif dc <= 2 and dr <= 2:
            king_relation = "KING_ZONE"

    dst_piece = state.board.get(dst)
    capture_target = dst_piece.kind if dst_piece else "NONE"

    impacts: list[str] = []
    after_state = next_state if next_state is not None else shogi.apply_candidate_move(state, mv)
    next_atk = build_atk_index(after_state.board)

    if next_atk.is_king_in_check(enemy):
        impacts.append("CHECK")

    for sq, p in after_state.board.items():
        if p.owner == enemy and p.kind in ("HI", "KA", "RY", "UM"):
            atkers = next_atk.sente_atks.get(sq, ()) if side == shogi.SENTE else next_atk.gote_atks.get(sq, ())
            if any(src == dst for src, _ in atkers):
                impacts.append(f"FORK_{p.kind}")

    if not impacts:
        impacts.append("POSITIONAL")

    impact_label = "+".join(sorted(impacts))
    signature_key = (
        f"[{act_type}]@[{balance}] "
        f"Cap:{capture_target} "
        f"KingRel:{king_relation} "
        f"Impact:{impact_label}"
    )

    return MoveSignature(
        key=signature_key,
        act_type=act_type,
        balance=balance,
        capture=capture_target,
        king_relation=king_relation,
        impacts=impact_label,
    )


def check_laser_support_for_pawn(state: shogi.BoardState, dst: shogi.Square) -> bool:
    """突き捨て歩の背後・同軸に味方大駒（飛・角・香）の障害物なし射線があるか判定する純粋関数。"""
    c, r_coord = dst
    side = state.turn

    for dr in (-1, 1):
        cur_r = r_coord + dr
        while 1 <= cur_r <= 9:
            p = state.board.get((c, cur_r))
            if p is not None:
                if p.owner == side:
                    if p.kind in ("HI", "RY"):
                        return True
                    if p.kind == "KY":
                        if (side == shogi.SENTE and dr > 0) or (side == shogi.GOTE and dr < 0):
                            return True
                break
            cur_r += dr

    for dc, dr in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
        cur_c, cur_r = c + dc, r_coord + dr
        while shogi.in_board(cur_c, cur_r):
            p = state.board.get((cur_c, cur_r))
            if p is not None:
                if p.owner == side and p.kind in ("KA", "UM"):
                    return True
                break
            cur_c += dc
            cur_r += dr

    return False


def evaluate_move_resonance(
    state: shogi.BoardState,
    mv: shogi.CandidateMove,
    atk_idx: AtkIndex,
    db: Mapping[str, Any],
    next_state: shogi.BoardState | None = None,
) -> MoveResonance:
    """1手に対する共鳴スコア・手筋ラベル・シグネチャキーを算出する純粋関数。"""
    after_state = next_state if next_state is not None else shogi.apply_candidate_move(state, mv)
    sig = extract_move_signature(state, mv, atk_idx, next_state=after_state)
    sig_key = sig.key

    labels: list[str] = []
    if "Impact:CHECK" in sig_key:
        labels.append("王手")
    if "FORK_HI" in sig_key:
        labels.append("飛車直射")
    if "FORK_RY" in sig_key:
        labels.append("竜直射")
    if "FORK_KA" in sig_key:
        labels.append("角直射")
    if "FORK_UM" in sig_key:
        labels.append("馬直射")
    if sig.king_relation == "KING_ADJACENT":
        labels.append("玉頭接点")
    if sig.capture != "NONE":
        cap_kanji = shogi.PIECE_KANJI.get(sig.capture, sig.capture)
        labels.append(f"{cap_kanji}捕獲")
    if sig.balance == "SAFE_SUPPORTED":
        labels.append("好援護")
    elif sig.balance == "SACRIFICE_OR_DANGER":
        labels.append("⚠️捨駒/危険")
    label_str = "・".join(labels) if labels else "陣形整備"

    # 1. 1手詰み（即詰み）は辞書有無・駒損に関係なく最優先
    if "Impact:CHECK" in sig_key:
        if not shogi.generate_legal_candidates(after_state):
            return MoveResonance(0.99, "👑即詰み!", sig_key)

    # 2. DB厳格照合
    entry = db.get(sig_key)
    if not entry or not entry.get("is_tactical", False):
        return MoveResonance(0.0, label_str, sig_key)

    base_score = float(entry["resonance"])

    # 3. 戦術的ボーナス加算（無援護危険手にはボーナスを与えない）
    tactical_bonus = 0.0
    is_danger = sig.balance == "SACRIFICE_OR_DANGER"
    if "Impact:CHECK" in sig_key and not is_danger:
        tactical_bonus += 0.20
    if any(k in sig_key for k in ("FORK_HI", "FORK_RY", "FORK_KA", "FORK_UM")) and not is_danger:
        tactical_bonus += 0.15
    if sig.king_relation == "KING_ADJACENT":
        tactical_bonus += 0.10

    if "Impact:POSITIONAL" in sig_key and sig.capture == "NONE":
        base_score = min(base_score, 0.70)

    final_score = round(min(0.99, base_score + tactical_bonus), 3)

    # 4. 暴発防止フィルター
    if is_danger:
        if mv.piece_kind == "FU" and not mv.is_drop:
            if not check_laser_support_for_pawn(state, mv.dst):
                final_score = round(final_score * 0.25, 3)
        elif sig.capture == "NONE":
            final_score = round(min(0.45, final_score * 0.50), 3)

    return MoveResonance(final_score, label_str, sig_key)


def load_signature_db(db_path: str | Path = DEFAULT_DB_PATH) -> dict[str, Any]:
    """Floodgate 手筋シグネチャ辞書 JSON を読み込む（不純I/O境界）。"""
    p = Path(db_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        sigs = data.get("signatures", {})
        return sigs if isinstance(sigs, dict) else {}
    except Exception:
        return {}


def _get_default_resonance_db() -> dict[str, Any] | None:
    """floodgate_signatures.json を遅延ロードする（非存在時は None）。"""
    global _RESONANCE_DB_CACHE, _RESONANCE_LOADED
    if not _RESONANCE_LOADED:
        cand_paths = (
            get_resource_dir() / DEFAULT_DB_PATH,
            get_user_data_dir() / DEFAULT_DB_PATH,
        )
        found = next((p for p in cand_paths if p.is_file()), None)
        _RESONANCE_DB_CACHE = load_signature_db(found) if found is not None else {}
        _RESONANCE_LOADED = True
    if not _RESONANCE_DB_CACHE:
        return None
    return _RESONANCE_DB_CACHE


def extract_pv_resonance_highlights(
    base_state: shogi.BoardState,
    pv_moves: Sequence[str],
    threshold: float = 0.50,
    max_items: int = 2,
    db: Mapping[str, Any] | None = None,
) -> tuple[list[tuple[int, str, float, str]], int | None]:
    """
    USIが読んだPV（最大10手）の中だけを Floodgate 手筋共鳴で照合し、
    高共鳴手 [(手目1始まり, 日本語手, 共鳴スコア, 手筋ラベル), ...] と最高共鳴手の深さを返す。
    """
    if not pv_moves:
        return [], None
    active_db = db if db is not None else _get_default_resonance_db()
    if not active_db:
        return [], None

    cur = base_state
    hits: list[tuple[int, str, float, str]] = []
    for idx, raw_tok in enumerate(pv_moves[:10], start=1):
        res = resolve_any_move(cur, raw_tok)
        if isinstance(res, shogi.Err):
            break
        cand = res.value
        next_cur = shogi.apply_candidate_move(cur, cand)
        mv_jp = format_move_with_direction(cur.turn, cand, is_check=shogi.is_in_check(next_cur))
        atk = build_atk_index(cur.board)
        mv_res = evaluate_move_resonance(cur, cand, atk, active_db, next_state=next_cur)
        if mv_res.score >= threshold:
            hits.append((idx, mv_jp, mv_res.score, mv_res.label))
        cur = next_cur

    if not hits:
        return [], None
    top_hits = sorted(hits, key=lambda x: (x[2], -x[0]), reverse=True)[:max_items]
    best_depth = top_hits[0][0]
    top_hits.sort(key=lambda x: x[0])
    return top_hits, best_depth


def format_pv_resonance_line(hits: Sequence[tuple[int, str, float, str]]) -> str:
    """extract_pv_resonance_highlights の結果を1行テキストへ整形する純粋関数。"""
    if not hits:
        return ""
    items = [f"{ply}手目 {mv_jp} [{lbl} / 共鳴{sc:.2f}]" for ply, mv_jp, sc, lbl in hits]
    return "  PV急所手筋(Floodgate共鳴): " + " / ".join(items)
