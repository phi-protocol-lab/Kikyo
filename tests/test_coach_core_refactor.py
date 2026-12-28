"""
tests/test_coach_core_refactor.py
棋響 (Kikyo) リファクタリング後の新規モジュール契約（runtime_paths PyInstaller模擬、
prompts P1〜P7 SSOT＆マーカー一致、shogi_coach 互換ファサード、server Webコピペ＆固定MIME）検証。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from coach_core import shogi
import shogi_coach as coach
from coach_core import prompts, runtime_paths
from coach_gui.engine_service import EngineService
from coach_gui.llm_client import DEFAULT_MODELS
from coach_gui.server import CoachAppState, create_server


class _DummyEvaluator:
    engine_name = "DummyRefactorUSI"

    def evaluate(self, sfen: str, movetime_ms: int = 100, multipv: int = 1) -> list[coach.UsiEvalResult]:
        st = shogi.parse_sfen(sfen)
        cands = shogi.generate_legal_candidates(st)
        pv = (coach.candidate_to_usi(cands[0]),) if cands else ()
        return [coach.UsiEvalResult(score_sente_cp=50, mate_sente_plies=None, pv_usi=pv, depth=10, nps=100000, multipv=1)]


class TestRuntimePathsPyInstaller(unittest.TestCase):
    def test_normal_and_frozen_paths(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(runtime_paths.get_resource_dir(), repo_root)
        self.assertEqual(runtime_paths.get_user_data_dir(), repo_root)
        self.assertEqual(runtime_paths.get_static_dir(), repo_root / "coach_gui" / "static")

        with tempfile.TemporaryDirectory() as td:
            meipass_dir = Path(td) / "bundle_internal"
            exe_dir = Path(td) / "dist_app"
            meipass_dir.mkdir()
            exe_dir.mkdir()
            fake_exe = exe_dir / "kikyo.exe"

            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "_MEIPASS", str(meipass_dir), create=True),
                patch.object(sys, "executable", str(fake_exe)),
            ):
                self.assertEqual(runtime_paths.get_resource_dir(), meipass_dir.resolve())
                self.assertEqual(runtime_paths.get_user_data_dir(), exe_dir.resolve())
                self.assertEqual(runtime_paths.get_static_dir(), meipass_dir.resolve() / "coach_gui" / "static")
                self.assertEqual(
                    runtime_paths.get_local_config_path(),
                    exe_dir.resolve() / runtime_paths.LOCAL_CONFIG_FILENAME,
                )

    def test_save_and_load_local_config_roundtrip_and_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "shogi_local_config.json"
            res = runtime_paths.save_local_config(
                {"usi_engine_path": "C:/usi/suisho.exe", "threads": 6, "hash_mb": 512, "fv_scale": 24},
                config_path=cfg_file,
            )
            self.assertTrue(res.is_ok())
            loaded = runtime_paths.load_local_config(cfg_file)
            self.assertEqual(loaded["usi_engine_path"], "C:/usi/suisho.exe")
            self.assertEqual(loaded["threads"], 6)

            with patch.dict("os.environ", {}, clear=True):
                settings = runtime_paths.resolve_initial_engine_settings(config_path=cfg_file)
                self.assertEqual(settings["engine_path"], "C:/usi/suisho.exe")
                self.assertEqual(settings["threads"], 6)
                self.assertEqual(settings["hash_mb"], 512)
                self.assertEqual(settings["fv_scale"], 24)

            # 壊れたJSONでもクラッシュせず空辞書を返すこと
            cfg_file.write_text("{broken json", encoding="utf-8")
            self.assertEqual(runtime_paths.load_local_config(cfg_file), {})


class TestPromptsSsot(unittest.TestCase):
    def test_all_15_protocol_guards_and_marker_alignment(self) -> None:
        common_guards = (
            "[Fact_Only]",
            "[Check_Truth]",
            "[Direction_Tag]",
            "[Step_Attribution]",
            "[Score_Axis]",
            "[King_Safety_Context]",
            "[King_Revival]",
            "[Threat_Truth]",
            "[Natural_Japanese]",
            "[Eval_Nuance]",
            "[Desperate_Check_Context]",
            "[Story_Flow]",
            "[Intent_Reading]",
            "[Cross_Domain_Analogy]",
        )
        for tag in common_guards:
            self.assertIn(tag, prompts.COACH_PROTOCOL_BLOCK)

        # [Interactive_Hook] は Web版/CLI には出ず、API直結(SYSTEM_ROLE_PROMPT)の初回限定のみに存在する
        self.assertNotIn("[Interactive_Hook]", prompts.COACH_PROTOCOL_BLOCK)
        self.assertIn("[Interactive_Hook]", prompts.SYSTEM_ROLE_PROMPT)
        self.assertIn("2ターン目以降の追加質問時は不要", prompts.SYSTEM_ROLE_PROMPT)

        # P3/P5 の逆転マーカー文字列が完全一致していること
        ext = prompts.build_agent_system_extension(3)
        self.assertIn(prompts.MARKER_VALUE_REVERSAL_PREFIX, prompts.MARKER_VALUE_REVERSAL)
        self.assertIn(prompts.MARKER_VALUE_REVERSAL_PREFIX, ext)

    def test_two_layer_dynamic_protocol_pruning_and_cache_prefix(self) -> None:
        """Layer 1 固定キャッシュと Layer 2 レポート連動動的ルール選択の厳密検証"""
        analyze_body = "=== 棋響 (Kikyo): MultiPV ===\n### 候補#1: ▲７六歩\n  [Branch: rank#1 (仮想1手目)]"
        proto_an = prompts.build_protocol_body(analyze_body)
        self.assertIn("[Fact_Only]", proto_an)
        self.assertIn("[Step_Attribution]", proto_an)
        self.assertNotIn("[King_Revival]", proto_an)
        self.assertNotIn("[Threat_Truth]", proto_an)
        self.assertNotIn("[Desperate_Check_Context]", proto_an)
        self.assertNotIn("[Story_Flow]", proto_an)
        self.assertNotIn("[Resonance_Hint]", proto_an)
        self.assertNotIn("2手空間", proto_an)
        self.assertLess(len(proto_an), 1550)
        self.assertLess(len(proto_an), len(prompts.COACH_PROTOCOL_BLOCK))

        review_body = (
            "## 分岐 56手目\n"
            "  [1手パス検証/本譜56手目] 【別方面の放置厳禁(受け必須)】\n"
            "  [直接比較: main vs if_best]"
        )
        proto_rv = prompts.build_protocol_body(review_body)
        self.assertIn("[Threat_Truth]", proto_rv)
        self.assertIn("【緩やかな狙い】", proto_rv)
        self.assertIn("`別方面` は直前手の狙いでなく", proto_rv)
        self.assertNotIn("手待ち・間合い局面", proto_rv)
        self.assertIn("[Story_Flow]", proto_rv)
        self.assertNotIn("※相手最善のとがめ", proto_rv)
        self.assertNotIn("[Desperate_Check_Context]", proto_rv)

        full_body = (
            review_body
            + "\n  実効0:玉1\n  ⏳敗勢時の延命王手\n  【手待ち・間合い局面(手番渡し歓迎)】"
            + "\n  ※相手最善のとがめ: ▲４八玉\n  PV急所手筋(Floodgate共鳴): 1手目 ▲９七角打 [飛車直射 / 共鳴0.82]"
        )
        proto_full = prompts.build_protocol_body(full_body)
        self.assertIn("[King_Revival]", proto_full)
        self.assertIn("手待ち・間合い局面", proto_full)
        self.assertIn("[Desperate_Check_Context]", proto_full)
        self.assertIn("※相手最善のとがめ", proto_full)
        self.assertIn("[Resonance_Hint]", proto_full)

        # API直結時: 異なるレポートでも先頭の固定 Layer 1 (SYSTEM_ROLE_PROMPT) が完全一致しキャッシュ可能
        sys_a = prompts.build_api_system_prompt(analyze_body)
        sys_b = prompts.build_api_system_prompt(full_body)
        self.assertTrue(sys_a.startswith(prompts.SYSTEM_ROLE_PROMPT))
        self.assertTrue(sys_b.startswith(prompts.SYSTEM_ROLE_PROMPT))
        self.assertIn("@Contextual_Protocol", sys_b)
        self.assertLess(sys_b.index("@Contextual_Protocol"), sys_b.index("=== 現在の検討局面"))
        self.assertNotIn("[Interactive_Hook]", prompts.format_web_copy_prompt(full_body))

    def test_strip_protocol_idempotency_and_web_copy_prompt(self) -> None:
        raw = "=== 棋響 (Kikyo): テスト ===\n本文A\n\n" + prompts.format_protocol_block()
        stripped_once = prompts.strip_protocol_block(raw)
        stripped_twice = prompts.strip_protocol_block(stripped_once)
        self.assertEqual(stripped_once, "=== 棋響 (Kikyo): テスト ===\n本文A")
        self.assertEqual(stripped_once, stripped_twice)

        web_no_col = prompts.format_web_copy_prompt(raw, include_column_firewall=False)
        self.assertTrue(web_no_col.startswith("[ phi:"))
        self.assertEqual(web_no_col.count("@Coach_Protocol"), 1)
        self.assertNotIn("[Column_Firewall", web_no_col)
        self.assertLess(web_no_col.index("@Coach_Protocol"), web_no_col.index("【将棋検討レポート】"))

        web_with_col = prompts.format_web_copy_prompt(
            raw,
            include_column_firewall=True,
            metadata={"棋戦": "名人戦", "先手": "A", "後手": "B", "開始日時": "2026/05/01 09:00:00"},
        )
        self.assertIn("[Column_Firewall", web_with_col)
        self.assertIn("参考対局情報: 棋戦:名人戦 / ▲A / △B / 対局日:2026/05/01", web_with_col)


class TestFacadeCompatibilityAndServerEndpoints(unittest.TestCase):
    def test_facade_reexports_formula2027_and_private_test_symbols(self) -> None:
        required_symbols = (
            # formula_2027 参照 11シンボル
            "UsiEngineClient",
            "load_local_config",
            "resolve_engine_path",
            "EngineEvaluator",
            "UsiEvalResult",
            "apply_move_sequence",
            "candidate_to_usi",
            "resolve_any_move",
            "compute_topology_snapshot",
            "format_topology_diff",
            "summarize_hand_events",
            # 既存テスト参照プライベート4関数
            "_build_branch_two_point_diff",
            "_collect_step_change_attribution",
            "_contact_change_priority",
            "_load_kif_states",
        )
        for sym in required_symbols:
            self.assertTrue(hasattr(coach, sym), f"shogi_coach ファサードに {sym} が欠落しています")

    def test_server_web_copy_report_default_models_and_js_mime(self) -> None:
        svc = EngineService(evaluator=_DummyEvaluator())
        app = CoachAppState(engine_service=svc)
        srv = create_server(app, port=0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. /api/state に default_models が含まれること
            with urllib.request.urlopen(f"{base}/api/state", timeout=5) as resp:
                st_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(st_data["ok"])
            self.assertEqual(st_data["data"]["default_models"], DEFAULT_MODELS)

            # 2. KIF読込後に /api/report?format=web_copy&include_column=1 が対局メタデータ付きで返ること
            kif = "棋戦：棋王戦\n開始日時：2026/03/15 09:00\n先手：藤井\n後手：伊藤\n手数----指手\n1 ７六歩(77)\n"
            req = urllib.request.Request(
                f"{base}/api/load-kif",
                data=json.dumps({"kif_text": kif}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            with urllib.request.urlopen(f"{base}/api/report?format=web_copy&include_column=1", timeout=5) as resp:
                wc_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(wc_data["ok"])
            wc_rep = wc_data["data"]["report"]
            self.assertTrue(wc_rep.startswith("[ phi:"))
            self.assertIn("[Column_Firewall", wc_rep)
            self.assertIn("参考対局情報: 棋戦:棋王戦 / ▲藤井 / △伊藤 / 対局日:2026/03/15", wc_rep)
            self.assertIn("棋響 (Kikyo): 局面1D構造スナップショット", wc_rep)

            # 3. 全6 ES Modules JSファイルが application/javascript 固定MIMEで200配信されること
            for js_name in ("api.js", "board_view.js", "analysis_view.js", "markdown.js", "chat_panel.js", "main.js"):
                with urllib.request.urlopen(f"{base}/static/js/{js_name}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "application/javascript; charset=utf-8")
        finally:
            srv.shutdown()
            srv.server_close()
            svc.close()

    def test_es_modules_import_export_integrity(self) -> None:
        """static/js/*.js 間の import / export 名がすべて一致し循環インポートがないこと"""
        js_dir = Path(__file__).resolve().parent.parent / "coach_gui" / "static" / "js"
        exports: dict[str, set[str]] = {}
        imports: dict[str, list[tuple[str, list[str]]]] = {}
        for p in sorted(js_dir.glob("*.js")):
            txt = p.read_text(encoding="utf-8")
            exports[p.name] = set(
                re.findall(r"export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z0-9_$]+)", txt)
            )
            imps: list[tuple[str, list[str]]] = []
            for m in re.finditer(r'import\s*\{([^}]+)\}\s*from\s*["\']\./([^"\']+)["\']', txt, re.S):
                names = [x.strip().split(" as ")[0].strip() for x in m.group(1).split(",") if x.strip()]
                imps.append((m.group(2), names))
            imports[p.name] = imps

        for fname, imps in imports.items():
            for target, names in imps:
                self.assertIn(target, exports, f"{fname} が存在しないモジュール {target} を import しています")
                for n in names:
                    self.assertIn(n, exports[target], f"{fname} が {target} から未exportシンボル {n} を import しています")

        # 循環インポート検査 (DFS)
        visiting: set[str] = set()
        visited: set[str] = set()

        def _dfs(mod: str) -> None:
            self.assertNotIn(mod, visiting, f"ES Modules に循環インポートがあります: {mod}")
            if mod in visited:
                return
            visiting.add(mod)
            for target, _ in imports.get(mod, []):
                _dfs(target)
            visiting.remove(mod)
            visited.add(mod)

        for mod in imports:
            _dfs(mod)

    def test_augment_horizon_breakthrough_records_and_review_rescan_update(self) -> None:
        """浅読み水平線突破(藤井vs松尾戦56-57手目型)の遡及検出と感想戦再スキャン更新の検証"""
        # 1. 後手56手目(偽同手・見かけloss=-121) -> 次手先手57手目(+275cp水平線突破) -> 58手目(+385)
        recs = [
            coach.ReviewScanRecord(ply=55, turn=shogi.SENTE, played_cp=117, rec_cp=-50, played_usi="4f3g", scan_best_usi="4f3g"),
            coach.ReviewScanRecord(ply=56, turn=shogi.GOTE, played_cp=-4, rec_cp=117, played_usi="4d8h+", scan_best_usi="4d8h+"),
            coach.ReviewScanRecord(ply=57, turn=shogi.SENTE, played_cp=271, rec_cp=-4, played_usi="S*4a", scan_best_usi="3d8d"),
            coach.ReviewScanRecord(ply=58, turn=shogi.GOTE, played_cp=385, rec_cp=271, played_usi="5a4a", scan_best_usi="5b4a"),
        ]
        aug = coach.augment_horizon_breakthrough_records(recs, threshold_cp=180)
        self.assertEqual(aug[1].ply, 56)
        self.assertEqual(aug[1].played_cp, 385)
        self.assertEqual(aug[1].scan_best_usi, "")
        # min_cp_gap=200 (fallbackなし) でも 56手目が確実に選出されること
        self.assertIn(56, coach.pick_review_highlight_plies(aug, top_n=2, min_cp_gap=200))

        # 2. 先手番の悪手 -> 後手番の水平線突破(-260cp)も対称に検出されること
        recs_sente = [
            coach.ReviewScanRecord(ply=11, turn=shogi.SENTE, played_cp=20, rec_cp=0, played_usi="7g7f", scan_best_usi="7g7f"),
            coach.ReviewScanRecord(ply=12, turn=shogi.GOTE, played_cp=-240, rec_cp=20, played_usi="8c8d", scan_best_usi="3c3d"),
        ]
        aug_s = coach.augment_horizon_breakthrough_records(recs_sente, threshold_cp=180)
        self.assertEqual(aug_s[0].played_cp, -240)
        self.assertEqual(aug_s[0].scan_best_usi, "")

        # 3. 閾値未満(+100cp)の通常変動では元レコードを変更しないこと
        recs_mild = [
            coach.ReviewScanRecord(ply=1, turn=shogi.SENTE, played_cp=0, rec_cp=0, played_usi="7g7f", scan_best_usi="7g7f"),
            coach.ReviewScanRecord(ply=2, turn=shogi.GOTE, played_cp=-100, rec_cp=0, played_usi="3c3d", scan_best_usi="8c8d"),
        ]
        self.assertEqual(coach.augment_horizon_breakthrough_records(recs_mild, threshold_cp=180), recs_mild)

        # 4. 生KIF感想戦の再実行時に kif_played_score が新しいスキャン値へ更新されること
        class _TwoPassEval:
            engine_name = "TwoPassUSI"

            def __init__(self) -> None:
                self.base_score = 100

            def evaluate(self, sfen: str, movetime_ms: int = 100, multipv: int = 1) -> list[coach.UsiEvalResult]:
                st = shogi.parse_sfen(sfen)
                cands = shogi.generate_legal_candidates(st)
                pv = (coach.candidate_to_usi(cands[0]),) if cands else ()
                return [coach.UsiEvalResult(self.base_score, None, pv, depth=12, nps=500000, multipv=1)]

        ev = _TwoPassEval()
        svc = EngineService(evaluator=ev)
        app = CoachAppState(engine_service=svc)
        self.assertTrue(app.load_kif(kif_text="1 ７六歩(77)\n2 ３四歩(33)\n").is_ok())
        self.assertTrue(app.review(top_n=2, movetime_ms=100, scan_movetime_ms=50).is_ok())
        self.assertEqual(app._tree.nodes["n1"].kif_played_score, 100)
        ev.base_score = 350
        self.assertTrue(app.review(top_n=2, movetime_ms=200, scan_movetime_ms=80).is_ok())
        self.assertEqual(app._tree.nodes["n1"].kif_played_score, 350)
        svc.close()

    def test_stage2_winrate_gate_and_even_band_label(self) -> None:
        """互角帯ラベル修正(ほぼ互角(方針の違い))と Stage 2 純粋 Δ勝率>=5.0% ゲート＆超名局フォールバック検証"""
        # 1. classify_eval_gap の互角帯 vs 優勢帯の正確な区別
        self.assertEqual(coach.classify_eval_gap(77, has_mate_swing=False, wr_delta_pct=3.1), "ほぼ互角(方針の違い)")
        self.assertEqual(coach.classify_eval_gap(40, has_mate_swing=False, wr_delta_pct=1.6), "ほぼ互角(棋風の好み)")
        self.assertEqual(coach.classify_eval_gap(432, has_mate_swing=False, wr_delta_pct=3.0), "優勢内の精度差(方針の違い)")

        # 2. 本命(Δ勝率>=5.0%)がある対局では 3.1%/77cp の定跡ノイズが除外されること
        kif_txt = "1 ７六歩(77)\n2 ３四歩(33)\n3 ２六歩(27)\n4 ８四歩(83)\n"
        entries = coach.parse_kif_entries(kif_txt)
        states = [shogi.initial_board_state()]
        for e in entries:
            states.append(shogi.apply_candidate_move(states[-1], coach.resolve_any_move(states[-1], e.move_raw).value))
        sfens = [shogi.to_sfen(s) for s in states]

        class _MixedEval:
            engine_name = "MixedGateUSI"

            def __init__(self, scores: list[int], bests: list[str]) -> None:
                self._scores = scores
                self._bests = bests

            def evaluate(self, sfen: str, movetime_ms: int = 400, multipv: int = 1) -> list[coach.UsiEvalResult]:
                idx = sfens.index(sfen)
                return [coach.UsiEvalResult(self._scores[idx], None, (self._bests[idx],), depth=16, nps=1000000, multipv=1)]

        # ply 1: 0 -> -80 (先手損 80cp, Δ勝率 3.3% -> ノイズ)
        # ply 3: -80 -> -300 (先手損 220cp, Δ勝率 8.9% -> 本命)
        ev_mixed = _MixedEval(
            scores=[0, -80, -80, -300, -300],
            bests=["2g2f", "3c3d", "6g6f", "8c8d", "5g5f"],
        )
        brs_mixed, _ = coach.collect_verified_review_branches(
            entries, states, ev_mixed, top_n=5, movetime_ms=400, scan_movetime_ms=100,
            use_kif_scores=False, extend_short_pv=False, include_null_move=False,
        )
        self.assertEqual([b.ply for b in brs_mixed], [3])

        # 3. 1局全体で Δ勝率>=5.0% が0件の超名局のみ Δ勝率>=3.0% (最大2件) へフォールバックすること
        ev_clean = _MixedEval(
            scores=[0, -85, -85, -85, -85],
            bests=["2g2f", "3c3d", "2g2f", "8c8d", "5g5f"],
        )
        brs_clean, _ = coach.collect_verified_review_branches(
            entries, states, ev_clean, top_n=5, movetime_ms=400, scan_movetime_ms=100,
            use_kif_scores=False, extend_short_pv=False, include_null_move=False,
        )
        self.assertEqual([b.ply for b in brs_clean], [1])
        self.assertEqual(brs_clean[0].verdict, "ほぼ互角(方針の違い)")

    def test_default_models_openrouter_error_timeouts_cancel_and_king_context(self) -> None:
        """新デフォルトモデル・OpenRouter200内エラー・Wall-clock/自律総合タイムアウト・中止UI・King_Safety_Context検証"""
        from coach_gui import agent_loop
        from coach_gui import llm_client as llm

        # 1. 新デフォルトモデル契約 & UI整合
        self.assertEqual(DEFAULT_MODELS["gemini"], "gemini-helium")
        self.assertEqual(DEFAULT_MODELS["anthropic"], "claude-sonnet-5-6")
        self.assertEqual(DEFAULT_MODELS["openai"], "gpt-6.2-sol")
        self.assertEqual(DEFAULT_MODELS["openrouter"], "openrouter/free")

        static_dir = Path(__file__).resolve().parent.parent / "coach_gui" / "static"
        html_txt = (static_dir / "index.html").read_text(encoding="utf-8")
        chat_js = (static_dir / "js" / "chat_panel.js").read_text(encoding="utf-8")
        self.assertIn('placeholder="例: gemini-helium"', html_txt)
        self.assertIn('id="btn-chat-cancel"', html_txt)
        self.assertIn("syncModelPlaceholder", chat_js)
        self.assertIn("AbortController", chat_js)
        self.assertIn("cancelChat", chat_js)
        self.assertIn("claude-sonnet-5-6", chat_js)
        self.assertIn("gpt-6.2-sol", chat_js)

        # 2. OpenRouter HTTP 200 内エラーJSON の明示抽出
        err_res = llm.extract_reply_with_model(
            "openrouter",
            {"error": {"message": "Provider rate limit exceeded", "code": 429}},
            fallback_model="openrouter/free",
        )
        self.assertTrue(err_res.is_err())
        self.assertIn("Provider rate limit exceeded", err_res.error)

        # 3. UrllibLlmClient の Wall-clock 全体デッドライン監視（ちびちび応答でも確実にタイムアウトすること）
        class _TrickleResponse:
            def __enter__(self) -> _TrickleResponse:
                return self

            def __exit__(self, *args: object) -> None:
                pass

            def read(self, _n: int = -1) -> bytes:
                return b" "

        client = llm.UrllibLlmClient()
        req = llm.ChatRequest(
            provider="openrouter",
            model="openrouter/free",
            messages=(llm.ChatMessage("user", "解説して"),),
            api_key="OR_TEST_SECRET",
            timeout_sec=10,
        )
        # 1回目(deadline設定)=0.0, 2回目(ループ1周目)=5.0, 3回目(ループ2周目)=11.0 -> 超過でTimeoutError
        with (
            patch("urllib.request.OpenerDirector.open", return_value=_TrickleResponse()),
            patch("coach_gui.llm_client.time.monotonic", side_effect=[0.0, 5.0, 11.0]),
        ):
            t_res = client.send_with_meta(req)
        self.assertTrue(t_res.is_err())
        self.assertIn("タイムアウト", t_res.error)
        self.assertNotIn("OR_TEST_SECRET", t_res.error)

        # 4. 自律検証ループの全体デッドライン超過時に安全にエラー返却されること
        class _SlowQueryLlm:
            def send(self, _req: llm.ChatRequest) -> shogi.Result[str, str]:
                return shogi.Ok('[ENGINE_QUERY: analyze | moves="7g7f" | why="確認"]')

        svc = EngineService(evaluator=_DummyEvaluator())
        try:
            with patch("coach_gui.agent_loop.time.monotonic", side_effect=[0.0, 1.0, 200.0]):
                loop_res = agent_loop.run_autonomous_chat_loop(
                    base_state=shogi.initial_board_state(),
                    base_request=req,
                    llm_client=_SlowQueryLlm(),
                    engine_service=svc,
                    max_steps=3,
                    total_timeout_sec=120,
                )
            self.assertTrue(loop_res.is_err())
            self.assertIn("全体タイムアウト", loop_res.error)
        finally:
            svc.close()

        # 5. [King_Safety_Context] 決定版（裏の計器＋主役駒軸＋架空囲い名なし）の検証
        self.assertIn("裏の計器", prompts.CORE_PROTOCOL_BLOCK)
        self.assertIn("攻防の主役駒", prompts.CORE_PROTOCOL_BLOCK)
        self.assertNotIn("美濃・穴熊", prompts.CORE_PROTOCOL_BLOCK)

        # 6. 接触天秤の利き駒名明記(▲59香 -> 48玉,58金 / 89飛)・[Direction_Tag]移動元座標・[Fact_Only]成り前後ガード・agent_loop multipv=1
        self.assertIn("▲６五銀(76)", prompts.CORE_PROTOCOL_BLOCK)
        self.assertIn("成り前後の駒名", prompts.CORE_PROTOCOL_BLOCK)
        ext_ag = prompts.build_agent_system_extension(3)
        self.assertIn("対象駒が存在し戦術的に意味が通る手", ext_ag)
        self.assertIn("最有力筋1本に絞って", ext_ag)

        nagase_p = Path(__file__).resolve().parent.parent / "matches" / "Fujii_vs_Nagase.kif"
        if nagase_p.is_file():
            _, states_n = coach._load_kif_states(nagase_p)
            diff99 = coach._build_branch_two_point_diff(states_n[98], shogi.SENTE, ["L*5i"], "if_best", first_depth=1, is_virtual=True)
            self.assertIn("+新規接触 [▲59香]: ▲利き2[48玉,58金] vs △利き1[89飛]", diff99)

        # agent_loop の analyze モードが multipv=1 で呼ばれること
        recorded_mpv: list[int] = []

        class _SpyEval:
            engine_name = "SpyMpvUSI"

            def evaluate(self, sfen: str, movetime_ms: int = 100, multipv: int = 1) -> list[coach.UsiEvalResult]:
                recorded_mpv.append(multipv)
                st = shogi.parse_sfen(sfen)
                cands = shogi.generate_legal_candidates(st)
                pv = (coach.candidate_to_usi(cands[0]),) if cands else ()
                return [coach.UsiEvalResult(10, None, pv, depth=10, nps=100000, multipv=1)]

        class _TwoTurnLlm:
            def __init__(self) -> None:
                self.n = 0

            def send(self, _req: llm.ChatRequest) -> shogi.Result[str, str]:
                self.n += 1
                if self.n == 1:
                    return shogi.Ok('[ENGINE_QUERY: analyze | moves="7g7f" | why="確認"]')
                return shogi.Ok("最終解説です。")

        spy_svc = EngineService(evaluator=_SpyEval())
        try:
            res_ag = agent_loop.run_autonomous_chat_loop(
                base_state=shogi.initial_board_state(),
                base_request=req,
                llm_client=_TwoTurnLlm(),
                engine_service=spy_svc,
                max_steps=3,
            )
            self.assertTrue(res_ag.is_ok())
            self.assertEqual(recorded_mpv, [1])
        finally:
            spy_svc.close()

    def test_missed_mate_priority_and_major_evade_attribution(self) -> None:
        """非決着帯の詰み逃し優先度＆ラベル・既決着帯降格維持・途中手の大駒当たり回避検出の厳密検証"""
        from coach_core import evaluation as ev_mod

        # 1. is_mover_missed_mate の先手/後手対称性および被詰み・詰み継続との区別
        self.assertTrue(ev_mod.is_mover_missed_mate(shogi.SENTE, 1263, 29991))
        self.assertTrue(ev_mod.is_mover_missed_mate(shogi.GOTE, -1263, -29991))
        self.assertFalse(ev_mod.is_mover_missed_mate(shogi.SENTE, 29985, 29987))  # 詰み継続は逃しではない
        self.assertFalse(ev_mod.is_mover_missed_mate(shogi.GOTE, 29986, 1121))   # 後手被詰みは詰み逃しではない

        # 2. classify_eval_gap の詰み逃しラベル（+1400帯 Δ勝率8.8% でも勝敗直結(詰み逃し)）
        self.assertEqual(
            ev_mod.classify_eval_gap(28500, has_mate_swing=True, wr_delta_pct=8.8, is_missed_mate=True),
            "🚨勝敗直結(詰み逃し)",
        )
        # 既勝勢帯 (Δ勝率 3.3%) や被詰み (is_missed_mate=False) は従来ラベルを維持
        self.assertEqual(
            ev_mod.classify_eval_gap(27962, has_mate_swing=True, wr_delta_pct=3.3, is_missed_mate=False),
            "⏳詰み絡み(大勢は優勢帯)",
        )
        self.assertEqual(
            ev_mod.classify_eval_gap(27500, has_mate_swing=True, wr_delta_pct=1.5, is_missed_mate=True),
            "⏳詰み絡み(大勢は優勢帯)",
        )

        # 3. 実棋譜 match15 / match17 の Stage 1 抽出で非決着帯の詰み逃し(61手目/75手目)が TOP 5 に選出され、
        #    既決着帯の詰み逃し(match17 98/102/140手目)はノイズにならないこと
        m15_p = Path(__file__).resolve().parent.parent / "matches" / "match15_piyosuke.kif"
        m17_p = Path(__file__).resolve().parent.parent / "matches" / "match17_piyosuke.kif"
        if m15_p.is_file():
            entries15, states15 = coach._load_kif_states(m15_p)
            recs15 = [
                coach.ReviewScanRecord(e.ply, states15[e.ply - 1].turn, e.kif_played_score, e.kif_rec_score)
                for e in entries15
                if e.kif_played_score is not None and e.kif_rec_score is not None
            ]
            top5_15 = ev_mod.pick_review_highlight_plies(recs15, top_n=5, min_cp_gap=200, fallback_min_cp_gap=80)
            self.assertEqual(top5_15, [37, 52, 61, 65, 69])

            # 4. match15 37手目推奨PV (Depth 5) で途中手の △55角 → ▲27飛(28) 大駒回避が1行出力されること
            diff37 = coach._build_branch_two_point_diff(
                states15[36], shogi.SENTE, ["2e2d", "2c2d", "3e2d", "B*5e", "2h2g"], "if_best",
                first_depth=1, second_depth=5, is_virtual=True,
            )
            self.assertIn("※大駒回避: 仮想41手目▲27飛(28)（△55角の当たりを回避）", diff37)

        if m17_p.is_file():
            entries17, states17 = coach._load_kif_states(m17_p)
            recs17 = [
                coach.ReviewScanRecord(e.ply, states17[e.ply - 1].turn, e.kif_played_score, e.kif_rec_score)
                for e in entries17
                if e.kif_played_score is not None and e.kif_rec_score is not None
            ]
            top5_17 = ev_mod.pick_review_highlight_plies(recs17, top_n=5, min_cp_gap=200, fallback_min_cp_gap=80)
            self.assertEqual(top5_17, [35, 54, 75, 79, 87])
            for decided_ply in (98, 102, 140, 146):
                self.assertNotIn(decided_ply, top5_17)

        # 5. 当たりのない通常の大駒移動では ※大駒回避 が誤出力されないこと
        diff_plain = coach._build_branch_two_point_diff(
            shogi.initial_board_state(), shogi.SENTE, ["7g7f", "8c8d", "2g2f", "8d8e", "2h2g"], "plain",
            first_depth=1, second_depth=5, is_virtual=True,
        )
        self.assertNotIn("※大駒回避", diff_plain)

        # 6. collect_verified_review_branches 経由で詰み逃しラベルが 🚨勝敗直結(詰み逃し) になること
        kif_s = "1 ７六歩(77)\n*#指し手[1400]▲７六歩\n*#推奨手[29991]▲２六歩\n2 ８四歩(83)\n"
        e_min = coach.parse_kif_entries(kif_s)
        s_min = [shogi.initial_board_state()]
        for e in e_min:
            s_min.append(shogi.apply_candidate_move(s_min[-1], coach.resolve_any_move(s_min[-1], e.move_raw).value))
        sf0, sf1 = shogi.to_sfen(s_min[0]), shogi.to_sfen(s_min[1])

        class _MateMissEval:
            engine_name = "MateMissUSI"

            def evaluate(self, sfen: str, movetime_ms: int = 100, multipv: int = 1) -> list[coach.UsiEvalResult]:
                if sfen == sf0:
                    return [coach.UsiEvalResult(None, 9, ("2g2f",), depth=20, nps=1000000, multipv=1)]
                if sfen == sf1:
                    return [coach.UsiEvalResult(1400, None, ("8c8d",), depth=20, nps=1000000, multipv=1)]
                return [coach.UsiEvalResult(0, None, (), depth=10, nps=100000, multipv=1)]

        branches, _ = coach.collect_verified_review_branches(
            e_min, s_min, _MateMissEval(), top_n=1, movetime_ms=200, include_null_move=False, extend_short_pv=False,
        )
        self.assertEqual(len(branches), 1)
        self.assertEqual(branches[0].verdict, "🚨勝敗直結(詰み逃し)")

    def test_mainline_window_context_and_agent_contextual_addon(self) -> None:
        """@Mainline_Context 生成・チャット文脈自動結合・条件5/vs書式・自律検証結果Layer2補完の厳密検証"""
        from coach_gui import agent_loop, game_tree as gt, llm_client as llm, server
        from coach_gui.engine_service import EngineService

        # 1. 棋譜なしの初期局面では空文字を返すこと
        init_tree = gt.create_initial_tree().value
        self.assertEqual(gt.build_mainline_window_context(init_tree, init_tree.current_id), "")

        # 2. 実棋譜 Okabe_vs_Miura20261209.kif の36手目で前後本譜(37▲29飛, 39▲69玉, 41▲79玉, 45▲45桂)が出力されること
        okabe_p = Path(__file__).resolve().parent.parent / "matches" / "Okabe_vs_Miura20261209.kif"
        if okabe_p.is_file():
            kif_txt = gt.decode_kif_bytes(okabe_p.read_bytes()).value
            tree_ok = gt.load_kif_into_tree(kif_txt).value
            nid36 = tree_ok.mainline_ids[36]
            ctx36 = gt.build_mainline_window_context(tree_ok, nid36, back=6, forward=14)
            self.assertIn("@Mainline_Context (本譜の前後手順 / 全", ctx36)
            self.assertIn("現在: 36手目", ctx36)
            self.assertIn("36:△５四銀", ctx36)
            self.assertIn("37:▲２九飛", ctx36)
            self.assertIn("39:▲６九玉", ctx36)
            self.assertIn("41:▲７九玉", ctx36)
            self.assertIn("45:▲４五桂", ctx36)

        # 3. @Autonomous_Engine_Query に条件5と vs="..." 書式が含まれること
        ext = prompts.build_agent_system_extension(3)
        self.assertIn("@Mainline_Context", ext)
        self.assertIn('vs="比較手(省略時は最善手)"', ext)
        self.assertIn("5. ユーザーから本譜手順の意図や別変化の比較", ext)

        # 4. server.CoachAppState.chat() が @Mainline_Context を自動結合し Layer 1 キャッシュ先頭を壊さないこと
        captured_reqs: list[llm.ChatRequest] = []

        class _CapLlm:
            def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
                captured_reqs.append(req)
                return shogi.Ok("了解しました。")

        eng_svc = EngineService()
        app = server.CoachAppState(engine_service=eng_svc, llm_client=_CapLlm())
        try:
            res_kif = app.load_kif(kif_text="1 ７六歩(77)\n2 ８四歩(83)\n3 ２六歩(27)\n4 ３四歩(33)\n")
            self.assertTrue(res_kif.is_ok())
            res_chat = app.chat({"messages": [{"role": "user", "content": "この順は？"}], "context_report": "=== 棋響 (Kikyo): MultiPV ===\n本文"})
            self.assertTrue(res_chat.is_ok())
            self.assertEqual(len(captured_reqs), 1)
            self.assertIn("@Mainline_Context", captured_reqs[0].context_report)
            self.assertIn("1:▲７六歩", captured_reqs[0].context_report)
            sys_prompt = prompts.build_api_system_prompt(captured_reqs[0].context_report)
            self.assertTrue(sys_prompt.startswith(prompts.SYSTEM_ROLE_PROMPT))
        finally:
            eng_svc.close()

        # 5. agent_loop が検証結果で初出した「手待ち・間合い局面」の Layer 2 ルールを自動補完すること（重複なし）
        seen_user_msgs: list[str] = []

        class _ZugzwangEval:
            engine_name = "ZugzwangUSI"

            def evaluate(self, sfen: str, movetime_ms: int = 100, multipv: int = 1) -> list[coach.UsiEvalResult]:
                st = shogi.parse_sfen(sfen)
                cands = shogi.generate_legal_candidates(st)
                pv = (coach.candidate_to_usi(cands[0]),) if cands else ()
                return [coach.UsiEvalResult(0, None, pv, depth=12, nps=500000, multipv=1)]

        class _QueryOnceLlm:
            def __init__(self) -> None:
                self.turn = 0

            def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
                self.turn += 1
                if self.turn == 1:
                    return shogi.Ok('[ENGINE_QUERY: what_if | ask="7g7f" | vs="2g2f" | why="手待ち確認"]')
                seen_user_msgs.append(req.messages[-1].content)
                return shogi.Ok("手待ち・間合い局面でした。")

        class _NullEnabledEngineService(EngineService):
            def compare_what_if(self, *args, **kwargs):
                kwargs["include_null_move"] = True
                return super().compare_what_if(*args, **kwargs)

        svc = _NullEnabledEngineService(evaluator=_ZugzwangEval())
        try:
            base_req = llm.ChatRequest(
                provider="gemini",
                model="gemini-helium",
                messages=(llm.ChatMessage(role="user", content="なぜ2手かけるの？"),),
                context_report="=== 棋響 (Kikyo): MultiPV ===\n### 候補#1: ▲７六歩\n  [Branch: rank#1 (仮想1手目)]",
                api_key="dummy",
            )
            ag_res = agent_loop.run_autonomous_chat_loop(
                base_state=shogi.initial_board_state(),
                base_request=base_req,
                llm_client=_QueryOnceLlm(),
                engine_service=svc,
                max_steps=3,
            )
            self.assertTrue(ag_res.is_ok())
            self.assertEqual(len(seen_user_msgs), 1)
            self.assertIn("【手待ち・間合い局面(手番渡し歓迎)】", seen_user_msgs[0])
            self.assertIn("@Contextual_Protocol (検証結果の追加解釈ルール)", seen_user_msgs[0])
            self.assertIn("[Threat_Truth]", seen_user_msgs[0])
            # 元レポートに既に含まれていた [Step_Attribution] は重複添付されないこと
            self.assertNotIn("[Step_Attribution]", seen_user_msgs[0])
        finally:
            svc.close()


if __name__ == "__main__":
    unittest.main()
