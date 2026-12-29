"""
tests/test_shogi_coach_gui.py
対話型・将棋検討室 GUI (coach_gui / shogi_coach_gui) の単体・結合・セキュリティ・E2Eテスト
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from coach_core import shogi
import shogi_coach as coach
import shogi_coach_gui as gui_cli
from coach_gui import agent_loop
from coach_gui import game_tree as gt
from coach_gui import llm_client as llm
from coach_gui.engine_service import EngineConfig, EngineService
from coach_gui.server import CoachAppState, create_server


REPO_ROOT = Path(__file__).resolve().parent.parent

SAMPLE_KIF_WITH_SCORES = """開始日時：2026/04/01
棋戦：テスト検討戦
先手：先手テスト
後手：後手テスト
手数----指手---------消費時間--
   1 ７六歩(77)   ( 0:01/00:00:01)
*#指し手[50]▲７六歩 △８四歩
   2 ８四歩(83)   ( 0:01/00:00:02)
*#指し手[20]△８四歩
*#推奨手[-10]△３四歩 ▲２六歩
   3 ２六歩(27)   ( 0:01/00:00:03)
*#指し手[-350]▲２六歩
*#推奨手[60]▲２二角成 △同銀
   4 ３四歩(33)   ( 0:01/00:00:04)
*#指し手[-300]△３四歩
   5 投了
"""


class _FakeEvaluator:
    """テスト用の決定論的フェイク USI 評価器"""

    def __init__(self, engine_name: str = "FakeUSI-GUI") -> None:
        self.engine_name = engine_name
        self.calls: list[tuple[str, int, int]] = []

    def evaluate(
        self,
        sfen: str,
        movetime_ms: int = 500,
        multipv: int = 1,
    ) -> list[coach.UsiEvalResult]:
        self.calls.append((sfen, movetime_ms, multipv))
        st = shogi.parse_sfen(sfen)
        legals = shogi.generate_legal_candidates(st)
        out: list[coach.UsiEvalResult] = []
        base_score = 180 if st.ply % 2 == 0 else -180
        for idx, cand in enumerate(legals[:multipv], start=1):
            usi = coach.candidate_to_usi(cand)
            next_st = shogi.apply_candidate_move(st, cand)
            next_legals = shogi.generate_legal_candidates(next_st)
            pv = (usi, coach.candidate_to_usi(next_legals[0])) if next_legals else (usi,)
            out.append(
                coach.UsiEvalResult(
                    score_sente_cp=base_score - (idx - 1) * 45,
                    mate_sente_plies=None,
                    pv_usi=pv,
                    depth=16,
                    nodes=120000,
                    nps=2500000,
                    multipv=idx,
                )
            )
        return out


class _FakeLlmProvider:
    """テスト用のフェイク LLM プロバイダ"""

    def __init__(self) -> None:
        self.received: list[llm.ChatRequest] = []

    def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
        self.received.append(req)
        return shogi.Ok(f"解説({req.provider}): 受信メッセージ数={len(req.messages)}")


class TestGameTreePure(unittest.TestCase):
    def test_initial_tree_and_sfen_roundtrip(self) -> None:
        res = gt.create_initial_tree()
        self.assertTrue(res.is_ok())
        tree = res.value
        self.assertEqual(tree.current_id, "root")
        self.assertEqual(tree.mainline_ids, ("root",))

        mid_sfen = "4k4/9/9/9/9/9/9/1B7/4K4 b GP 15"
        res_mid = gt.create_initial_tree(mid_sfen)
        self.assertTrue(res_mid.is_ok())
        self.assertEqual(res_mid.value.current_node().ply, 14)

        bad_res = gt.create_initial_tree("invalid/sfen/here")
        self.assertTrue(bad_res.is_err())

    def test_kif_load_cp932_base64_and_metadata(self) -> None:
        raw_cp932 = SAMPLE_KIF_WITH_SCORES.encode("cp932")
        b64 = base64.b64encode(raw_cp932).decode("ascii")
        dec = gt.decode_kif_base64(b64)
        self.assertTrue(dec.is_ok())

        tree_res = gt.load_kif_into_tree(dec.value)
        self.assertTrue(tree_res.is_ok())
        tree = tree_res.value
        self.assertEqual(len(tree.mainline_ids), 5)  # root + 4 moves
        self.assertEqual(tree.metadata.get("先手"), "先手テスト")
        self.assertEqual(tree.metadata.get("後手"), "後手テスト")
        self.assertEqual(tree.metadata.get("棋戦"), "テスト検討戦")

        series = gt.build_eval_series(tree)
        self.assertEqual(len(series), 5)
        self.assertEqual(series[1]["score_cp"], 50)
        self.assertEqual(series[3]["score_cp"], -350)
        self.assertTrue(series[3]["is_blunder"])

    def test_real_match_kif_files_load_completely(self) -> None:
        """実在するプロ棋譜 (CP932 132手) とぴよ将棋棋譜 (UTF-8 184手) が完全再生できること"""
        targets = [
            (REPO_ROOT / "matches" / "Fujii_vs_Nagase.kif", 132),
            (REPO_ROOT / "matches" / "match17_piyosuke.kif", 184),
        ]
        for path, expected_plies in targets:
            if not path.is_file():
                continue
            dec = gt.decode_kif_bytes(path.read_bytes())
            self.assertTrue(dec.is_ok(), f"Decode failed: {path}")
            tree_res = gt.load_kif_into_tree(dec.value)
            self.assertTrue(tree_res.is_ok(), f"Load failed for {path}: {tree_res}")
            tree = tree_res.value
            self.assertEqual(len(tree.mainline_ids) - 1, expected_plies)
            ser = gt.serialize_tree_state(tree)
            self.assertTrue(ser.is_ok())

    def test_variation_branching_dedup_lca_and_delete(self) -> None:
        tree = gt.load_kif_into_tree(SAMPLE_KIF_WITH_SCORES).value
        # 2手目 (8四歩の後) へ移動し、本譜の2六歩(2g2f)とは別の手 5六歩(5g5f) を指す
        tree = gt.jump_mainline_ply(tree, 2).value
        base_id = tree.current_id

        mv1 = gt.play_move_on_tree(tree, "5g5f")
        self.assertTrue(mv1.is_ok())
        tree, var_node1, is_new1 = mv1.value
        self.assertTrue(is_new1)
        self.assertFalse(var_node1.is_mainline)

        # 変化の2手目: △3四歩(3c3d)
        mv2 = gt.play_move_on_tree(tree, "3c3d")
        self.assertTrue(mv2.is_ok())
        tree, var_node2, is_new2 = mv2.value
        self.assertTrue(is_new2)

        # 分岐点 (LCA) 自動検出
        div_res = gt.find_branch_divergence(tree)
        self.assertTrue(div_res.is_ok())
        div = div_res.value
        self.assertTrue(div.is_from_variation)
        self.assertEqual(div.base_node.node_id, base_id)
        self.assertEqual(div.ask_moves_usi, ("5g5f", "3c3d"))
        self.assertEqual(div.vs_moves_usi, ("2g2f", "3c3d"))

        # 一度戻って同じ 5g5f を指しても重複ブランチを作らないこと
        tree_back = gt.select_node(tree, base_id).value
        mv_dup = gt.play_move_on_tree(tree_back, "5g5f")
        self.assertTrue(mv_dup.is_ok())
        tree_dup, dup_node, is_new_dup = mv_dup.value
        self.assertFalse(is_new_dup)
        self.assertEqual(dup_node.node_id, var_node1.node_id)

        # 本譜へ戻るナビゲーション
        tree_main = gt.navigate_tree(tree_dup, "mainline").value
        self.assertEqual(tree_main.current_id, base_id)
        self.assertTrue(tree_main.current_node().is_mainline)

        # 本譜・root削除は拒否され、変化ブランチ削除は子孫ごと消えること
        self.assertTrue(gt.delete_branch(tree, "root").is_err())
        self.assertTrue(gt.delete_branch(tree, base_id).is_err())
        del_res = gt.delete_branch(tree, var_node1.node_id)
        self.assertTrue(del_res.is_ok())
        tree_after_del = del_res.value
        self.assertNotIn(var_node1.node_id, tree_after_del.nodes)
        self.assertNotIn(var_node2.node_id, tree_after_del.nodes)
        self.assertEqual(tree_after_del.current_id, base_id)

    def test_serialize_board_state_promote_and_drop_legals(self) -> None:
        st = shogi.parse_sfen("4k4/9/9/9/9/9/9/1B7/4K4 b GP 1")
        ser = gt.serialize_board_state(st)
        legals = ser["legals"]
        assert isinstance(legals, list)
        # 8h3c (不成) と 8h3c+ (成) の両方が合法手に含まれること
        usis = {m["usi"] for m in legals}
        self.assertIn("8h3c", usis)
        self.assertIn("8h3c+", usis)
        self.assertIn("G*5b", usis)

    def test_play_sequence_on_tree_expands_variation_and_stops_on_illegal(self) -> None:
        tree = gt.load_kif_into_tree(SAMPLE_KIF_WITH_SCORES).value
        tree = gt.jump_mainline_ply(tree, 2).value
        base_id = tree.current_id

        # 3手の変化手順を展開し、途中で不正手があっても有効手だけ展開されること
        res = gt.play_sequence_on_tree(tree, ["5g5f", "3c3d", "5f5e", "9z9z"], base_node_id=base_id, select_first=True)
        self.assertTrue(res.is_ok())
        new_tree, first_id, applied = res.value
        self.assertEqual(applied, 3)
        self.assertEqual(new_tree.current_id, first_id)
        self.assertFalse(new_tree.current_node().is_mainline)

        # next ナビゲーションで2手目・3手目と順に追えること
        t2 = gt.navigate_tree(new_tree, "next").value
        self.assertEqual(t2.current_node().move_usi, "3c3d")
        t3 = gt.navigate_tree(t2, "next").value
        self.assertEqual(t3.current_node().move_usi, "5f5e")

        # 空手順・初手から非合法・存在しない base_node_id は Err
        self.assertTrue(gt.play_sequence_on_tree(tree, []).is_err())
        self.assertTrue(gt.play_sequence_on_tree(tree, ["9z9z"]).is_err())
        self.assertTrue(gt.play_sequence_on_tree(tree, ["5g5f"], base_node_id="missing").is_err())


class TestEngineService(unittest.TestCase):
    def test_analyze_lru_cache_and_arrows(self) -> None:
        fake = _FakeEvaluator()
        svc = EngineService(evaluator=fake)
        st = shogi.initial_board_state()

        r1 = svc.analyze_position(st, movetime_ms=300, multipv=3)
        self.assertTrue(r1.is_ok())
        summary, report = r1.value
        self.assertEqual(len(summary.candidates), 3)
        self.assertNotIn("@Coach_Protocol", report)
        self.assertEqual(len(fake.calls), 1)

        # 同一条件2回目はキャッシュヒットし evaluate は増えない
        r2 = svc.analyze_position(st, movetime_ms=300, multipv=3)
        self.assertTrue(r2.is_ok())
        self.assertEqual(len(fake.calls), 1)

    def test_what_if_and_review_both_modes(self) -> None:
        fake = _FakeEvaluator()
        svc = EngineService(evaluator=fake)
        st = shogi.initial_board_state()

        wi = svc.compare_what_if(st, ask_moves=["7g7f"], vs_moves=["2g2f"], movetime_ms=200)
        self.assertTrue(wi.is_ok())
        self.assertIn("What-If", str(wi.value["report"]))
        self.assertNotIn("@Coach_Protocol", str(wi.value["report"]))

        wi_nm = svc.compare_what_if(st, ask_moves=["7g7f"], vs_moves=["2g2f"], movetime_ms=200, include_null_move=True)
        self.assertTrue(wi_nm.is_ok())
        self.assertIn("[1手パス検証/", str(wi_nm.value["report"]))

        # KIFスコア付き感想戦と全手スキャン感想戦
        entries = coach.parse_kif_entries(SAMPLE_KIF_WITH_SCORES)
        states = [shogi.initial_board_state()]
        for e in entries:
            c = coach.resolve_any_move(states[-1], e.move_raw).value
            states.append(shogi.apply_candidate_move(states[-1], c))
        mainline_ids = ["root", "n1", "n2", "n3", "n4"]

        rv_kif = svc.review_game(entries, states, mainline_ids, top_n=3, movetime_ms=100, use_kif_scores=True)
        self.assertTrue(rv_kif.is_ok())
        self.assertGreaterEqual(len(rv_kif.value["highlights"]), 1)
        self.assertIsInstance(rv_kif.value["highlights"][0].get("best_pv_usi"), list)
        self.assertNotIn("@Coach_Protocol", str(rv_kif.value["report"]))
        self.assertIn("1局ハイライト感想戦レポート", str(rv_kif.value["report"]))

        rv_scan = svc.review_game(entries, states, mainline_ids, top_n=3, movetime_ms=100, scan_movetime_ms=50, use_kif_scores=False)
        self.assertTrue(rv_scan.is_ok())
        self.assertEqual(len(rv_scan.value["node_scores"]), 4)

    def test_review_game_rejects_same_move_and_syncs_report_with_highlights(self) -> None:
        """EngineService.review_game が best==played 同一手バグを除外し highlights と report を完全一致させること"""
        kif_txt = "1 ７六歩(77)\n2 ８四歩(83)\n3 ２六歩(27)\n"
        entries = coach.parse_kif_entries(kif_txt)
        states = [shogi.initial_board_state()]
        for e in entries:
            states.append(shogi.apply_candidate_move(states[-1], coach.resolve_any_move(states[-1], e.move_raw).value))
        mainline_ids = ["root", "n1", "n2", "n3"]
        sfens = [shogi.to_sfen(s) for s in states]

        class _SameMoveGuardEval:
            engine_name = "GuardUSI"

            def evaluate(self, sfen: str, movetime_ms: int = 500, multipv: int = 1) -> list[coach.UsiEvalResult]:
                idx = sfens.index(sfen)
                if movetime_ms <= 120:
                    tbl = {
                        0: (300, ("2g2f",)),
                        1: (50, ("3c3d",)),
                        2: (400, ("2g2f",)),
                        3: (390, ("3c3d",)),
                    }
                else:
                    # ply 1 (▲76歩) は本解析で best=="7g7f" (同一手!) -> 除外されること
                    # ply 2 (△84歩) は best=="3c3d" (+50) vs played (+400) -> 採用されること
                    tbl = {
                        0: (80, ("7g7f",)),
                        1: (50, ("3c3d",)),
                        2: (400, ("2g2f",)),
                        3: (390, ("3c3d",)),
                    }
                cp, pv = tbl[idx]
                return [coach.UsiEvalResult(cp, None, pv, depth=18, nps=2000000, multipv=1)]

        svc = EngineService(evaluator=_SameMoveGuardEval())
        rv = svc.review_game(entries, states, mainline_ids, top_n=5, movetime_ms=400, scan_movetime_ms=120, use_kif_scores=False)
        self.assertTrue(rv.is_ok())
        hl = rv.value["highlights"]
        self.assertEqual([h["ply"] for h in hl], [2])
        rev_evals = rv.value["reviewed_node_evals"]
        # 拒否された ply 1 の分岐前("root")は未登録であること
        self.assertNotIn("root", rev_evals)
        # 採用された ply 2 の分岐前("n1")に推奨手 3c3d の矢印付き評価が登録されること
        self.assertIn("n1", rev_evals)
        self.assertEqual([c.usi for c in rev_evals["n1"].candidates], ["3c3d"])
        self.assertEqual(rev_evals["n1"].score_text, "+50")
        # 着手後("n2")はスコア専用(candidates=())で次手の勝手な矢印が出ないこと
        self.assertIn("n2", rev_evals)
        self.assertEqual(rev_evals["n2"].score_text, "+400")
        self.assertEqual(rev_evals["n2"].candidates, ())
        # Pass 0 廃止: 後続手("n3")へ 2手目のスコアが擬似コピーされないこと
        self.assertNotIn("n3", rev_evals)
        rep = str(rv.value["report"])
        self.assertIn("分岐 2手目", rep)
        self.assertNotIn("分岐 1手目", rep)
        self.assertNotIn("@Coach_Protocol", rep)

        # 手動 MultiPV=3 解析済みノードの候補手が Review のスコア専用同期で消されないこと
        app = CoachAppState(engine_service=svc)
        self.assertTrue(app.load_kif(kif_text=kif_txt).is_ok())
        self.assertTrue(app.navigate(node_id="n2").is_ok())
        manual_eval = gt.EvalSummary(
            score_sente_cp=350,
            mate_sente_plies=None,
            score_text="+350",
            depth=15,
            nps=1000000,
            engine_name="GuardUSI",
            candidates=(
                gt.CandidateArrow(1, "2g2f", "▲２六歩(27)[上]", (2, 7), (2, 6), False, "FU", "+350", 350, None, ("▲２六歩(27)[上]",), ("2g2f",)),
                gt.CandidateArrow(2, "6g6f", "▲６六歩(67)[上]", (6, 7), (6, 6), False, "FU", "+300", 300, None, ("▲６六歩(67)[上]",), ("6g6f",)),
            ),
        )
        app._tree = gt.attach_node_eval(app._tree, "n2", manual_eval)
        rev_res = app.review(top_n=5, movetime_ms=400, scan_movetime_ms=120, use_kif_scores=False)
        self.assertTrue(rev_res.is_ok())
        n2_eval = app._tree.nodes["n2"].engine_eval
        self.assertIsNotNone(n2_eval)
        assert n2_eval is not None
        self.assertEqual(n2_eval.score_text, "+400")
        self.assertEqual(len(n2_eval.candidates), 2)

    def test_engine_config_security_and_unconfigured_error(self) -> None:
        svc = EngineService(config=EngineConfig(engine_path=""))
        self.assertFalse(svc.status()["connected"])

        # 未設定での解析は明快な Err を返す
        res = svc.analyze_position(shogi.initial_board_state())
        self.assertTrue(res.is_err())

        # 改行注入を拒否
        inj = svc.configure("C:\\bad\npath.exe")
        self.assertTrue(inj.is_err())

        # 存在しないパスは接続エラー
        missing = svc.configure("Z:\\definitely_missing_usi_engine_9999.exe")
        self.assertTrue(missing.is_err())


class TestLlmClient(unittest.TestCase):
    def test_build_http_request_spec_all_providers(self) -> None:
        msgs = (llm.ChatMessage(role="user", content="この局面の狙いは？"),)
        report = "=== TEST REPORT ==="

        # Gemini: キーはURLではなく x-goog-api-key ヘッダで渡されること
        g_req = llm.ChatRequest(provider="gemini", model="gemini-2.5-flash", messages=msgs, context_report=report, api_key="SECRET_GEM_KEY")
        g_spec = llm.build_http_request_spec(g_req)
        self.assertTrue(g_spec.is_ok())
        g_url, g_headers, g_payload = g_spec.value
        self.assertNotIn("SECRET_GEM_KEY", g_url)
        self.assertEqual(g_headers.get("x-goog-api-key"), "SECRET_GEM_KEY")
        self.assertIn("@Coach_Protocol", str(g_payload["system_instruction"]))

        # OpenAI
        o_req = llm.ChatRequest(provider="openai", model="gpt-4o-mini", messages=msgs, context_report=report, api_key="SECRET_OAI")
        o_spec = llm.build_http_request_spec(o_req)
        self.assertTrue(o_spec.is_ok())
        self.assertEqual(o_spec.value[1].get("Authorization"), "Bearer SECRET_OAI")

        # Anthropic
        a_req = llm.ChatRequest(provider="anthropic", model="", messages=msgs, context_report=report, api_key="SECRET_ANT")
        a_spec = llm.build_http_request_spec(a_req)
        self.assertTrue(a_spec.is_ok())
        self.assertEqual(a_spec.value[1].get("x-api-key"), "SECRET_ANT")

        # OpenRouter (汎用モデル / openrouter/free)
        or_req = llm.ChatRequest(provider="openrouter", model="", messages=msgs, context_report=report, api_key="SECRET_OR")
        or_spec = llm.build_http_request_spec(or_req)
        self.assertTrue(or_spec.is_ok())
        self.assertEqual(or_spec.value[0], "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(or_spec.value[1].get("Authorization"), "Bearer SECRET_OR")
        self.assertEqual(or_spec.value[1].get("X-Title"), "Kikyo (Shogi Coach)")
        self.assertEqual(or_spec.value[2].get("model"), "openrouter/free")

        # OpenAI互換 (Ollama等: APIキー省略可)
        l_req = llm.ChatRequest(provider="openai_compat", model="llama3.1", messages=msgs, base_url="http://127.0.0.1:11434/v1")
        l_spec = llm.build_http_request_spec(l_req)
        self.assertTrue(l_spec.is_ok())
        self.assertEqual(l_spec.value[0], "http://127.0.0.1:11434/v1/chat/completions")

    def test_extract_reply_text_and_secret_redaction(self) -> None:
        self.assertEqual(
            llm.extract_reply_text("gemini", {"candidates": [{"content": {"parts": [{"text": "好手です"}]}}]}),
            shogi.Ok("好手です"),
        )
        self.assertEqual(
            llm.extract_reply_text("openai", {"choices": [{"message": {"content": "狙いは銀上がり"}}]}),
            shogi.Ok("狙いは銀上がり"),
        )
        self.assertEqual(
            llm.extract_reply_text("openrouter", {"choices": [{"message": {"content": "OpenRouter解説"}}]}),
            shogi.Ok("OpenRouter解説"),
        )
        self.assertEqual(
            llm.extract_reply_text("anthropic", {"content": [{"type": "text", "text": "玉が広いです"}]}),
            shogi.Ok("玉が広いです"),
        )
        self.assertTrue(llm.extract_reply_text("gemini", {}).is_err())

        # エラー文面にAPIキーが混入してもマスクされること
        client = llm.UrllibLlmClient()
        req = llm.ChatRequest(
            provider="openai",
            model="gpt-4o-mini",
            messages=(llm.ChatMessage("user", "hi"),),
            api_key="SUPER_SECRET_TOKEN_XYZ",
        )
        with patch("urllib.request.OpenerDirector.open", side_effect=RuntimeError("failed with SUPER_SECRET_TOKEN_XYZ")):
            res = client.send(req)
        self.assertTrue(res.is_err())
        self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", res.error)
        self.assertIn("***", res.error)

    def test_explanation_styles_and_coach_protocol_rules(self) -> None:
        p_beg = llm.build_system_prompt("REPORT", "beginner")
        p_con = llm.build_system_prompt("REPORT", "concise")
        p_unk = llm.build_system_prompt("REPORT", "unknown_style")
        # 解説トーンは [Natural_Japanese] へ一本化され、重複ブロックなしで先頭に Φ_Lang スイッチが入ること
        self.assertTrue(p_beg.startswith("[ phi:v3.8 |"))
        self.assertNotIn("【解説スタイル: やさしい物語解説】", p_beg)
        self.assertNotIn("例え話を1文添えてください", p_beg)
        self.assertIn("香車が歩の奥の金まで睨む", p_beg)
        self.assertIn("[Natural_Japanese]", p_beg)
        self.assertIn("[Cross_Domain_Analogy]", p_beg)
        self.assertIn("[Interactive_Hook]", p_beg)
        self.assertEqual(p_beg, p_con)
        self.assertEqual(p_beg, p_unk)

        # レポート末尾に埋め込まれた重複 Φ_Lang ヘッダーと @Coach_Protocol は除去され、先頭の各1回のみになること
        dup_report = "=== REPORT BODY ===\nSFEN: test\n\n" + coach.format_protocol_block()
        p_dedup = llm.build_system_prompt(dup_report, "standard")
        self.assertEqual(p_dedup.count("[ phi:v3.8"), 1)
        self.assertEqual(p_dedup.count("@Coach_Protocol"), 1)
        self.assertIn("=== REPORT BODY ===", p_dedup)
        self.assertLess(p_dedup.index("@Coach_Protocol"), p_dedup.index("=== REPORT BODY ==="))

    def test_extract_reply_with_model_and_invoke_meta(self) -> None:
        """OpenRouter free ガチャ先モデル名や Gemini modelVersion 等の実応答モデル名抽出とフォールバック検証"""
        or_res = llm.extract_reply_with_model(
            "openrouter",
            {"model": "google/gemini-2.5-flash:free", "choices": [{"message": {"content": "解説本文"}}]},
            fallback_model="openrouter/free",
        )
        self.assertTrue(or_res.is_ok())
        self.assertEqual(or_res.value, llm.LlmReply(text="解説本文", model="google/gemini-2.5-flash:free"))

        gem_res = llm.extract_reply_with_model(
            "gemini",
            {"modelVersion": "gemini-2.5-flash-001", "candidates": [{"content": {"parts": [{"text": "好手"}]}}]},
            fallback_model="gemini-2.5-flash",
        )
        self.assertTrue(gem_res.is_ok())
        self.assertEqual(gem_res.value, llm.LlmReply(text="好手", model="gemini-2.5-flash-001"))

        ant_res = llm.extract_reply_with_model(
            "anthropic",
            {"model": "claude-3-5-sonnet-20241022", "content": [{"type": "text", "text": "玉形が堅い"}]},
            fallback_model="claude-3-5-sonnet-latest",
        )
        self.assertTrue(ant_res.is_ok())
        self.assertEqual(ant_res.value.model, "claude-3-5-sonnet-20241022")

        # レスポンスに model フィールドが無い場合はリクエスト指定モデルへフォールバック
        fb_res = llm.extract_reply_with_model(
            "openai",
            {"choices": [{"message": {"content": "フォールバック"}}]},
            fallback_model="gpt-4o-mini",
        )
        self.assertTrue(fb_res.is_ok())
        self.assertEqual(fb_res.value.model, "gpt-4o-mini")

        # 従来の send() のみ持つテストダブルに対しても invoke_llm_with_meta が安全にモデル名を補完すること
        fake = _FakeLlmProvider()
        req = llm.ChatRequest(
            provider="openrouter",
            model="openrouter/free",
            messages=(llm.ChatMessage("user", "解説して"),),
        )
        meta_res = llm.invoke_llm_with_meta(fake, req)
        self.assertTrue(meta_res.is_ok())
        self.assertEqual(meta_res.value.model, "openrouter/free")


class TestHttpServerE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.fake_eval = _FakeEvaluator()
        self.fake_llm = _FakeLlmProvider()
        self.engine_svc = EngineService(evaluator=self.fake_eval)
        self.app_state = CoachAppState(engine_service=self.engine_svc, llm_client=self.fake_llm)
        self.httpd = create_server(self.app_state, port=0)
        self.host, self.port = self.httpd.server_address
        self.base_url = f"http://{self.host}:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.engine_svc.close()

    def _req(self, path: str, method: str = "GET", body: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_binds_loopback_only_and_static_security(self) -> None:
        self.assertEqual(self.host, "127.0.0.1")

        # 静的ファイル正常配信（棋響ブランディング & ES Modules 固定MIME）
        with urllib.request.urlopen(f"{self.base_url}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("棋響", html)
            self.assertIn("Kikyo", html)

        with urllib.request.urlopen(f"{self.base_url}/static/js/main.js", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/javascript", resp.headers.get("Content-Type", ""))

        # パストラバーサル拒否
        for bad_path in ("/static/../../shogi_coach.py", "/static/%2e%2e/server.py"):
            code, payload = self._req(bad_path, "GET")
            self.assertIn(code, (403, 404))
            self.assertFalse(payload["ok"])

    def test_full_rest_workflow_and_error_handling(self) -> None:
        # 0. ヘルスチェック
        code, health = self._req("/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["data"]["status"], "ok")
        self.assertTrue(health["data"]["engine"]["connected"])

        # 1. 初期状態取得
        code, res = self._req("/api/state")
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["board_state"]["ply"], 0)

        # 2. KIF Base64 読込 (CP932)
        b64 = base64.b64encode(SAMPLE_KIF_WITH_SCORES.encode("cp932")).decode("ascii")
        code, res = self._req("/api/load-kif", "POST", {"kif_base64": b64})
        self.assertEqual(code, 200)
        self.assertEqual(res["data"]["mainline_max_ply"], 4)

        # 3. 2手目へ移動して変化手順作成
        code, res = self._req("/api/navigate", "POST", {"ply": 2})
        self.assertEqual(code, 200)
        self.assertEqual(res["data"]["board_state"]["ply"], 2)

        code, res = self._req("/api/move", "POST", {"move": "5g5f"})
        self.assertEqual(code, 200)
        self.assertTrue(res["data"]["is_new_branch"])
        var_id = res["data"]["played_node_id"]

        # 4. What-If 自動比較 (分岐点自動特定)
        code, res = self._req("/api/what-if", "POST", {"movetime_ms": 100})
        self.assertEqual(code, 200)
        self.assertIn("What-If", res["data"]["report"])

        # 5. MultiPV 解析 (GUI画面はデータ本体のみ返し、Web版コピーAPIでプロトコルが付与されること)
        code, res = self._req("/api/analyze", "POST", {"movetime_ms": 100, "multipv": 3, "use_resonance": True})
        self.assertEqual(code, 200)
        self.assertEqual(len(res["data"]["eval_summary"]["candidates"]), 3)
        self.assertNotIn("@Coach_Protocol", res["data"]["report"])
        code_wc, res_wc = self._req("/api/report?format=web_copy", "GET")
        self.assertEqual(code_wc, 200)
        self.assertIn("[King_Safety_Context]", res_wc["data"]["report"])
        self.assertNotIn("[Interactive_Hook]", res_wc["data"]["report"])

        code, res_no_res = self._req("/api/analyze", "POST", {"movetime_ms": 100, "multipv": 1, "use_resonance": False})
        self.assertEqual(code, 200)
        self.assertNotIn("PV急所手筋(Floodgate共鳴):", res_no_res["data"]["report"])

        # 6. 1局ハイライト感想戦 (TOP N ノードへ USI 再解析評価値が同期されること)
        code, res = self._req("/api/review", "POST", {"top_n": 3, "movetime_ms": 100})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(res["data"]["highlights"]), 1)
        first_hl = res["data"]["highlights"][0]
        self.assertIn("winrate_drop_pct", first_hl)
        played_nid = first_hl["played_node_id"]
        synced_node = res["data"]["state"]["nodes"][played_nid]
        self.assertIsNotNone(synced_node["engine_eval"])
        self.assertEqual(synced_node["engine_eval"]["score_text"], first_hl["played_score"])

        # 7. AIチャット連携 (直近レポートとモデル名が自動注入・返却されること)
        code, res = self._req(
            "/api/chat",
            "POST",
            {
                "provider": "gemini",
                "style": "concise",
                "messages": [{"role": "user", "content": "感想戦の要点は？"}],
            },
        )
        self.assertEqual(code, 200)
        self.assertIn("解説(gemini)", res["data"]["reply"])
        self.assertEqual(res["data"]["model"], "gemini-helium")
        self.assertIn("感想戦", self.fake_llm.received[-1].context_report)
        self.assertEqual(self.fake_llm.received[-1].explanation_style, "concise")

        # 7b. PV まるごと変化展開 (/api/play-sequence)
        code, seq_res = self._req(
            "/api/play-sequence",
            "POST",
            {"base_node_id": "n2", "moves": ["5g5f", "3c3d"], "select_first": True},
        )
        self.assertEqual(code, 200)
        self.assertEqual(seq_res["data"]["applied_count"], 2)
        self.assertEqual(seq_res["data"]["current_id"], seq_res["data"]["first_node_id"])

        # 8. 変化手順削除
        code, res = self._req("/api/branch/delete", "POST", {"node_id": var_id})
        self.assertEqual(code, 200)
        self.assertNotIn(var_id, res["data"]["nodes"])

        # 9. リセット後のフォールバック1D構造レポート
        code, res = self._req("/api/reset", "POST", {})
        self.assertEqual(code, 200)
        code, rep = self._req("/api/report", "GET")
        self.assertEqual(code, 200)
        self.assertIn("1D構造スナップショット", rep["data"]["report"])

        # 10. 異常系入力が 500 にならず 400 JSON で返ること
        for path, bad_body in (
            ("/api/navigate", {"ply": "not_an_int"}),
            ("/api/analyze", {"movetime_ms": "abc"}),
            ("/api/what-if", {"ask_moves": "not_a_list"}),
            ("/api/review", {"top_n": "invalid"}),
            ("/api/move", {"move": "9z9z"}),
            ("/api/play-sequence", {"moves": []}),
            ("/api/play-sequence", {"moves": "not_a_list"}),
        ):
            code, err = self._req(path, "POST", bad_body)
            self.assertEqual(code, 400, f"Expected 400 for {path} with {bad_body}, got {code}: {err}")
            self.assertFalse(err["ok"])


class TestCliConfigResolution(unittest.TestCase):
    def test_cli_env_precedence(self) -> None:
        args = argparse.Namespace(engine="C:\\cli\\eng.exe", threads=6, hash_mb=512, fv_scale=24)
        cfg = gui_cli._resolve_initial_engine_config(args)
        self.assertEqual(cfg.engine_path, "C:\\cli\\eng.exe")
        self.assertEqual(cfg.threads, 6)
        self.assertEqual(cfg.hash_mb, 512)
        self.assertEqual(cfg.fv_scale, 24)

        args_empty = argparse.Namespace(engine="", threads=None, hash_mb=None, fv_scale=None)
        with patch.dict(os.environ, {"SHOGI_USI_ENGINE": "C:\\env\\eng.exe"}, clear=False):
            cfg_env = gui_cli._resolve_initial_engine_config(args_empty)
        self.assertEqual(cfg_env.engine_path, "C:\\env\\eng.exe")

    def test_frontend_dom_ids_match_index_html(self) -> None:
        """static/js/*.js が参照する全DOM ID が index.html に実在し、XSS禁止APIを含まないこと"""
        import re

        from coach_core import prompts as core_prompts

        html_text = (REPO_ROOT / "coach_gui" / "static" / "index.html").read_text(encoding="utf-8")
        js_dir = REPO_ROOT / "coach_gui" / "static" / "js"
        js_files = sorted(js_dir.glob("*.js"))
        self.assertEqual(
            {p.name for p in js_files},
            {"api.js", "board_view.js", "analysis_view.js", "markdown.js", "chat_panel.js", "main.js"},
        )
        js_text = "\n".join(p.read_text(encoding="utf-8") for p in js_files)
        html_ids = set(re.findall(r'\bid="([^"]+)"', html_text))
        js_refs = set(re.findall(r'\$\("([^"]+)"\)', js_text))
        missing = js_refs - html_ids
        self.assertEqual(missing, set(), f"index.html に存在しないIDを static/js/*.js が参照しています: {missing}")

        # XSS防止: innerHTML 等の危険なDOM挿入APIを一切使用していないこと
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(forbidden, js_text, f"static/js/*.js に禁止API '{forbidden}' が含まれています")

        # 候補手色統一クラス・Markdown レンダラ・強制ページスクロール廃止・じっくり秒数の存在確認
        css_text = (REPO_ROOT / "coach_gui" / "static" / "style.css").read_text(encoding="utf-8")
        for token in (".cand-item.rank-1", ".cand-item.rank-2", ".cand-item.rank-3", ".cand-rank.rank-1", ".chat-md table"):
            self.assertIn(token, css_text)
        self.assertIn("renderMarkdownToElement", js_text)
        self.assertNotIn("scrollIntoView", js_text, "ページ全体強制スクロールの原因となる scrollIntoView は使用禁止")
        self.assertIn('value="3000"', html_text)
        self.assertIn('value="5000"', html_text)
        self.assertIn('id="chk-resonance"', html_text)
        self.assertIn('id="chk-web-search-col"', html_text)
        self.assertIn("3候補をすべて比較", html_text)
        self.assertIn('id="chk-autonomous"', html_text)
        self.assertIn(".agent-trace", css_text)
        self.assertIn("What-Ifを比較解説", html_text)
        self.assertNotIn("btn-refresh-fallback", html_text)
        self.assertIn("最も重要な根拠", html_text)
        self.assertIn("scoreToWinratePct", js_text)
        self.assertIn("classifyAdvantageLabel", js_text)
        self.assertIn("busyTimerId", js_text)
        self.assertIn("/api/report?format=web_copy", js_text)
        self.assertIn("kikyo_llm_prefs", js_text)
        self.assertIn("shogi_coach_llm_prefs", js_text)
        self.assertNotIn('id="explanation-style"', html_text)
        self.assertIn("st.base_node_id", js_text)
        self.assertIn("data.model", js_text)
        self.assertIn("appendCodeOnly", js_text)
        self.assertIn("blockquote", js_text)
        self.assertIn(".chat-md blockquote", css_text)
        self.assertIn("BIZ UDPGothic", css_text)
        self.assertNotIn("例え話を1文添える", js_text)
        # Web検索コラム＆プロトコル先頭配置が Python SSOT (coach_core.prompts) で管理されていること
        web_copy = core_prompts.format_web_copy_prompt(
            "=== SAMPLE ===\n\n" + core_prompts.format_protocol_block(),
            include_column_firewall=True,
            metadata={"棋戦": "王将戦", "先手": "藤井", "後手": "永瀬", "開始日時": "2026/02/08 09:00"},
        )
        self.assertIn("[Column_Firewall", web_copy)
        self.assertIn("両対局者・対局日（年月日）」が一致", web_copy)
        self.assertIn("参考対局情報: 棋戦:王将戦 / ▲藤井 / △永瀬 / 対局日:2026/02/08", web_copy)
        self.assertIn("【将棋検討レポート】", web_copy)
        self.assertTrue(web_copy.startswith("[ phi:"))
        # 3モード配色導線・チップ再編・Web版タブ改称・万能コピーボタン色
        self.assertIn("構造化レポート（Web版対応）", html_text)
        self.assertIn('class="report-note"', html_text)
        self.assertIn(".report-note", css_text)
        self.assertNotIn("構造化レポート＆無料コピペ", html_text)
        self.assertIn("1局を振り返って解説", html_text)
        self.assertNotIn("次の方針は？", html_text)
        for cls_tok in ("btn-review", "btn-webcopy", "chip-analyze", "chip-what-if", "chip-review"):
            self.assertIn(cls_tok, html_text)
            self.assertIn(f".{cls_tok}", css_text)

    def test_http_review_auto_scales_scan_movetime_when_omitted(self) -> None:
        """/api/review で scan_movetime_ms 省略時に movetime_ms に応じたスキャン時間が自動適用されること"""
        fake_eval = _FakeEvaluator()
        svc = EngineService(evaluator=fake_eval)
        state = CoachAppState(engine_service=svc, llm_client=_FakeLlmProvider())
        self.assertTrue(state.load_kif(kif_text="1 ７六歩(77)\n2 ８四歩(83)\n").is_ok())
        srv = create_server(state, port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            body = json.dumps({"top_n": 3, "movetime_ms": 2000, "use_kif_scores": False}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/review",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            # movetime_ms=2000 -> 自動 scan_movetime_ms=400 で評価器が呼ばれていること
            used_mts = {mt for _, mt, _ in fake_eval.calls}
            self.assertIn(400, used_mts)
        finally:
            srv.shutdown()
            srv.server_close()
            svc.close()


class _ScriptedLlmProvider:
    """自律検証ループ検証用のスクリプト応答フェイクLLM"""

    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.requests: list[llm.ChatRequest] = []

    def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
        self.requests.append(req)
        if not self._replies:
            return shogi.Ok("デフォルト最終解説")
        return shogi.Ok(self._replies.pop(0))


class TestAutonomousAgentLoop(unittest.TestCase):
    def test_parse_engine_query_variants_and_guards(self) -> None:
        # 方向タグ [上] 付きの日本語手順でも途中切断されず正常パース＆方向タグ除去されること
        q1 = agent_loop.parse_engine_query(
            '[ENGINE_QUERY: what_if | ask="▲７六歩(77)[上] ➔ △３四歩(33)[上]" | vs="▲２六歩(27)[上]" | why="角道を開けた変化の確認"]'
        )
        self.assertIsNotNone(q1)
        assert q1 is not None
        self.assertEqual(q1.mode, "what_if")
        self.assertEqual(q1.ask_moves, ("▲７六歩(77)", "△３四歩(33)"))
        self.assertEqual(q1.vs_moves, ("▲２六歩(27)",))
        self.assertEqual(q1.why, "角道を開けた変化の確認")

        # シングルクォート + analyze モード
        q2 = agent_loop.parse_engine_query("[ENGINE_QUERY: analyze | moves='7g7f 3c3d' | why='2手先の解析']")
        self.assertIsNotNone(q2)
        assert q2 is not None
        self.assertEqual(q2.mode, "analyze")
        self.assertEqual(q2.ask_moves, ("7g7f", "3c3d"))

        # [王手] や [右引][王手] 付き符号も安全に剥離して抽出できること
        q_chk = agent_loop.parse_engine_query(
            '[ENGINE_QUERY: what_if | ask="▲５二竜(61)[右引][王手] △５二同玉(42)[右寄]" | vs="▲６三角打[王手]" | why="王手タグ剥離検証"]'
        )
        self.assertIsNotNone(q_chk)
        assert q_chk is not None
        self.assertEqual(q_chk.ask_moves, ("▲５二竜(61)", "△５二同玉(42)"))
        self.assertEqual(q_chk.vs_moves, ("▲６三角打",))

        # 不正・空・合言葉なしは None
        self.assertIsNone(agent_loop.parse_engine_query("通常の解説文です"))
        self.assertIsNone(agent_loop.parse_engine_query('[ENGINE_QUERY: exec | ask="rm -rf /"]'))
        self.assertIsNone(agent_loop.parse_engine_query('[ENGINE_QUERY: what_if | ask=""]'))

    def test_autonomous_loop_multi_step_illegal_recovery_and_forced_stop(self) -> None:
        st0 = shogi.initial_board_state()
        fake_eval = _FakeEvaluator()
        svc = EngineService(evaluator=fake_eval)

        # 1周目 what_if (正常) -> 2周目 非合法手 (安全スキップ) -> 3周目 analyze (正常) -> 最終回答
        scripted = _ScriptedLlmProvider(
            [
                '[ENGINE_QUERY: what_if | ask="▲７六歩(77)[上] △３四歩(33)[上]" | why="角道変化"]',
                '[ENGINE_QUERY: what_if | ask="9z9z" | why="不正手テスト"]',
                '[ENGINE_QUERY: analyze | moves="2g2f 8c8d" | why="飛車先交換確認"]',
                "全検証を踏まえた最終解説です。",
            ]
        )
        base_req = llm.ChatRequest(
            provider="gemini",
            model="gemini-2.5-flash",
            messages=(llm.ChatMessage("user", "深く解説して"),),
            context_report="BASE_REPORT",
        )
        res = agent_loop.run_autonomous_chat_loop(
            base_state=st0,
            base_request=base_req,
            llm_client=scripted,
            engine_service=svc,
            max_steps=3,
            query_movetime_ms=200,
        )
        self.assertTrue(res.is_ok())
        data = res.value
        self.assertEqual(data["reply"], "全検証を踏まえた最終解説です。")
        steps = data["agent_steps"]
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 3)
        self.assertTrue(steps[0]["ok"])
        self.assertEqual(steps[0]["ask_moves_usi"], ["7g7f", "3c3d"])
        self.assertFalse(steps[1]["ok"])
        self.assertTrue(steps[2]["ok"])
        self.assertEqual(steps[2]["mode"], "analyze")

        # max_steps 上限で LLM がクエリを出し続けても強制収束＆タグ除去されること
        endless = _ScriptedLlmProvider(
            [
                '[ENGINE_QUERY: what_if | ask="7g7f" | why="1回目"]',
                '[ENGINE_QUERY: what_if | ask="2g2f" | why="2回目"] 補足テキスト',
            ]
        )
        res_cap = agent_loop.run_autonomous_chat_loop(
            base_state=st0,
            base_request=base_req,
            llm_client=endless,
            engine_service=svc,
            max_steps=1,
            query_movetime_ms=100,
        )
        self.assertTrue(res_cap.is_ok())
        self.assertEqual(res_cap.value["reply"], "補足テキスト")
        self.assertEqual(len(res_cap.value["agent_steps"]), 1)

        # USI未接続時は自動で通常チャットへフォールバック
        unconf_svc = EngineService(config=EngineConfig(engine_path=""))
        fallback_llm = _ScriptedLlmProvider(["通常回答です"])
        res_fb = agent_loop.run_autonomous_chat_loop(
            base_state=st0,
            base_request=base_req,
            llm_client=fallback_llm,
            engine_service=unconf_svc,
        )
        self.assertTrue(res_fb.is_ok())
        self.assertEqual(res_fb.value["agent_steps"], [])
        self.assertEqual(fallback_llm.requests[0].extra_system_instruction, "")

    def test_http_chat_autonomous_e2e(self) -> None:
        fake_eval = _FakeEvaluator()
        scripted = _ScriptedLlmProvider(
            [
                '[ENGINE_QUERY: what_if | ask="7g7f" | why="初手検証"]',
                "自律検証済みのE2E解説です。",
            ]
        )
        svc = EngineService(evaluator=fake_eval)
        state = CoachAppState(engine_service=svc, llm_client=scripted)
        srv = create_server(state, port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            body = json.dumps(
                {
                    "provider": "gemini",
                    "autonomous": True,
                    "max_steps": 99,  # 3回へ安全クランプされること
                    "messages": [{"role": "user", "content": "反事実を検証して"}],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/chat",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["data"]["reply"], "自律検証済みのE2E解説です。")
            self.assertEqual(res["data"]["model"], "gemini-helium")
            self.assertEqual(len(res["data"]["agent_steps"]), 1)
            self.assertTrue(res["data"]["agent_steps"][0]["ok"])

            # 異常系 max_steps="bad" は 400
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/chat",
                data=json.dumps({"messages": [{"role": "user", "content": "hi"}], "max_steps": "bad"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            srv.shutdown()
            srv.server_close()
            svc.close()

    def test_ply_query_parsing_branch_resolution_fallback_and_meta_model(self) -> None:
        """感想戦チャットからの任意 ply 指定（直前優先＋直後フォールバック）と実モデル名返却の検証"""
        # 1. parse_engine_query の ply パース ＆ 自律検証トリガー文言（4大条件構造化＋マーカー一致）
        ext_sys = agent_loop.build_agent_system_extension(3)
        self.assertIn(coach.MARKER_VALUE_REVERSAL_PREFIX, ext_sys)
        self.assertIn("一見タダで取れそうな駒を相手が取らずに逃げている理由", ext_sys)
        self.assertIn("「※1手間挟み合流」がある分岐", ext_sys)
        self.assertIn("銀捨て・叩きの歩など一見損な準備手", ext_sys)
        q_dq = agent_loop.parse_engine_query('[ENGINE_QUERY: what_if | ply="56" | ask="P*3f 3g5i" | why="56手目検証"]')
        self.assertIsNotNone(q_dq)
        assert q_dq is not None
        self.assertEqual(q_dq.ply, 56)

        q_num = agent_loop.parse_engine_query("[ENGINE_QUERY: analyze | ply=12 | moves='7g7f' | why='12手目']")
        self.assertIsNotNone(q_num)
        assert q_num is not None
        self.assertEqual(q_num.ply, 12)

        q_zero = agent_loop.parse_engine_query('[ENGINE_QUERY: what_if | ply="0" | ask="7g7f"]')
        self.assertIsNotNone(q_zero)
        assert q_zero is not None
        self.assertIsNone(q_zero.ply)

        # 2. KIF読込後・盤面は0手目のまま ply="3" (3手目直前=n2) と ply="2"直後フォールバック(n2) の両方が成功し、実モデル名が返ること
        class _MetaScriptedLlm:
            def __init__(self, replies: list[tuple[str, str]]) -> None:
                self._replies = list(replies)

            def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
                r = self.send_with_meta(req)
                return shogi.Ok(r.value.text) if isinstance(r, shogi.Ok) else r

            def send_with_meta(self, req: llm.ChatRequest) -> shogi.Result[llm.LlmReply, str]:
                txt, mdl = self._replies.pop(0)
                return shogi.Ok(llm.LlmReply(text=txt, model=mdl))

        fake_eval = _FakeEvaluator()
        svc = EngineService(evaluator=fake_eval)
        meta_llm = _MetaScriptedLlm(
            [
                # 3手目直前(n2: 7g7f->8c8d後)から ▲56歩(5g5f) を検証
                ('[ENGINE_QUERY: what_if | ply="3" | ask="▲56歩" | why="3手目分岐の検証"]', "openrouter/step1"),
                # ply="2" を指定したが 2手目直後(n2)からの先手着手 ▲56歩 を指定 -> 直後フォールバックで解決されること
                ('[ENGINE_QUERY: analyze | ply="2" | moves="▲56歩" | why="直後フォールバック検証"]', "openrouter/step2"),
                ("分岐検証を踏まえた最終解説です。", "google/gemini-2.5-flash:free"),
            ]
        )
        state = CoachAppState(engine_service=svc, llm_client=meta_llm)
        self.assertTrue(state.load_kif(kif_text=SAMPLE_KIF_WITH_SCORES).is_ok())
        self.assertTrue(state.navigate(ply=0).is_ok())  # GUI盤面は0手目のまま

        res = state.chat(
            {
                "provider": "openrouter",
                "model": "openrouter/free",
                "autonomous": True,
                "max_steps": 3,
                "messages": [{"role": "user", "content": "3手目を深掘りして"}],
            }
        )
        self.assertTrue(res.is_ok(), f"chat failed: {res}")
        data = res.value
        self.assertEqual(data["reply"], "分岐検証を踏まえた最終解説です。")
        self.assertEqual(data["model"], "google/gemini-2.5-flash:free")
        steps = data["agent_steps"]
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 2)
        self.assertTrue(steps[0]["ok"])
        self.assertEqual(steps[0]["base_ply"], 3)
        self.assertEqual(steps[0]["base_node_id"], state._tree.mainline_ids[2])
        self.assertEqual(steps[0]["ask_moves_usi"], ["5g5f"])
        self.assertTrue(steps[1]["ok"])
        self.assertEqual(steps[1]["base_ply"], 2)
        self.assertEqual(steps[1]["base_node_id"], state._tree.mainline_ids[2])
        svc.close()

    def test_analyze_empty_moves_and_malformed_query_never_leaks(self) -> None:
        """analyze + moves="" の本譜指定局面解析と、壊れた [ENGINE_QUERY] の生タグ漏洩防止を検証"""
        q_empty = agent_loop.parse_engine_query(
            '[ENGINE_QUERY: analyze | ply="116" | moves="" | why="116手目終了局面の追撃確認"]'
        )
        self.assertIsNotNone(q_empty)
        assert q_empty is not None
        self.assertEqual(q_empty.mode, "analyze")
        self.assertEqual(q_empty.ply, 116)
        self.assertEqual(q_empty.ask_moves, ())

        q_omit = agent_loop.parse_engine_query('[ENGINE_QUERY: analyze | ply="3" | why="省略形式"]')
        self.assertIsNotNone(q_omit)
        assert q_omit is not None
        self.assertEqual(q_omit.ply, 3)
        self.assertEqual(q_omit.ask_moves, ())

        # what_if は従来どおり空手順を拒否
        self.assertIsNone(agent_loop.parse_engine_query('[ENGINE_QUERY: what_if | ply="116" | ask=""]'))

        class _ScriptedLlm:
            def __init__(self, replies: list[str]) -> None:
                self._replies = list(replies)

            def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
                return shogi.Ok(self._replies.pop(0))

        fake_eval = _FakeEvaluator()
        svc = EngineService(evaluator=fake_eval)
        scripted = _ScriptedLlm(
            [
                # 1回目: 壊れたクエリ（生タグのまま返してはならない）
                '[ENGINE_QUERY: invalid_mode | ply="2"]',
                # 2回目: moves="" の本譜2手目終了局面そのものの解析
                '[ENGINE_QUERY: analyze | ply="2" | moves="" | why="2手目終了局面そのものの追撃確認"]',
                # 3回目: 最終解説
                "2手目終了局面の検証結果に基づく解説です。",
            ]
        )
        state = CoachAppState(engine_service=svc, llm_client=scripted)
        self.assertTrue(state.load_kif(kif_text=SAMPLE_KIF_WITH_SCORES).is_ok())
        self.assertTrue(state.navigate(ply=0).is_ok())

        res = state.chat(
            {
                "provider": "gemini",
                "model": "gemini-helium",
                "autonomous": True,
                "max_steps": 3,
                "messages": [{"role": "user", "content": "2手目終了局面を確認して"}],
            }
        )
        self.assertTrue(res.is_ok(), f"chat failed: {res}")
        data = res.value
        self.assertEqual(data["reply"], "2手目終了局面の検証結果に基づく解説です。")
        self.assertNotIn("[ENGINE_QUERY", str(data["reply"]))
        steps = data["agent_steps"]
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0]["ok"])
        self.assertEqual(steps[0]["mode"], "analyze")
        self.assertEqual(steps[0]["ask_moves"], [])
        self.assertEqual(steps[0]["base_ply"], 2)
        self.assertEqual(steps[0]["base_node_id"], state._tree.mainline_ids[2])
        svc.close()

    def test_play_sequence_select_base_true_returns_sequence_node_ids(self) -> None:
        """play_sequence(select_base=True) が基準局面維持のまま sequence_node_ids を返すことを検証"""
        svc = EngineService(evaluator=_FakeEvaluator())
        state = CoachAppState(engine_service=svc)
        self.assertTrue(state.load_kif(kif_text=SAMPLE_KIF_WITH_SCORES).is_ok())
        base_id = state._tree.mainline_ids[2]

        res = state.play_sequence(moves=["5g5f", "3c3d"], base_node_id=base_id, select_first=False, select_base=True)
        self.assertTrue(res.is_ok(), f"play_sequence failed: {res}")
        payload = res.value
        self.assertEqual(payload["current_id"], base_id)
        self.assertEqual(payload["base_node_id"], base_id)
        self.assertEqual(payload["applied_count"], 2)
        seq_ids = payload["sequence_node_ids"]
        assert isinstance(seq_ids, list)
        self.assertEqual(len(seq_ids), 3)
        self.assertEqual(seq_ids[0], base_id)
        self.assertEqual(seq_ids[1], payload["first_node_id"])
        # trace_sequence_node_ids 単体検証
        traced = gt.trace_sequence_node_ids(state._tree, base_id, ["5g5f", "3c3d"])
        self.assertEqual(traced, seq_ids)
        svc.close()

    def test_three_pane_layout_pv_step_bar_and_flat_tree_assets(self) -> None:
        """案A(3ペイン)・ピン留めMultiPV＆PVステップバー・1本道フラット分岐ツリー・空手順ジャンプUIの静的契約検証"""
        static_dir = REPO_ROOT / "coach_gui" / "static"
        html_text = (static_dir / "index.html").read_text(encoding="utf-8")
        css_text = (static_dir / "style.css").read_text(encoding="utf-8")
        av_js = (static_dir / "js" / "analysis_view.js").read_text(encoding="utf-8")
        cp_js = (static_dir / "js" / "chat_panel.js").read_text(encoding="utf-8")

        for token in ("pane-mid", "pv-step-bar", "pv-step-chips", "pin-eval-badge", "btn-pin-jump-base", "btn-pin-reanalyze"):
            self.assertIn(token, html_text)
        for token in ("@media (min-width: 1360px)", ".pane-mid", "white-space: nowrap", ".pv-chip"):
            self.assertIn(token, css_text)
        for token in ("findAncestorWithEval", "children.slice(1)", "Math.min(depth, 5)", "firstArrow: c.dst ? c : null"):
            self.assertIn(token, av_js)
        self.assertIn("局面を表示", cp_js)
        self.assertNotIn("@Coach_Protocol付き", html_text)
        self.assertNotIn(".style-picker", css_text)
        main_js = (static_dir / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn('payload.action === "mainline"', main_js)

    def test_mainline_check_tag_fallback_report_and_illegal_vs_rejection(self) -> None:
        """@Mainline_Contextの[王手]付与・Fallbackレポートの軸表記統一・非合法vs手順のエラー返却を検証"""
        # 1. play_move_on_tree / @Mainline_Context に [王手] が付与されること
        st_chk = shogi.parse_sfen("4k4/9/4G4/9/9/9/9/9/4K4 b G 1")
        tree = gt.create_initial_tree(shogi.to_sfen(st_chk)).value
        tree, node_chk, _ = gt.play_move_on_tree(tree, "G*5b").value
        self.assertIn("[王手]", node_chk.move_jp)
        ctx = gt.build_mainline_window_context(tree, node_chk.node_id)
        self.assertIn("[王手]", ctx)

        # 2. build_position_fallback_report が旧コンパス方位(↑北)や旧v5.0_raw記号・偽ピンを出さず軸表記へ統一されていること
        fb = gt.build_position_fallback_report(shogi.initial_board_state())
        self.assertIn("@Position_Rays", fb)
        self.assertNotIn("↑北", fb)
        self.assertNotIn("══>", fb)
        self.assertNotIn("防衛連結", fb)
        # 縦香→味方歩→自玉（歩はそもそも縦にしか動けず射線外へ出られない偽ピン）で絶対ピン誤記が出ないこと
        st_false_pin = shogi.parse_sfen("4k4/9/4l4/9/4P4/9/9/9/4K4 b - 1")
        fb_fp = gt.build_position_fallback_report(st_false_pin)
        self.assertNotIn("絶対盾", fb_fp)
        self.assertNotIn("@Absolute_Pins", fb_fp)

        # 3. what_if で非合法な vs 手順が指定された場合、最善手比較へすり替えずエラー記録されること
        class _ScriptedVsLlm:
            def __init__(self, replies: list[str]) -> None:
                self._replies = list(replies)

            def send(self, req: llm.ChatRequest) -> shogi.Result[str, str]:
                return shogi.Ok(self._replies.pop(0))

        svc = EngineService(evaluator=_FakeEvaluator())
        scripted = _ScriptedVsLlm(
            [
                '[ENGINE_QUERY: what_if | ask="▲76歩" | vs="▲99玉" | why="非合法vsテスト"]',
                "エラーを受けて既存データで回答しました。",
            ]
        )
        state = CoachAppState(engine_service=svc, llm_client=scripted)
        res = state.chat(
            {
                "provider": "gemini",
                "model": "gemini-helium",
                "autonomous": True,
                "max_steps": 3,
                "messages": [{"role": "user", "content": "比較して"}],
            }
        )
        self.assertTrue(res.is_ok(), f"chat failed: {res}")
        steps = res.value["agent_steps"]
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 1)
        self.assertFalse(steps[0]["ok"])
        self.assertIn("比較対象(vs)が非合法", steps[0]["summary"])
        svc.close()

    def test_hand_panel_fixed_height_and_docs_note_links(self) -> None:
        """持駒台の高さ固定(0pxレイアウトシフト)およびnote記事・和風バナーリンクの契約検証"""
        import re

        static_dir = REPO_ROOT / "coach_gui" / "static"
        css_text = (static_dir / "style.css").read_text(encoding="utf-8")
        bv_js = (static_dir / "js" / "board_view.js").read_text(encoding="utf-8")

        m_panel = re.search(r"\.hand-panel\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(m_panel)
        panel_body = m_panel.group(1) if m_panel else ""
        self.assertIn("height: 40px;", panel_body)
        self.assertNotIn("min-height:", panel_body)
        self.assertIn("flex-shrink: 0;", panel_body)

        m_pieces = re.search(r"\.hand-pieces\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(m_pieces)
        pieces_body = m_pieces.group(1) if m_pieces else ""
        self.assertIn("flex-wrap: nowrap;", pieces_body)
        self.assertIn("height: 100%;", pieces_body)

        m_empty = re.search(r"\.hand-empty\s*\{([^}]*)\}", css_text)
        self.assertIsNotNone(m_empty)
        empty_body = m_empty.group(1) if m_empty else ""
        self.assertIn("padding: 0;", empty_body)
        self.assertIn("line-height: 1;", empty_body)

        self.assertIn('sp.className = "hand-empty";', bv_js)
        self.assertNotIn('sp.className = "empty-note";', bv_js)

        note_url = "https://note.com/phi_protocol_lab/n/n7960f13a1af5"
        readme_path = REPO_ROOT / "KIKYO_README.md"
        if not readme_path.exists():
            readme_path = REPO_ROOT / "README.md"
        readme_text = readme_path.read_text(encoding="utf-8")
        self.assertIn(note_url, readme_text)
        banner_rel = "docs/images/kikyo_title_banner_wafu_1280x670.png"
        self.assertIn(banner_rel, readme_text)
        self.assertTrue((REPO_ROOT / banner_rel).is_file(), f"バナー画像が存在しません: {banner_rel}")

        guide_text = (REPO_ROOT / "docs" / "KIKYO_USER_GUIDE.md").read_text(encoding="utf-8")
        self.assertIn(note_url, guide_text)


if __name__ == "__main__":
    unittest.main()
