"""
coach_gui/game_tree.py
分岐ツリー・KIF再生・変化分岐点特定・盤面シリアライズを担う純粋ドメイン層。
外部I/O・ネットワーク・スレッド状態を持たず、すべて不変オブジェクトと純粋関数で構成する。
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, replace
from typing import Sequence

from coach_core import shogi
import shogi_coach as coach


# ============================================================================
# ドメイン値オブジェクト (不変)
# ============================================================================
@dataclass(frozen=True)
class CandidateArrow:
    """盤面上の推奨手・比較手矢印を表す不変オブジェクト"""

    rank: int
    usi: str
    jp: str
    src: tuple[int, int] | None
    dst: tuple[int, int]
    is_drop: bool
    piece_kind: str
    score_text: str
    score_cp: int | None
    mate_plies: int | None
    pv_jp: tuple[str, ...]
    pv_usi: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "rank": self.rank,
            "usi": self.usi,
            "jp": self.jp,
            "src": list(self.src) if self.src is not None else None,
            "dst": list(self.dst),
            "is_drop": self.is_drop,
            "piece_kind": self.piece_kind,
            "score_text": self.score_text,
            "score_cp": self.score_cp,
            "mate_plies": self.mate_plies,
            "pv_jp": list(self.pv_jp),
            "pv_usi": list(self.pv_usi),
        }


@dataclass(frozen=True)
class EvalSummary:
    """ノードに紐づくUSI解析サマリー（評価値は常に先手視点 ▲+ / △-）"""

    score_sente_cp: int | None
    mate_sente_plies: int | None
    score_text: str
    depth: int
    nps: int
    engine_name: str
    candidates: tuple[CandidateArrow, ...] = ()

    def numeric_sente_score(self) -> int:
        if self.mate_sente_plies is not None:
            return (
                30000 - abs(self.mate_sente_plies)
                if self.mate_sente_plies > 0
                else -(30000 - abs(self.mate_sente_plies))
            )
        return self.score_sente_cp if self.score_sente_cp is not None else 0

    def to_dict(self) -> dict[str, object]:
        return {
            "score_sente_cp": self.score_sente_cp,
            "mate_sente_plies": self.mate_sente_plies,
            "score_text": self.score_text,
            "depth": self.depth,
            "nps": self.nps,
            "engine_name": self.engine_name,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class MoveNode:
    """分岐ツリーの1局面ノード"""

    node_id: str
    parent_id: str | None
    ply: int
    sfen: str
    move_usi: str | None
    move_jp: str | None
    is_mainline: bool
    children_ids: tuple[str, ...] = ()
    kif_played_score: int | None = None
    kif_rec_score: int | None = None
    kif_rec_pv: tuple[str, ...] = ()
    engine_eval: EvalSummary | None = None
    comment: str = ""

    def effective_score_cp(self) -> int | None:
        if self.engine_eval is not None:
            return self.engine_eval.numeric_sente_score()
        return self.kif_played_score

    def to_summary_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "parent_id": self.parent_id,
            "ply": self.ply,
            "move_usi": self.move_usi,
            "move_jp": self.move_jp,
            "is_mainline": self.is_mainline,
            "children_ids": list(self.children_ids),
            "kif_played_score": self.kif_played_score,
            "kif_rec_score": self.kif_rec_score,
            "effective_score_cp": self.effective_score_cp(),
            "engine_eval": self.engine_eval.to_dict() if self.engine_eval is not None else None,
            "comment": self.comment,
        }


@dataclass(frozen=True)
class GameTree:
    """本譜＋変化手順全体を保持する不変ツリー"""

    nodes: dict[str, MoveNode]
    root_id: str
    current_id: str
    mainline_ids: tuple[str, ...]
    next_seq: int
    metadata: dict[str, str]
    kif_entries: tuple[coach.KifMoveEntry, ...] = ()

    def current_node(self) -> MoveNode:
        return self.nodes[self.current_id]


@dataclass(frozen=True)
class BranchDivergence:
    """変化手順と本譜の分岐点情報（What-If自動比較用）"""

    base_node: MoveNode
    ask_moves_usi: tuple[str, ...]
    vs_moves_usi: tuple[str, ...]
    is_from_variation: bool


# ============================================================================
# KIF デコード＆メタデータ抽出
# ============================================================================
def decode_kif_bytes(raw: bytes) -> shogi.Result[str, str]:
    """KIFバイト列を UTF-8 / CP932 / Shift_JIS の順で安全にデコードする純粋関数"""
    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis"):
        try:
            return shogi.Ok(raw.decode(enc))
        except Exception:
            continue
    return shogi.Err("KIFファイルの文字コード判定に失敗しました (UTF-8 / Shift-JIS 対応)")


def decode_kif_base64(b64_text: str) -> shogi.Result[str, str]:
    """Base64エンコードされたKIFデータをデコードする純粋関数"""
    try:
        raw = base64.b64decode(b64_text, validate=True)
    except Exception as exc:
        return shogi.Err(f"KIFデータのBase64デコードに失敗しました: {exc}")
    return decode_kif_bytes(raw)


MAX_KIF_TEXT_CHARS = 1_000_000
MAX_KIF_PLIES = 1000
MAX_SFEN_LEN = 512
MAX_SEQUENCE_MOVES = 200


def _sanitize_meta_text(raw: str, max_len: int = 64) -> str:
    cleaned = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in raw).strip()
    return cleaned[:max_len]


def parse_kif_metadata(kif_text: str) -> dict[str, str]:
    """KIFヘッダ（先手・後手・棋戦・開始日時等）を抽出する純粋関数"""
    keys = ("先手", "後手", "下手", "上手", "棋戦", "開始日時", "終了日時", "場所", "手合割")
    meta: dict[str, str] = {}
    for ln in kif_text.splitlines()[:40]:
        line = ln.strip()
        if not line or line.startswith("手数"):
            break
        m = re.match(r"^([^：:]+)[：:](.*)$", line)
        if m:
            k = m.group(1).strip()
            v = _sanitize_meta_text(m.group(2))
            if k in keys and v:
                meta[k] = v
    return meta


# ============================================================================
# ツリー構築・操作の純粋関数群
# ============================================================================
def create_initial_tree(sfen: str | None = None) -> shogi.Result[GameTree, str]:
    """初期局面または指定SFENから新規 GameTree を生成する純粋関数"""
    if sfen and len(sfen) > MAX_SFEN_LEN:
        return shogi.Err(f"SFEN文字列が上限 ({MAX_SFEN_LEN}文字) を超えています")
    try:
        base_state = shogi.parse_sfen(sfen) if (sfen and sfen.strip()) else shogi.initial_board_state()
    except Exception as exc:
        return shogi.Err(f"SFENの読み込みに失敗しました: {exc}")

    root = MoveNode(
        node_id="root",
        parent_id=None,
        ply=base_state.ply,
        sfen=shogi.to_sfen(base_state),
        move_usi=None,
        move_jp=None,
        is_mainline=True,
    )
    return shogi.Ok(
        GameTree(
            nodes={"root": root},
            root_id="root",
            current_id="root",
            mainline_ids=("root",),
            next_seq=1,
            metadata={},
            kif_entries=(),
        )
    )


def load_kif_into_tree(kif_text: str) -> shogi.Result[GameTree, str]:
    """KIFテキストを解析し、本譜ノード列を持つ GameTree を構築する純粋関数"""
    if not kif_text or not kif_text.strip():
        return shogi.Err("KIFテキストが空です")
    if len(kif_text) > MAX_KIF_TEXT_CHARS:
        return shogi.Err(f"KIFテキストサイズが上限 ({MAX_KIF_TEXT_CHARS // 1000}KB相当) を超えています")

    entries = coach.parse_kif_entries(kif_text)
    if not entries:
        return shogi.Err("KIFから有効な指し手を検出できませんでした")
    if len(entries) > MAX_KIF_PLIES:
        return shogi.Err(f"KIF手数が上限 ({MAX_KIF_PLIES}手) を超えています")

    metadata = parse_kif_metadata(kif_text)
    cur_state = shogi.initial_board_state()
    root = MoveNode(
        node_id="root",
        parent_id=None,
        ply=0,
        sfen=shogi.to_sfen(cur_state),
        move_usi=None,
        move_jp=None,
        is_mainline=True,
    )
    nodes: dict[str, MoveNode] = {"root": root}
    mainline: list[str] = ["root"]
    seq = 1

    for entry in entries:
        res = coach.resolve_any_move(cur_state, entry.move_raw)
        if isinstance(res, shogi.Err):
            return shogi.Err(f"KIF {entry.ply}手目 '{entry.move_raw}' の再生に失敗しました: {res.error}")
        cand = res.value
        move_usi = coach.candidate_to_usi(cand)
        next_state = shogi.apply_candidate_move(cur_state, cand)
        move_jp = coach.format_move_with_direction(cur_state.turn, cand, is_check=shogi.is_in_check(next_state))

        parent_id = mainline[-1]
        node_id = f"n{seq}"
        seq += 1

        parent_node = nodes[parent_id]
        nodes[parent_id] = replace(parent_node, children_ids=parent_node.children_ids + (node_id,))
        nodes[node_id] = MoveNode(
            node_id=node_id,
            parent_id=parent_id,
            ply=next_state.ply,
            sfen=shogi.to_sfen(next_state),
            move_usi=move_usi,
            move_jp=move_jp,
            is_mainline=True,
            kif_played_score=entry.kif_played_score,
            kif_rec_score=entry.kif_rec_score,
            kif_rec_pv=entry.kif_rec_pv,
        )
        mainline.append(node_id)
        cur_state = next_state

    return shogi.Ok(
        GameTree(
            nodes=nodes,
            root_id="root",
            current_id="root",
            mainline_ids=tuple(mainline),
            next_seq=seq,
            metadata=metadata,
            kif_entries=tuple(entries),
        )
    )


def rebuild_board_state_for_node(tree: GameTree, node_id: str) -> shogi.Result[shogi.BoardState, str]:
    """root から指定ノードまでの手順を再生し、last_dest / history を含む完全な BoardState を復元する純粋関数"""
    if node_id not in tree.nodes:
        return shogi.Err(f"指定されたノードが存在しません: {node_id}")

    path_ids: list[str] = []
    cur_id: str | None = node_id
    while cur_id is not None:
        path_ids.append(cur_id)
        cur_id = tree.nodes[cur_id].parent_id
    path_ids.reverse()

    root_node = tree.nodes[path_ids[0]]
    state = shogi.parse_sfen(root_node.sfen)
    for nid in path_ids[1:]:
        node = tree.nodes[nid]
        if not node.move_usi:
            continue
        res = coach.usi_to_candidate(state, node.move_usi)
        if isinstance(res, shogi.Err):
            return shogi.Err(f"ノード {nid} ({node.move_usi}) の盤面復元に失敗: {res.error}")
        state = shogi.apply_candidate_move(state, res.value)
    return shogi.Ok(state)


def play_move_on_tree(
    tree: GameTree,
    move_token: str,
) -> shogi.Result[tuple[GameTree, MoveNode, bool], str]:
    """
    現在ノードから1手指す純粋関数。
    - 既存の子ノードと同じ指し手なら重複作成せずそのノードへ移動する。
    - 本譜の末尾から指した場合は本譜を延長し、途中から別手を指した場合は変化手順ブランチを作成する。
    戻り値: Ok((new_tree, target_node, is_new_branch))
    """
    state_res = rebuild_board_state_for_node(tree, tree.current_id)
    if isinstance(state_res, shogi.Err):
        return state_res
    cur_state = state_res.value

    mv_res = coach.resolve_any_move(cur_state, move_token)
    if isinstance(mv_res, shogi.Err):
        return shogi.Err(f"非合法または解釈できない指し手です '{move_token}': {mv_res.error}")
    cand = mv_res.value
    move_usi = coach.candidate_to_usi(cand)

    cur_node = tree.nodes[tree.current_id]
    for cid in cur_node.children_ids:
        child = tree.nodes[cid]
        if child.move_usi == move_usi:
            return shogi.Ok((replace(tree, current_id=cid), child, False))

    next_state = shogi.apply_candidate_move(cur_state, cand)
    move_jp = coach.format_move_with_direction(cur_state.turn, cand, is_check=shogi.is_in_check(next_state))
    new_id = f"n{tree.next_seq}"
    is_extend_mainline = cur_node.is_mainline and (tree.current_id == tree.mainline_ids[-1])

    new_node = MoveNode(
        node_id=new_id,
        parent_id=tree.current_id,
        ply=next_state.ply,
        sfen=shogi.to_sfen(next_state),
        move_usi=move_usi,
        move_jp=move_jp,
        is_mainline=is_extend_mainline,
    )

    new_nodes = dict(tree.nodes)
    new_nodes[tree.current_id] = replace(cur_node, children_ids=cur_node.children_ids + (new_id,))
    new_nodes[new_id] = new_node
    new_mainline = tree.mainline_ids + (new_id,) if is_extend_mainline else tree.mainline_ids

    new_tree = replace(
        tree,
        nodes=new_nodes,
        current_id=new_id,
        mainline_ids=new_mainline,
        next_seq=tree.next_seq + 1,
    )
    return shogi.Ok((new_tree, new_node, not is_extend_mainline))


def trace_sequence_node_ids(
    tree: GameTree,
    base_node_id: str,
    moves_usi: Sequence[str],
) -> list[str]:
    """
    指定基準ノードから moves_usi に一致する子ノード列を辿り、
    [base_node_id, 1手目node_id, 2手目node_id, ...] を返す純粋関数。
    """
    if base_node_id not in tree.nodes:
        return []
    out = [base_node_id]
    cur_id = base_node_id
    for raw_mv in moves_usi:
        mv = raw_mv.strip()
        if not mv:
            continue
        cur_node = tree.nodes.get(cur_id)
        if cur_node is None:
            break
        matched = next(
            (cid for cid in cur_node.children_ids if tree.nodes.get(cid) and tree.nodes[cid].move_usi == mv),
            None,
        )
        if matched is None:
            break
        out.append(matched)
        cur_id = matched
    return out


def play_sequence_on_tree(
    tree: GameTree,
    moves_usi: Sequence[str],
    base_node_id: str | None = None,
    select_first: bool = True,
    select_base: bool = False,
) -> shogi.Result[tuple[GameTree, str, int], str]:
    """
    指定基準ノード（省略時は現在ノード）から連続手順を分岐ツリーへ一括展開する純粋関数。
    - 途中で非合法手があればそこで停止し、1手も進められなかった場合のみ Err を返す。
    - select_first=True の場合は展開した最初の1手目のノードを選択状態にする（矢印キーで1手ずつ追える）。
    戻り値: Ok((new_tree, first_node_id, applied_count))
    """
    if not moves_usi:
        return shogi.Err("展開する手順が空です")
    if len(moves_usi) > MAX_SEQUENCE_MOVES:
        return shogi.Err(f"展開手順数が上限 ({MAX_SEQUENCE_MOVES}手) を超えています")

    start_id = base_node_id or tree.current_id
    sel_res = select_node(tree, start_id)
    if isinstance(sel_res, shogi.Err):
        return sel_res

    cur_tree = sel_res.value
    first_node_id: str | None = None
    applied = 0

    for raw_mv in moves_usi:
        mv = raw_mv.strip()
        if not mv:
            continue
        step_res = play_move_on_tree(cur_tree, mv)
        if isinstance(step_res, shogi.Err):
            break
        cur_tree, target_node, _ = step_res.value
        if first_node_id is None:
            first_node_id = target_node.node_id
        applied += 1

    if applied == 0 or first_node_id is None:
        return shogi.Err("指定された読み筋を現在局面へ展開できませんでした")

    if select_base:
        cur_tree = replace(cur_tree, current_id=start_id)
    elif select_first:
        cur_tree = replace(cur_tree, current_id=first_node_id)
    return shogi.Ok((cur_tree, first_node_id, applied))


def select_node(tree: GameTree, node_id: str) -> shogi.Result[GameTree, str]:
    """指定ノードへ移動する純粋関数"""
    if node_id not in tree.nodes:
        return shogi.Err(f"指定されたノードが存在しません: {node_id}")
    return shogi.Ok(replace(tree, current_id=node_id))


def navigate_tree(tree: GameTree, action: str) -> shogi.Result[GameTree, str]:
    """prev / next / first / last / mainline のナビゲーションを行う純粋関数"""
    cur = tree.nodes[tree.current_id]
    if action == "prev":
        if cur.parent_id is not None:
            return shogi.Ok(replace(tree, current_id=cur.parent_id))
        return shogi.Ok(tree)
    if action == "next":
        if cur.children_ids:
            # 本譜の子があれば優先、なければ先頭の子へ
            main_child = next((cid for cid in cur.children_ids if tree.nodes[cid].is_mainline), cur.children_ids[0])
            return shogi.Ok(replace(tree, current_id=main_child))
        return shogi.Ok(tree)
    if action == "first":
        return shogi.Ok(replace(tree, current_id=tree.root_id))
    if action == "last":
        return shogi.Ok(replace(tree, current_id=tree.mainline_ids[-1]))
    if action == "mainline":
        # 現在ノードが変化手順なら、最寄りの本譜祖先へ戻る
        nid: str | None = tree.current_id
        while nid is not None:
            if tree.nodes[nid].is_mainline:
                return shogi.Ok(replace(tree, current_id=nid))
            nid = tree.nodes[nid].parent_id
        return shogi.Ok(replace(tree, current_id=tree.root_id))
    return shogi.Err(f"未対応のナビゲーション操作です: {action}")


def jump_mainline_ply(tree: GameTree, ply: int) -> shogi.Result[GameTree, str]:
    """本譜の指定手数へジャンプする純粋関数"""
    if not tree.mainline_ids:
        return shogi.Err("本譜が空です")
    root_ply = tree.nodes[tree.root_id].ply
    idx = max(0, min(len(tree.mainline_ids) - 1, ply - root_ply))
    return shogi.Ok(replace(tree, current_id=tree.mainline_ids[idx]))


def delete_branch(tree: GameTree, node_id: str) -> shogi.Result[GameTree, str]:
    """変化手順ブランチ（指定ノードとその全子孫）を削除する純粋関数。本譜とrootは保護する。"""
    if node_id not in tree.nodes:
        return shogi.Err(f"指定されたノードが存在しません: {node_id}")
    target = tree.nodes[node_id]
    if target.node_id == tree.root_id or target.is_mainline:
        return shogi.Err("本譜ノードおよび初期局面は削除できません")

    # 削除対象サブツリーを収集
    to_remove: set[str] = set()
    stack = [node_id]
    while stack:
        nid = stack.pop()
        if nid in to_remove:
            continue
        to_remove.add(nid)
        stack.extend(tree.nodes[nid].children_ids)

    new_nodes = {k: v for k, v in tree.nodes.items() if k not in to_remove}
    parent_id = target.parent_id
    if parent_id is not None and parent_id in new_nodes:
        p = new_nodes[parent_id]
        new_nodes[parent_id] = replace(p, children_ids=tuple(c for c in p.children_ids if c != node_id))

    new_current = parent_id if (tree.current_id in to_remove and parent_id is not None) else tree.current_id
    return shogi.Ok(replace(tree, nodes=new_nodes, current_id=new_current))


def attach_node_eval(tree: GameTree, node_id: str, summary: EvalSummary) -> GameTree:
    """指定ノードにUSI評価サマリーを紐づけた新しい GameTree を返す純粋関数"""
    if node_id not in tree.nodes:
        return tree
    new_nodes = dict(tree.nodes)
    new_nodes[node_id] = replace(new_nodes[node_id], engine_eval=summary)
    return replace(tree, nodes=new_nodes)


def find_branch_divergence(tree: GameTree, node_id: str | None = None) -> shogi.Result[BranchDivergence, str]:
    """
    指定ノード（既定は現在ノード）から本譜との分岐点（LCA）を特定する純粋関数。
    - 変化手順上にいる場合: 分岐点ノード、分岐点からの変化手順(ask)、分岐点からの本譜手順(vs: 最大3手) を返す。
    - 本譜上にいる場合: 1手前のノードを基準に、直前の1手を ask、最善手比較(vs=空) として返す。
    """
    target_id = node_id or tree.current_id
    if target_id not in tree.nodes:
        return shogi.Err(f"ノードが存在しません: {target_id}")

    cur = tree.nodes[target_id]
    if not cur.is_mainline:
        ask_rev: list[str] = []
        nid: str | None = target_id
        while nid is not None and not tree.nodes[nid].is_mainline:
            n = tree.nodes[nid]
            if n.move_usi:
                ask_rev.append(n.move_usi)
            nid = n.parent_id
        base_id = nid or tree.root_id
        base_node = tree.nodes[base_id]
        ask_moves = tuple(reversed(ask_rev))

        # 分岐点からの本譜手順（最大3手）を抽出
        vs_list: list[str] = []
        walk_id = base_id
        for _ in range(3):
            w_node = tree.nodes[walk_id]
            next_main = next((cid for cid in w_node.children_ids if tree.nodes[cid].is_mainline), None)
            if next_main is None:
                break
            m_usi = tree.nodes[next_main].move_usi
            if m_usi:
                vs_list.append(m_usi)
            walk_id = next_main

        return shogi.Ok(
            BranchDivergence(
                base_node=base_node,
                ask_moves_usi=ask_moves,
                vs_moves_usi=tuple(vs_list),
                is_from_variation=True,
            )
        )

    # 本譜上: 親ノードから現在手への1手を ask とし、vs は空（エンジン最善手と比較）
    if cur.parent_id is None or not cur.move_usi:
        return shogi.Err("初期局面では変化手順の比較ができません。駒を動かすか、手を進めてください。")

    return shogi.Ok(
        BranchDivergence(
            base_node=tree.nodes[cur.parent_id],
            ask_moves_usi=(cur.move_usi,),
            vs_moves_usi=(),
            is_from_variation=False,
        )
    )


# ============================================================================
# フロントエンド向けシリアライズ純粋関数群
# ============================================================================
def serialize_board_state(state: shogi.BoardState) -> dict[str, object]:
    """BoardState と全合法手をフロントエンド向けJSON辞書へ変換する純粋関数"""
    board_map: dict[str, dict[str, str]] = {}
    for (col, row), piece in state.board.items():
        board_map[f"{col}{row}"] = {
            "owner": piece.owner,
            "kind": piece.kind,
            "kanji": shogi.PIECE_KANJI[piece.kind],
            "promoted": piece.kind in ("TO", "NY", "NK", "NG", "UM", "RY"),
        }

    legals = shogi.generate_legal_candidates(state)
    legal_list: list[dict[str, object]] = []
    for cand in legals:
        legal_list.append(
            {
                "usi": coach.candidate_to_usi(cand),
                "jp": coach.format_move_with_direction(state.turn, cand),
                "token": cand.token,
                "src": list(cand.src) if cand.src is not None else None,
                "dst": list(cand.dst),
                "piece_kind": cand.piece_kind,
                "is_promote": cand.is_promote,
                "is_drop": cand.is_drop,
                "is_capture": cand.is_capture,
            }
        )

    hands_out: dict[str, list[dict[str, object]]] = {shogi.SENTE: [], shogi.GOTE: []}
    for side in (shogi.SENTE, shogi.GOTE):
        side_hand = state.hands.get(side, {})
        for kind in shogi.HAND_PIECE_ORDER:
            cnt = side_hand.get(kind, 0)
            if cnt > 0:
                hands_out[side].append(
                    {
                        "kind": kind,
                        "kanji": shogi.PIECE_KANJI[kind],
                        "count": cnt,
                    }
                )

    return {
        "sfen": shogi.to_sfen(state),
        "turn": state.turn,
        "turn_jp": "先手(▲)" if state.turn == shogi.SENTE else "後手(△)",
        "ply": state.ply,
        "last_dest": list(state.last_dest) if state.last_dest is not None else None,
        "in_check": shogi.is_in_check(state),
        "board": board_map,
        "hands": hands_out,
        "legals": legal_list,
    }


def build_eval_series(tree: GameTree) -> list[dict[str, object]]:
    """本譜の評価値推移グラフ用データ配列を生成する純粋関数"""
    series: list[dict[str, object]] = []
    prev_score: int | None = None
    for nid in tree.mainline_ids:
        node = tree.nodes[nid]
        score = node.effective_score_cp()
        swing = abs(score - prev_score) if (score is not None and prev_score is not None) else 0
        wr_delta = (
            abs(coach.score_to_winrate(score) - coach.score_to_winrate(prev_score))
            if (score is not None and prev_score is not None)
            else 0.0
        )
        series.append(
            {
                "node_id": nid,
                "ply": node.ply,
                "move_jp": node.move_jp or "開始局面",
                "score_cp": score,
                "swing": swing,
                "winrate_delta": round(wr_delta * 100.0, 1),
                "is_blunder": wr_delta >= 0.15,
            }
        )
        if score is not None:
            prev_score = score
    return series


def serialize_tree_state(tree: GameTree) -> shogi.Result[dict[str, object], str]:
    """現在局面・分岐ツリー・評価推移を統合したAPIレスポンス用辞書を生成する純粋関数"""
    st_res = rebuild_board_state_for_node(tree, tree.current_id)
    if isinstance(st_res, shogi.Err):
        return st_res
    cur_state = st_res.value
    cur_node = tree.nodes[tree.current_id]

    div_res = find_branch_divergence(tree, tree.current_id)
    divergence_info: dict[str, object] | None = None
    if isinstance(div_res, shogi.Ok):
        d = div_res.value
        divergence_info = {
            "base_node_id": d.base_node.node_id,
            "base_ply": d.base_node.ply,
            "ask_moves_usi": list(d.ask_moves_usi),
            "vs_moves_usi": list(d.vs_moves_usi),
            "is_from_variation": d.is_from_variation,
        }

    return shogi.Ok(
        {
            "board_state": serialize_board_state(cur_state),
            "current_id": tree.current_id,
            "root_id": tree.root_id,
            "mainline_ids": list(tree.mainline_ids),
            "mainline_max_ply": tree.nodes[tree.mainline_ids[-1]].ply,
            "is_on_mainline": cur_node.is_mainline,
            "metadata": dict(tree.metadata),
            "nodes": {nid: n.to_summary_dict() for nid, n in tree.nodes.items()},
            "eval_series": build_eval_series(tree),
            "divergence": divergence_info,
        }
    )


def build_position_fallback_report(state: shogi.BoardState, include_protocol: bool = False) -> str:
    """USIエンジン未接続時でもAIへ渡せる1Dトポロジー単体レポートを生成する純粋関数"""
    turn_jp = "先手(▲)" if state.turn == shogi.SENTE else "後手(△)"
    snap = coach.compute_topology_snapshot(state, state.turn)
    lines = [
        f"=== {coach.REPORT_TITLE_PREFIX}: 局面1D構造スナップショット ({state.ply}手目・次:{turn_jp}) ===",
        coach.REPORT_LEGEND_LINE,
        f"SFEN: {shogi.to_sfen(state)}",
        coach.format_king_escape_absolute(state),
        "",
        "@Position_Rays (現在局面の射線: 絶対主語・軸表記)",
    ]
    if snap.rays:
        lines.extend(f"  - {r}" for r in sorted(snap.rays))
    else:
        lines.append("  - (なし)")
    if snap.major_mobility:
        mob_s = " / ".join(f"{k}:{v}" for k, v in sorted(snap.major_mobility.items()))
        lines += ["", f"大駒可動域: {mob_s}"]
    lines += [
        "",
        "@Board_ASCII (現在局面)",
        shogi.format_board_ascii(state),
    ]
    if include_protocol:
        lines += ["", coach.format_protocol_block("\n".join(lines))]
    return "\n".join(lines)


def build_mainline_window_context(
    tree: GameTree,
    current_id: str,
    back: int = 6,
    forward: int = 14,
) -> str:
    """現在局面の前後にある本譜手順をコンパクトな文脈テキストへ整形する純粋関数"""
    total_plies = len(tree.mainline_ids) - 1
    if total_plies <= 0:
        return ""
    cur_node = tree.nodes.get(current_id)
    cur_ply = cur_node.ply if cur_node is not None else 0
    cur_ply = max(0, min(total_plies, cur_ply))

    lo = max(1, cur_ply - max(0, back))
    hi = min(total_plies, cur_ply + max(0, forward))

    def _fmt_ply(p: int) -> str:
        node = tree.nodes[tree.mainline_ids[p]]
        return f"{p}:{node.move_jp or node.move_usi or '?'}"

    before_items = [_fmt_ply(p) for p in range(lo, cur_ply + 1)]
    after_items = [_fmt_ply(p) for p in range(cur_ply + 1, hi + 1)]
    lines = [f"@Mainline_Context (本譜の前後手順 / 全{total_plies}手 / 現在: {cur_ply}手目)"]
    if before_items:
        lines.append("  直前本譜: " + " ➔ ".join(before_items))
    if after_items:
        lines.append("  後続本譜: " + " ➔ ".join(after_items))
    return "\n".join(lines)
