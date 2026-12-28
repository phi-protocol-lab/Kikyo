"""
coach_gui/agent_loop.py
API直結チャットにおいて、LLM自身が裏のローカルUSIエンジン（読み取り専用・最大3回）へ
反事実変化（What-If / Analyze）を問い合わせて検証する自律検証ループモジュール。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from typing import Callable, Sequence

from coach_core import shogi
import shogi_coach as coach
from coach_core import prompts
from coach_gui.engine_service import EngineService
from coach_gui.llm_client import ChatMessage, ChatRequest, LlmChatProvider, invoke_llm_with_meta


MAX_AGENT_STEPS_LIMIT = 3
MAX_QUERY_MOVES = 10
MIN_QUERY_MOVETIME_MS = 100
MAX_QUERY_MOVETIME_MS = 1000

_QUERY_BLOCK_RE = re.compile(r"\[ENGINE_QUERY\s*:\s*([^\r\n]+)\]")
_KV_RE = re.compile(r"""([a-zA-Z_]+)\s*=\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)'|(\d+))""")
_DIR_TAG_RE = re.compile(r"(?:\[[上下左右引寄・王手]+\])+$")


@dataclass(frozen=True)
class EngineQuerySpec:
    """LLMが発行した1件のUSI検証リクエスト"""

    mode: str  # "what_if" | "analyze"
    ask_moves: tuple[str, ...]
    vs_moves: tuple[str, ...] = ()
    why: str = ""
    ply: int | None = None


@dataclass(frozen=True)
class AgentStepLog:
    """UI表示用の1ステップ検証ログ"""

    step: int
    mode: str
    ask_moves: tuple[str, ...]
    ask_moves_usi: tuple[str, ...]
    vs_moves: tuple[str, ...]
    why: str
    ok: bool
    summary: str
    base_ply: int | None = None
    base_node_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "step": self.step,
            "mode": self.mode,
            "ask_moves": list(self.ask_moves),
            "ask_moves_usi": list(self.ask_moves_usi),
            "vs_moves": list(self.vs_moves),
            "why": self.why,
            "ok": self.ok,
            "summary": self.summary,
            "base_ply": self.base_ply,
            "base_node_id": self.base_node_id,
        }


# ============================================================================
# 純粋関数群: 合言葉パース / プロンプト拡張 / 要約抽出
# ============================================================================
def _split_move_tokens(raw: str) -> tuple[str, ...]:
    out: list[str] = []
    for t in re.split(r"[\s　➔→,]+", raw.strip()):
        cleaned = _DIR_TAG_RE.sub("", t.strip()).strip()
        if cleaned:
            out.append(cleaned)
    return tuple(out[:MAX_QUERY_MOVES])


def parse_engine_query(reply_text: str) -> EngineQuerySpec | None:
    """
    LLM返答テキストから [ENGINE_QUERY: ...] を厳密抽出する純粋関数。
    対応形式:
      [ENGINE_QUERY: what_if | ask="▲45歩 △45同歩" | vs="▲67歩打" | why="同歩と取られた場合の反撃確認"]
      [ENGINE_QUERY: analyze | moves="▲45歩 △31玉" | why="2手進んだ先の候補手確認"]
    不正・空手順・合言葉なしの場合は None を返す。
    """
    if not reply_text:
        return None
    m = _QUERY_BLOCK_RE.search(reply_text)
    if not m:
        return None
    inner = m.group(1).strip()
    if "\n" in inner or "\r" in inner:
        return None

    parts = [p.strip() for p in inner.split("|")]
    mode = parts[0].strip().lower() if parts else ""
    if mode not in ("what_if", "analyze"):
        return None

    kv: dict[str, str] = {}
    for k, v_dq, v_sq, v_num in _KV_RE.findall(inner):
        val = v_dq if v_dq != "" else (v_sq if v_sq != "" else v_num)
        kv[k.strip().lower()] = val.strip()

    raw_ask = kv.get("ask") or kv.get("moves") or ""
    ask_moves = _split_move_tokens(raw_ask)
    if mode == "what_if" and not ask_moves:
        return None

    vs_moves = _split_move_tokens(kv.get("vs", "")) if mode == "what_if" else ()
    why = kv.get("why", "").strip()[:120]
    ply_val: int | None = None
    raw_ply = kv.get("ply", "").strip()
    if raw_ply.isdigit():
        parsed_ply = int(raw_ply)
        if 1 <= parsed_ply <= 999:
            ply_val = parsed_ply
    return EngineQuerySpec(mode=mode, ask_moves=ask_moves, vs_moves=vs_moves, why=why, ply=ply_val)


def build_agent_system_extension(max_steps: int = MAX_AGENT_STEPS_LIMIT) -> str:
    """自律検証モードON時にシステムプロンプト末尾へ結合するツール使用プロトコル"""
    return prompts.build_agent_system_extension(max_steps=max_steps)


def extract_report_headline(report: str) -> str:
    """検証レポートからUI折りたたみ見出し用の1行要約を抽出する純粋関数"""
    for raw in report.splitlines():
        ln = raw.strip()
        if ln.startswith("判定:") or ln.startswith("### 候補#1:"):
            return ln[:140]
    for raw in report.splitlines():
        ln = raw.strip()
        if ln:
            return ln[:140]
    return "検証完了"


def strip_engine_query_tags(text: str) -> str:
    """最終回答に万一 [ENGINE_QUERY: ...] が残っていた場合に除去する純粋関数"""
    cleaned = _QUERY_BLOCK_RE.sub("", text).strip()
    return cleaned or text.strip()


# ============================================================================
# 自律検証オーケストレータ（読み取り専用・安全ガード付き）
# ============================================================================
def run_autonomous_chat_loop(
    base_state: shogi.BoardState,
    base_request: ChatRequest,
    llm_client: LlmChatProvider,
    engine_service: EngineService,
    max_steps: int = MAX_AGENT_STEPS_LIMIT,
    query_movetime_ms: int = 400,
    ply_state_resolver: Callable[[int], tuple[shogi.BoardState, str] | None] | None = None,
    default_base_node_id: str | None = None,
    total_timeout_sec: int = 120,
) -> shogi.Result[dict[str, object], str]:
    """
    LLM とローカル USI エンジンを最大 max_steps 回まで自動往復させ、
    反事実検証ログ (agent_steps)・実応答モデル名 (model)・最終解説 (reply) を返す。
    """
    steps_limit = max(1, min(MAX_AGENT_STEPS_LIMIT, int(max_steps)))
    mt = max(MIN_QUERY_MOVETIME_MS, min(MAX_QUERY_MOVETIME_MS, int(query_movetime_ms)))

    # USIエンジンが未設定・未接続の場合は自律ツール指示を付けずに通常チャットへフォールバック
    eng_status = engine_service.status()
    if not eng_status.get("connected") and not eng_status.get("engine_path"):
        res = invoke_llm_with_meta(llm_client, base_request)
        if isinstance(res, shogi.Err):
            return res
        return shogi.Ok({"reply": res.value.text, "model": res.value.model, "agent_steps": []})

    agent_ext = build_agent_system_extension(steps_limit)
    extra_sys = (
        f"{base_request.extra_system_instruction}\n\n{agent_ext}".strip()
        if base_request.extra_system_instruction
        else agent_ext
    )

    conv: list[ChatMessage] = list(base_request.messages)
    step_logs: list[AgentStepLog] = []
    seen_ctx_lines: set[str] = set(
        ln for ln in prompts.build_contextual_protocol(base_request.context_report).splitlines()
        if ln.strip().startswith("- [")
    )
    deadline = time.monotonic() + max(15, int(total_timeout_sec))

    for turn_idx in range(steps_limit + 1):
        remaining_sec = int(deadline - time.monotonic())
        if remaining_sec <= 0:
            return shogi.Err(f"自律検証が全体タイムアウト ({total_timeout_sec}秒) に達しました。モデルの応答が遅いか混雑しています。")
        is_final_forced = turn_idx == steps_limit
        turn_req = replace(
            base_request,
            messages=tuple(conv),
            timeout_sec=min(int(base_request.timeout_sec), max(5, remaining_sec)),
            extra_system_instruction="" if is_final_forced else extra_sys,
        )
        llm_res = invoke_llm_with_meta(llm_client, turn_req)
        if isinstance(llm_res, shogi.Err):
            return llm_res
        reply = llm_res.value.text
        reply_model = llm_res.value.model

        if is_final_forced:
            return shogi.Ok(
                {
                    "reply": strip_engine_query_tags(reply),
                    "model": reply_model,
                    "agent_steps": [s.to_dict() for s in step_logs],
                }
            )

        query = parse_engine_query(reply)
        if query is None:
            if _QUERY_BLOCK_RE.search(reply):
                step_num = len(step_logs) + 1
                remaining_turns = max(0, steps_limit - turn_idx - 1)
                if turn_idx < steps_limit:
                    conv.append(ChatMessage(role="assistant", content=reply))
                    conv.append(
                        ChatMessage(
                            role="user",
                            content=(
                                f"[インカム検証エラー #{step_num}] [ENGINE_QUERY] の書式が不正です。"
                                f"残りの検証可能回数: {remaining_turns}回。"
                                "正しい書式（例: [ENGINE_QUERY: analyze | ply=\"56\" | moves=\"\" | why=\"確認\"]）で1行のみ出力するか、"
                                "[ENGINE_QUERY] を書かずに既存データのみで最終解説を日本語で出力してください。"
                            ),
                        )
                    )
                    continue
                return shogi.Ok(
                    {
                        "reply": strip_engine_query_tags(reply),
                        "model": reply_model,
                        "agent_steps": [s.to_dict() for s in step_logs],
                    }
                )
            return shogi.Ok(
                {
                    "reply": reply,
                    "model": reply_model,
                    "agent_steps": [s.to_dict() for s in step_logs],
                }
            )

        step_num = len(step_logs) + 1
        remaining = steps_limit - step_num

        # 対象局面の解決
        # - analyze で moves=""（空手順）の場合: 指定 ply 終了局面そのもの（ply省略時は現在局面）を解析
        # - 手順ありの場合: ply 指定時は直前局面 ply-1 を優先し、非合法時のみ直後局面 ply へフォールバック
        query_base_state = base_state
        query_base_node_id = default_base_node_id
        applied_res: shogi.Result[tuple[shogi.BoardState, list[str], list[str]], str]
        if query.mode == "analyze" and not query.ask_moves:
            if query.ply is not None and ply_state_resolver is not None:
                resolved_exact = ply_state_resolver(query.ply)
                if resolved_exact is not None:
                    st_e, nid_e = resolved_exact
                    query_base_state = st_e
                    query_base_node_id = nid_e
                    applied_res = shogi.Ok((st_e, [], []))
                else:
                    applied_res = shogi.Err(f"指定された手数 ply={query.ply} の局面が見つかりません")
            else:
                applied_res = shogi.Ok((query_base_state, [], []))
        elif query.ply is not None and ply_state_resolver is not None:
            resolved_before = ply_state_resolver(query.ply - 1)
            if resolved_before is not None:
                st_b, nid_b = resolved_before
                res_b = coach.apply_move_sequence(st_b, query.ask_moves)
                if isinstance(res_b, shogi.Ok):
                    query_base_state = st_b
                    query_base_node_id = nid_b
                    applied_res = res_b
                else:
                    resolved_after = ply_state_resolver(query.ply)
                    if resolved_after is not None:
                        st_a, nid_a = resolved_after
                        res_a = coach.apply_move_sequence(st_a, query.ask_moves)
                        if isinstance(res_a, shogi.Ok):
                            query_base_state = st_a
                            query_base_node_id = nid_a
                            applied_res = res_a
                        else:
                            applied_res = res_b
                    else:
                        applied_res = res_b
            else:
                applied_res = shogi.Err(f"指定された手数 ply={query.ply} の局面が見つかりません")
        else:
            applied_res = coach.apply_move_sequence(query_base_state, query.ask_moves)

        if isinstance(applied_res, shogi.Err):
            err_msg = f"非合法または解釈できない手順: {applied_res.error}"
            step_logs.append(
                AgentStepLog(
                    step=step_num,
                    mode=query.mode,
                    ask_moves=query.ask_moves,
                    ask_moves_usi=(),
                    vs_moves=query.vs_moves,
                    why=query.why,
                    ok=False,
                    summary=err_msg,
                    base_ply=query.ply,
                    base_node_id=query_base_node_id,
                )
            )
            conv.append(ChatMessage(role="assistant", content=reply))
            conv.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"[インカム検証エラー #{step_num}] {err_msg}\n"
                        f"残りの検証可能回数: {remaining}回。"
                        "別の合法手順を指定するか、既存データのみで最終解説を日本語で出力してください。"
                    ),
                )
            )
            continue

        target_state, _, ask_usi = applied_res.value

        vs_usi: list[str] = []
        if query.mode == "what_if" and query.vs_moves:
            vs_applied = coach.apply_move_sequence(query_base_state, query.vs_moves)
            if isinstance(vs_applied, shogi.Err):
                err_msg = f"比較対象(vs)が非合法または解釈できません: {vs_applied.error}"
                step_logs.append(
                    AgentStepLog(
                        step=step_num,
                        mode=query.mode,
                        ask_moves=query.ask_moves,
                        ask_moves_usi=tuple(ask_usi),
                        vs_moves=query.vs_moves,
                        why=query.why,
                        ok=False,
                        summary=err_msg,
                        base_ply=query.ply,
                        base_node_id=query_base_node_id,
                    )
                )
                conv.append(ChatMessage(role="assistant", content=reply))
                conv.append(
                    ChatMessage(
                        role="user",
                        content=(
                            f"[インカム検証エラー #{step_num}] {err_msg}\n"
                            f"残りの検証可能回数: {remaining}回。"
                            "比較対象(vs)を正しい合法手順へ修正（または省略して最善手比較）するか、"
                            "既存データのみで最終解説を日本語で出力してください。"
                        ),
                    )
                )
                continue
            vs_usi = vs_applied.value[2]

        if query.mode == "what_if":
            exec_res = engine_service.compare_what_if(
                base_state=query_base_state,
                ask_moves=ask_usi,
                vs_moves=vs_usi,
                movetime_ms=mt,
                use_resonance=True,
                include_ascii=False,
                include_protocol=False,
            )
            if isinstance(exec_res, shogi.Ok):
                rep_text = str(exec_res.value.get("report", ""))
                ok_flag = True
                headline = extract_report_headline(rep_text)
            else:
                rep_text = ""
                ok_flag = False
                headline = f"USI実行エラー: {exec_res.error}"
        else:
            an_res = engine_service.analyze_position(
                state=target_state,
                movetime_ms=mt,
                multipv=1,
                use_resonance=True,
                include_ascii=False,
                include_protocol=False,
            )
            if isinstance(an_res, shogi.Ok):
                _, rep_text = an_res.value
                ok_flag = True
                headline = extract_report_headline(rep_text)
            else:
                rep_text = ""
                ok_flag = False
                headline = f"USI実行エラー: {an_res.error}"

        step_logs.append(
            AgentStepLog(
                step=step_num,
                mode=query.mode,
                ask_moves=query.ask_moves,
                ask_moves_usi=tuple(ask_usi),
                vs_moves=query.vs_moves,
                why=query.why,
                ok=ok_flag,
                summary=headline,
                base_ply=query.ply,
                base_node_id=query_base_node_id,
            )
        )
        conv.append(ChatMessage(role="assistant", content=reply))
        if ok_flag:
            new_ctx_lines = [
                ln for ln in prompts.build_contextual_protocol(rep_text).splitlines()
                if ln.strip().startswith("- [") and ln not in seen_ctx_lines
            ]
            ctx_addon = ""
            if new_ctx_lines:
                seen_ctx_lines.update(new_ctx_lines)
                ctx_addon = "\n\n@Contextual_Protocol (検証結果の追加解釈ルール)\n" + "\n".join(new_ctx_lines)
            tail_hint = (
                "これ以上 [ENGINE_QUERY] は出力せず、ここまでの全検証結果を統合して最終解説を日本語で出力してください。"
                if remaining == 0
                else f"残りの検証可能回数: {remaining}回。十分な材料が揃っていれば [ENGINE_QUERY] を書かずに最終解説を出力してください。"
            )
            conv.append(
                ChatMessage(
                    role="user",
                    content=f"[インカム自動検証結果 #{step_num} ({query.why or query.mode})]\n{rep_text}{ctx_addon}\n\n{tail_hint}",
                )
            )
        else:
            conv.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"[インカム検証エラー #{step_num}] {headline}\n"
                        "既存データのみで最終解説を日本語で出力してください。"
                    ),
                )
            )

    return shogi.Err("自律検証ループが予期せず終了しました")
