#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
shogi_coach_gui.py
棋響 (Kikyo) — 対話型・将棋検討室 GUI 起動エントリポイント。
Python標準ライブラリのみで 127.0.0.1 にローカルWebサーバーを起動する。
"""

from __future__ import annotations

import argparse
import ctypes
import secrets
import signal
import sys
import threading
import webbrowser
from typing import Callable, Sequence

from coach_core import prompts, runtime_paths
from coach_gui.engine_service import EngineConfig, EngineService
from coach_gui.server import CoachAppState, create_server

runtime_paths.lockdown_frozen_sys_path()


def _configure_console_utf8() -> None:
    """Windows のクラシックコンソール (CP932) でも文字化け・UnicodeEncodeError を防ぐ"""
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_configure_console_utf8()


def _register_shutdown_hooks(on_shutdown: Callable[[], None]) -> object | None:
    """コンソール×ボタン (CTRL_CLOSE_EVENT) や SIGBREAK/SIGTERM で確実に終了処理を走らせる"""
    triggered = threading.Event()

    def _run_once() -> None:
        if triggered.is_set():
            return
        triggered.set()
        try:
            on_shutdown()
        except Exception:
            pass

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, lambda _s, _f: _run_once())
            except Exception:
                pass

    if sys.platform == "win32":
        try:
            handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint32)

            def _ctrl_handler(ctrl_type: int) -> int:
                # CTRL_C_EVENT(0), CTRL_BREAK_EVENT(1), CTRL_CLOSE_EVENT(2), CTRL_LOGOFF_EVENT(5), CTRL_SHUTDOWN_EVENT(6)
                if ctrl_type in (0, 1, 2, 5, 6):
                    _run_once()
                    return 0
                return 0

            cb = handler_type(_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(cb, 1)
            return cb  # GC 防止のため参照を保持
        except Exception:
            return None
    return None


def _resolve_initial_engine_config(args: argparse.Namespace) -> EngineConfig:
    """CLI引数 -> 環境変数 -> shogi_local_config.json の順で初期エンジン設定を解決する（未設定でも起動可）"""
    resolved = runtime_paths.resolve_initial_engine_settings(
        cli_engine=str(args.engine or ""),
        threads=args.threads,
        hash_mb=args.hash_mb,
        fv_scale=args.fv_scale,
    )
    return EngineConfig(
        engine_path=str(resolved["engine_path"]),
        threads=int(resolved["threads"]),  # type: ignore[arg-type]
        hash_mb=int(resolved["hash_mb"]),  # type: ignore[arg-type]
        fv_scale=resolved["fv_scale"],     # type: ignore[arg-type]
        extra_options=resolved["extra_options"],  # type: ignore[arg-type]
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{prompts.APP_DISPLAY_NAME} — 対話型・将棋検討室 GUI (ローカルWebアプリ)")
    parser.add_argument("--port", type=int, default=8765, help="ローカル待受ポート (既定: 8765)")
    parser.add_argument("--engine", default="", help="USIエンジン実行ファイルパス")
    parser.add_argument("--threads", type=int, default=None, help="USI Threads 数")
    parser.add_argument("--hash", type=int, default=None, dest="hash_mb", help="USI_Hash MB")
    parser.add_argument("--fv-scale", type=int, default=None, help="FV_SCALE")
    parser.add_argument("--no-browser", action="store_true", help="起動時にブラウザを自動で開かない")
    args = parser.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        print("[エラー] --port は 0〜65535 の整数で指定してください。", file=sys.stderr)
        return 2

    cfg = _resolve_initial_engine_config(args)
    engine_service = EngineService(config=cfg)
    app_state = CoachAppState(engine_service=engine_service)
    auth_token = secrets.token_urlsafe(32)
    httpd = create_server(app_state, port=args.port, auth_token=auth_token)
    actual_port = httpd.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/auth?token={auth_token}"

    print(f"[{prompts.APP_DISPLAY_NAME}] サーバーを起動しました: {url}", flush=True)
    print(f"[{prompts.APP_DISPLAY_NAME}] ※セキュリティ保護のため、別ブラウザで開く際は上記URLを使用してください。", flush=True)
    if cfg.engine_path:
        print(f"[{prompts.APP_DISPLAY_NAME}] USIエンジン設定: {cfg.engine_path} (解析時に自動接続)", flush=True)
    else:
        print(f"[{prompts.APP_DISPLAY_NAME}] USIエンジン未設定 (画面右上の「エンジン設定」から指定可能)", flush=True)
    print(f"[{prompts.APP_DISPLAY_NAME}] 終了するには Ctrl+C を押してください。", flush=True)

    def _cleanup() -> None:
        engine_service.close()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    _ctrl_ref = _register_shutdown_hooks(_cleanup)
    _ = _ctrl_ref

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[{prompts.APP_DISPLAY_NAME}] サーバーを終了しています...")
    finally:
        httpd.server_close()
        engine_service.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
