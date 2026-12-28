"""
tests/test_shogi_engine.py
『棋響 (Kikyo)』純粋将棋盤面エンジン (coach_core/shogi/)・曖昧指し手解決 (coach_core/moves.py)・
Floodgate 手筋共鳴統合 (coach_core/resonance.py) の単体・境界セキュリティ・等価回帰・構造ガードテスト。
"""

from __future__ import annotations

import ast
import importlib.util
import sys
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import shogi_coach as coach
from coach_core import moves, resonance, runtime_paths, shogi
from coach_core.shogi import geometry, rules, state

RELEASE_CI_PATH = REPO_ROOT / "release_v526" / "shogi_ci_engine.py"
RELEASE_SIDECAR_PATH = REPO_ROOT / "release_v526" / "shogi_resonance_sidecar.py"
FLOODGATE_DB_PATH = REPO_ROOT / "floodgate_signatures.json"


def _load_module_from_path(mod_name: str, file_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(mod_name, str(file_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestShogiStateAndContracts(unittest.TestCase):
    def test_result_types_and_single_source_identity(self) -> None:
        ok_val = shogi.Ok(10).map(lambda x: x * 2)
        err_val = shogi.Err("bad").map(lambda x: x * 2)
        self.assertTrue(ok_val.is_ok())
        self.assertFalse(ok_val.is_err())
        self.assertEqual(ok_val.value, 20)
        self.assertFalse(err_val.is_ok())
        self.assertTrue(err_val.is_err())
        self.assertEqual(err_val.error, "bad")

        # サブパッケージ窓口・実体・他モジュール経由の Ok/Err が単一クラスであること
        self.assertIs(shogi.Ok, state.Ok)
        self.assertIs(shogi.Err, state.Err)
        st0 = shogi.initial_board_state()
        r_mv = moves.resolve_any_move(st0, "7g7f")
        self.assertIsInstance(r_mv, shogi.Ok)
        r_bad = moves.resolve_any_move(st0, "9z9z")
        self.assertIsInstance(r_bad, shogi.Err)
        r_seq = coach.apply_move_sequence(st0, ["7g7f"])
        self.assertIsInstance(r_seq, state.Ok)
        self.assertIs(runtime_paths.shogi.Ok, shogi.Ok)

    def test_value_objects_are_frozen(self) -> None:
        st0 = shogi.initial_board_state()
        piece = shogi.Piece(shogi.SENTE, "FU")
        cand = shogi.generate_legal_candidates(st0)[0]
        km = shogi.analyze_king_escape(st0, shogi.SENTE)
        _, rays = shogi.extract_1d_lasers_raw(st0)
        atk = resonance.build_atk_index(st0.board)
        sig = resonance.extract_move_signature(st0, cand, atk)
        mres = resonance.MoveResonance(0.5, "test", sig.key)

        for obj, attr, val in (
            (st0, "ply", 99),
            (piece, "kind", "HI"),
            (cand, "is_promote", True),
            (km, "zone_pressure_count", 9),
            (rays[0], "ray_id", "X"),
            (atk, "kings", {}),
            (sig, "key", "X"),
            (mres, "score", 0.0),
        ):
            with self.assertRaises(FrozenInstanceError):
                setattr(obj, attr, val)

    def test_initial_state_sfen_roundtrip_and_ascii_board(self) -> None:
        st0 = shogi.initial_board_state()
        self.assertEqual(len(st0.board), 40)
        self.assertEqual(st0.turn, shogi.SENTE)
        self.assertEqual(st0.ply, 0)
        self.assertEqual(shogi.to_sfen(st0), shogi.START_SFEN)
        st_parsed = shogi.parse_sfen(shogi.START_SFEN)
        self.assertEqual(st_parsed.board, st0.board)
        self.assertEqual(st_parsed.hands, st0.hands)
        self.assertEqual(st_parsed.turn, st0.turn)
        self.assertEqual(st_parsed.ply, st0.ply)

        # 成香・成桂・成銀の1文字略称（杏/圭/全）が維持されること
        st_prom = shogi.parse_sfen("4k4/9/9/9/3+L+N+S3/9/9/9/4K4 b - 1")
        ascii_board = shogi.format_board_ascii(st_prom)
        self.assertIn(" 杏", ascii_board)
        self.assertIn(" 圭", ascii_board)
        self.assertIn(" 全", ascii_board)


class TestParseSfenDefensiveValidation(unittest.TestCase):
    def test_valid_compat_sfens(self) -> None:
        st1 = shogi.parse_sfen("startpos")
        self.assertEqual(shogi.to_sfen(st1), shogi.START_SFEN)

        st2 = shogi.parse_sfen("startpos moves 7g7f 3c3d")
        self.assertEqual(shogi.to_sfen(st2), shogi.START_SFEN)

        # 手数省略SFEN
        st3 = shogi.parse_sfen("4k4/9/9/9/9/9/9/9/4K4 b -")
        self.assertEqual(st3.ply, 0)

        # 合成テスト局面（盤上＋持駒合算が18歩超でも単体持駒上限内なら受理）
        st4 = shogi.parse_sfen("lnsgkgsnl/1r5b1/pppppp1pp/6p2/9/2P6/PP1PPPPPP/1B5R1/LNSGKGSNL b 5P5p 90")
        self.assertEqual(st4.hands[shogi.SENTE]["FU"], 5)
        self.assertEqual(st4.hands[shogi.GOTE]["FU"], 5)
        self.assertEqual(st4.ply, 89)

        res_ok = shogi.try_parse_sfen(shogi.START_SFEN)
        self.assertIsInstance(res_ok, shogi.Ok)

    def test_invalid_sfens_raise_value_error(self) -> None:
        bad_sfens = [
            "",
            "   ",
            shogi.START_SFEN + "\x00",
            "4k4/9/9/9/9/9/9/9/4K4\nb - 1",          # 途中改行（制御文字）
            "1" * 513,
            "4k4/9/9/9/9/9/9/9/4K4 b - 1 extra",
            "4k4/9/9/9/9/9/9/4K4 b - 1",              # 8段
            "4k4/9/9/9/9/9/9/9/9/4K4 b - 1",          # 10段
            "9P/9/9/9/9/9/9/9/4K4 b - 1",             # 10マス
            "8/9/9/9/9/9/9/9/4K4 b - 1",              # 8マス
            "04k4/9/9/9/9/9/9/9/4K4 b - 1",           # '0'
            "４k4/9/9/9/9/9/9/9/4K4 b - 1",           # 全角数字
            "²k6/9/9/9/9/9/9/9/4K4 b - 1",            # 上付き数字
            "4k4+/9/9/9/9/9/9/9/4K4 b - 1",           # 末尾単独 '+'
            "4+k4/9/9/9/9/9/9/9/4K4 b - 1",           # 不正成駒 +k
            "4+G4/9/9/9/9/9/9/9/4K4 b - 1",           # 不正成駒 +G
            "4x4/9/9/9/9/9/9/9/4K4 b - 1",            # 未知駒
            "4k4/9/9/9/9/9/9/9/4K4 x - 1",            # 不正手番
            "4k4/9/9/9/9/9/9/9/4K4 b K 1",            # 持駒に玉
            "4k4/9/9/9/9/9/9/9/4K4 b X 1",            # 持駒に未知文字
            "4k4/9/9/9/9/9/9/9/4K4 b 0P 1",           # 0枚
            "4k4/9/9/9/9/9/9/9/4K4 b 999999P 1",      # 巨大持駒
            "4k4/9/9/9/9/9/9/9/4K4 b 19P 1",          # 上限18超過
            "4k4/9/9/9/9/9/9/9/4K4 b 10P9P 1",        # 累積19超過
            "4k4/9/9/9/9/9/9/9/4K4 b 3 1",            # 末尾数字残り
            "4k4/9/9/9/9/9/9/9/4K4 b - 0",            # 手数0
            "4k4/9/9/9/9/9/9/9/4K4 b - -1",           # 負手数
            "4k4/9/9/9/9/9/9/9/4K4 b - abc",          # 非数字手数
            "4k4/9/9/9/9/9/9/9/4K4 b - 100001",       # 上限超過手数
        ]
        for sfen in bad_sfens:
            with self.subTest(sfen=sfen[:40]):
                with self.assertRaises(ValueError):
                    shogi.parse_sfen(sfen)
                res = shogi.try_parse_sfen(sfen)
                self.assertIsInstance(res, shogi.Err)


class TestShogiRulesAndGeometry(unittest.TestCase):
    def test_uchifuzume_vs_tsukifuzume_vs_non_mate_pawn_drop(self) -> None:
        # 1. 打ち歩詰め: 1一玉・2一香・2二歩(後手)、先手1三金・持駒歩 -> ▲1二歩打は反則除外
        st_uchi = shogi.parse_sfen("7lk/7p1/8G/9/9/9/9/9/4K4 b P 1")
        toks_uchi = {c.token for c in shogi.generate_legal_candidates(st_uchi)}
        self.assertNotIn("▲１二歩打", toks_uchi)

        # 2. 突き歩詰め: 1三歩を1二へ進めるのは合法
        st_tsuki = shogi.parse_sfen("7lk/7p1/8P/8G/9/9/9/9/4K4 b - 1")
        toks_tsuki = {c.token for c in shogi.generate_legal_candidates(st_tsuki)}
        self.assertIn("▲１二歩(13)", toks_tsuki)
        self.assertIn("▲１二歩成(13)", toks_tsuki)

        # 3. 打ち歩王手だが玉が2二へ逃げられる（1三香は1二歩を支えるが2二には利かない） -> ▲1二歩打は合法
        st_escape = shogi.parse_sfen("7lk/9/8L/9/9/9/9/9/4K4 b P 1")
        toks_escape = {c.token for c in shogi.generate_legal_candidates(st_escape)}
        self.assertIn("▲１二歩打", toks_escape)

    def test_nifu_and_forced_promotion(self) -> None:
        # 5筋に生歩、4筋にと金、持駒に歩・香・桂
        st = shogi.parse_sfen("4k4/9/9/9/4P+P3/9/9/9/4K4 b PLN 1")
        cands = shogi.generate_legal_candidates(st)
        fu_drops = {c.dst for c in cands if c.is_drop and c.piece_kind == "FU"}
        # 5筋には打てないが、4筋（と金のみ）には打てる
        self.assertTrue(all(col != 5 for col, _ in fu_drops))
        self.assertTrue(any(col == 4 for col, _ in fu_drops))
        # 1段目へ歩・香は打てず、1-2段目へ桂は打てない
        self.assertTrue(all(row != 1 for _, row in fu_drops))
        ky_drops = {c.dst for c in cands if c.is_drop and c.piece_kind == "KY"}
        self.assertTrue(all(row != 1 for _, row in ky_drops))
        ke_drops = {c.dst for c in cands if c.is_drop and c.piece_kind == "KE"}
        self.assertTrue(all(row >= 3 for _, row in ke_drops))

        # 強制成り: 2段目の先手歩が1段目へ進むときは成のみ生成
        st_force = shogi.parse_sfen("4k4/1P7/9/9/9/9/9/9/4K4 b - 1")
        p_moves = [c for c in shogi.generate_legal_candidates(st_force) if c.src == (8, 2)]
        self.assertEqual(len(p_moves), 1)
        self.assertTrue(p_moves[0].is_promote)

    def test_double_check_pin_classification_and_king_recapture(self) -> None:
        # 両王手（5一飛＋4八銀の両王手状態を作る: 5九玉に対し5五飛と4八馬が同時に王手）
        st_dbl = shogi.parse_sfen("4k4/9/9/9/4r4/9/9/5+b3/4K2R1 b G 1")
        cands_dbl = shogi.generate_legal_candidates(st_dbl)
        # 両王手時は玉の移動のみ合法
        self.assertTrue(len(cands_dbl) > 0)
        self.assertTrue(all(c.piece_kind == "OU" and not c.is_drop for c in cands_dbl))

        # 4種ピン分類: "" / "king_danger" / "pin" / "unresolved_check"
        # 先手5九玉・5八金(5筋の敵5五飛に絶対ピン)・3九銀(自由)
        st_pin = shogi.parse_sfen("4k4/9/9/9/4r4/9/9/4G4/4K1S2 b - 1")
        self.assertEqual(shogi.classify_pin_or_check_restriction(st_pin.board, (5, 8), (4, 8), shogi.SENTE), "pin")
        self.assertEqual(shogi.classify_pin_or_check_restriction(st_pin.board, (5, 8), (5, 7), shogi.SENTE), "")
        self.assertEqual(shogi.classify_pin_or_check_restriction(st_pin.board, (3, 9), (3, 8), shogi.SENTE), "")

        # 王手中の既存王手放置 ("unresolved_check") および玉の敵利きマス進入不可 ("king_danger")
        st_chk = shogi.parse_sfen("4k4/9/9/9/4r4/9/9/9/4K1S2 b - 1")
        self.assertEqual(shogi.classify_pin_or_check_restriction(st_chk.board, (5, 9), (5, 8), shogi.SENTE), "king_danger")
        self.assertEqual(shogi.classify_pin_or_check_restriction(st_chk.board, (3, 9), (3, 8), shogi.SENTE), "unresolved_check")

        # 玉による味方駒取り返し判定: 5八金を敵5七銀が狙っているだけで他に敵利きなし -> 玉の5八取り返しは安全 (False)
        st_recap = shogi.parse_sfen("4k4/9/9/9/9/9/4s4/4G4/4K4 b - 1")
        self.assertFalse(shogi.is_piece_pinned_off_target(st_recap.board, (5, 9), (5, 8), shogi.SENTE))

        # apply_candidate_move 不変性
        orig_board = dict(st_pin.board)
        orig_hands = {k: dict(v) for k, v in st_pin.hands.items()}
        mv0 = shogi.generate_legal_candidates(st_pin)[0]
        next_st = shogi.apply_candidate_move(st_pin, mv0)
        self.assertEqual(st_pin.board, orig_board)
        self.assertEqual(st_pin.hands, orig_hands)
        self.assertEqual(next_st.ply, st_pin.ply + 1)

    def test_king_escape_laser_penetration_and_lasers_filter(self) -> None:
        # 5八玉に対し5三飛が縦利き -> 玉が5九へ後退しても飛車レーザー貫通のため5九は安全退路から除外
        st = shogi.parse_sfen("4k4/9/4r4/9/9/9/9/4K4/9 b - 1")
        km = shogi.analyze_king_escape(st, shogi.SENTE)
        self.assertEqual(km.king_sq, (5, 8))
        self.assertNotIn((5, 9), km.safe_escapes)
        self.assertNotIn((5, 7), km.safe_escapes)
        self.assertIn((4, 8), km.safe_escapes)
        self.assertIn((6, 8), km.safe_escapes)

        # 初期局面では1/9筋端香が味方歩に即遮蔽されるため射線出力から除外される
        st0 = shogi.initial_board_state()
        txt, rays = shogi.extract_1d_lasers_raw(st0)
        self.assertIn("## 第2層A：@1D_Lasers", txt)
        ky_rays = [r for r in rays if r.src_piece.kind == "KY"]
        self.assertEqual(ky_rays, [])

    def test_resolve_fuzzy_move_all_fallbacks(self) -> None:
        st0 = shogi.initial_board_state()
        legals0 = [c.token for c in shogi.generate_legal_candidates(st0)]

        self.assertEqual(moves.resolve_fuzzy_move("MOVE: ▲76歩 [0.42]", legals0), shogi.Ok("▲７六歩(77)"))
        self.assertEqual(moves.resolve_fuzzy_move("@Select move='☗7f歩'", legals0), shogi.Ok("▲７六歩(77)"))
        self.assertEqual(moves.resolve_fuzzy_move("77歩-76", legals0), shogi.Ok("▲７六歩(77)"))
        self.assertEqual(moves.resolve_fuzzy_move("歩77→76", legals0), shogi.Ok("▲７六歩(77)"))

        # 成 / 不成 優先と曖昧複数候補エラー
        st_prom = shogi.parse_sfen("4k4/9/9/9/9/9/9/1B7/4K4 b - 1")
        legals_p = [c.token for c in shogi.generate_legal_candidates(st_prom)]
        self.assertEqual(moves.resolve_fuzzy_move("▲３三角成", legals_p), shogi.Ok("▲３三角成(88)"))
        self.assertEqual(moves.resolve_fuzzy_move("▲３三角不成", legals_p), shogi.Ok("▲３三角(88)"))

        # 2枚の金が5八へ動ける局面での曖昧エラー
        st_amb = shogi.parse_sfen("4k4/9/9/9/9/9/9/9/3GKG3 b - 1")
        legals_a = [c.token for c in shogi.generate_legal_candidates(st_amb)]
        err_amb = moves.resolve_fuzzy_move("▲５八金", legals_a)
        self.assertIsInstance(err_amb, shogi.Err)
        self.assertIn("複数", err_amb.error)
        self.assertEqual(moves.resolve_fuzzy_move("▲５八金(49)", legals_a), shogi.Ok("▲５八金(49)"))

        # 「打」省略フォールバック
        st_drop = shogi.parse_sfen("4k4/9/9/9/9/9/9/9/4K4 b L 1")
        legals_d = [c.token for c in shogi.generate_legal_candidates(st_drop)]
        self.assertEqual(moves.resolve_fuzzy_move("▲４九香", legals_d), shogi.Ok("▲４九香打"))


class TestFloodgateResonancePure(unittest.TestCase):
    def test_mate_in_one_overrides_empty_db(self) -> None:
        # 5一玉に対し▲5二金打で1手詰み（頭金）
        st = shogi.parse_sfen("4k4/9/4G4/9/9/9/9/9/4K4 b G 1")
        cand = moves.resolve_any_move(st, "G*5b").value
        atk = resonance.build_atk_index(st.board)
        res = resonance.evaluate_move_resonance(st, cand, atk, db={})
        self.assertEqual(res.score, 0.99)
        self.assertEqual(res.label, "👑即詰み!")

    def test_tactical_filter_positional_cap_and_pawn_laser_guard(self) -> None:
        st0 = shogi.initial_board_state()
        cand_76 = moves.resolve_any_move(st0, "7g7f").value
        atk0 = resonance.build_atk_index(st0.board)
        sig_76 = resonance.extract_move_signature(st0, cand_76, atk0)

        # is_tactical=False -> 0.0
        r_off = resonance.evaluate_move_resonance(
            st0, cand_76, atk0, db={sig_76.key: {"resonance": 0.90, "is_tactical": False}}
        )
        self.assertEqual(r_off.score, 0.0)

        # POSITIONAL 非捕獲 -> base_score 0.70 キャップ
        r_cap = resonance.evaluate_move_resonance(
            st0, cand_76, atk0, db={sig_76.key: {"resonance": 0.95, "is_tactical": True}}
        )
        self.assertEqual(r_cap.score, 0.70)

        # 歩の突き捨て暴発防止: 背後レーザーあり vs なし
        st_no_laser = shogi.parse_sfen("4k4/9/9/3g5/4P4/9/9/9/4K4 b - 1")
        c_nl = moves.resolve_any_move(st_no_laser, "5e5d").value
        a_nl = resonance.build_atk_index(st_no_laser.board)
        s_nl = resonance.extract_move_signature(st_no_laser, c_nl, a_nl)
        self.assertEqual(s_nl.balance, "SACRIFICE_OR_DANGER")
        self.assertFalse(resonance.check_laser_support_for_pawn(st_no_laser, c_nl.dst))
        r_nl = resonance.evaluate_move_resonance(
            st_no_laser, c_nl, a_nl, db={s_nl.key: {"resonance": 0.60, "is_tactical": True}}
        )
        self.assertEqual(r_nl.score, 0.15)  # 0.60 * 0.25

        # 斜め7六角から5四へ障害物なしレーザーあり（かつ敵金2枚利きで SACRIFICE_OR_DANGER 維持）
        st_with_laser = shogi.parse_sfen("4k4/9/4g4/3g5/4P4/2B6/9/9/4K4 b - 1")
        c_wl = moves.resolve_any_move(st_with_laser, "5e5d").value
        a_wl = resonance.build_atk_index(st_with_laser.board)
        self.assertTrue(resonance.check_laser_support_for_pawn(st_with_laser, c_wl.dst))
        r_wl = resonance.evaluate_move_resonance(
            st_with_laser, c_wl, a_wl, db={s_nl.key: {"resonance": 0.60, "is_tactical": True}}
        )
        self.assertEqual(r_wl.score, 0.60)

        # AtkIndex 空マス参照で KeyError が出ないこと & DB非存在時縮退
        self.assertEqual(atk0.sente_atks.get((5, 5), ()), ())
        self.assertEqual(resonance.load_signature_db(REPO_ROOT / "__nonexistent_db__.json"), {})
        hits_empty, depth_empty = resonance.extract_pv_resonance_highlights(st0, ["7g7f"], db={})
        self.assertEqual(hits_empty, [])
        self.assertIsNone(depth_empty)


@unittest.skipUnless(RELEASE_CI_PATH.is_file(), "release_v526/shogi_ci_engine.py が存在しない公開環境ではスキップ")
class TestEquivalenceAgainstReleaseV526(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ref_ci = _load_module_from_path("_ref_release_v526_ci", RELEASE_CI_PATH)

    def test_exact_equivalence_across_diverse_positions(self) -> None:
        test_sfens = [
            shogi.START_SFEN,
            "lr5nl/2g2kg2/4ppsp1/p1pps1p1p/1p1n3P1/P1PSSPP1P/1P2P1N2/2GK1G3/LN5RL b BPb 43",
            "1r5n+L/5l1k1/3gp1sg1/4s2p1/pp1p1P3/4Pp3/1P1SB1S2/2G1GK3/7L1 w B2NL2Prn7p 98",
            "4k4/9/9/9/9/9/9/1+rB2K3/9 b - 1",
            "4k4/9/4r4/9/9/9/9/4K4/9 b - 1",
            "7lk/7p1/8G/9/9/9/9/9/4K4 b P 1",
            "7lk/7p1/8P/8G/9/9/9/9/4K4 b - 1",
            "4k4/9/9/9/4P+P3/9/9/9/4K4 b PLN 1",
            "4k4/9/9/9/4r4/9/9/5+b3/4K2R1 b G 1",
            "4k4/9/9/9/3+L+N+S3/9/9/9/4K4 b - 1",
            "lnsgkgsnl/1r5b1/pppppp1pp/6p2/9/2P6/PP1PPPPPP/1B5R1/LNSGKGSNL b Pp 40",
            "lnsgkgsnl/1r5b1/pppppp1pp/6p2/9/2P6/PP1PPPPPP/1B5R1/LNSGKGSNL w 2P3p 41",
        ]
        # さらに初期局面から8手進めた連番局面も追加して計20局面を検証
        cur_s = shogi.initial_board_state()
        for mv in ("7g7f", "3c3d", "2g2f", "8c8d", "2f2e", "8d8e", "6i7h", "4a3b"):
            cur_s = shogi.apply_candidate_move(cur_s, moves.resolve_any_move(cur_s, mv).value)
            test_sfens.append(shogi.to_sfen(cur_s))

        ref = self.ref_ci
        for sfen in test_sfens:
            with self.subTest(sfen=sfen):
                st_new = shogi.parse_sfen(sfen)
                st_ref = ref.parse_sfen(sfen)

                self.assertEqual(shogi.to_sfen(st_new), ref.to_sfen(st_ref))
                self.assertEqual(shogi.to_sfen_position_key(st_new), ref.to_sfen_position_key(st_ref))
                self.assertEqual(shogi.format_board_ascii(st_new), ref.format_board_ascii(st_ref))

                c_new = shogi.generate_legal_candidates(st_new)
                c_ref = ref.generate_legal_candidates(st_ref)
                self.assertEqual(
                    [(c.token, c.src, c.dst, c.piece_kind, c.is_promote, c.is_drop, c.is_capture, c.is_same_sq) for c in c_new],
                    [(c.token, c.src, c.dst, c.piece_kind, c.is_promote, c.is_drop, c.is_capture, c.is_same_sq) for c in c_ref],
                )

                for side in (shogi.SENTE, shogi.GOTE):
                    km_new = shogi.analyze_king_escape(st_new, side)
                    km_ref = ref.analyze_king_escape(st_ref, side)
                    self.assertEqual(km_new.king_sq, km_ref.king_sq)
                    self.assertEqual(km_new.safe_escapes, km_ref.safe_escapes)
                    self.assertEqual(km_new.zone_pressure_count, km_ref.zone_pressure_count)
                    self.assertEqual(km_new.opp_hand_kinds, km_ref.opp_hand_kinds)

                txt_new, rays_new = shogi.extract_1d_lasers_raw(st_new)
                txt_ref, rays_ref = ref.extract_1d_lasers_raw(st_ref)
                self.assertEqual(txt_new, txt_ref)
                self.assertEqual(len(rays_new), len(rays_ref))
                for rn, rr in zip(rays_new, rays_ref):
                    self.assertEqual(
                        (rn.ray_id, rn.owner, rn.src_sq, rn.src_piece.owner, rn.src_piece.kind, rn.dir_name, rn.empty_path, rn.text_line),
                        (rr.ray_id, rr.owner, rr.src_sq, rr.src_piece.owner, rr.src_piece.kind, rr.dir_name, rr.empty_path, rr.text_line),
                    )

                # ピン制約分類の全駒スポット検証
                for sq, piece in st_new.board.items():
                    for dc, dr in shogi.step_vectors(piece.owner, piece.kind):
                        t_sq = (sq[0] + dc, sq[1] + dr)
                        if shogi.in_board(*t_sq):
                            self.assertEqual(
                                shogi.classify_pin_or_check_restriction(st_new.board, sq, t_sq, piece.owner),
                                ref.classify_pin_or_check_restriction(st_ref.board, sq, t_sq, piece.owner),
                            )

                # 代表クエリの曖昧手解決一致
                legal_toks = [c.token for c in c_new]
                for q in ("▲76歩", "△34歩", "同銀", "▲22角成", "▲49香"):
                    rn = moves.resolve_fuzzy_move(q, legal_toks)
                    rr = ref.Resolve_Fuzzy_Move(q, legal_toks)
                    self.assertEqual(rn.is_ok(), rr.is_ok())
                    if rn.is_ok():
                        self.assertEqual(rn.value, rr.value)


@unittest.skipUnless(
    RELEASE_CI_PATH.is_file() and RELEASE_SIDECAR_PATH.is_file() and FLOODGATE_DB_PATH.is_file(),
    "release_v526 サイドカーまたは DB が存在しない環境ではスキップ",
)
class TestResonanceEquivalenceAgainstReleaseV526(unittest.TestCase):
    def test_exact_signature_score_and_label_match(self) -> None:
        # release_v526 サイドカーは import shogi_ci_engine を使うため一時差し替えして独立ロード
        prev_ci = sys.modules.get("shogi_ci_engine")
        ref_ci = _load_module_from_path("_ref_res_ci", RELEASE_CI_PATH)
        sys.modules["shogi_ci_engine"] = ref_ci
        try:
            ref_sidecar = _load_module_from_path("_ref_release_v526_sidecar", RELEASE_SIDECAR_PATH)
        finally:
            if prev_ci is not None:
                sys.modules["shogi_ci_engine"] = prev_ci
            else:
                sys.modules.pop("shogi_ci_engine", None)

        db = resonance.load_signature_db(FLOODGATE_DB_PATH)
        self.assertGreater(len(db), 500)

        sfens = [
            "lr5nl/2g2kg2/4ppsp1/p1pps1p1p/1p1n3P1/P1PSSPP1P/1P2P1N2/2GK1G3/LN5RL b BPb 43",
            "1r5n+L/5l1k1/3gp1sg1/4s2p1/pp1p1P3/4Pp3/1P1SB1S2/2G1GK3/7L1 w B2NL2Prn7p 98",
            "4k4/9/4G4/9/9/9/9/9/4K4 b G 1",
            "4k4/9/4r4/9/9/9/9/4K4/9 b G 1",
        ]
        for sfen in sfens:
            with self.subTest(sfen=sfen):
                st_new = shogi.parse_sfen(sfen)
                st_ref = ref_ci.parse_sfen(sfen)
                atk_new = resonance.build_atk_index(st_new.board)
                atk_ref = ref_sidecar.build_atk_index(st_ref.board)
                cands_new = shogi.generate_legal_candidates(st_new)
                cands_ref = ref_ci.generate_legal_candidates(st_ref)
                self.assertEqual(len(cands_new), len(cands_ref))
                for cn, cr in zip(cands_new, cands_ref):
                    r_new = resonance.evaluate_move_resonance(st_new, cn, atk_new, db)
                    sc_ref, lbl_ref, key_ref = ref_sidecar.evaluate_move_resonance(st_ref, cr, atk_ref, db)
                    self.assertEqual(r_new.signature_key, key_ref)
                    self.assertEqual(r_new.score, sc_ref)
                    self.assertEqual(r_new.label, lbl_ref)


class TestArchitectureAndImportGuards(unittest.TestCase):
    def test_zero_legacy_engine_imports_and_no_reverse_dependency(self) -> None:
        forbidden = {
            "shogi_ci_engine",
            "shogi_resonance_sidecar",
            "shogi_tactical_radar",
            "extract_shogi_signatures",
        }
        scan_files = (
            list((REPO_ROOT / "coach_core").rglob("*.py"))
            + list((REPO_ROOT / "coach_gui").rglob("*.py"))
            + [REPO_ROOT / "shogi_coach.py", REPO_ROOT / "shogi_coach_gui.py"]
        )
        for pub_test in (
            "test_shogi_coach.py",
            "test_shogi_coach_gui.py",
            "test_coach_core_refactor.py",
            "test_security_hardening.py",
            "test_shogi_engine.py",
        ):
            pt = REPO_ROOT / "tests" / pub_test
            if pt.is_file():
                scan_files.append(pt)
        formula_dir = REPO_ROOT / "formula_2027"
        if formula_dir.is_dir():
            scan_files += list(formula_dir.rglob("*.py"))

        for fp in scan_files:
            tree = ast.parse(fp.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name, forbidden, f"旧モジュール import 残存: {fp}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden, f"旧モジュール from import 残存: {fp}")

        # coach_core/shogi/*.py は coach_core.shogi 以外の coach_core / coach_gui モジュールへ逆依存しないこと
        for fp in (REPO_ROOT / "coach_core" / "shogi").glob("*.py"):
            tree = ast.parse(fp.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith("coach_core"):
                        self.assertTrue(
                            node.module == "coach_core.shogi" or node.module.startswith("coach_core.shogi."),
                            f"下層エンジンからの逆依存を検出: {fp} -> {node.module}",
                        )
                    self.assertFalse(node.module.startswith("coach_gui"), f"GUI層への逆依存: {fp}")

        # state.py は rules / geometry にも依存しない最下層であること
        state_tree = ast.parse((REPO_ROOT / "coach_core" / "shogi" / "state.py").read_text(encoding="utf-8"))
        for node in ast.walk(state_tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertFalse(node.module.startswith("coach_core"), f"state.py に内部依存あり: {node.module}")


if __name__ == "__main__":
    unittest.main()
