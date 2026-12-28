"""
coach_core/moves.py
USI変換・KIFパース・曖昧日本語指し手解決・移動方向タグ・手順連続適用・持駒収支（純粋層）。
"""

from __future__ import annotations

import re
from typing import Sequence

from coach_core import shogi
from coach_core.models import (
    INT_TO_USI_ROW,
    KANJI_NUM_MAP,
    KIF_PIECE_TO_KIND,
    KIND_TO_USI_DROP,
    KifMoveEntry,
    USI_DROP_TO_KIND,
    USI_ROW_TO_INT,
    ZEN_TO_HAN,
)


_TRAILING_MOVE_TAGS_RE = re.compile(r"(?:\[[上下左右引寄・王手]+\])+$")
_USI_RANK_TO_HALF: dict[str, str] = {chr(ord("a") + i): str(i + 1) for i in range(9)}


def _normalize_fuzzy_query(raw_input: str) -> str:
    """
    人間の入力やLLMの出力から不要な装飾 (`MOVE:`, `[0.42]`, 空白等) を除去し、
    半角数字座標を全角数字＋漢数字へ正規化する純粋関数。
    西洋・チェス風移動表記も標準的な将棋表記へ自動正規化する。
    """
    cleaned = raw_input.strip()
    cleaned = re.sub(r"^(?:MOVE\s*:\s*|@Select\s+move\s*=\s*)", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip("\"'`")
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"\s+", "", cleaned)
    cleaned = cleaned.replace("☗", "▲").replace("☖", "△")
    cleaned = cleaned.replace("王", "玉").replace("龍", "竜")
    cleaned = cleaned.replace("✕", "x").replace("×", "x")

    m_src_dst = re.match(
        r"^([▲△]?)([1-9１-９]{2})([歩香桂銀金角飛玉と杏圭全馬竜])(?:[-–→x]|\b)([1-9１-９]{2})(?:[歩香桂銀金角飛玉と杏圭全馬竜])?(\+)?$",
        cleaned,
    )
    if m_src_dst:
        prefix, src_raw, piece, dst_raw, prom = m_src_dst.groups()
        s_c = shogi.HANKAKU_FROM_ZENKAKU.get(src_raw[0], src_raw[0])
        s_r = shogi.HANKAKU_FROM_ZENKAKU.get(src_raw[1], src_raw[1])
        d_c = shogi.HANKAKU_FROM_ZENKAKU.get(dst_raw[0], dst_raw[0])
        d_r = shogi.HANKAKU_FROM_ZENKAKU.get(dst_raw[1], dst_raw[1])
        prom_str = "成" if prom == "+" else ""
        c_zen = shogi.ZENKAKU_DIGITS.get(d_c, d_c)
        r_kan = shogi.KANJI_RANKS.get(d_r, d_r)
        return f"{prefix}{c_zen}{r_kan}{piece}{prom_str}({s_c}{s_r})"

    m_p_src_dst = re.match(
        r"^([▲△]?)([歩香桂銀金角飛玉と杏圭全馬竜])([1-9１-９]{2})(?:[-–→x]|\b)([1-9１-９]{2})(\+)?$",
        cleaned,
    )
    if m_p_src_dst:
        prefix, piece, src_raw, dst_raw, prom = m_p_src_dst.groups()
        s_c = shogi.HANKAKU_FROM_ZENKAKU.get(src_raw[0], src_raw[0])
        s_r = shogi.HANKAKU_FROM_ZENKAKU.get(src_raw[1], src_raw[1])
        d_c = shogi.HANKAKU_FROM_ZENKAKU.get(dst_raw[0], dst_raw[0])
        d_r = shogi.HANKAKU_FROM_ZENKAKU.get(dst_raw[1], dst_raw[1])
        prom_str = "成" if prom == "+" else ""
        c_zen = shogi.ZENKAKU_DIGITS.get(d_c, d_c)
        r_kan = shogi.KANJI_RANKS.get(d_r, d_r)
        return f"{prefix}{c_zen}{r_kan}{piece}{prom_str}({s_c}{s_r})"

    def _repl_coord(m: re.Match[str]) -> str:
        prefix = m.group(1) or ""
        c_raw, r_raw = m.group(2), m.group(3)
        c_half = shogi.HANKAKU_FROM_ZENKAKU.get(c_raw, c_raw)
        r_half = _USI_RANK_TO_HALF.get(r_raw, shogi.HANKAKU_FROM_ZENKAKU.get(r_raw, r_raw))
        return f"{prefix}{shogi.ZENKAKU_DIGITS.get(c_half, c_half)}{shogi.KANJI_RANKS.get(r_half, r_half)}"

    return re.sub(
        r"^([▲△]?)([1-9１-９])([1-9１-９a-i一二三四五六七八九])",
        _repl_coord,
        cleaned,
    )


def _strip_src_parens(token: str) -> str:
    """'▲７六歩(77)' -> '▲７六歩'"""
    return re.sub(r"\([1-9]{2}\)$", "", token)


def _is_promotion_token(token: str) -> bool:
    """トークンが「成る手」（例: ▲２二角成(88)）かどうかを判定する。"""
    return _strip_src_parens(token).endswith("成")


def resolve_fuzzy_move(
    user_text: str,
    legal_moves: Sequence[str],
) -> shogi.Result[str, str]:
    """
    人間の省略入力 (`▲７六歩`, `76歩`, `同銀`, `２二角成`, `２二角(88)`) や
    スコア付き文字列を合法手リストと照合し、一意の標準トークンへ解決する純粋関数。
    """
    if not legal_moves:
        return shogi.Err("現在の局面には合法手がありません（詰み・終局）")

    query = _normalize_fuzzy_query(user_text)
    if not query:
        return shogi.Err("指し手が空です")

    if query in legal_moves:
        return shogi.Ok(query)

    turn_mark = legal_moves[0][0] if legal_moves[0].startswith(("▲", "△")) else ""
    has_unpromote_word = "不成" in query
    query_core = query.replace("不成", "")
    wants_promote = (not has_unpromote_word) and query_core.endswith("成") or ("成(" in query_core)

    q_with_mark = query_core if query_core.startswith(("▲", "△")) else f"{turn_mark}{query_core}"

    if q_with_mark in legal_moves:
        return shogi.Ok(q_with_mark)

    def _filter_by_promotion_intent(cands: list[str]) -> list[str]:
        if len(cands) <= 1:
            return cands
        filtered = [c for c in cands if _is_promotion_token(c) == wants_promote]
        return filtered if filtered else cands

    no_src_matches = [m for m in legal_moves if _strip_src_parens(m) == q_with_mark]
    if not no_src_matches and "(" in q_with_mark:
        no_src_matches = [
            m for m in legal_moves
            if m.replace("同", "") == q_with_mark.replace("同", "")
        ]
    if not no_src_matches and "(" not in q_with_mark:
        no_src_matches = [
            m for m in legal_moves
            if _strip_src_parens(m).replace("同", "") == q_with_mark.replace("同", "")
        ]
    no_src_matches = _filter_by_promotion_intent(no_src_matches)
    if len(no_src_matches) == 1:
        return shogi.Ok(no_src_matches[0])
    if len(no_src_matches) > 1:
        return shogi.Err(
            f"複数の駒が移動可能です。移動元を指定してください: {', '.join(no_src_matches)}"
        )

    if not q_with_mark.endswith("打"):
        drop_candidate = f"{q_with_mark}打"
        if drop_candidate in legal_moves:
            return shogi.Ok(drop_candidate)

    q_no_mark = q_with_mark.lstrip("▲△")
    if q_no_mark.startswith("同"):
        after_same = q_no_mark[1:]
        if "(" in after_same:
            same_matches = [m for m in legal_moves if f"同{after_same}" in m]
        else:
            same_matches = [
                m for m in legal_moves
                if _strip_src_parens(m).endswith(f"同{after_same}")
            ]
        same_matches = _filter_by_promotion_intent(same_matches)
        if len(same_matches) == 1:
            return shogi.Ok(same_matches[0])
        if len(same_matches) > 1:
            return shogi.Err(
                f"複数の「同{after_same}」があります。移動元を指定してください: {', '.join(same_matches)}"
            )

    return shogi.Err(
        f"指定された手 '{user_text}' は現在の局面で指せません（反則または該当なし）。"
    )


def normalize_usi_score_to_sente(
    turn: str,
    score_type: str,
    raw_val: str,
) -> tuple[int | None, int | None]:
    """USI の手番視点スコア (cp / mate) を先手視点 (▲+ / △-) に正規化する純粋関数"""
    sign = 1 if turn == shogi.SENTE else -1
    if score_type == "cp":
        try:
            return int(raw_val) * sign, None
        except ValueError:
            return None, None
    if score_type == "mate":
        if raw_val == "+":
            return None, 1 * sign
        if raw_val == "-":
            return None, -1 * sign
        try:
            val = int(raw_val)
            return None, val * sign
        except ValueError:
            return None, None
    return None, None


def candidate_to_usi(cand: shogi.CandidateMove) -> str:
    """shogi.CandidateMove を USI 記法文字列へ変換する純粋関数"""
    dc, dr = cand.dst
    dst_s = f"{dc}{INT_TO_USI_ROW[dr]}"
    if cand.is_drop:
        return f"{KIND_TO_USI_DROP[cand.piece_kind]}*{dst_s}"
    assert cand.src is not None
    sc, sr = cand.src
    prom = "+" if cand.is_promote else ""
    return f"{sc}{INT_TO_USI_ROW[sr]}{dst_s}{prom}"


def usi_to_candidate(
    state: shogi.BoardState,
    usi_str: str,
    legals: Sequence[shogi.CandidateMove] | None = None,
) -> shogi.Result[shogi.CandidateMove, str]:
    """USI 記法文字列を現在局面の合法 CandidateMove へ解決する純粋関数"""
    tok = usi_str.strip()
    cands = list(legals) if legals is not None else shogi.generate_legal_candidates(state)

    m_drop = re.match(r"^([PLNSGBR])\*([1-9])([a-i])$", tok)
    if m_drop:
        pk = USI_DROP_TO_KIND[m_drop.group(1)]
        dst = (int(m_drop.group(2)), USI_ROW_TO_INT[m_drop.group(3)])
        for c in cands:
            if c.is_drop and c.piece_kind == pk and c.dst == dst:
                return shogi.Ok(c)
        return shogi.Err(f"非合法なUSI駒打ち: {tok}")

    m_mv = re.match(r"^([1-9])([a-i])([1-9])([a-i])(\+)?$", tok)
    if m_mv:
        src = (int(m_mv.group(1)), USI_ROW_TO_INT[m_mv.group(2)])
        dst = (int(m_mv.group(3)), USI_ROW_TO_INT[m_mv.group(4)])
        is_prom = bool(m_mv.group(5))
        for c in cands:
            if not c.is_drop and c.src == src and c.dst == dst and c.is_promote == is_prom:
                return shogi.Ok(c)
        return shogi.Err(f"非合法なUSI移動手: {tok}")

    return shogi.Err(f"不正なUSI記法: {tok}")


def _parse_kif_score_token(s: str | None) -> int | None:
    if not s:
        return None
    s = s.strip()
    if "詰" in s:
        return -30000 if s.startswith("-") else 30000
    try:
        return int(s)
    except ValueError:
        return None


def parse_kif_entries(kif_text: str) -> list[KifMoveEntry]:
    """KIF テキストから手順およびぴよ将棋評価コメント（存在時）を抽出する純粋関数"""
    raw_entries: list[dict[str, object]] = []
    cur: dict[str, object] | None = None
    for ln in kif_text.splitlines():
        m_mv = re.match(r"^\s*(\d+)\s+(同[\s　]+\S+|\S+)", ln)
        if m_mv:
            mv = re.sub(r"[\s　]+", "", m_mv.group(2))
            if mv in ("投了", "中断", "千日手", "持将棋", "詰み", "切れ負け", "反則勝ち", "反則負け"):
                break
            cur = {
                "ply": int(m_mv.group(1)),
                "move_raw": mv,
                "kif_played_score": None,
                "kif_rec_score": None,
                "kif_rec_pv": (),
            }
            raw_entries.append(cur)
            continue
        if cur is not None:
            m_p = re.match(r"^\*#指し手\[([^\]]+)\]", ln)
            if m_p:
                cur["kif_played_score"] = _parse_kif_score_token(m_p.group(1))
            m_r = re.match(r"^\*#推奨手\[([^\]]+)\](.*)$", ln)
            if m_r:
                cur["kif_rec_score"] = _parse_kif_score_token(m_r.group(1))
                pv_toks = tuple(t for t in m_r.group(2).strip().split() if t.startswith(("▲", "△")))
                cur["kif_rec_pv"] = pv_toks

    return [
        KifMoveEntry(
            ply=int(e["ply"]),
            move_raw=str(e["move_raw"]),
            kif_played_score=e["kif_played_score"],  # type: ignore[arg-type]
            kif_rec_score=e["kif_rec_score"],        # type: ignore[arg-type]
            kif_rec_pv=e["kif_rec_pv"],              # type: ignore[arg-type]
        )
        for e in raw_entries
    ]


def resolve_any_move(
    state: shogi.BoardState,
    token: str,
    legals: Sequence[shogi.CandidateMove] | None = None,
) -> shogi.Result[shogi.CandidateMove, str]:
    """USI / KIF座標形式 / 日本語Fuzzy記法 のいずれかを合法 CandidateMove へ解決する純粋関数"""
    tok = _TRAILING_MOVE_TAGS_RE.sub("", token.strip()).strip()
    cands = list(legals) if legals is not None else shogi.generate_legal_candidates(state)

    if re.match(r"^(?:[PLNSGBR]\*[1-9][a-i]|[1-9][a-i][1-9][a-i]\+?)$", tok):
        return usi_to_candidate(state, tok, cands)

    tok_h = re.sub(r"^[▲△]", "", tok).translate(ZEN_TO_HAN)
    m_kif = re.match(
        r"^(?:([1-9])([一二三四五六七八九])|同)(成香|成桂|成銀|[歩香桂銀金角飛玉王と杏圭全馬竜龍])(不成|成|打)?(?:\((\d)(\d)\))?$",
        tok_h,
    )
    if m_kif:
        if m_kif.group(1):
            dst = (int(m_kif.group(1)), KANJI_NUM_MAP[m_kif.group(2)])
        elif state.last_dest is not None:
            dst = state.last_dest
        else:
            dst = None
        if dst is not None:
            pk = KIF_PIECE_TO_KIND[m_kif.group(3)]
            is_prom = m_kif.group(4) == "成"
            is_drop = m_kif.group(4) == "打"
            src = (int(m_kif.group(5)), int(m_kif.group(6))) if m_kif.group(5) else None
            matched = [
                c for c in cands
                if c.dst == dst and c.piece_kind == pk and c.is_promote == is_prom and c.is_drop == is_drop
                and (src is None or c.src == src)
            ]
            if len(matched) == 1:
                return shogi.Ok(matched[0])

    res = resolve_fuzzy_move(tok, [c.token for c in cands])
    if isinstance(res, shogi.Err):
        return res
    cand = next(c for c in cands if c.token == res.value)
    return shogi.Ok(cand)


def describe_move_direction(turn: str, cand: shogi.CandidateMove) -> str:
    """指し手の移動方向を指し手本人視点（上/引/寄・左/右）で返す純粋関数（打駒は空文字）"""
    if cand.is_drop or cand.src is None:
        return ""
    dc = cand.dst[0] - cand.src[0]
    dr = cand.dst[1] - cand.src[1]
    sign = 1 if turn == shogi.SENTE else -1
    forward = -dr * sign
    left = dc * sign

    h_dir = "左" if left > 0 else ("右" if left < 0 else "")
    v_dir = "上" if forward > 0 else ("引" if forward < 0 else "寄")
    return f"{h_dir}{v_dir}"


def format_move_with_direction(turn: str, cand: shogi.CandidateMove, is_check: bool = False) -> str:
    """指し手トークンに指し手本人視点の移動方向タグ [左上] 等および王手時の [王手] を付与する純粋関数"""
    direction = describe_move_direction(turn, cand)
    base = f"{cand.token}[{direction}]" if direction else cand.token
    return f"{base}[王手]" if is_check else base


def apply_move_sequence(
    base_state: shogi.BoardState,
    move_tokens: Sequence[str],
    include_direction: bool = True,
    include_check: bool = True,
) -> shogi.Result[tuple[shogi.BoardState, list[str], list[str]], str]:
    """手順リストを連続適用し、(最終盤面, 日本語トークン列, USI列) を返す純粋関数"""
    cur = base_state
    jp_list: list[str] = []
    usi_list: list[str] = []
    for raw_tok in move_tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        res = resolve_any_move(cur, tok)
        if isinstance(res, shogi.Err):
            return shogi.Err(f"手順 '{tok}' の解決に失敗: {res.error}")
        cand = res.value
        next_state = shogi.apply_candidate_move(cur, cand)
        is_chk = include_check and shogi.is_in_check(next_state)
        if include_direction:
            jp_list.append(format_move_with_direction(cur.turn, cand, is_check=is_chk))
        else:
            jp_list.append(f"{cand.token}[王手]" if is_chk else cand.token)
        usi_list.append(candidate_to_usi(cand))
        cur = next_state
    return shogi.Ok((cur, jp_list, usi_list))


def summarize_hand_events(
    base_state: shogi.BoardState,
    move_tokens: Sequence[str],
) -> list[str]:
    """手順中の捕獲(+駒)および駒打ち(-駒)の途中収支イベント列を抽出する純粋関数"""
    cur = base_state
    events: list[str] = []
    for raw_tok in move_tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        res = resolve_any_move(cur, tok)
        if isinstance(res, shogi.Err):
            break
        cand = res.value
        next_cur = shogi.apply_candidate_move(cur, cand)
        mv_disp = format_move_with_direction(cur.turn, cand, is_check=shogi.is_in_check(next_cur))
        if cand.is_drop:
            events.append(f"{mv_disp}(-{shogi.PIECE_KANJI[cand.piece_kind]})")
        elif cand.dst in cur.board:
            cap_p = cur.board[cand.dst]
            base_kind = shogi.UNPROMOTE_MAP.get(cap_p.kind, cap_p.kind)
            events.append(f"{mv_disp}(+{shogi.PIECE_KANJI[base_kind]})")
        cur = next_cur
    return events
