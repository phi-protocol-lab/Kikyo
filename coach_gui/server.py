"""
coach_gui/server.py
127.0.0.1 限定の ThreadingHTTPServer による JSON REST API ＆ 静的ファイル配信層。
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import secrets
import socket
import sys
import threading
import urllib.parse
from dataclasses import replace
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from coach_core import shogi
import shogi_coach as coach
from coach_core import prompts, runtime_paths
from coach_gui import agent_loop
from coach_gui import game_tree as gt
from coach_gui.engine_service import EngineService
from coach_gui.llm_client import (
    DEFAULT_MODELS,
    ChatRequest,
    LlmChatProvider,
    UrllibLlmClient,
    invoke_llm_with_meta,
    parse_chat_messages,
)


STATIC_DIR = runtime_paths.get_static_dir()
MAX_BODY_BYTES = 8 * 1024 * 1024  # 8MB 上限

_STATIC_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def _parse_int_field(body: dict[str, Any], key: str, default: int) -> shogi.Result[int, str]:
    raw = body.get(key, default)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return shogi.Ok(default)
    try:
        return shogi.Ok(int(raw))
    except (TypeError, ValueError):
        return shogi.Err(f"{key} は整数で指定してください")


def _parse_optional_str_list(body: dict[str, Any], key: str) -> shogi.Result[list[str] | None, str]:
    raw = body.get(key)
    if raw is None:
        return shogi.Ok(None)
    if not isinstance(raw, list):
        return shogi.Err(f"{key} は配列で指定してください")
    return shogi.Ok([str(x) for x in raw])


class CoachAppState:
    """GUIサーバー全体の共有状態（スレッドロック保護）"""

    def __init__(
        self,
        engine_service: EngineService,
        llm_client: LlmChatProvider | None = None,
    ) -> None:
        self._lock = threading.RLock()
        init_res = gt.create_initial_tree()
        assert isinstance(init_res, shogi.Ok)
        self._tree: gt.GameTree = init_res.value
        self._engine = engine_service
        self._llm: LlmChatProvider = llm_client or UrllibLlmClient()
        self._latest_report: str = ""
        self._latest_report_kind: str = ""  # "analyze" | "what_if" | "review" | ""
        self._latest_highlights: list[dict[str, object]] = []

    def _clear_position_report_locked(self) -> None:
        if self._latest_report_kind != "review":
            self._latest_report = ""
            self._latest_report_kind = ""

    def get_health_payload(self) -> dict[str, object]:
        st = self._engine.status()
        return {
            "status": "ok",
            "engine": {
                "connected": bool(st.get("connected", False)),
                "engine_name": str(st.get("engine_name", "") or ""),
            },
        }

    def get_state_payload(self) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            ser_res = gt.serialize_tree_state(self._tree)
            if isinstance(ser_res, shogi.Err):
                return ser_res
            data = ser_res.value
            data["engine"] = self._engine.status()
            data["latest_report"] = self._latest_report
            data["latest_report_kind"] = self._latest_report_kind
            data["highlights"] = list(self._latest_highlights)
            data["default_models"] = dict(DEFAULT_MODELS)
            return shogi.Ok(data)

    def reset(self, sfen: str | None = None) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            res = gt.create_initial_tree(sfen)
            if isinstance(res, shogi.Err):
                return res
            self._tree = res.value
            self._latest_report = ""
            self._latest_report_kind = ""
            self._latest_highlights = []
            return self.get_state_payload()

    def load_kif(self, kif_text: str | None = None, kif_base64: str | None = None) -> shogi.Result[dict[str, object], str]:
        text = kif_text or ""
        if kif_base64:
            dec = gt.decode_kif_base64(kif_base64)
            if isinstance(dec, shogi.Err):
                return dec
            text = dec.value
        res = gt.load_kif_into_tree(text)
        if isinstance(res, shogi.Err):
            return res
        with self._lock:
            self._tree = res.value
            self._latest_report = ""
            self._latest_report_kind = ""
            self._latest_highlights = []
            return self.get_state_payload()

    def play_move(self, move_token: str) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            res = gt.play_move_on_tree(self._tree, move_token)
            if isinstance(res, shogi.Err):
                return res
            new_tree, target_node, is_new_branch = res.value
            self._tree = new_tree
            self._clear_position_report_locked()
            state_res = self.get_state_payload()
            if isinstance(state_res, shogi.Err):
                return state_res
            state_res.value["played_node_id"] = target_node.node_id
            state_res.value["is_new_branch"] = is_new_branch
            return state_res

    def play_sequence(
        self,
        moves: list[str],
        base_node_id: str | None = None,
        select_first: bool = True,
        select_base: bool = False,
    ) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            res = gt.play_sequence_on_tree(
                self._tree,
                moves_usi=moves,
                base_node_id=base_node_id,
                select_first=select_first,
                select_base=select_base,
            )
            if isinstance(res, shogi.Err):
                return res
            new_tree, first_node_id, applied_count = res.value
            start_id = base_node_id or self._tree.current_id
            seq_node_ids = gt.trace_sequence_node_ids(new_tree, start_id, moves)
            self._tree = new_tree
            self._clear_position_report_locked()
            state_res = self.get_state_payload()
            if isinstance(state_res, shogi.Err):
                return state_res
            state_res.value["base_node_id"] = start_id
            state_res.value["first_node_id"] = first_node_id
            state_res.value["applied_count"] = applied_count
            state_res.value["sequence_node_ids"] = seq_node_ids
            return state_res

    def navigate(
        self,
        node_id: str | None = None,
        ply: int | None = None,
        action: str | None = None,
    ) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            if node_id:
                res = gt.select_node(self._tree, node_id)
            elif ply is not None:
                try:
                    ply_int = int(ply)
                except (TypeError, ValueError):
                    return shogi.Err("ply は整数で指定してください")
                res = gt.jump_mainline_ply(self._tree, ply_int)
            elif action:
                res = gt.navigate_tree(self._tree, action)
            else:
                return shogi.Err("node_id / ply / action のいずれかを指定してください")
            if isinstance(res, shogi.Err):
                return res
            self._tree = res.value
            self._clear_position_report_locked()
            return self.get_state_payload()

    def delete_branch(self, node_id: str) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            res = gt.delete_branch(self._tree, node_id)
            if isinstance(res, shogi.Err):
                return res
            self._tree = res.value
            return self.get_state_payload()

    def analyze(self, movetime_ms: int = 500, multipv: int = 3, use_resonance: bool = True) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            cur_id = self._tree.current_id
            st_res = gt.rebuild_board_state_for_node(self._tree, cur_id)
            if isinstance(st_res, shogi.Err):
                return st_res
            cur_state = st_res.value

        an_res = self._engine.analyze_position(
            cur_state, movetime_ms=movetime_ms, multipv=multipv, use_resonance=use_resonance
        )
        if isinstance(an_res, shogi.Err):
            return an_res
        summary, report = an_res.value

        with self._lock:
            if cur_id in self._tree.nodes:
                self._tree = gt.attach_node_eval(self._tree, cur_id, summary)
            self._latest_report = report
            self._latest_report_kind = "analyze"
            state_res = self.get_state_payload()
            if isinstance(state_res, shogi.Err):
                return state_res
            return shogi.Ok(
                {
                    "eval_summary": summary.to_dict(),
                    "report": report,
                    "state": state_res.value,
                }
            )

    def what_if(
        self,
        base_node_id: str | None = None,
        ask_moves: list[str] | None = None,
        vs_moves: list[str] | None = None,
        movetime_ms: int = 500,
        use_resonance: bool = True,
    ) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            if base_node_id and ask_moves:
                st_res = gt.rebuild_board_state_for_node(self._tree, base_node_id)
                if isinstance(st_res, shogi.Err):
                    return st_res
                base_state = st_res.value
                ask_seq = list(ask_moves)
                vs_seq = list(vs_moves or [])
            else:
                div_res = gt.find_branch_divergence(self._tree, self._tree.current_id)
                if isinstance(div_res, shogi.Err):
                    return div_res
                div = div_res.value
                st_res = gt.rebuild_board_state_for_node(self._tree, div.base_node.node_id)
                if isinstance(st_res, shogi.Err):
                    return st_res
                base_state = st_res.value
                ask_seq = list(ask_moves) if ask_moves else list(div.ask_moves_usi)
                vs_seq = list(vs_moves) if vs_moves is not None else list(div.vs_moves_usi)

        wi_res = self._engine.compare_what_if(
            base_state=base_state,
            ask_moves=ask_seq,
            vs_moves=vs_seq,
            movetime_ms=movetime_ms,
            use_resonance=use_resonance,
        )
        if isinstance(wi_res, shogi.Err):
            return wi_res

        with self._lock:
            self._latest_report = str(wi_res.value.get("report", ""))
            self._latest_report_kind = "what_if"
            return shogi.Ok(wi_res.value)

    def review(
        self,
        top_n: int = 5,
        movetime_ms: int = 400,
        scan_movetime_ms: int = 120,
        use_kif_scores: bool = True,
    ) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            mainline_ids = self._tree.mainline_ids
            if len(mainline_ids) < 2:
                return shogi.Err("感想戦を実行するには棋譜（1手以上）を読み込んでください")

            states: list[shogi.BoardState] = []
            entries: list[coach.KifMoveEntry] = []
            cur_st = shogi.parse_sfen(self._tree.nodes[mainline_ids[0]].sfen)
            states.append(cur_st)
            for idx, nid in enumerate(mainline_ids[1:], start=1):
                node = self._tree.nodes[nid]
                if not node.move_usi:
                    return shogi.Err(f"本譜ノード {nid} の指し手が欠落しています")
                c_res = coach.usi_to_candidate(cur_st, node.move_usi)
                if isinstance(c_res, shogi.Err):
                    return shogi.Err(f"本譜 {idx}手目の復元に失敗: {c_res.error}")
                cur_st = shogi.apply_candidate_move(cur_st, c_res.value)
                states.append(cur_st)
                entries.append(
                    coach.KifMoveEntry(
                        ply=idx,
                        move_raw=node.move_usi,
                        kif_played_score=node.kif_played_score,
                        kif_rec_score=node.kif_rec_score,
                        kif_rec_pv=node.kif_rec_pv,
                    )
                )

        rv_res = self._engine.review_game(
            entries=entries,
            states=states,
            mainline_ids=mainline_ids,
            top_n=top_n,
            movetime_ms=movetime_ms,
            scan_movetime_ms=scan_movetime_ms,
            use_kif_scores=use_kif_scores,
        )
        if isinstance(rv_res, shogi.Err):
            return rv_res

        payload = rv_res.value
        node_scores = payload.get("node_scores", {})
        reviewed_evals = payload.get("reviewed_node_evals", {})
        with self._lock:
            if isinstance(node_scores, dict) and node_scores:
                new_nodes = dict(self._tree.nodes)
                for nid, sc in node_scores.items():
                    if (
                        nid in new_nodes
                        and (new_nodes[nid].kif_played_score is None or new_nodes[nid].kif_rec_score is None)
                        and isinstance(sc, int)
                    ):
                        new_nodes[nid] = replace(new_nodes[nid], kif_played_score=sc)
                self._tree = replace(self._tree, nodes=new_nodes)

            if isinstance(reviewed_evals, dict) and reviewed_evals:
                for nid, ev_sum in reviewed_evals.items():
                    if nid in self._tree.nodes and isinstance(ev_sum, gt.EvalSummary):
                        existing = self._tree.nodes[nid].engine_eval
                        if existing is not None and len(existing.candidates) >= 2 and not ev_sum.candidates:
                            ev_sum = replace(ev_sum, candidates=existing.candidates)
                        self._tree = gt.attach_node_eval(self._tree, nid, ev_sum)

            self._latest_report = str(payload.get("report", ""))
            self._latest_report_kind = "review"
            raw_hl = payload.get("highlights", [])
            self._latest_highlights = list(raw_hl) if isinstance(raw_hl, list) else []
            state_res = self.get_state_payload()
            if isinstance(state_res, shogi.Err):
                return state_res
            return shogi.Ok(
                {
                    "report": self._latest_report,
                    "highlights": list(self._latest_highlights),
                    "state": state_res.value,
                }
            )

    def configure_engine(self, body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        engine_path = str(body.get("engine_path", "") or "")
        try:
            threads = int(body.get("threads", 4) or 4)
            hash_mb = int(body.get("hash_mb", 256) or 256)
            raw_fv = body.get("fv_scale")
            fv_scale = int(raw_fv) if (raw_fv is not None and str(raw_fv).strip() != "") else None
        except (TypeError, ValueError):
            return shogi.Err("threads / hash_mb / fv_scale は整数で指定してください")
        save_local = bool(body.get("save_local", False))
        return self._engine.configure(
            engine_path=engine_path,
            threads=threads,
            hash_mb=hash_mb,
            fv_scale=fv_scale,
            save_local=save_local,
        )

    def chat(self, body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        msgs_res = parse_chat_messages(body.get("messages"))
        if isinstance(msgs_res, shogi.Err):
            return msgs_res

        context_report = str(body.get("context_report", "") or "").strip()
        with self._lock:
            if not context_report:
                if self._latest_report:
                    context_report = self._latest_report
                else:
                    st_res = gt.rebuild_board_state_for_node(self._tree, self._tree.current_id)
                    if isinstance(st_res, shogi.Ok):
                        context_report = gt.build_position_fallback_report(st_res.value)
            mainline_ctx = gt.build_mainline_window_context(self._tree, self._tree.current_id)
        if mainline_ctx and "@Mainline_Context" not in context_report:
            context_report = f"{context_report}\n\n{mainline_ctx}".strip()

        try:
            temperature = float(body.get("temperature", 0.3) if body.get("temperature") is not None else 0.3)
        except (TypeError, ValueError):
            return shogi.Err("temperature は数値で指定してください")

        autonomous = bool(body.get("autonomous", False))
        try:
            max_steps = int(body.get("max_steps", 3) if body.get("max_steps") is not None else 3)
            query_mt = int(body.get("query_movetime_ms", 400) if body.get("query_movetime_ms") is not None else 400)
        except (TypeError, ValueError):
            return shogi.Err("max_steps / query_movetime_ms は整数で指定してください")

        req = ChatRequest(
            provider=str(body.get("provider", "gemini") or "gemini"),
            model=str(body.get("model", "") or ""),
            messages=msgs_res.value,
            context_report=context_report,
            api_key=str(body.get("api_key", "") or ""),
            base_url=str(body.get("base_url", "") or ""),
            temperature=temperature,
            explanation_style=str(body.get("style", "beginner") or "beginner"),
        )
        if autonomous:
            with self._lock:
                tree_snapshot = self._tree
                cur_id = tree_snapshot.current_id
                st_res = gt.rebuild_board_state_for_node(tree_snapshot, cur_id)
                if isinstance(st_res, shogi.Err):
                    return st_res
                cur_state = st_res.value

            def _resolve_ply_state(ply_idx: int) -> tuple[shogi.BoardState, str] | None:
                if ply_idx < 0 or ply_idx >= len(tree_snapshot.mainline_ids):
                    return None
                nid = tree_snapshot.mainline_ids[ply_idx]
                r_st = gt.rebuild_board_state_for_node(tree_snapshot, nid)
                if isinstance(r_st, shogi.Err):
                    return None
                return r_st.value, nid

            return agent_loop.run_autonomous_chat_loop(
                base_state=cur_state,
                base_request=req,
                llm_client=self._llm,
                engine_service=self._engine,
                max_steps=max_steps,
                query_movetime_ms=query_mt,
                ply_state_resolver=_resolve_ply_state,
                default_base_node_id=cur_id,
            )

        reply_res = invoke_llm_with_meta(self._llm, req)
        if isinstance(reply_res, shogi.Err):
            return reply_res
        return shogi.Ok({"reply": reply_res.value.text, "model": reply_res.value.model, "agent_steps": []})

    def get_fallback_report(
        self,
        fmt: str = "raw",
        include_column: bool = False,
    ) -> shogi.Result[dict[str, object], str]:
        with self._lock:
            st_res = gt.rebuild_board_state_for_node(self._tree, self._tree.current_id)
            if isinstance(st_res, shogi.Err):
                return st_res
            report = self._latest_report or gt.build_position_fallback_report(st_res.value)
            meta = dict(self._tree.metadata)
        if fmt == "web_copy":
            formatted = prompts.format_web_copy_prompt(
                report,
                include_column_firewall=include_column,
                metadata=meta,
            )
            return shogi.Ok({"report": formatted, "raw_report": report})
        return shogi.Ok({"report": report})


def _build_post_routes(app_state: CoachAppState) -> dict[str, Callable[[dict[str, Any]], shogi.Result[dict[str, object], str]]]:
    """POST REST エンドポイントの宣言的ルートディスパッチ表を構築する"""

    def _handle_move(body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        mv = str(body.get("move", "") or "").strip()
        if not mv:
            return shogi.Err("move を指定してください")
        return app_state.play_move(mv)

    def _handle_play_sequence(body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        moves = body.get("moves")
        if not isinstance(moves, list) or not moves:
            return shogi.Err("moves は1手以上の配列で指定してください")
        raw_base = body.get("base_node_id")
        base_id = str(raw_base).strip() if raw_base is not None else None
        return app_state.play_sequence(
            moves=[str(m) for m in moves],
            base_node_id=base_id or None,
            select_first=bool(body.get("select_first", True)),
            select_base=bool(body.get("select_base", False)),
        )

    def _handle_analyze(body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        mt_res = _parse_int_field(body, "movetime_ms", 500)
        if isinstance(mt_res, shogi.Err):
            return mt_res
        mpv_res = _parse_int_field(body, "multipv", 3)
        if isinstance(mpv_res, shogi.Err):
            return mpv_res
        return app_state.analyze(
            movetime_ms=mt_res.value,
            multipv=mpv_res.value,
            use_resonance=bool(body.get("use_resonance", True)),
        )

    def _handle_what_if(body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        mt_res = _parse_int_field(body, "movetime_ms", 500)
        if isinstance(mt_res, shogi.Err):
            return mt_res
        ask_res = _parse_optional_str_list(body, "ask_moves")
        if isinstance(ask_res, shogi.Err):
            return ask_res
        vs_res = _parse_optional_str_list(body, "vs_moves")
        if isinstance(vs_res, shogi.Err):
            return vs_res
        return app_state.what_if(
            base_node_id=body.get("base_node_id"),
            ask_moves=ask_res.value,
            vs_moves=vs_res.value,
            movetime_ms=mt_res.value,
            use_resonance=bool(body.get("use_resonance", True)),
        )

    def _handle_review(body: dict[str, Any]) -> shogi.Result[dict[str, object], str]:
        top_res = _parse_int_field(body, "top_n", 5)
        if isinstance(top_res, shogi.Err):
            return top_res
        mt_res = _parse_int_field(body, "movetime_ms", 400)
        if isinstance(mt_res, shogi.Err):
            return mt_res
        default_scan = coach.derive_review_scan_movetime_ms(mt_res.value)
        scan_res = _parse_int_field(body, "scan_movetime_ms", default_scan)
        if isinstance(scan_res, shogi.Err):
            return scan_res
        return app_state.review(
            top_n=top_res.value,
            movetime_ms=mt_res.value,
            scan_movetime_ms=scan_res.value,
            use_kif_scores=bool(body.get("use_kif_scores", True)),
        )

    return {
        "/api/reset": lambda b: app_state.reset(b.get("sfen")),
        "/api/load-kif": lambda b: app_state.load_kif(b.get("kif_text"), b.get("kif_base64")),
        "/api/move": _handle_move,
        "/api/play-sequence": _handle_play_sequence,
        "/api/navigate": lambda b: app_state.navigate(node_id=b.get("node_id"), ply=b.get("ply"), action=b.get("action")),
        "/api/branch/delete": lambda b: app_state.delete_branch(str(b.get("node_id", "") or "").strip()),
        "/api/analyze": _handle_analyze,
        "/api/what-if": _handle_what_if,
        "/api/review": _handle_review,
        "/api/engine/config": app_state.configure_engine,
        "/api/chat": app_state.chat,
    }


_CSP_HEADER_VALUE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _build_static_file_map(resolved_static: Path) -> dict[str, Path]:
    """静的ディレクトリ配下の実ファイルのみを起動時に列挙したホワイトリスト辞書を構築する"""
    files: dict[str, Path] = {}
    if not resolved_static.is_dir():
        return files
    for p in resolved_static.rglob("*"):
        if p.is_file():
            try:
                rel = p.resolve().relative_to(resolved_static).as_posix()
                files[rel] = p.resolve()
            except ValueError:
                continue
    return files


class _LocalOnlyHttpServer(ThreadingHTTPServer):
    """Windows ポートハイジャック防止 (SO_EXCLUSIVEADDRUSE) ＆ デーモンスレッド化サーバー"""

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


def create_handler_class(
    app_state: CoachAppState,
    static_dir: Path | None = None,
    auth_token: str | None = None,
) -> type[BaseHTTPRequestHandler]:
    """app_state を束縛した HTTPRequestHandler クラスを生成するファクトリ"""
    resolved_static = (static_dir if static_dir is not None else runtime_paths.get_static_dir()).resolve()
    static_files = _build_static_file_map(resolved_static)
    post_routes = _build_post_routes(app_state)
    csrf_token = secrets.token_urlsafe(24) if auth_token else ""
    req_semaphore = threading.Semaphore(32)

    class CoachHttpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.settimeout(30.0)
            except Exception:
                pass

        def _send_security_headers(self) -> None:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
            self.send_header("Content-Security-Policy", _CSP_HEADER_VALUE)

        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_result(self, res: shogi.Result[dict[str, object], str], err_status: int = HTTPStatus.BAD_REQUEST) -> None:
            if isinstance(res, shogi.Ok):
                self._send_json(HTTPStatus.OK, {"ok": True, "data": res.value})
            else:
                self._send_json(err_status, {"ok": False, "error": res.error})

        def _get_session_cookie(self) -> str:
            raw_cookie = self.headers.get("Cookie", "")
            if not raw_cookie:
                return ""
            c = SimpleCookie()
            try:
                c.load(raw_cookie)
            except Exception:
                return ""
            morsel = c.get("kikyo_session")
            return morsel.value if morsel is not None else ""

        def _is_authenticated_session(self) -> bool:
            if not auth_token:
                return True
            cookie_val = self._get_session_cookie()
            return bool(cookie_val) and hmac.compare_digest(cookie_val, auth_token)

        def _validate_boundary(self, *, is_api: bool, is_post: bool) -> tuple[int, str] | None:
            actual_port = self.server.server_address[1]
            allowed_hosts = {f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if host_hdr not in allowed_hosts:
                return (HTTPStatus.FORBIDDEN, "不正な Host ヘッダです")

            origin_hdr = (self.headers.get("Origin") or "").strip().lower()
            if origin_hdr:
                allowed_origins = {f"http://127.0.0.1:{actual_port}", f"http://localhost:{actual_port}"}
                if origin_hdr not in allowed_origins:
                    return (HTTPStatus.FORBIDDEN, "外部オリジンからのアクセスは拒否されました")

            if is_api:
                sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sfs and sfs != "same-origin":
                    return (HTTPStatus.FORBIDDEN, "クロスサイトからの API アクセスは拒否されました")
                if is_post:
                    ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if ctype != "application/json":
                        return (HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type は application/json を指定してください")
                if auth_token:
                    if not self._is_authenticated_session():
                        return (HTTPStatus.UNAUTHORIZED, "未認証のセッションです。起動時のURLから開き直してください")
                    req_csrf = (self.headers.get("X-Kikyo-Token") or "").strip()
                    if not req_csrf or not hmac.compare_digest(req_csrf, csrf_token):
                        return (HTTPStatus.FORBIDDEN, "不正なセキュリティトークンです")
            return None

        def _read_json_body(self) -> shogi.Result[dict[str, Any], str]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return shogi.Err("不正な Content-Length ヘッダです")
            if length < 0 or length > MAX_BODY_BYTES:
                return shogi.Err(f"リクエストサイズ上限 ({MAX_BODY_BYTES // (1024 * 1024)}MB) を超えています")
            if length == 0:
                return shogi.Ok({})
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                return shogi.Err(f"JSONのパースに失敗しました: {exc}")
            if not isinstance(parsed, dict):
                return shogi.Err("JSONボディはオブジェクト形式で指定してください")
            return shogi.Ok(parsed)

        def _send_unauthenticated_page(self) -> None:
            html = (
                "<!DOCTYPE html><html lang='ja'><head><meta charset='UTF-8'>"
                "<title>棋響 (Kikyo) — 認証が必要です</title></head>"
                "<body style='font-family:sans-serif;padding:2rem;background:#0f172a;color:#e2e8f0;'>"
                "<h2>棋響 (Kikyo) — セッション認証が必要です</h2>"
                "<p>セキュリティ保護のため、起動時にコンソールへ表示された認証付きURL（<code>/auth?token=...</code>）から開いてください。</p>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self._send_security_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)

        def _serve_static(self, rel_path: str, *, inject_csrf: bool = False) -> None:
            clean = urllib.parse.unquote(rel_path).lstrip("/")
            if not clean:
                clean = "index.html"
            if "\\" in clean or ":" in clean or "\x00" in clean or ".." in clean.split("/"):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "アクセスが拒否されました"})
                return
            candidate = static_files.get(clean)
            if candidate is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "ファイルが見つかりません"})
                return
            suffix = candidate.suffix.lower()
            content_type = _STATIC_MIME_TYPES.get(suffix)
            if not content_type:
                ctype, _ = mimetypes.guess_type(str(candidate))
                content_type = ctype or "application/octet-stream"
                if content_type.startswith(("text/", "application/javascript", "application/json")):
                    content_type += "; charset=utf-8"
            raw = candidate.read_bytes()
            if inject_csrf and csrf_token and suffix == ".html":
                text = raw.decode("utf-8")
                meta_tag = f'  <meta name="kikyo-csrf" content="{csrf_token}" />\n</head>'
                text = text.replace("</head>", meta_tag, 1)
                raw = text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self._send_security_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store" if inject_csrf else "no-cache")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if not req_semaphore.acquire(blocking=False):
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "同時リクエスト上限に達しました"})
                return
            try:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                is_api = path.startswith("/api/")
                err = self._validate_boundary(is_api=is_api, is_post=False)
                if err is not None:
                    self._send_json(err[0], {"ok": False, "error": err[1]})
                    return

                if path == "/auth":
                    if not auth_token:
                        self.send_response(HTTPStatus.FOUND)
                        self._send_security_headers()
                        self.send_header("Location", "/")
                        self.end_headers()
                        return
                    qs = urllib.parse.parse_qs(parsed.query)
                    q_tok = (qs.get("token", [""])[0] or "").strip()
                    if not q_tok or not hmac.compare_digest(q_tok, auth_token):
                        self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "認証トークンが無効です"})
                        return
                    self.send_response(HTTPStatus.FOUND)
                    self._send_security_headers()
                    self.send_header("Set-Cookie", f"kikyo_session={auth_token}; HttpOnly; SameSite=Strict; Path=/")
                    self.send_header("Location", "/")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return

                if path == "/" or path == "/index.html":
                    if auth_token and not self._is_authenticated_session():
                        self._send_unauthenticated_page()
                        return
                    self._serve_static("index.html", inject_csrf=bool(auth_token))
                    return
                if path.startswith("/static/"):
                    self._serve_static(path[len("/static/") :])
                    return
                if path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"ok": True, "data": app_state.get_health_payload()})
                    return
                if path == "/api/state":
                    self._send_result(app_state.get_state_payload())
                    return
                if path == "/api/report":
                    qs = urllib.parse.parse_qs(parsed.query)
                    fmt = (qs.get("format", ["raw"])[0] or "raw").strip().lower()
                    raw_col = (qs.get("include_column", qs.get("web_search_col", ["0"]))[0] or "0").strip().lower()
                    inc_col = raw_col in ("1", "true", "yes", "on")
                    self._send_result(app_state.get_fallback_report(fmt=fmt, include_column=inc_col))
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})
            finally:
                req_semaphore.release()

        def do_POST(self) -> None:  # noqa: N802
            if not req_semaphore.acquire(blocking=False):
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "同時リクエスト上限に達しました"})
                return
            try:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                err = self._validate_boundary(is_api=path.startswith("/api/"), is_post=True)
                if err is not None:
                    self._send_json(err[0], {"ok": False, "error": err[1]})
                    return
                handler = post_routes.get(path)
                if handler is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})
                    return
                body_res = self._read_json_body()
                if isinstance(body_res, shogi.Err):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": body_res.error})
                    return
                self._send_result(handler(body_res.value))
            finally:
                req_semaphore.release()

    return CoachHttpHandler


def create_server(
    app_state: CoachAppState,
    port: int = 8765,
    static_dir: Path | None = None,
    auth_token: str | None = None,
) -> ThreadingHTTPServer:
    """常に 127.0.0.1 のみにバインドする ThreadingHTTPServer を生成する"""
    handler_cls = create_handler_class(app_state, static_dir=static_dir, auth_token=auth_token)
    return _LocalOnlyHttpServer(("127.0.0.1", port), handler_cls)
