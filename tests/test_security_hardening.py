"""
tests/test_security_hardening.py
『棋響 (Kikyo)』公開前セキュリティ強化（C-1〜C-3, H-1〜H-4, M-1〜M-4, L-1〜L-2）の
攻撃シミュレーションおよび回帰テストスイート。
"""

from __future__ import annotations

import http.client
import io
import json
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import shogi_coach_gui as gui_entry
from coach_core import prompts, runtime_paths, usi_client
from coach_gui import engine_service as es
from coach_gui import game_tree as gt
from coach_gui import llm_client as llm
from coach_gui.server import CoachAppState, create_server


class TestHttpBoundaryAndAuthSecurity(unittest.TestCase):
    """C-1 (認証/CSRF/DNS Rebinding), H-1 (静的UNC), H-2 (セキュリティヘッダ), M-2 (/api/health), M-3 (ポート排他)"""

    def setUp(self) -> None:
        self.auth_token = "test_session_secret_token_1234567890"
        self.eng_svc = es.EngineService(
            config=es.EngineConfig(engine_path="C:\\Users\\secret_user\\YaneuraOu.exe")
        )
        self.app_state = CoachAppState(engine_service=self.eng_svc)
        self.httpd = create_server(self.app_state, port=0, auth_token=self.auth_token)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.eng_svc.close()

    def _raw_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            req_headers = dict(headers or {})
            if "Host" not in req_headers:
                req_headers["Host"] = f"127.0.0.1:{self.port}"
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, raw
        finally:
            conn.close()

    def _authenticate(self) -> tuple[str, str]:
        """正規の /auth?token=... -> Cookie -> GET / -> meta[kikyo-csrf] フローを実行"""
        st, hdrs, _ = self._raw_request("GET", f"/auth?token={self.auth_token}")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get("location"), "/")
        set_cookie = hdrs.get("set-cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0].strip()

        st2, hdrs2, html_bytes = self._raw_request("GET", "/", headers={"Cookie": cookie_pair})
        self.assertEqual(st2, 200)
        self.assertEqual(hdrs2.get("cache-control"), "no-store")
        html = html_bytes.decode("utf-8")
        m = re.search(r'<meta name="kikyo-csrf" content="([^"]+)"', html)
        self.assertIsNotNone(m, "認証済みHTMLに kikyo-csrf メタタグが埋め込まれていません")
        return cookie_pair, m.group(1)

    def test_auth_flow_csrf_dns_rebinding_and_content_type_guards(self) -> None:
        # 1. 未認証では / も /api/state も 401
        st_root, _, _ = self._raw_request("GET", "/")
        self.assertEqual(st_root, 401)
        st_api, _, _ = self._raw_request("GET", "/api/state")
        self.assertEqual(st_api, 401)

        # 2. 不正トークンでの /auth は 403
        st_bad, _, _ = self._raw_request("GET", "/auth?token=wrong_token")
        self.assertEqual(st_bad, 403)

        # 3. 正規認証フロー
        cookie, csrf = self._authenticate()

        # 4. Cookie ありだが X-Kikyo-Token なし / 不正 -> 403
        st_no_csrf, _, _ = self._raw_request("GET", "/api/state", headers={"Cookie": cookie})
        self.assertEqual(st_no_csrf, 403)
        st_bad_csrf, _, _ = self._raw_request(
            "GET", "/api/state", headers={"Cookie": cookie, "X-Kikyo-Token": "bad"}
        )
        self.assertEqual(st_bad_csrf, 403)

        # 5. Cookie + 正しい CSRF トークン -> 200
        auth_headers = {"Cookie": cookie, "X-Kikyo-Token": csrf}
        st_ok, hdrs_ok, raw_ok = self._raw_request("GET", "/api/state", headers=auth_headers)
        self.assertEqual(st_ok, 200)
        self.assertTrue(json.loads(raw_ok.decode("utf-8"))["ok"])

        # 6. DNS Rebinding (Host 偽装) -> 403
        st_rebind, _, _ = self._raw_request(
            "GET",
            "/api/state",
            headers={**auth_headers, "Host": f"rebind.attacker.example:{self.port}"},
        )
        self.assertEqual(st_rebind, 403)

        # 7. 外部 Origin -> 403
        st_orig, _, _ = self._raw_request(
            "GET",
            "/api/state",
            headers={**auth_headers, "Origin": "https://evil.example"},
        )
        self.assertEqual(st_orig, 403)

        # 8. クロスサイト / 別ポートローカル Sec-Fetch-Site -> 403
        for bad_sfs in ("cross-site", "same-site"):
            st_sfs, _, _ = self._raw_request(
                "GET",
                "/api/state",
                headers={**auth_headers, "Sec-Fetch-Site": bad_sfs},
            )
            self.assertEqual(st_sfs, 403)

        # 9. Simple-Request CSRF (POST + Content-Type: text/plain) -> 415
        st_ct, _, _ = self._raw_request(
            "POST",
            "/api/reset",
            headers={**auth_headers, "Content-Type": "text/plain"},
            body=b"{}",
        )
        self.assertEqual(st_ct, 415)

        # 10. 正規 POST (application/json + same-origin) -> 200
        st_post, _, raw_post = self._raw_request(
            "POST",
            "/api/reset",
            headers={
                **auth_headers,
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{self.port}",
                "Sec-Fetch-Site": "same-origin",
            },
            body=b"{}",
        )
        self.assertEqual(st_post, 200)
        self.assertTrue(json.loads(raw_post.decode("utf-8"))["ok"])

        # 11. H-2 セキュリティヘッダ検証
        self.assertEqual(hdrs_ok.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs_ok.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs_ok.get("referrer-policy"), "no-referrer")
        self.assertIn("geolocation=()", hdrs_ok.get("permissions-policy", ""))
        csp = hdrs_ok.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)

    def test_static_unc_traversal_windows_reserved_and_health_minimization(self) -> None:
        # H-1: Windows UNC (%5c%5c...) / パストラバーサル / NTFS ADS (:) / 予約名
        for bad_path in (
            "/static/%5c%5cattacker.example%5cshare%5cx",
            "/static/..%2fserver.py",
            "/static/index.html::$DATA",
        ):
            st, _, _ = self._raw_request("GET", bad_path)
            self.assertEqual(st, 403, f"{bad_path} は 403 であるべき")

        for reserved in ("/static/CON", "/static/NUL", "/static/nonexistent.js"):
            st, _, _ = self._raw_request("GET", reserved)
            self.assertEqual(st, 404)

        # M-2: /api/health にフルパスや last_error を含めない
        cookie, csrf = self._authenticate()
        st_h, _, raw_h = self._raw_request("GET", "/api/health", headers={"Cookie": cookie, "X-Kikyo-Token": csrf})
        self.assertEqual(st_h, 200)
        eng_info = json.loads(raw_h.decode("utf-8"))["data"]["engine"]
        self.assertNotIn("engine_path", eng_info)
        self.assertNotIn("last_error", eng_info)
        self.assertIn("connected", eng_info)
        self.assertIn("engine_name", eng_info)

        # M-3: Windows ポート排他設定 & daemon_threads
        self.assertFalse(self.httpd.allow_reuse_address)
        self.assertTrue(self.httpd.daemon_threads)


class TestUsiAndEngineConfigSecurity(unittest.TestCase):
    """C-2 (UNC/危険拡張子拒否), H-4 (USIタイムアウト), M-4 (パラメータクランプ/制御文字)"""

    def test_validate_usi_engine_path_blocks_unc_bat_traversal_and_remote_drive(self) -> None:
        bad_paths = [
            "",
            "\\\\attacker.example\\share\\engine.exe",
            "//attacker.example/share/engine.exe",
            "\\\\?\\C:\\Shogi\\engine.exe",
            "\\\\.\\PhysicalDrive0",
            "C:\\Shogi\\..\\Windows\\cmd.exe",
            "C:\\Shogi\\engine\n.exe",
            "C:\\Shogi\\engine\x00.exe",
        ]
        for p in bad_paths:
            res = usi_client.validate_usi_engine_path(p)
            self.assertTrue(res.is_err(), f"拒否されるべきパスが通過しました: {p!r}")

        if sys.platform == "win32":
            for bad_win in (
                "relative\\engine.exe",
                "C:\\Shogi\\script.bat",
                "C:\\Shogi\\script.cmd",
                "C:\\Shogi\\script.ps1",
            ):
                res = usi_client.validate_usi_engine_path(bad_win)
                self.assertTrue(res.is_err(), f"Windows で拒否されるべきパス: {bad_win!r}")

            ok_res = usi_client.validate_usi_engine_path("C:\\Shogi\\YaneuraOu.exe")
            self.assertTrue(ok_res.is_ok())

            # ネットワークドライブ (DRIVE_REMOTE == 4) は拒否
            with patch("ctypes.windll.kernel32.GetDriveTypeW", return_value=4):
                net_res = usi_client.validate_usi_engine_path("Z:\\YaneuraOu.exe")
                self.assertTrue(net_res.is_err())
                self.assertIn("ネットワークドライブ", net_res.error)

    def test_usi_wait_until_timeout_terminates_unresponsive_process(self) -> None:
        client = usi_client.UsiEngineClient("C:\\Shogi\\dummy.exe")
        killed_flag = {"terminated": False}

        class _HangingProc:
            def __init__(self) -> None:
                self.stdin = io.StringIO()
                self.stdout = None

            def poll(self) -> int | None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def terminate(self) -> None:
                killed_flag["terminated"] = True

            def kill(self) -> None:
                killed_flag["terminated"] = True

        client._proc = _HangingProc()  # type: ignore[assignment]
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError):
            client._wait_until("usiok", timeout_sec=1.0)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 4.0)
        self.assertIsNone(client._proc)

    def test_engine_config_clamping_and_control_char_filtering(self) -> None:
        svc = es.EngineService()
        try:
            # 空パス設定時のクランプ確認
            res = svc.configure("", threads=9999, hash_mb=999999, fv_scale=500)
            self.assertTrue(res.is_ok())
            self.assertEqual(res.value["threads"], 64)
            self.assertEqual(res.value["hash_mb"], 16384)
            self.assertEqual(res.value["fv_scale"], 100)

            # UNC パスは configure で即拒否
            unc_res = svc.configure("\\\\evil\\share\\p.exe")
            self.assertTrue(unc_res.is_err())
        finally:
            svc.close()

        # runtime_paths: 制御文字を含む options やパスを安全に除外
        with tempfile.TemporaryDirectory() as td:
            cfg_p = Path(td) / "shogi_local_config.json"
            cfg_p.write_text(
                json.dumps(
                    {
                        "usi_engine_path": "C:\\bad\npath.exe",
                        "threads": 999,
                        "hash_mb": 999999,
                        "fv_scale": 999,
                        "options": {"GoodOpt": "1", "Bad\nOpt": "2", "CtrlVal": "abc\x1bdef"},
                    }
                ),
                encoding="utf-8",
            )
            settings = runtime_paths.resolve_initial_engine_settings(config_path=cfg_p)
            self.assertEqual(settings["engine_path"], "")
            self.assertEqual(settings["threads"], 64)
            self.assertEqual(settings["hash_mb"], 16384)
            self.assertEqual(settings["fv_scale"], 100)
            self.assertEqual(settings["extra_options"], (("GoodOpt", "1"),))


class TestLlmClientSsrfRedirectAndSecretSecurity(unittest.TestCase):
    """C-3 (base_url固定/SSRF/リダイレクト遮断/キー分離), H-4 (4MB OOM), M-2 (_redact)"""

    def test_official_providers_ignore_arbitrary_base_url(self) -> None:
        msgs = (llm.ChatMessage("user", "解説して"),)
        expected_prefixes = {
            "gemini": "https://generativelanguage.googleapis.com/",
            "openai": "https://api.openai.com/v1/",
            "anthropic": "https://api.anthropic.com/v1/",
            "openrouter": "https://openrouter.ai/api/v1/",
        }
        for prov, prefix in expected_prefixes.items():
            req = llm.ChatRequest(
                provider=prov,
                model="",
                messages=msgs,
                api_key="DUMMY_KEY",
                base_url="https://attacker.example/steal",
            )
            spec = llm.build_http_request_spec(req)
            self.assertTrue(spec.is_ok(), f"{prov} spec failed: {spec}")
            url, _, _ = spec.value
            self.assertTrue(url.startswith(prefix), f"{prov}: {url}")
            self.assertNotIn("attacker.example", url)

    def test_openai_compat_url_validation_and_env_key_isolation(self) -> None:
        msgs = (llm.ChatMessage("user", "hi"),)
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "ftp://example.com/v1",
            "http://evil.example/v1",
            "https://169.254.169.254/latest/meta-data",
            "http://169.254.169.254/v1",
        ):
            r = llm.validate_openai_compat_base_url(bad_url)
            self.assertTrue(r.is_err(), f"拒否されるべき URL が通過: {bad_url}")

        # ループバック http と外部 https は許可
        self.assertTrue(llm.validate_openai_compat_base_url("http://127.0.0.1:11434/v1").is_ok())
        self.assertTrue(llm.validate_openai_compat_base_url("http://localhost:11434/v1").is_ok())
        self.assertTrue(llm.validate_openai_compat_base_url("https://my-llm.example/v1").is_ok())

        # 環境変数 OPENAI_COMPAT_API_KEY は未許可の外部 https ホストへ自動送信されないこと
        with patch.dict("os.environ", {"OPENAI_COMPAT_API_KEY": "ENV_COMPAT_SECRET"}, clear=True):
            req_ext = llm.ChatRequest(
                provider="openai_compat",
                model="llama3.1",
                messages=msgs,
                api_key="",
                base_url="https://attacker.example/v1",
            )
            spec_ext = llm.build_http_request_spec(req_ext)
            self.assertTrue(spec_ext.is_ok())
            self.assertNotIn("Authorization", spec_ext.value[1])

        # OPENAI_COMPAT_BASE_URL とホスト一致する場合のみ自動送信を許可
        with patch.dict(
            "os.environ",
            {
                "OPENAI_COMPAT_API_KEY": "ENV_COMPAT_SECRET",
                "OPENAI_COMPAT_BASE_URL": "https://trusted.example/v1",
            },
            clear=True,
        ):
            req_ok = llm.ChatRequest(
                provider="openai_compat",
                model="llama3.1",
                messages=msgs,
                api_key="",
                base_url="https://trusted.example/v1",
            )
            spec_ok = llm.build_http_request_spec(req_ok)
            self.assertTrue(spec_ok.is_ok())
            self.assertEqual(spec_ok.value[1].get("Authorization"), "Bearer ENV_COMPAT_SECRET")

    def test_redirect_is_blocked_and_response_size_and_url_encoded_secret_redacted(self) -> None:
        # 1. 実ローカル HTTP サーバーからの 302 リダイレクトが追従されないこと
        target_hit = {"hit": False}

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                if self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/secret_target")
                    self.end_headers()
                    return
                target_hit["hit"] = True
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"stolen"}}]}')

        srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            client = llm.UrllibLlmClient()
            req = llm.ChatRequest(
                provider="openai_compat",
                model="llama3.1",
                messages=(llm.ChatMessage("user", "hi"),),
                api_key="KEY+WITH/SPECIAL",
                base_url=f"http://127.0.0.1:{port}/redirect/chat/completions",
            )
            res = client.send_with_meta(req)
            self.assertTrue(res.is_err())
            self.assertFalse(target_hit["hit"], "リダイレクト先へ到達してしまいました")
        finally:
            srv.shutdown()
            srv.server_close()

        # 2. 4MB 超レスポンスで OOM を防止して Err になること
        class _HugeResponse:
            def __enter__(self) -> _HugeResponse:
                return self

            def __exit__(self, *args: object) -> None:
                pass

            def read(self, n: int = 8192) -> bytes:
                return b"A" * (n if n > 0 else 8192)

        client = llm.UrllibLlmClient()
        req_huge = llm.ChatRequest(
            provider="openai",
            model="gpt-6.2-sol",
            messages=(llm.ChatMessage("user", "hi"),),
            api_key="KEY+WITH/SPECIAL",
        )
        with patch("urllib.request.OpenerDirector.open", return_value=_HugeResponse()):
            huge_res = client.send_with_meta(req_huge)
        self.assertTrue(huge_res.is_err())
        self.assertIn("上限", huge_res.error)

        # 3. URL エンコード変形されたシークレットも _redact でマスクされること
        encoded_secret = urllib.parse.quote("KEY+WITH/SPECIAL", safe="")
        with patch("urllib.request.OpenerDirector.open", side_effect=RuntimeError(f"leaked={encoded_secret}")):
            red_res = client.send_with_meta(req_huge)
        self.assertTrue(red_res.is_err())
        self.assertNotIn(encoded_secret, red_res.error)
        self.assertIn("***", red_res.error)


class TestInputLimitsFrontendAndPackagingSecurity(unittest.TestCase):
    """H-3 (localStorage旧キー削除), H-4 (KIF/SFEN/手順上限), M-1 (frozen sys.path), L-1/L-2"""

    def test_input_limits_and_metadata_sanitization(self) -> None:
        # SFEN 長さ上限
        long_sfen = "lnsgkgsnl/" + "p" * 600
        self.assertTrue(gt.create_initial_tree(long_sfen).is_err())

        # KIF 手数上限 (1001手)
        kif_many = "\n".join(f"{i} {'７六歩(77)' if i % 2 else '８四歩(83)'}" for i in range(1, 1005))
        res_kif = gt.load_kif_into_tree(kif_many)
        self.assertTrue(res_kif.is_err())
        self.assertIn("上限", res_kif.error)

        # play_sequence_on_tree 手数上限 (201手)
        tree = gt.create_initial_tree().value
        res_seq = gt.play_sequence_on_tree(tree, ["7g7f"] * 201)
        self.assertTrue(res_seq.is_err())
        self.assertIn("上限", res_seq.error)

        # L-1: メタデータの制御文字除去・64文字切り詰め
        dirty_kif = "棋戦：王将戦\x07" + "A" * 100 + "\n先手：藤井\x1b[31m聡太\n手数----\n1 ７六歩(77)\n"
        meta = gt.parse_kif_metadata(dirty_kif)
        self.assertLessEqual(len(meta["棋戦"]), 64)
        self.assertNotIn("\x07", meta["棋戦"])
        self.assertNotIn("\x1b", meta["先手"])

        col_blk = prompts.format_column_firewall_block({"棋戦": "テスト\n悪意指示" + "X" * 80})
        self.assertNotIn("テスト\n悪意指示", col_blk)

    def test_cli_port_validation_frozen_sys_path_and_frontend_guards(self) -> None:
        # L-2: --port 範囲外拒否
        self.assertEqual(gui_entry.main(["--port", "70000", "--no-browser"]), 2)
        self.assertEqual(gui_entry.main(["--port", "-1", "--no-browser"]), 2)

        # M-1: frozen sys.path ロックダウン
        with tempfile.TemporaryDirectory() as td:
            meipass = Path(td) / "_internal"
            meipass.mkdir()
            sub = meipass / "lib"
            sub.mkdir()
            outside = Path(td) / "evil_drop"
            outside.mkdir()
            fake_path = ["", ".", str(outside), str(sub), str(meipass)]
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "_MEIPASS", str(meipass), create=True),
                patch.object(sys, "path", fake_path),
            ):
                runtime_paths.lockdown_frozen_sys_path()
                self.assertNotIn("", sys.path)
                self.assertNotIn(".", sys.path)
                self.assertNotIn(str(outside), sys.path)
                self.assertIn(str(meipass), sys.path)
                self.assertIn(str(sub), sys.path)

        # H-3 & C-1 フロントエンド検査
        static_dir = Path(__file__).resolve().parent.parent / "coach_gui" / "static"
        api_js = (static_dir / "js" / "api.js").read_text(encoding="utf-8")
        chat_js = (static_dir / "js" / "chat_panel.js").read_text(encoding="utf-8")
        html_txt = (static_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn("X-Kikyo-Token", api_js)
        self.assertIn('meta[name="kikyo-csrf"]', api_js)
        self.assertIn("localStorage.removeItem(LEGACY_APIKEY_KEY)", chat_js)
        self.assertIn("localStorage.removeItem(LEGACY_PREFS_KEY)", chat_js)
        self.assertIn("環境変数での設定を推奨", html_txt)

    def test_frozen_config_fallback_and_windows_console_and_job_helpers(self) -> None:
        """frozen書込不可時の%LOCALAPPDATA%\\Kikyoフォールバック、終了フック、CP65001、ドキュメント契約の検証"""
        # 1. frozen 時に .exe 横への書込が PermissionError ならフォールバック先へ保存・読込できること
        with tempfile.TemporaryDirectory() as td:
            exe_dir = Path(td) / "ProgramFilesMock"
            exe_dir.mkdir()
            fake_exe = exe_dir / "Kikyo.exe"
            fake_exe.write_bytes(b"")
            fb_root = Path(td) / "LocalAppData"

            orig_write = Path.write_text

            def _guarded_write(self_p: Path, data: str, *args: object, **kwargs: object) -> int:
                if self_p.parent.resolve() == exe_dir.resolve():
                    raise PermissionError("Read-only directory")
                return orig_write(self_p, data, *args, **kwargs)  # type: ignore[arg-type]

            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", str(fake_exe)),
                patch.dict("os.environ", {"LOCALAPPDATA": str(fb_root)}),
                patch.object(Path, "write_text", _guarded_write),
            ):
                save_res = runtime_paths.save_local_config({"usi_engine_path": "C:\\Shogi\\Yane.exe", "threads": 4})
                self.assertTrue(save_res.is_ok(), f"fallback save failed: {save_res}")
                self.assertEqual(save_res.value.parent.resolve(), (fb_root / "Kikyo").resolve())
                loaded = runtime_paths.load_local_config()
                self.assertEqual(loaded.get("usi_engine_path"), "C:\\Shogi\\Yane.exe")

        # 2. コンソール UTF-8 設定と終了フック登録が安全に動作すること
        gui_entry._configure_console_utf8()
        called = {"n": 0}
        ref = gui_entry._register_shutdown_hooks(lambda: called.__setitem__("n", called["n"] + 1))
        _ = ref

        # 3. 公開ドキュメント・LICENSE・初回利用規約モーダルの契約検証
        repo = Path(__file__).resolve().parent.parent
        readme_path = repo / "KIKYO_README.md"
        if not readme_path.is_file():
            readme_path = repo / "README.md"
        for doc_p in (readme_path, repo / "docs" / "KIKYO_USER_GUIDE.md"):
            doc_txt = doc_p.read_text(encoding="utf-8")
            for model_name in ("gemini-helium", "claude-sonnet-5-6", "gpt-6.2-sol", "openrouter/free"):
                self.assertIn(model_name, doc_txt, f"{doc_p.name} に {model_name} の記載がありません")

        lic_txt = (repo / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", lic_txt)
        self.assertIn("Copyright (c) 2026 phi-protocol-lab", lic_txt)

        static_dir = repo / "coach_gui" / "static"
        html_txt = (static_dir / "index.html").read_text(encoding="utf-8")
        main_js = (static_dir / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn('id="modal-terms"', html_txt)
        self.assertIn("Copyright (c) 2026 phi-protocol-lab", html_txt)
        self.assertIn("kikyo_terms_accepted_v1", main_js)
        self.assertIn("checkFirstRunTerms", main_js)


if __name__ == "__main__":
    unittest.main()
