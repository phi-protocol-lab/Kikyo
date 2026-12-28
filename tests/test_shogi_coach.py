"""
test_shogi_coach.py: shogi_coach.py の純粋単体テスト ＆ フェイクUSI結合テスト
"""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coach_core import shogi
import shogi_coach as coach


class _FakeEvaluator:
    """テスト用の決定論的フェイク USI 評価器"""

    def __init__(
        self,
        responses: dict[str, list[coach.UsiEvalResult]] | None = None,
        engine_name: str = "FakeUSI-Test",
    ) -> None:
        self.responses = responses or {}
        self.engine_name = engine_name
        self.calls: list[tuple[str, int, int]] = []

    def evaluate(
        self,
        sfen: str,
        movetime_ms: int = 500,
        multipv: int = 1,
    ) -> list[coach.UsiEvalResult]:
        self.calls.append((sfen, movetime_ms, multipv))
        if sfen in self.responses:
            return self.responses[sfen][:multipv]
        st = shogi.parse_sfen(sfen)
        legals = shogi.generate_legal_candidates(st)
        out: list[coach.UsiEvalResult] = []
        for idx, cand in enumerate(legals[:multipv], 1):
            usi = coach.candidate_to_usi(cand)
            out.append(
                coach.UsiEvalResult(
                    score_sente_cp=100 - idx * 30,
                    mate_sente_plies=None,
                    pv_usi=(usi,),
                    depth=15,
                    nodes=100000,
                    nps=3000000,
                    multipv=idx,
                )
            )
        return out


class TestShogiCoach(unittest.TestCase):
    def test_usi_roundtrip_move_promote_and_drop(self) -> None:
        """移動・成り・駒打ちの USI ⇔ CandidateMove 往復変換が完全一致すること"""
        st0 = shogi.initial_board_state()
        for cand in shogi.generate_legal_candidates(st0):
            usi = coach.candidate_to_usi(cand)
            res = coach.usi_to_candidate(st0, usi)
            self.assertTrue(res.is_ok(), f"Roundtrip failed for {usi}: {res}")
            self.assertEqual(res.value, cand)

        # 駒打ち＆成りの往復
        st_mid = shogi.parse_sfen("4k4/9/9/9/9/9/9/1B7/4K4 b GP 1")
        for usi in ("G*5b", "P*5c", "8h3c+", "8h3c"):
            res = coach.usi_to_candidate(st_mid, usi)
            self.assertTrue(res.is_ok(), f"Failed for {usi}: {res}")
            self.assertEqual(coach.candidate_to_usi(res.value), usi)

    def test_normalize_usi_score_to_sente(self) -> None:
        """手番視点の USI スコア (cp / mate) が常に先手視点へ正規化されること"""
        self.assertEqual(coach.normalize_usi_score_to_sente(shogi.SENTE, "cp", "350"), (350, None))
        self.assertEqual(coach.normalize_usi_score_to_sente(shogi.GOTE, "cp", "350"), (-350, None))
        self.assertEqual(coach.normalize_usi_score_to_sente(shogi.GOTE, "cp", "-120"), (120, None))
        self.assertEqual(coach.normalize_usi_score_to_sente(shogi.SENTE, "mate", "5"), (None, 5))
        self.assertEqual(coach.normalize_usi_score_to_sente(shogi.GOTE, "mate", "5"), (None, -5))
        self.assertEqual(coach.normalize_usi_score_to_sente(shogi.GOTE, "mate", "-3"), (None, 3))

    def test_parse_usi_info_lines_multipv(self) -> None:
        """MultiPV の info 行群から各順位の最終結果が正しくパースされること"""
        lines = [
            "info depth 10 multipv 1 score cp 200 nodes 1000 nps 500000 pv 7g7f 8c8d",
            "info depth 12 multipv 1 score cp 330 nodes 5000 nps 1000000 pv P*8h 8i7g",
            "info depth 12 multipv 2 score cp 120 nodes 5000 nps 1000000 pv B*6d 7g7f",
        ]
        res = coach.parse_usi_info_lines(lines, turn=shogi.GOTE, multipv=2)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0].score_sente_cp, -330)
        self.assertEqual(res[0].pv_usi, ("P*8h", "8i7g"))
        self.assertEqual(res[1].score_sente_cp, -120)

    def test_parse_kif_and_apply_mixed_sequence(self) -> None:
        """KIFパース（評価付き・なし）および日本語Fuzzy＋USI混在手順の連続適用"""
        sample_kif = """
手数----指手---------消費時間--
   1 ７六歩(77)   ( 0:01/00:00:01)
*#指し手[50]▲７六歩 △８四歩
   2 ８四歩(83)   ( 0:01/00:00:02)
*#指し手[40]△８四歩
*#推奨手[-10]△３四歩 ▲２六歩
   3 投了
"""
        entries = coach.parse_kif_entries(sample_kif)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].move_raw, "７六歩(77)")
        self.assertEqual(entries[0].kif_played_score, 50)
        self.assertEqual(entries[1].kif_rec_score, -10)
        self.assertEqual(entries[1].kif_rec_pv, ("△３四歩", "▲２六歩"))

        res = coach.apply_move_sequence(shogi.initial_board_state(), ["▲76歩", "8c8d", "▲２六歩"])
        self.assertTrue(res.is_ok())
        st_end, jp_list, usi_list = res.value
        self.assertEqual(st_end.ply, 3)
        self.assertEqual(usi_list, ["7g7f", "8c8d", "2g2f"])
        self.assertEqual(jp_list, ["▲７六歩(77)[上]", "△８四歩(83)[上]", "▲２六歩(27)[上]"])

        # include_direction=False の場合は生トークンを返すこと
        res_plain = coach.apply_move_sequence(
            shogi.initial_board_state(), ["▲76歩", "8c8d"], include_direction=False
        )
        self.assertTrue(res_plain.is_ok())
        self.assertEqual(res_plain.value[1], ["▲７六歩(77)", "△８四歩(83)"])

    def test_topology_diff_detects_ray_and_escape_changes(self) -> None:
        """format_topology_diff が玉退路・射線・持ち駒の変化を正確に抽出すること"""
        st0 = shogi.initial_board_state()
        res = coach.apply_move_sequence(st0, ["7g7f"])
        self.assertTrue(res.is_ok())
        st1, jp1, _ = res.value
        s0 = coach.compute_topology_snapshot(st0, shogi.SENTE)
        s1 = coach.compute_topology_snapshot(st1, shogi.SENTE)
        diff_txt = coach.format_topology_diff(s0, s1, "main", jp1)
        self.assertIn("[Branch: main (1手終了時点の差分) | ▲７六歩(77)[上]]", diff_txt)
        self.assertIn("(斜め:空77,66,55,44)─敵狙い→[△33歩]", diff_txt)
        self.assertIn("▲利き1[88角] vs △利き2[21桂,22角]", diff_txt)
        self.assertIn("+射線: [▲88角]", diff_txt)

    def test_cli_what_if_analyze_review_with_fake_evaluator(self) -> None:
        """what-if / analyze / review CLI がフェイクUSI評価器で完走すること"""
        fake = _FakeEvaluator()

        # 1. what-if
        buf1 = io.StringIO()
        with patch("sys.stdout", buf1):
            rc1 = coach.main(
                ["what-if", "--ask", "▲76歩", "--vs", "▲26歩", "--no-ascii"],
                evaluator=fake,
            )
        self.assertEqual(rc1, 0)
        out1 = buf1.getvalue()
        self.assertIn("棋響 (Kikyo): What-If 構造比較", out1)
        self.assertIn("エンジン: FakeUSI-Test", out1)
        self.assertIn("Git風 1Dトポロジー差分", out1)

        # 2. analyze
        buf2 = io.StringIO()
        with patch("sys.stdout", buf2):
            rc2 = coach.main(["analyze", "--multipv", "2", "--no-ascii"], evaluator=fake)
        self.assertEqual(rc2, 0)
        out2 = buf2.getvalue()
        self.assertIn("MultiPV 構造比較", out2)
        self.assertIn("エンジン: FakeUSI-Test", out2)

        # 3. review
        with tempfile.TemporaryDirectory() as td:
            kif_p = Path(td) / "mini.kif"
            kif_p.write_text(
                "1 ７六歩(77)\n*#指し手[50]▲７六歩\n*#推奨手[350]▲２六歩\n2 ８四歩(83)\n",
                encoding="utf-8",
            )
            buf3 = io.StringIO()
            with patch("sys.stdout", buf3):
                rc3 = coach.main(["review", "--kif", str(kif_p), "--top", "1"], evaluator=fake)
            self.assertEqual(rc3, 0)
            out3 = buf3.getvalue()
            self.assertIn("1局ハイライト感想戦レポート", out3)
            self.assertIn("FakeUSI-Test で再解析済み", out3)
            # 本譜(実戦)の2手目 △84歩(83) がAI予想手にすり替わらず保持されていること
            self.assertIn("main(実戦) / Depth 2 (1〜2手目終了時点の差分) | ▲７六歩(77)[上] ➔ △８四歩(83)[上]", out3)
            self.assertIn(coach.REPORT_LEGEND_LINE, out3)

    def test_describe_move_direction_all_directions_and_sides(self) -> None:
        """先手・後手それぞれの全8方向および打駒の方向タグが指し手本人視点で完全一致すること"""
        sente_cases = [
            ((5, 4), (6, 3), "左上"),  # ▲63竜(54)
            ((6, 6), (7, 7), "左引"),  # ▲77銀(66)
            ((3, 6), (2, 6), "右寄"),  # ▲26玉(36)
            ((7, 7), (7, 6), "上"),    # ▲76歩(77)
            ((5, 7), (5, 8), "引"),    # ▲58玉(57)
            ((3, 6), (4, 6), "左寄"),  # ▲46玉(36)
            ((5, 5), (4, 4), "右上"),  # ▲44竜(55)
            ((5, 5), (4, 6), "右引"),  # ▲46竜(55)
        ]
        for src, dst, expected in sente_cases:
            cand = shogi.CandidateMove(
                token="▲test", src=src, dst=dst, piece_kind="OU",
                is_drop=False, is_promote=False, is_capture=False, is_same_sq=False,
            )
            self.assertEqual(
                coach.describe_move_direction(shogi.SENTE, cand),
                expected,
                f"SENTE {src}->{dst}",
            )
            self.assertEqual(
                coach.format_move_with_direction(shogi.SENTE, cand),
                f"▲test[{expected}]",
            )

        gote_cases = [
            ((3, 1), (2, 2), "左上"),  # △22玉(31)
            ((2, 2), (3, 1), "右引"),  # △31玉(22)
            ((8, 3), (8, 4), "上"),    # △84歩(83)
            ((5, 3), (5, 2), "引"),    # △52玉(53)
            ((5, 2), (4, 2), "左寄"),  # △42玉(52)
            ((5, 2), (6, 2), "右寄"),  # △62玉(52)
            ((5, 2), (6, 3), "右上"),  # △63玉(52)
            ((5, 2), (4, 1), "左引"),  # △41玉(52)
        ]
        for src, dst, expected in gote_cases:
            cand = shogi.CandidateMove(
                token="△test", src=src, dst=dst, piece_kind="OU",
                is_drop=False, is_promote=False, is_capture=False, is_same_sq=False,
            )
            self.assertEqual(
                coach.describe_move_direction(shogi.GOTE, cand),
                expected,
                f"GOTE {src}->{dst}",
            )
            self.assertEqual(
                coach.format_move_with_direction(shogi.GOTE, cand),
                f"△test[{expected}]",
            )

        # 打駒は方向タグを付与しないこと
        drop_cand = shogi.CandidateMove(
            token="△２五香打", src=None, dst=(2, 5), piece_kind="KY",
            is_drop=True, is_promote=False, is_capture=False, is_same_sq=False,
        )
        self.assertEqual(coach.describe_move_direction(shogi.GOTE, drop_cand), "")
        self.assertEqual(coach.format_move_with_direction(shogi.GOTE, drop_cand), "△２五香打")

    def test_parse_usi_handshake_and_setoption_filtering(self) -> None:
        """usi 応答からエンジン名とオプション一覧を抽出し、対応オプションのみ送信すること"""
        handshake = [
            "id name YaneuraOu NNUE 9.90",
            "id author yaneurao",
            "option name Threads type spin default 4 min 1 max 512",
            "option name USI_Hash type spin default 16 min 1 max 33554432",
            "option name OwnBook type check default true",
            "option name Minimum Thinking Time type spin default 2000 min 1000 max 100000",
            "usiok",
        ]
        name, opts = coach.parse_usi_handshake(handshake)
        self.assertEqual(name, "YaneuraOu NNUE 9.90")
        self.assertIn("Threads", opts)
        self.assertIn("Minimum Thinking Time", opts)
        self.assertNotIn("FV_SCALE", opts)

        # FV_SCALE 非対応エンジンでは fv_scale 指定しても未送信
        cmds, warns = coach.build_usi_setoption_commands(
            opts, threads=2, hash_mb=128, fv_scale=24, own_book=False
        )
        self.assertEqual(
            cmds,
            [
                "setoption name Threads value 2",
                "setoption name USI_Hash value 128",
                "setoption name OwnBook value false",
            ],
        )
        self.assertEqual(warns, [])

        # extra_options は既定値を上書きし、未記載オプションには警告を返す
        cmds2, warns2 = coach.build_usi_setoption_commands(
            opts,
            threads=4,
            hash_mb=256,
            extra_options=[("OwnBook", "true"), ("CustomOpt", "42")],
        )
        self.assertIn("setoption name OwnBook value true", cmds2)
        self.assertNotIn("setoption name OwnBook value false", cmds2)
        self.assertIn("setoption name CustomOpt value 42", cmds2)
        self.assertEqual(len(warns2), 1)
        self.assertIn("CustomOpt", warns2[0])

    def test_parse_cli_usi_options_and_resolve_engine_path(self) -> None:
        """--option パースとエンジンパス解決（未指定エラー・環境変数・CLI優先）の検証"""
        ok_res = coach.parse_cli_usi_options(["FV_SCALE=24", "EvalDir=C:/foo=bar/eval"])
        self.assertTrue(ok_res.is_ok())
        self.assertEqual(ok_res.value, (("FV_SCALE", "24"), ("EvalDir", "C:/foo=bar/eval")))

        self.assertTrue(coach.parse_cli_usi_options(["INVALID"]).is_err())
        self.assertTrue(coach.parse_cli_usi_options(["=123"]).is_err())
        self.assertTrue(coach.parse_cli_usi_options(["FV_SCALE=24\nquit"]).is_err())
        self.assertTrue(coach.parse_cli_usi_options(["FV_SCALE=24\rquit"]).is_err())

        with patch.dict("os.environ", {}, clear=True), patch.object(coach, "load_local_config", return_value={}):
            with self.assertRaises(ValueError):
                coach.resolve_engine_path("")
            self.assertEqual(coach.resolve_engine_path("C:/eng/a.exe"), Path("C:/eng/a.exe"))

        with patch.dict("os.environ", {"SHOGI_USI_ENGINE": "C:/env/b.exe"}, clear=True):
            self.assertEqual(coach.resolve_engine_path(""), Path("C:/env/b.exe"))
            self.assertEqual(coach.resolve_engine_path("C:/cli/c.exe"), Path("C:/cli/c.exe"))

    def test_usi_client_security_and_eof_guards(self) -> None:
        """改行注入拒否・ディレクトリ指定拒否・EOF時エラー検出の検証"""
        # 1. ディレクトリ指定は拡張子ガードまたは is_file() で拒否されること
        with tempfile.TemporaryDirectory() as td:
            client_dir = coach.UsiEngineClient(td)
            with self.assertRaises((FileNotFoundError, ValueError)):
                client_dir.__enter__()
            fake_exe_dir = Path(td) / "not_a_file.exe"
            fake_exe_dir.mkdir()
            client_exe_dir = coach.UsiEngineClient(fake_exe_dir)
            with self.assertRaises(FileNotFoundError):
                client_exe_dir.__enter__()

        # 2. _send は改行文字を含むコマンドを拒否すること
        client = coach.UsiEngineClient("dummy.exe")
        with self.assertRaises(ValueError):
            client._send("setoption name A value B\nquit")
        with self.assertRaises(ValueError):
            client._send("usi\risready")

        # 3. _wait_until は期待応答前にEOFになった場合、直近出力付きで RuntimeError を出すこと
        class _DummyProc:
            def __init__(self, lines: list[str]) -> None:
                self.stdout = io.StringIO("".join(lines))

        client._proc = _DummyProc(["info string eval file not found\n"])  # type: ignore[assignment]
        with self.assertRaises(RuntimeError) as ctx:
            client._wait_until("readyok")
        self.assertIn("readyok", str(ctx.exception))
        self.assertIn("eval file not found", str(ctx.exception))

    def test_absolute_pin_tag_in_topology_snapshot(self) -> None:
        """影の奥が敵玉(OU)で実際に移動制限を受ける射線に ‹※絶対ピン!› と absolute_pins が付与されること"""
        st_pin = shogi.parse_sfen("4k4/9/9/9/9/9/9/1+rB2K3/9 b - 1")
        snap = coach.compute_topology_snapshot(st_pin, shogi.SENTE)
        self.assertTrue(any("‹※絶対ピン!›" in r for r in snap.rays), f"No pin tag in {snap.rays}")
        self.assertTrue(any("[▲78角]は[△88竜]により完全不動(動くと▲48玉に王手)" == p for p in snap.absolute_pins))
        ke_txt = coach.format_king_escape_absolute(st_pin)
        self.assertIn("@Absolute_Pins", ke_txt)
        self.assertIn("[▲78角]は[△88竜]により完全不動", ke_txt)

    def test_true_pin_vs_false_pin_and_98th_ply_branch(self) -> None:
        """偽ピン（縦香×縦専用歩）を除外し、真の絶対ピン（完全不動/一部制限）とピン駒名を厳密出力すること"""
        # 1. 非直線座標でも安全に "" を返すこと（無限ループ防御）
        st0 = shogi.initial_board_state()
        self.assertEqual(coach.classify_ray_pin_restriction(st0.board, (1, 5), (2, 3), (3, 1)), "")
        self.assertNotIn("@Absolute_Pins", coach.format_king_escape_absolute(st0))

        # 2. 98手目候補#2 Depth 5: ▲28香は△18飛により完全不動、△24歩は縦軸専用のため偽ピン除外
        st98 = shogi.parse_sfen("1r5n+L/5l1k1/3gp1sg1/4s2p1/pp1p1P3/4Pp3/1P1SB1S2/2G1GK3/7L1 w B2NL2Prn7p 98")
        s0 = coach.compute_topology_snapshot(st98)
        r5 = coach.apply_move_sequence(st98, ["R*1h", "L*2h", "4b4e", "N*3e", "2c3d"])
        self.assertTrue(r5.is_ok())
        st5, jp5, _ = r5.value
        s5 = coach.compute_topology_snapshot(st5)

        self.assertEqual(coach.classify_ray_pin_restriction(st5.board, (2, 8), (2, 4), (2, 2)), "")
        self.assertEqual(coach.classify_ray_pin_restriction(st5.board, (1, 8), (2, 8), (4, 8)), "full")

        diff_txt = coach.format_topology_diff(s0, s5, "rank#2 / Depth 5", jp5)
        self.assertIn("+絶対ピン発生: [▲28香]は[△18飛]により完全不動(動くと▲48玉に王手)", diff_txt)
        self.assertNotIn("[△24歩]は", diff_txt)
        self.assertIn("[▲28香](2筋縦:空27,26,25)─敵狙い→[△24歩] ￤ 影:[△22玉]\n", diff_txt)
        self.assertIn("▲利き1[28香](実効0:▲28香ピン) vs △利き2[", diff_txt)

    def test_pv_resonance_highlights_extend_short_pv_and_king_safety_context(self) -> None:
        """43手目PV内の7手目▲97角打共鳴検出・動的Depth7展開・短PV自動補完・入城ルールの検証"""
        st43 = shogi.parse_sfen("lr5nl/2g2kg2/4ppsp1/p1pps1p1p/1p1n3P1/P1PSSPP1P/1P2P1N2/2GK1G3/LN5RL b BPb 43")
        pv_67 = ("P*6g", "8e8f", "8g8f", "8a8f", "3g4e", "3c4d", "B*9g", "8f8a", "9g6d", "7b6c")

        # 1. Floodgate辞書がある環境では7手目▲97角打が最高共鳴として検出されること
        hits, best_depth = coach.extract_pv_resonance_highlights(st43, pv_67)
        if (Path(coach.__file__).resolve().parent / "floodgate_signatures.json").is_file():
            self.assertEqual(best_depth, 7)
            line = coach.format_pv_resonance_line(hits)
            self.assertIn("7手目 ▲９七角打", line)
            self.assertIn("飛車直射", line)

        # 2. run_analyze で use_resonance True/False 切替と動的Depth 7展開、入城ルール確認
        fake = _FakeEvaluator(
            responses={
                shogi.to_sfen(st43): [
                    coach.UsiEvalResult(107, None, pv_67, depth=15, nodes=1000, nps=2000000, multipv=1),
                ]
            }
        )
        rep_on = coach.run_analyze(st43, fake, multipv=1, use_resonance=True)
        self.assertIn("[King_Safety_Context]", rep_on)
        self.assertIn("Depth 10 (仮想43〜52手目終了時点の差分)", rep_on)
        self.assertIn("▲64角:安全1/全8(△当たり)", rep_on)
        if hits:
            self.assertIn("PV急所手筋(Floodgate共鳴):", rep_on)

        rep_off = coach.run_analyze(st43, fake, multipv=1, use_resonance=False)
        self.assertNotIn("PV急所手筋(Floodgate共鳴):", rep_off)

        # 3. 短PV自動補完: 2手PVが延長され、4手以上のPVは追加探索しないこと
        st0 = shogi.initial_board_state()
        ext_fake = _FakeEvaluator()
        short_ext = coach.extend_pv_if_short(st0, ("7g7f", "3c3d"), ext_fake, movetime_ms=600)
        self.assertGreater(len(short_ext), 2)
        self.assertEqual(len(ext_fake.calls), 1)

        long_pv = ("7g7f", "3c3d", "2g2f", "8c8d")
        long_ext = coach.extend_pv_if_short(st0, long_pv, ext_fake, movetime_ms=600)
        self.assertEqual(long_ext, long_pv)
        self.assertEqual(len(ext_fake.calls), 1)

    def test_detect_pv_transpositions_exact_partial_and_same_turn_guard(self) -> None:
        """手順前後の完全同一局面合流・同手番初手登場・相手番同マス打誤検知防止の検証"""
        # 1. 完全同一局面合流
        st0 = shogi.initial_board_state()
        exact = coach.detect_pv_transpositions(
            st0,
            [(1, ("7g7f", "3c3d", "2g2f")), (2, ("2g2f", "3c3d", "7g7f"))],
        )
        self.assertEqual(len(exact), 1)
        self.assertIn("候補#1(3手目) と 候補#2(3手目) は完全同一局面へ合流", exact[0])

        # 2. 43手目の部分合流 (候補#1の3手目に候補#3初手▲67歩打が登場)
        st43 = shogi.parse_sfen("lr5nl/2g2kg2/4ppsp1/p1pps1p1p/1p1n3P1/P1PSSPP1P/1P2P1N2/2GK1G3/LN5RL b BPb 43")
        partial = coach.detect_pv_transpositions(
            st43,
            [
                (1, ("6h5h", "4c4d", "P*6g")),
                (3, ("P*6g", "8e8f", "8g8f")),
            ],
        )
        self.assertEqual(len(partial), 1)
        self.assertIn("候補#1の3手目に候補#3の初手(▲６七歩打)が登場", partial[0])

        # 3. 相手番（2手目）の同マス駒打ち P*5e は誤検知されないこと
        st_drop = shogi.parse_sfen("4k4/9/9/9/9/9/9/9/4K4 b Pp 1")
        no_false = coach.detect_pv_transpositions(
            st_drop,
            [(1, ("5i4h", "P*5e")), (2, ("P*5e", "5a4b"))],
        )
        self.assertEqual(no_false, [])

        # 4. run_analyze へ ※手順前後メモ: が出力されること
        fake = _FakeEvaluator(
            responses={
                shogi.to_sfen(st43): [
                    coach.UsiEvalResult(131, None, ("6h5h", "4c4d", "P*6g"), 15, 1000, 2000000, 1),
                    coach.UsiEvalResult(107, None, ("P*6g", "8e8f", "8g8f"), 15, 1000, 2000000, 2),
                ]
            }
        )
        rep = coach.run_analyze(st43, fake, multipv=2, use_resonance=False)
        self.assertIn("※手順前後メモ:", rep)
        self.assertIn("候補#1の3手目に候補#2の初手(▲６七歩打)が登場", rep)
        self.assertIn("(#1比 24cp差 / Δ勝率1.0%:ほぼ互角(棋風の好み))", rep)
        self.assertIn("[Eval_Nuance]", rep)
        self.assertIn("段数は盤面表記の数字をそのまま呼び暗算変換するな", rep)

        # 5. マイナス評価値同士の200cp以上差および詰み絡み判定
        fake_neg = _FakeEvaluator(
            responses={
                shogi.to_sfen(st43): [
                    coach.UsiEvalResult(-805, None, ("6h5h",), 20, 1000, 2000000, 1),
                    coach.UsiEvalResult(-1022, None, ("P*6g",), 20, 1000, 2000000, 2),
                    coach.UsiEvalResult(None, -5, ("4f4e",), 20, 1000, 2000000, 3),
                ]
            }
        )
        rep_neg = coach.run_analyze(st43, fake_neg, multipv=3, use_resonance=False)
        self.assertIn("(#1比 217cp差 / Δ勝率5.3%:⚡有力なポイント(やや疑問))", rep_neg)
        self.assertIn("(#1比 詰み絡み / Δ勝率", rep_neg)

    def test_winrate_review_refutation_and_what_if_best_match(self) -> None:
        """勝率ベースReview抽出（決着済み詰み逃し除外＆真の逆転優先）・直後とがめ・What-If最善手一致の検証"""
        # 1. 勝率ベース抽出: 決着済み(-3600 vs -30000)の詰み逃しより逆転(+800 vs -800)と非決着詰み逃しを優先
        recs = [
            (9, -227, 54),       # 序盤微差の50%跨ぎ
            (54, 1085, -1411),   # 大逆転
            (75, 1294, 29987),   # 非決着帯の詰み逃し
            (87, -888, 811),     # 先手→後手逆転
            (140, -3616, -29983),  # 既に決着済み(勝率99%超)の詰み逃し
            (146, -3422, -29983),  # 同上
        ]
        picked = coach.pick_review_highlight_plies(recs, top_n=3)
        self.assertEqual(picked, [54, 75, 87])

        # 2. Match17 75手目の直後とがめ (▲51角打 -> △51同金(+角 / ▲61竜へ当たり))
        m17 = Path(coach.__file__).resolve().parent / "matches" / "match17_piyosuke.kif"
        if m17.is_file():
            entries, states = coach._load_kif_states(m17)
            ref75 = coach.describe_immediate_refutation(states[74], entries[74].move_raw, entries[75].move_raw)
            self.assertIn("△５一同金(52)[引]", ref75)
            self.assertIn("+角", ref75)
            self.assertIn("▲61竜へ当たり", ref75)

        # 3. What-If 最善手一致時は同じ手同士を比較せず次善手#2と自動比較すること
        st0 = shogi.initial_board_state()
        fake = _FakeEvaluator(
            responses={
                shogi.to_sfen(st0): [
                    coach.UsiEvalResult(150, None, ("7g7f", "3c3d"), 20, 1000, 2000000, 1),
                    coach.UsiEvalResult(102, None, ("2g2f", "8c8d"), 20, 1000, 2000000, 2),
                ]
            }
        )
        rep = coach.run_what_if(st0, ["7g7f"], [], fake, use_resonance=False)
        self.assertIn("✨最善手一致！(次善手候補#2との比較)", rep)
        self.assertIn("[ask/最善] ▲７六歩(77)[上]", rep)
        self.assertIn("[vs/次善 ] ▲２六歩(27)[上]", rep)

    def test_coach_protocol_balance_breakdown_and_hand_events(self) -> None:
        """@Coach_Protocol 自動埋め込み＆--no-protocol・天秤(玉/ピン分離)・途中収支の検証"""
        fake = _FakeEvaluator()

        # 1. デフォルトで @Coach_Protocol が出力され、--no-protocol で省略されること
        buf_on = io.StringIO()
        with patch("sys.stdout", buf_on):
            rc_on = coach.main(["analyze", "--multipv", "1", "--no-ascii"], evaluator=fake)
        self.assertEqual(rc_on, 0)
        self.assertIn("@Coach_Protocol", buf_on.getvalue())
        self.assertIn("[Fact_Only]", buf_on.getvalue())
        # 初期局面Analyzeはピン・実効制約が出ないため動的選択で [King_Revival] は省略され、フル版定数には含まれること
        self.assertNotIn("[King_Revival]", buf_on.getvalue())
        self.assertIn("[King_Revival]", coach.COACH_PROTOCOL_BLOCK)

        buf_off = io.StringIO()
        with patch("sys.stdout", buf_off):
            rc_off = coach.main(["analyze", "--multipv", "1", "--no-ascii", "--no-protocol"], evaluator=fake)
        self.assertEqual(rc_off, 0)
        self.assertNotIn("@Coach_Protocol", buf_off.getvalue())

        # 2. 天秤で 玉進入不可(玉1) と 絶対ピン(ピン1) が区別されること
        # 52後手玉、42後手金(12先手竜で水平ピン)、43先手金(32先手竜の紐付き)
        board_mix = {
            (5, 2): shogi.Piece(shogi.GOTE, "OU"),
            (4, 2): shogi.Piece(shogi.GOTE, "KI"),
            (4, 3): shogi.Piece(shogi.SENTE, "KI"),
            (1, 2): shogi.Piece(shogi.SENTE, "RY"),
            (3, 2): shogi.Piece(shogi.SENTE, "RY"),
            (5, 9): shogi.Piece(shogi.SENTE, "OU"),
        }
        st_mix = shogi.BoardState(
            board=board_mix,
            hands={shogi.SENTE: {}, shogi.GOTE: {}},
            turn=shogi.SENTE,
            ply=80,
            last_dest=None,
            history=(),
        )
        snap_mix = coach.compute_topology_snapshot(st_mix, shogi.SENTE)
        bal_43 = snap_mix.contested_balances.get("[▲43金]", "")
        self.assertIn("▲利き1[32竜] vs △利き2[42金,52玉](実効0:玉1,△42金ピン)", bal_43, f"Unexpected balance: {bal_43}")
        self.assertIn("[△42金]は[▲32竜]により軸外へ移動不可(動くと△52玉に王手)", snap_mix.absolute_pins)

        # 2b. 絶対座標軸表記と絶対主語 @King_Escape の検証
        self.assertEqual(coach.describe_ray_board_direction((1, 8), (4, 8)), "8段横")
        self.assertEqual(coach.describe_ray_board_direction((8, 8), (4, 8)), "8段横")
        self.assertEqual(coach.describe_ray_board_direction((1, 8), (1, 5)), "1筋縦")
        self.assertEqual(coach.describe_ray_board_direction((4, 2), (4, 5)), "4筋縦")
        self.assertEqual(coach.describe_ray_board_direction((8, 8), (3, 3)), "斜め")
        self.assertEqual(coach.describe_ray_board_direction((5, 7), (7, 9)), "斜め")
        self.assertEqual(coach.describe_ray_board_direction((1, 5), (2, 3)), "跳躍")
        ke_abs = coach.format_king_escape_absolute(st_mix)
        self.assertIn("▲先手玉[▲59玉]", ke_abs)
        self.assertIn("△後手玉[△52玉]", ke_abs)
        self.assertNotIn("自玉", ke_abs)
        self.assertNotIn("敵玉", ke_abs)

        # 3. 途中収支 (捕獲 +歩 / 打駒 -歩) が抽出され差分へ出力されること
        st_seq = shogi.parse_sfen("lnsgkgsnl/1r5b1/p1ppppppp/9/1p7/9/PPPPPPPPP/1B5R1/LNSGKGSNL w - 1")
        evs = coach.summarize_hand_events(st_seq, ["8e8f", "8g8f", "8b8f", "P*8g"])
        self.assertEqual(
            evs,
            [
                "▲８六同歩(87)[上](+歩)",
                "△８六同飛(82)[上](+歩)",
                "▲８七歩打(-歩)",
            ],
        )
        s0 = coach.compute_topology_snapshot(st_seq, shogi.GOTE)
        res_end = coach.apply_move_sequence(st_seq, ["8e8f", "8g8f", "8b8f", "P*8g"])
        self.assertTrue(res_end.is_ok())
        s1 = coach.compute_topology_snapshot(res_end.value[0], shogi.GOTE)
        diff_txt = coach.format_topology_diff(s0, s1, "test", res_end.value[1], hand_events=evs)
        self.assertIn("途中収支: ▲８六同歩(87)[上](+歩) ➔ △８六同飛(82)[上](+歩) ➔ ▲８七歩打(-歩)", diff_txt)

    def test_check_tag_and_check_truth_protocol(self) -> None:
        """王手の手のみに [王手] が付与され、非王手(△65桂等)には付かないこと・[王手]付き入力解決・[Check_Truth]の検証"""
        # 1. 豊島戦76手目仮想局面のPV10手はすべて非王手（△65桂を王手と誤認させない）
        st_toyo = shogi.parse_sfen("l6nl/3gkg1s1/2nbp2p1/p1Pp1pP1p/4P2P1/P1+pPBPS1P/4G1K2/1+r1SG4/LN5RL w S3Pn 76")
        pv_toyo = ["7f6f", "5g6f", "6c3f", "3g3f", "7c6e", "6f6g", "8h9i", "P*6c", "6b6c", "P*6f"]
        res_toyo = coach.apply_move_sequence(st_toyo, pv_toyo)
        self.assertTrue(res_toyo.is_ok())
        jp_toyo = res_toyo.value[1]
        self.assertEqual(len(jp_toyo), 10)
        self.assertTrue(all("[王手]" not in mv for mv in jp_toyo), f"Unexpected check tag in {jp_toyo}")
        self.assertEqual(jp_toyo[4], "△６五桂(73)[左上]")

        # 2. 王手の手（打駒王手・移動王手）には確実に [王手] が付くこと
        st_chk = shogi.parse_sfen("4k4/9/4P4/9/9/9/9/9/4K4 b G 1")
        r_drop = coach.apply_move_sequence(st_chk, ["G*5b"])
        self.assertTrue(r_drop.is_ok())
        self.assertEqual(r_drop.value[1], ["▲５二金打[王手]"])

        st98 = shogi.parse_sfen("1r5n+L/5l1k1/3gp1sg1/4s2p1/pp1p1P3/4Pp3/1P1SB1S2/2G1GK3/7L1 w B2NL2Prn7p 98")
        r_seq = coach.apply_move_sequence(st98, ["R*1h", "L*2h"])
        self.assertTrue(r_seq.is_ok())
        self.assertEqual(r_seq.value[1][0], "△１八飛打[王手]")
        self.assertEqual(r_seq.value[1][1], "▲２八香打")

        # 3. resolve_any_move が [王手]・[上/引/左/右] 付きトークンを安全に解決できること
        r_tagged = coach.resolve_any_move(st_chk, "▲５二金打[王手]")
        self.assertTrue(r_tagged.is_ok())
        self.assertEqual(coach.candidate_to_usi(r_tagged.value), "G*5b")
        r_dir_tagged = coach.resolve_any_move(shogi.initial_board_state(), "▲７六歩(77)[上][王手]")
        self.assertTrue(r_dir_tagged.is_ok())
        self.assertEqual(coach.candidate_to_usi(r_dir_tagged.value), "7g7f")

        # 4. @Coach_Protocol に [Check_Truth] とヘッダ凡例注釈が含まれること
        self.assertIn("[Check_Truth]", coach.COACH_PROTOCOL_BLOCK)
        rep = coach.run_analyze(st_chk, _FakeEvaluator(), multipv=1, use_resonance=False)
        self.assertIn("王手の手のみ[王手]付与", rep)

    def test_two_stage_verified_review_fujii_curve_and_same_move_rejection(self) -> None:
        """手番方向付き損失・藤井曲線適応しきい値・Stage 2 同一手/好手拒否の検証"""
        # 1. 手番方向付き損失計算
        self.assertEqual(coach.compute_mover_loss_cp(shogi.SENTE, 100, 400), 300)
        self.assertEqual(coach.compute_mover_loss_cp(shogi.SENTE, 500, 200), -300)
        self.assertEqual(coach.compute_mover_loss_cp(shogi.GOTE, 400, 100), 300)
        self.assertEqual(coach.compute_mover_loss_cp(shogi.GOTE, 100, 400), -300)

        # 2. pick_review_highlight_plies: 好手(負損失)・同一手除外 & 藤井曲線適応フォールバック(200→80)
        fujii_recs = [
            coach.ReviewScanRecord(ply=51, turn=shogi.SENTE, played_cp=250, rec_cp=50, played_usi="3e3d", scan_best_usi="2e2d"),  # 先手好手(-200cp) -> 除外
            coach.ReviewScanRecord(ply=56, turn=shogi.GOTE, played_cp=180, rec_cp=0, played_usi="4d8h+", scan_best_usi="P*3f"),    # 後手損失+180cp
            coach.ReviewScanRecord(ply=66, turn=shogi.GOTE, played_cp=760, rec_cp=620, played_usi="P*6e", scan_best_usi="6c5b"),   # 後手損失+140cp
            coach.ReviewScanRecord(ply=70, turn=shogi.GOTE, played_cp=1150, rec_cp=920, played_usi="5b6c", scan_best_usi="5b6c"),  # 同一手 -> 除外
            coach.ReviewScanRecord(ply=74, turn=shogi.GOTE, played_cp=29993, rec_cp=1500, played_usi="S*2g", scan_best_usi="G*5e"),  # 後手詰み見落とし
        ]
        # fallback なしでは 200cp 超の 74 のみ
        self.assertEqual(coach.pick_review_highlight_plies(fujii_recs, top_n=5, min_cp_gap=200), [74])
        # fallback=80 で藤井曲線の 56, 66 も拾いつつ好手(51)と同一手(70)は除外
        self.assertEqual(
            coach.pick_review_highlight_plies(fujii_recs, top_n=5, min_cp_gap=200, fallback_min_cp_gap=80),
            [56, 66, 74],
        )

        # 3. collect_verified_review_branches: Stage 2 同一手拒否・詰み発見好手拒否・浅スキャン幻影拒否・空入力安全
        self.assertEqual(coach.collect_verified_review_branches([], [], _FakeEvaluator()), ([], {}))

        kif_txt = "1 ７六歩(77)\n2 ８四歩(83)\n3 ２六歩(27)\n4 ３四歩(33)\n"
        entries = coach.parse_kif_entries(kif_txt)
        states = [shogi.initial_board_state()]
        for e in entries:
            states.append(shogi.apply_candidate_move(states[-1], coach.resolve_any_move(states[-1], e.move_raw).value))
        sfens = [shogi.to_sfen(s) for s in states]

        class _Stage2FilterEvaluator:
            engine_name = "Stage2CheckUSI"

            def evaluate(self, sfen: str, movetime_ms: int = 500, multipv: int = 1) -> list[coach.UsiEvalResult]:
                idx = sfens.index(sfen)
                if movetime_ms <= 120:
                    # Stage 1 浅スキャン:
                    # ply 1 (▲76歩): +300 -> +50 (先手損失+250, scan_best != played)
                    # ply 2 (△84歩): +50 -> +400 (後手損失+350, 真の疑問手)
                    # ply 3 (▲26歩): +400 -> +250 (先手損失+150, 浅スキャン幻影)
                    # ply 4 (△34歩): +250 -> +420 (後手損失+170, 本解析では後手好手・詰み発見)
                    scan_table = {
                        0: (300, None, ("2g2f",)),
                        1: (50, None, ("3c3d",)),
                        2: (400, None, ("5g5f",)),
                        3: (250, None, ("8d8e",)),
                        4: (420, None, ("2f2e",)),
                    }
                    cp, mate, pv = scan_table[idx]
                    return [coach.UsiEvalResult(cp, mate, pv, depth=12, nps=1000000, multipv=1)]
                # Stage 2 本解析 (movetime_ms=400):
                # ply 1: best_usi == "7g7f" (本譜と完全一致 -> 拒否!)
                # ply 2: base=+50 (best="3c3d") vs played=+420 (後手損失+370cp -> 採用!)
                # ply 3: base=+420 (best="5g5f") vs played=+400 (先手損失+20cp < 50 -> 拒否!)
                # ply 4: base=+400 (best="8d8e") vs played=-詰(5手) (後手側が詰み発見で大幅有利化 -> 拒否!)
                deep_table = {
                    0: (100, None, ("7g7f",)),
                    1: (50, None, ("3c3d",)),
                    2: (420, None, ("5g5f",)),
                    3: (400, None, ("8d8e",)),
                    4: (None, -5, ("5i5h",)),
                }
                cp, mate, pv = deep_table[idx]
                return [coach.UsiEvalResult(cp, mate, pv, depth=20, nps=2000000, multipv=1)]

        branches, scan_scores = coach.collect_verified_review_branches(
            entries=entries,
            states=states,
            evaluator=_Stage2FilterEvaluator(),
            top_n=5,
            movetime_ms=400,
            scan_movetime_ms=120,
            use_kif_scores=False,
        )
        self.assertEqual(len(scan_scores), 4)
        self.assertEqual([b.ply for b in branches], [2])
        self.assertEqual(branches[0].mover_loss_cp, 370)
        self.assertEqual(branches[0].best_pv_usi[0], "3c3d")

        # 0分岐時の明示メッセージ
        empty_rep = coach.format_review_report(entries, states, [], engine_name="Stage2CheckUSI", include_protocol=False)
        self.assertIn("明確な疑問手・評価値急変", empty_rep)

    def test_escape_open_close_diff_and_desperate_spite_check_detector(self) -> None:
        """玉退路の開通/閉鎖マス明示(松尾戦62手目)・敗勢時延命王手検出(松尾戦74手目)・新プロトコルの検証"""
        # 1. @Coach_Protocol の肯定表現 [Direction_Tag]・[Desperate_Check_Context]・[Story_Flow]・比喩最大1箇所
        self.assertIn("[右寄]`=右へ横移動", coach.COACH_PROTOCOL_BLOCK)
        self.assertNotIn("言い換えるな", coach.COACH_PROTOCOL_BLOCK)
        self.assertIn("[Desperate_Check_Context]", coach.COACH_PROTOCOL_BLOCK)
        self.assertIn("[Story_Flow]", coach.COACH_PROTOCOL_BLOCK)
        self.assertIn("最大1箇所", coach.COACH_PROTOCOL_BLOCK)

        # 2. 松尾戦62手目 △51金(41)[右寄]: 退路数 3->3 でも (開通:41 / 閉鎖:51) が出力されること
        matsuo_p = Path(coach.__file__).resolve().parent / "matches" / "Fujii_vs_Matsuo20210323.kif"
        if matsuo_p.is_file():
            entries, states = coach._load_kif_states(matsuo_p)
            s61 = coach.compute_topology_snapshot(states[61], shogi.GOTE)
            s62 = coach.compute_topology_snapshot(states[62], shogi.GOTE)
            diff62 = coach.format_topology_diff(s61, s62, "main / Depth 1", ["△５一金(41)[右寄]"])
            self.assertIn("(開通:41 / 閉鎖:51)", diff62)

            # 3. 松尾戦74手目: 敗勢(-1908cp)・本譜被詰(+詰7)・推奨 △58金[王手]→▲58同玉 は True
            st73 = states[73]
            ev_best_spite = coach.UsiEvalResult(1908, None, ("6h5h", "4i5h", "S*6i"), depth=20, nps=2000000, multipv=1)
            ev_played_mated = coach.UsiEvalResult(None, 7, ("N*7e",), depth=22, nps=2000000, multipv=1)
            self.assertTrue(coach.is_desperate_spite_check_pv(st73, ev_best_spite, ev_played_mated))

            # 非王手の受け手 (△54歩など) や僅差(-500cp)では False
            ev_best_close = coach.UsiEvalResult(500, None, ("6h5h", "4i5h"), depth=20, nps=2000000, multipv=1)
            self.assertFalse(coach.is_desperate_spite_check_pv(st73, ev_best_close, ev_played_mated))
            ev_best_nonchk = coach.UsiEvalResult(1908, None, ("S*5b", "N*7e"), depth=20, nps=2000000, multipv=1)
            self.assertFalse(coach.is_desperate_spite_check_pv(st73, ev_best_nonchk, ev_played_mated))

            # 4. format_review_report が ⏳敗勢時の延命王手 と ※AI補足 を出力すること
            br_spite = coach.VerifiedReviewBranch(
                ply=74,
                turn=shogi.GOTE,
                played_usi="S*2g",
                played_jp="△２七銀打",
                ev_best=ev_best_spite,
                ev_played=ev_played_mated,
                best_pv_usi=("6h5h", "4i5h", "S*6i"),
                best_pv_jp=("△５八金(68)[左寄][王手]", "▲５八同玉(49)[左上]", "△６九銀打[王手]"),
                mover_loss_cp=28085,
                wr_delta_pct=4.0,
                has_mate_swing=True,
                verdict="⏳敗勢時の延命王手(大勢は変わらず)",
                is_desperate_check=True,
            )
            rep_spite = coach.format_review_report(entries, states, [br_spite], engine_name="TestUSI")
            self.assertIn("⏳敗勢時の延命王手(大勢は変わらず)", rep_spite)
            self.assertIn("※AI補足: すでに相手勝勢（大差）で", rep_spite)

        # 5. 勝勢側の即詰み逃し（Match17 75手目型）は False
        st_win = shogi.parse_sfen("4k4/9/4P4/9/9/9/9/9/4K4 b G 1")
        ev_best_win = coach.UsiEvalResult(2500, None, ("G*5b", "5a5b"), depth=20, nps=2000000, multipv=1)
        ev_played_loss = coach.UsiEvalResult(None, -5, ("5i4h",), depth=20, nps=2000000, multipv=1)
        self.assertFalse(coach.is_desperate_spite_check_pv(st_win, ev_best_win, ev_played_loss))

        # 6. deprioritize=True の延命王手は同程度の通常分岐より低優先になること
        recs = [
            coach.ReviewScanRecord(ply=56, turn=shogi.GOTE, played_cp=500, rec_cp=0),
            coach.ReviewScanRecord(ply=74, turn=shogi.GOTE, played_cp=29993, rec_cp=1900, deprioritize=True),
        ]
        self.assertEqual(coach.pick_review_highlight_plies(recs, top_n=1, min_cp_gap=0), [56])

    def test_scan_movetime_scaling_board_removal_diff_and_decided_delay(self) -> None:
        """scan_movetime_ms 自動連動・盤上消滅(移動/捕獲)と接触消滅の区別・既決着敗勢の非王手延命判定の検証"""
        # 1. derive_review_scan_movetime_ms の境界値
        self.assertEqual(coach.derive_review_scan_movetime_ms(300), 120)
        self.assertEqual(coach.derive_review_scan_movetime_ms(500), 120)
        self.assertEqual(coach.derive_review_scan_movetime_ms(1000), 250)
        self.assertEqual(coach.derive_review_scan_movetime_ms(2000), 400)
        self.assertEqual(coach.derive_review_scan_movetime_ms(3000), 500)
        self.assertEqual(coach.derive_review_scan_movetime_ms(5000), 800)

        # 2. 松尾戦62手目 Depth 5 では捕獲された [△63歩] が -盤上消滅(移動/捕獲) として出力されること
        matsuo_p = Path(coach.__file__).resolve().parent / "matches" / "Fujii_vs_Matsuo20210323.kif"
        if matsuo_p.is_file():
            entries, states = coach._load_kif_states(matsuo_p)
            diff5 = coach._build_branch_two_point_diff(
                states[61], shogi.GOTE, [e.move_raw for e in entries[61:66]], "main(実戦)"
            )
            self.assertIn("-盤上消滅(移動/捕獲) [△63歩]", diff5)

        # 3. 駒が盤上に残ったまま相手利きだけ離れた場合は -接触消滅 になること
        st_stay = shogi.parse_sfen("4k4/9/4p4/9/4R4/9/9/9/4K4 b - 1")
        s_before = coach.compute_topology_snapshot(st_stay, shogi.SENTE)
        r_away = coach.apply_move_sequence(st_stay, ["5e6e"])
        self.assertTrue(r_away.is_ok())
        s_after = coach.compute_topology_snapshot(r_away.value[0], shogi.SENTE)
        diff_stay = coach.format_topology_diff(s_before, s_after, "away", r_away.value[1])
        self.assertIn("-接触消滅 [△53歩]", diff_stay)
        self.assertNotIn("-盤上消滅(移動/捕獲) [△53歩]", diff_stay)

        # 4. 既決着敗勢(+2222 / 相手勝率97%超)かつ非王手受け(△46桂打型)でも ⏳敗勢時の延命(大勢は変わらず) になること
        kif_txt = "1 ７六歩(77)\n2 ８四歩(83)\n"
        ents = coach.parse_kif_entries(kif_txt)
        sts = [shogi.initial_board_state()]
        for e in ents:
            sts.append(shogi.apply_candidate_move(sts[-1], coach.resolve_any_move(sts[-1], e.move_raw).value))
        sfens = [shogi.to_sfen(s) for s in sts]

        class _DecidedNonCheckDelayEval:
            engine_name = "DelayUSI"

            def evaluate(self, sfen: str, movetime_ms: int = 500, multipv: int = 1) -> list[coach.UsiEvalResult]:
                idx = sfens.index(sfen)
                if idx == 0:
                    return [coach.UsiEvalResult(2222, None, ("7g7f",), depth=20, nps=2000000, multipv=1)]
                if idx == 1:
                    # ply 2 (後手番): 推奨 △34歩 (+2222, 非王手) vs 本譜 △84歩 (+詰7手)
                    return [coach.UsiEvalResult(2222, None, ("3c3d", "2g2f"), depth=20, nps=2000000, multipv=1)]
                return [coach.UsiEvalResult(None, 7, ("2g2f",), depth=22, nps=2000000, multipv=1)]

        brs, _ = coach.collect_verified_review_branches(
            ents, sts, _DecidedNonCheckDelayEval(), top_n=5, movetime_ms=400, scan_movetime_ms=120, use_kif_scores=False
        )
        self.assertEqual(len(brs), 1)
        self.assertEqual(brs[0].ply, 2)
        self.assertTrue(brs[0].is_desperate_check)
        self.assertEqual(brs[0].verdict, "⏳敗勢時の延命(大勢は変わらず)")
        rep = coach.format_review_report(ents, sts, brs, engine_name="DelayUSI", include_protocol=False)
        self.assertIn("即詰みを先延ばしにする延命手（実戦的な逆転筋ではない）", rep)

    def test_phase16_ray_anchors_check_noise_filter_step_tags_diff_of_diffs_and_winrate_labels(self) -> None:
        """Phase 16: 射線役割アンカー・王手放置スパム抑制・接触上限・発生手目タグ・直接比較・局面要約・Δ勝率ラベル・Φ_Langヘッダーの検証"""
        # 1. Φ_Lang 解析スイッチ＆プロトコル規約
        proto_full = coach.format_protocol_block()
        self.assertTrue(proto_full.startswith("[ phi:v3.8 |"))
        self.assertIn("@Pipe", proto_full)
        self.assertIn("[Step_Attribution]", proto_full)
        self.assertIn("[Cross_Domain_Analogy]", proto_full)
        self.assertIn("`Δ勝率` を最重視", proto_full)
        self.assertIn("`10%以上`", proto_full)

        # 2. Δ勝率ベースの判定ラベル: 優勢帯432cp(Δ3.0%)と互角帯445cp(Δ17.9%)の明確な区別
        self.assertEqual(coach.classify_eval_gap(432, has_mate_swing=False, wr_delta_pct=3.0), "優勢内の精度差(方針の違い)")
        self.assertEqual(coach.classify_eval_gap(445, has_mate_swing=False, wr_delta_pct=17.9), "⚠️大差(最大の分水嶺)")
        self.assertEqual(coach.classify_eval_gap(304, has_mate_swing=False, wr_delta_pct=6.6), "⚡有力なポイント(やや疑問)")
        self.assertEqual(coach.classify_eval_gap(24, has_mate_swing=False, wr_delta_pct=1.0), "ほぼ互角(棋風の好み)")

        # 3. 王手中局面で (実効0:王手放置1) スパムが出ないこと（真の王手状態は1行注記）
        st_in_chk = shogi.parse_sfen("4k4/4R4/9/9/9/1p7/1P7/9/4K4 w - 1")
        snap_chk = coach.compute_topology_snapshot(st_in_chk)
        self.assertTrue(snap_chk.in_check)
        for bal in snap_chk.contested_balances.values():
            self.assertNotIn("王手放置", bal)
        diff_chk = coach.format_topology_diff(coach.compute_topology_snapshot(shogi.initial_board_state()), snap_chk, "chk", [])
        self.assertIn("手番側玉に王手がかかっている局面", diff_chk)

        # 4. 松尾戦実棋譜での統合検証（射線アンカー・発生手目タグ・接触上限・直接比較＆駒損得逆転・コンパクト局面要約・分岐間ダイジェスト）
        matsuo_p = Path(coach.__file__).resolve().parent / "matches" / "Fujii_vs_Matsuo20210323.kif"
        if matsuo_p.is_file():
            entries, states = coach._load_kif_states(matsuo_p)

            # 4a. 51手目 ▲34飛: 味方支え vs 敵狙いアンカー分離＋5手後の通算手数タグ
            diff51 = coach._build_branch_two_point_diff(
                states[50], shogi.SENTE, [e.move_raw for e in entries[50:55]], "main(実戦)"
            )
            self.assertIn("[▲34飛](4段横:空0)─味方支え→[▲24歩]", diff51)
            self.assertIn("[▲34飛](4段横:空0)─敵狙い→[△44角] ￤ 影:[△84飛]", diff51)
            self.assertIn("開通:48(55手目▲37角)", diff51)

            # 4b. 接触件数上限フィルタ (max_contacts=2)
            s50 = coach.compute_topology_snapshot(states[50])
            s55 = coach.compute_topology_snapshot(states[55])
            attr51 = coach._collect_step_change_attribution(states[50], [e.move_raw for e in entries[50:55]])
            diff_lim = coach.format_topology_diff(
                s50, s55, "lim", ["▲３四飛(35)[上]"], max_contacts=2, focus_squares=attr51.focus_squares
            )
            self.assertIn("件の遠方・軽微な接触変化を省略", diff_lim)

            # 4c. 56手目 直接比較サマリ: 本譜(▲41銀打タダ捨て後 +420) vs 推奨(△36歩打→▲59角 -25) で駒損得逆転シグナル発火
            main56 = [e.move_raw for e in entries[55:58]]  # △88角成 ▲41銀打 △同金 (3手後: 先手銀損)
            best56 = ["P*3f", "3g5i", "4d8h+"]              # △36歩打 ▲59角 △88角成 (3手後)
            comp56 = coach.format_branch_comparison_summary(
                states[55],
                main56,
                best56,
                "main(実戦)",
                "if_best(推奨)",
                coach.UsiEvalResult(420, None, (), depth=20),
                coach.UsiEvalResult(-25, None, (), depth=20),
                max_plies=3,
            )
            self.assertIn("[直接比較: main(実戦)(58手目/3手後) vs if_best(推奨)(仮想58手目/3手後)]", comp56)
            # 途中収支にも王手タグが付与されること
            st_chk_hand = shogi.parse_sfen("4k4/9/4G4/9/9/9/9/9/4K4 b G 1")
            ev_chk = coach.summarize_hand_events(st_chk_hand, ["G*5b"])
            self.assertTrue(ev_chk and "[王手]" in ev_chk[0])
            self.assertIn("持駒差:", comp56)
            self.assertIn("52退路3[51,61,62](広がり4/上部0)/▲接触0 vs if_best(推奨):52退路3[41,61,62](広がり4/上部0)/▲接触0", comp56)
            self.assertIn("※注目: 駒損得と評価値の向きが逆転", comp56)

            # 4d. コンパクト基準局面要約＆分岐間1行経過ダイジェスト
            compact56 = coach.format_compact_position_summary(states[55])
            self.assertIn("基準局面 玉形:", compact56)
            self.assertIn("基準局面 大駒:", compact56)
            self.assertIn("基準局面 持駒:", compact56)
            interval51_56 = coach.summarize_interval_between_plies(entries, states, 51, 56)
            self.assertIn("前回からの経過 (52〜55手目):", interval51_56)
            self.assertIn("37付近で駒交換", interval51_56)

    def test_phase17_review_short_pv_extension_and_protocol_refinements(self) -> None:
        """Phase 17: 1局感想戦TOP Nの短PV自動補完および視点混同防止・比喩非強制化の検証"""
        # 1. プロトコル文言の検証
        proto = coach.format_protocol_block()
        self.assertIn("上下左右を使わず", proto)
        self.assertIn("毎ターン強制・誇張禁止", proto)

        # 2. 推奨PVが2手で途切れた分岐が extend_short_pv=True で4手以上に自動補完されること
        kif_txt = "1 ７六歩(77)\n2 ８四歩(83)\n"
        entries = coach.parse_kif_entries(kif_txt)
        states = [shogi.initial_board_state()]
        for e in entries:
            states.append(shogi.apply_candidate_move(states[-1], coach.resolve_any_move(states[-1], e.move_raw).value))
        sfens = [shogi.to_sfen(s) for s in states]
        st_after_2 = coach.apply_move_sequence(states[1], ["3c3d", "2g2f"]).value[0]
        sfen_ext = shogi.to_sfen(st_after_2)

        class _ShortPvReviewEval:
            engine_name = "ShortPvUSI"

            def __init__(self) -> None:
                self.ext_called = 0

            def evaluate(self, sfen: str, movetime_ms: int = 500, multipv: int = 1) -> list[coach.UsiEvalResult]:
                if sfen == sfen_ext:
                    self.ext_called += 1
                    return [coach.UsiEvalResult(50, None, ("8c8d", "2f2e", "8d8e"), depth=14, nps=1000000, multipv=1)]
                idx = sfens.index(sfen)
                if idx == 0:
                    return [coach.UsiEvalResult(0, None, ("7g7f",), depth=16, nps=1000000, multipv=1)]
                if idx == 1:
                    # ply 2 (△84歩): 推奨は 2手だけの短PV ("3c3d", "2g2f")
                    return [coach.UsiEvalResult(0, None, ("3c3d", "2g2f"), depth=16, nps=1000000, multipv=1)]
                return [coach.UsiEvalResult(450, None, ("2g2f", "3c3d"), depth=16, nps=1000000, multipv=1)]

        ev_on = _ShortPvReviewEval()
        brs_on, _ = coach.collect_verified_review_branches(
            entries, states, ev_on, top_n=5, movetime_ms=400, scan_movetime_ms=120,
            use_kif_scores=False, extend_short_pv=True, include_null_move=False,
        )
        self.assertEqual(len(brs_on), 1)
        self.assertEqual(ev_on.ext_called, 1)
        self.assertEqual(brs_on[0].best_pv_usi, ("3c3d", "2g2f", "8c8d", "2f2e", "8d8e"))
        self.assertEqual(len(brs_on[0].best_pv_jp), 5)
        self.assertEqual(brs_on[0].ev_best.pv_usi, brs_on[0].best_pv_usi)

        # extend_short_pv=False では補助探索を行わないこと
        ev_off = _ShortPvReviewEval()
        brs_off, _ = coach.collect_verified_review_branches(
            entries, states, ev_off, top_n=5, movetime_ms=400, scan_movetime_ms=120,
            use_kif_scores=False, extend_short_pv=False, include_null_move=False,
        )
        self.assertEqual(ev_off.ext_called, 0)
        self.assertEqual(brs_off[0].best_pv_usi, ("3c3d", "2g2f"))

    def test_phase18_king_space_losing_attack_null_move_threat_and_protocols(self) -> None:
        """Phase 18: 玉の2手脱出空間＆上部開拓度・交換損当たり降格・1手パス役割ラベル・王手安全スキップ・2階建てプロトコル検証"""
        # 1. 2階建てプロトコル ([Threat_Truth] & [Intent_Reading])
        proto = coach.format_protocol_block()
        self.assertIn("[Threat_Truth]", proto)
        self.assertIn("[Intent_Reading]", proto)

        # 2. 1手パス役割ラベル分類 (詰めろ / 放置厳禁 / 継続の狙い / 緩やかな狙い)
        lbl_mate, _ = coach.classify_null_move_threat(
            shogi.GOTE, coach.UsiEvalResult(900, None, ()), coach.UsiEvalResult(None, -7, ("S*7i",))
        )
        self.assertEqual(lbl_mate, "【詰めろ(放置で7手詰み)】")
        lbl_must, _ = coach.classify_null_move_threat(
            shogi.GOTE, coach.UsiEvalResult(612, None, ()), coach.UsiEvalResult(-1263, None, ("6h6g",))
        )
        self.assertEqual(lbl_must, "【放置厳禁(受け必須)】")
        lbl_cont, _ = coach.classify_null_move_threat(
            shogi.SENTE, coach.UsiEvalResult(200, None, ()), coach.UsiEvalResult(520, None, ("P*6d",))
        )
        self.assertEqual(lbl_cont, "【継続の狙い】")
        lbl_mild, _ = coach.classify_null_move_threat(
            shogi.SENTE, coach.UsiEvalResult(100, None, ()), coach.UsiEvalResult(150, None, ("7g7f",))
        )
        self.assertEqual(lbl_mild, "【緩やかな狙い】")

        # 3. 王手中局面では probe_null_move_threat が評価器を呼ばずに None を返すこと
        st_chk = shogi.parse_sfen("4k4/4R4/9/9/9/9/9/9/4K4 w - 1")
        fake_guard = _FakeEvaluator()
        self.assertIsNone(coach.probe_null_move_threat(st_chk, fake_guard, movetime_ms=150))
        self.assertEqual(len(fake_guard.calls), 0)

        # 4. 交換損の当たり降格: 紐付き67銀(価値5)に敵の57馬(価値11)のみが当たる場合 losing_attack_keys に登録されること
        st_lose = shogi.parse_sfen("4k4/9/9/9/9/9/3S+b4/2G6/4K4 b - 1")
        snap_lose = coach.compute_topology_snapshot(st_lose)
        self.assertIn("[▲67銀]", snap_lose.losing_attack_keys)
        p_lose = coach._contact_change_priority("[▲67銀]", "new", snap_lose, snap_lose, frozenset())
        p_normal = coach._contact_change_priority("[▲67銀]", "new", snap_lose, coach.TopologySnapshot(
            snap_lose.sente_king, snap_lose.gote_king, snap_lose.hands, snap_lose.rays,
            snap_lose.contested_balances, snap_lose.major_mobility, False
        ), frozenset())
        self.assertEqual(p_normal - p_lose, 50)

        # 5. 岡部vs三浦戦実棋譜での玉の懐（隣接1でも2手空間4・上部4 / 121手目上部封鎖0 vs 上部脱出2）検証
        okabe_p = Path(coach.__file__).resolve().parent / "matches" / "Okabe_vs_Miura20261209.kif"
        if okabe_p.is_file():
            entries, states = coach._load_kif_states(okabe_p)
            sp77_g = coach.analyze_king_space(states[76], shogi.GOTE)
            self.assertEqual((sp77_g.adj_safe, sp77_g.space_d2, sp77_g.upper_space), (1, 4, 4))
            compact77 = coach.format_compact_position_summary(states[76])
            self.assertIn("広がり4/上部4", compact77)
            ke77 = coach.format_king_escape_absolute(states[76])
            self.assertIn("玉の懐(広がり)4マス(上部4)", ke77)

            # 121手目: 本譜5手後(上部2) vs 推奨5手後(上部0)
            st121_m5 = coach.apply_move_sequence(states[120], [e.move_raw for e in entries[120:125]]).value[0]
            st121_b5 = coach.apply_move_sequence(states[120], ["6e2a", "2b2a", "N*1c", "2a3b", "P*3c"]).value[0]
            self.assertEqual(coach.analyze_king_space(st121_m5, shogi.GOTE).upper_space, 2)
            self.assertEqual(coach.analyze_king_space(st121_b5, shogi.GOTE).upper_space, 0)

        # 6. What-If および Review の include_null_move=True で [1手パス検証/ が出力されること
        st0 = shogi.initial_board_state()
        rep_wi = coach.run_what_if(st0, ["7g7f"], ["2g2f"], _FakeEvaluator(), use_resonance=False, include_null_move=True)
        self.assertIn("[1手パス検証/", rep_wi)

        kif_mini = "1 ７六歩(77)\n*#指し手[50]▲７六歩\n*#推奨手[350]▲２六歩\n2 ８四歩(83)\n"
        ents_m = coach.parse_kif_entries(kif_mini)
        sts_m = [shogi.initial_board_state()]
        for e in ents_m:
            sts_m.append(shogi.apply_candidate_move(sts_m[-1], coach.resolve_any_move(sts_m[-1], e.move_raw).value))
        brs_nm, _ = coach.collect_verified_review_branches(
            ents_m, sts_m, _FakeEvaluator(), top_n=1, movetime_ms=200, include_null_move=True
        )
        self.assertEqual(len(brs_nm), 1)
        self.assertGreaterEqual(len(brs_nm[0].threat_notes), 1)
        rep_rv = coach.format_review_report(ents_m, sts_m, brs_nm, include_protocol=True)
        self.assertIn("[1手パス検証/", rep_rv)
        self.assertIn("[Threat_Truth]", rep_rv)
        self.assertIn("[Intent_Reading]", rep_rv)

    def test_phase19_null_move_spatial_link_abs_ply_rays_and_two_tier_protocol(self) -> None:
        """Phase 19: 1手パス空間連関判定(別方面分離)・通算/仮想手数同期・絶対座標射線・2ブロックプロトコル検証"""
        # 1. @Coach_Protocol の2ブロック構成および衝突解消ルールの検証
        proto = coach.format_protocol_block()
        idx_guard = proto.index("■ 厳守制約")
        idx_style = proto.index("■ 解説スタイル")
        self.assertLess(idx_guard, idx_style)
        self.assertIn("本文出力では `[王手]` を残さず", proto)
        self.assertIn("上下左右を使わず「8筋の縦利き」「4段目の横利き」", proto)
        self.assertIn("`別方面` は直前手の狙いでなく", proto)
        self.assertIn("本譜:`81手目`、変化/推奨:`仮想81手目`", proto)

        # 2. format_null_move_threat_line の別方面ラベル付与検証
        th_linked = coach.NullMoveThreat(
            label="【放置厳禁(受け必須)】",
            null_eval=coach.UsiEvalResult(-300, None, ("G*6d",)),
            pv_jp=("△６四金打",),
            mover_gain_cp=500,
            is_linked_to_last_move=True,
        )
        th_unrelated = coach.NullMoveThreat(
            label="【放置厳禁(受け必須)】",
            null_eval=coach.UsiEvalResult(-300, None, ("G*6d",)),
            pv_jp=("△６四金打",),
            mover_gain_cp=500,
            is_linked_to_last_move=False,
        )
        th_unrelated_mate = coach.NullMoveThreat(
            label="【詰めろ(放置で7手詰み)】",
            null_eval=coach.UsiEvalResult(None, -7, ("S*7i",)),
            pv_jp=("△７九銀打",),
            mover_gain_cp=29000,
            is_linked_to_last_move=False,
        )
        self.assertIn("【放置厳禁(受け必須)】", coach.format_null_move_threat_line("本譜86手目", th_linked))
        self.assertNotIn("別方面", coach.format_null_move_threat_line("本譜86手目", th_linked))
        self.assertIn("【別方面の放置厳禁(受け必須)】", coach.format_null_move_threat_line("本譜86手目", th_unrelated))
        self.assertIn("【別方面の詰めろ(放置で7手詰み)】", coach.format_null_move_threat_line("本譜112手目", th_unrelated_mate))

        # 3. 合成局面での遠距離レーザー射線連関 vs 射線外別方面の検証
        # ▲88飛を打った直後(last_dest=(8,8)): 8筋レーザー上の ▲82歩打 は True、無関係な ▲15歩 は False
        st_laser = shogi.parse_sfen("4k4/9/9/9/9/8P/9/1R7/4K4 w P 10")
        st_laser = shogi.BoardState(
            board=st_laser.board, hands=st_laser.hands, turn=st_laser.turn,
            ply=st_laser.ply, last_dest=(8, 8), history=st_laser.history,
        )
        null_laser = shogi.BoardState(
            board=st_laser.board, hands=st_laser.hands, turn=shogi.SENTE,
            ply=st_laser.ply, last_dest=(8, 8), history=st_laser.history,
        )
        cand_on_ray = coach.usi_to_candidate(null_laser, "P*8b").value
        cand_far = coach.usi_to_candidate(null_laser, "1f1e").value
        self.assertTrue(coach.is_threat_linked_to_last_move(st_laser, cand_on_ray))
        self.assertFalse(coach.is_threat_linked_to_last_move(st_laser, cand_far))

        # 4. 岡部vs三浦戦実棋譜での4ケース空間連関＋通算/仮想手数同期検証
        okabe_p = Path(coach.__file__).resolve().parent / "matches" / "Okabe_vs_Miura20261209.kif"
        if okabe_p.is_file():
            entries, states = coach._load_kif_states(okabe_p)

            def _check_link(ply_after: int, null_usi: str) -> bool:
                st_a = states[ply_after]
                null_st = shogi.BoardState(
                    board=st_a.board, hands=st_a.hands, turn=shogi.opposite_turn(st_a.turn),
                    ply=st_a.ply, last_dest=st_a.last_dest, history=st_a.history,
                )
                c = coach.usi_to_candidate(null_st, null_usi).value
                return coach.is_threat_linked_to_last_move(st_a, c)

            # 80手目 △57馬 -> △84馬(同一駒活用) = True
            self.assertTrue(_check_link(80, "5g8d"))
            # 86手目 △58同と -> △64金打(別方面の馬いじめ) = False
            self.assertFalse(_check_link(86, "G*6d"))
            # 109手目 ▲43銀打 -> ▲34桂打(近接＆王手) = True
            self.assertTrue(_check_link(109, "N*3d"))
            # 112手目 △31歩打 -> △67と(別方面) = False
            self.assertFalse(_check_link(112, "6h6g"))

            # probe_null_move_threat 経由で 86手目 △58同と + G*6d が is_linked_to_last_move=False になること
            st86 = states[86]
            null86 = shogi.BoardState(
                board=st86.board, hands=st86.hands, turn=shogi.GOTE,
                ply=st86.ply, last_dest=st86.last_dest, history=st86.history,
            )
            fake86 = _FakeEvaluator(
                responses={
                    shogi.to_sfen(null86): [coach.UsiEvalResult(-250, None, ("G*6d",), depth=16, multipv=1)],
                }
            )
            th86 = coach.probe_null_move_threat(
                st86, fake86, normal_eval=coach.UsiEvalResult(350, None, ()), movetime_ms=150
            )
            self.assertIsNotNone(th86)
            assert th86 is not None
            self.assertFalse(th86.is_linked_to_last_move)
            self.assertIn("【別方面の放置厳禁(受け必須)】", coach.format_null_move_threat_line("本譜86手目 △５八同と", th86))

            # 通算手数タグ: 77手目分岐の本譜は 77〜81手目＆80手目△57馬、推奨は 仮想77〜81手目＆仮想N手目
            diff77_main = coach._build_branch_two_point_diff(
                states[76], shogi.SENTE, [e.move_raw for e in entries[76:81]], "main(実戦)", is_virtual=False
            )
            self.assertIn("main(実戦) / Depth 5 (77〜81手目終了時点の差分)", diff77_main)
            self.assertIn("閉鎖:79(80手目△57馬)", diff77_main)

            diff77_virt = coach._build_branch_two_point_diff(
                states[76], shogi.SENTE, [e.move_raw for e in entries[76:81]], "if_best(推奨)", is_virtual=True
            )
            self.assertIn("if_best(推奨) / Depth 5 (仮想77〜81手目終了時点の差分)", diff77_virt)
            self.assertIn("閉鎖:79(仮想80手目△57馬)", diff77_virt)

            # 1手パス検証タグにも通算/仮想手数が出力されること
            rep_wi77 = coach.run_what_if(
                states[76], ["P*7d"], ["8d8e"], _FakeEvaluator(), use_resonance=False, include_null_move=True
            )
            self.assertIn("[1手パス検証/ask(仮想77手目)", rep_wi77)
            self.assertIn("[1手パス検証/vs(仮想77手目)", rep_wi77)

    def test_phase20_ray_verb_arrow_and_review_insertion_merge(self) -> None:
        """Phase 20: 射線矢印動詞化(主語逆転防止＆内部方向語廃止)および感想戦1手間挟み合流自動検出の検証"""
        # 1. detect_review_branch_insertion_merge: 100手目相当の1手間挟み合流を0ms検出
        note = coach.detect_review_branch_insertion_merge(
            base_ply=99,
            played_usi="P*1b",
            played_jp="△１二歩打",
            best_pv_usi=("P*1e", "1f1e", "P*1b", "7f8e"),
            best_pv_jp=("△１五歩打", "▲１五同飛(16)[上]", "△１二歩打", "▲８五銀(76)[左上]"),
        )
        self.assertEqual(
            note,
            "  ※1手間挟み合流: 推奨手順の仮想102手目に本譜初手(△１二歩打)が登場（先に △１五歩打 ➔ ▲１五同飛(16)[上] を挟む手順前後）",
        )

        # 2. 相手番(idx=1)に同一USIが出ても誤検知しないこと、および非合流・空USIは空文字
        self.assertEqual(
            coach.detect_review_branch_insertion_merge(
                base_ply=10, played_usi="P*5e", played_jp="▲５五歩打",
                best_pv_usi=("7g7f", "P*5e", "2g2f"), best_pv_jp=("▲７六歩", "△５五歩打", "▲２六歩"),
            ),
            "",
        )
        self.assertEqual(
            coach.detect_review_branch_insertion_merge(
                base_ply=10, played_usi="", played_jp="", best_pv_usi=("7g7f", "3c3d", "2g2f"), best_pv_jp=()
            ),
            "",
        )

        # 3. 岡部vs三浦戦117手目 ▲62飛打: 主語(▲62飛)─味方支え→目的語(▲65馬) の単方向出力＋9筋9段側等の不在確認
        okabe_p = Path(coach.__file__).resolve().parent / "matches" / "Okabe_vs_Miura20261209.kif"
        if okabe_p.is_file():
            entries, states = coach._load_kif_states(okabe_p)
            diff117 = coach._build_branch_two_point_diff(
                states[116], shogi.SENTE, ["R*6b"], "rank#1", is_virtual=True
            )
            self.assertIn("[▲62飛](6筋縦:空63,64)─味方支え→[▲65馬] ￤ 影:[▲67銀]", diff117)
            self.assertIn("[▲62飛](2段横:空52)─敵狙い→[△42金] ￤ 影:[△22玉] ‹※絶対ピン!›", diff117)
            for banned in ("1筋側", "9筋側", "1段側", "9段側", "──>"):
                self.assertNotIn(banned, diff117)

            # 4. format_review_report に ※1手間挟み合流: が出力されること（100手目）
            br100 = coach.VerifiedReviewBranch(
                ply=100,
                turn=shogi.GOTE,
                played_usi="P*1b",
                played_jp="△１二歩打",
                ev_best=coach.UsiEvalResult(813, None, ("P*1e", "1f1e", "P*1b", "7f8e"), depth=16),
                ev_played=coach.UsiEvalResult(1080, None, ("7f8e",), depth=16),
                best_pv_usi=("P*1e", "1f1e", "P*1b", "7f8e"),
                best_pv_jp=("△１五歩打", "▲１五同飛(16)[上]", "△１二歩打", "▲８五銀(76)[左上]"),
                mover_loss_cp=267,
                wr_delta_pct=5.2,
                has_mate_swing=False,
                verdict="⚡有力なポイント(やや疑問)",
            )
            rep100 = coach.format_review_report(entries, states, [br100], include_protocol=True)
            self.assertIn("※1手間挟み合流: 推奨手順の仮想102手目に本譜初手(△１二歩打)が登場", rep100)
            self.assertIn("─味方支え→", rep100)

        # 5. Phase 20.1: 互角帯のツークツワンク/手待ち局面ラベルと別方面接頭辞ガード
        lbl_zug, g_zug = coach.classify_null_move_threat(
            shogi.SENTE, coach.UsiEvalResult(33, None, ()), coach.UsiEvalResult(0, None, ("7i8h",))
        )
        self.assertEqual(lbl_zug, "【手待ち・間合い局面(手番渡し歓迎)】")
        self.assertEqual(g_zug, -33)
        lbl_wait, _ = coach.classify_null_move_threat(
            shogi.SENTE, coach.UsiEvalResult(16, None, ()), coach.UsiEvalResult(34, None, ("6i7i",))
        )
        self.assertEqual(lbl_wait, "【手待ち・間合い局面(手番渡し歓迎)】")
        # 互角帯外(+800 -> +810)および評価値不明(None)では手待ちラベルにならないこと
        lbl_non_even, _ = coach.classify_null_move_threat(
            shogi.SENTE, coach.UsiEvalResult(800, None, ()), coach.UsiEvalResult(810, None, ("7g7f",))
        )
        self.assertEqual(lbl_non_even, "【緩やかな狙い】")
        lbl_unknown, _ = coach.classify_null_move_threat(
            shogi.SENTE, coach.UsiEvalResult(None, None, ()), coach.UsiEvalResult(None, None, ("7g7f",))
        )
        self.assertEqual(lbl_unknown, "【緩やかな狙い】")
        # 後手番のツークツワンク(-20 -> +10: 後手目線gain=-30)と通常緩やか(-20 -> -100: gain=+80)
        lbl_gote_zug, g_gote_zug = coach.classify_null_move_threat(
            shogi.GOTE, coach.UsiEvalResult(-20, None, ()), coach.UsiEvalResult(10, None, ("4b4a",))
        )
        self.assertEqual(lbl_gote_zug, "【手待ち・間合い局面(手番渡し歓迎)】")
        self.assertEqual(g_gote_zug, -30)
        lbl_gote_mild, g_gote_mild = coach.classify_null_move_threat(
            shogi.GOTE, coach.UsiEvalResult(-20, None, ()), coach.UsiEvalResult(-100, None, ("6d6e",))
        )
        self.assertEqual(lbl_gote_mild, "【緩やかな狙い】")
        self.assertEqual(g_gote_mild, 80)
        # 手待ち・間合い局面には is_linked_to_last_move=False でも 別方面の を付けないこと
        th_wait = coach.NullMoveThreat(
            label="【手待ち・間合い局面(手番渡し歓迎)】",
            null_eval=coach.UsiEvalResult(0, None, ("7i8h",)),
            pv_jp=("▲８八玉(79)[左上]",),
            mover_gain_cp=-33,
            is_linked_to_last_move=False,
        )
        line_wait = coach.format_null_move_threat_line("ask(仮想39手目) ▲７九玉", th_wait)
        self.assertIn("【手待ち・間合い局面(手番渡し歓迎)】", line_wait)
        self.assertNotIn("別方面", line_wait)
        self.assertIn("【手待ち・間合い局面(手番渡し歓迎)】", coach.format_protocol_block())

        # 6. Phase 20.2: 本譜に対する相手最善のとがめPV (0ms復活・一致時抑制)
        if okabe_p.is_file():
            entries, states = coach._load_kif_states(okabe_p)
            # 77手目 ▲74歩打 の実戦78手目は △47と(3g4g)。相手最善とがめが △56歩(5e5f) なら1行出力
            ev_refute_diff = coach.UsiEvalResult(-174, None, ("5e5f", "6g5f", "N*6d"), depth=18)
            line_diff = coach.format_played_refutation_line(
                states[77], entries[77].move_raw, ev_refute_diff, base_ply=states[76].ply
            )
            self.assertIn("※相手最善のとがめ(本譜78手目と別手): △５六歩(55)[上] ➔ ▲５六同銀(67)[右上] ➔ △６四桂打", line_diff)

            # 実戦78手目 △47と(3g4g) と一致していれば重複出力せず空文字
            ev_refute_same = coach.UsiEvalResult(-95, None, ("3g4g", "7d7c+"), depth=18)
            self.assertEqual(
                coach.format_played_refutation_line(states[77], entries[77].move_raw, ev_refute_same, base_ply=states[76].ply),
                "",
            )
            # 最終手(actual_reply_raw=None)および空PVの境界チェック
            line_no_reply = coach.format_played_refutation_line(states[77], None, ev_refute_diff, base_ply=states[76].ply)
            self.assertIn("※相手最善のとがめ: △５六歩(55)[上]", line_no_reply)
            self.assertEqual(
                coach.format_played_refutation_line(states[77], entries[77].move_raw, coach.UsiEvalResult(-95, None, ()), base_ply=states[76].ply),
                "",
            )

            # format_review_report 経由で本譜行直後に埋め込まれること
            br77 = coach.VerifiedReviewBranch(
                ply=77,
                turn=shogi.SENTE,
                played_usi="P*7d",
                played_jp="▲７四歩打",
                ev_best=coach.UsiEvalResult(356, None, ("8d8e", "5e5f"), depth=18),
                ev_played=ev_refute_diff,
                best_pv_usi=("8d8e", "5e5f"),
                best_pv_jp=("▲８五馬(84)[引]", "△５六歩(55)[上]"),
                mover_loss_cp=530,
                wr_delta_pct=18.4,
                has_mate_swing=False,
                verdict="⚠️大差(最大の分水嶺)",
            )
            rep77 = coach.format_review_report(entries, states, [br77], include_protocol=True)
            self.assertIn("※相手最善のとがめ(本譜78手目と別手): △５六歩(55)[上]", rep77)
            self.assertIn("相手が逃した真のとがめ筋", rep77)


if __name__ == "__main__":
    unittest.main()
