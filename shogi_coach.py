"""
shogi_coach.py
棋響 (Kikyo) — 対話型・将棋検討＆感想戦コーチ CLI および後方互換ファサード。

実体モジュールは coach_core/ へ責務分離されており、本モジュールは
formula_2027 / coach_gui / 既存テスト向けの公開・互換シンボルを再エクスポートする。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from coach_core import shogi

from coach_core.evaluation import (
    augment_horizon_breakthrough_records,
    classify_eval_gap,
    classify_null_move_threat,
    compute_mover_loss_cp,
    derive_review_scan_movetime_ms,
    format_null_move_threat_line,
    is_desperate_spite_check_pv,
    is_threat_linked_to_last_move,
    pick_review_highlight_plies,
    score_to_winrate,
)
from coach_core.models import (
    INT_TO_USI_ROW,
    KANJI_NUM_MAP,
    KIF_PIECE_TO_KIND,
    KIND_TO_USI_DROP,
    USI_DROP_TO_KIND,
    USI_ROW_TO_INT,
    ZEN_TO_HAN,
    EngineEvaluator,
    KifMoveEntry,
    KingSpaceMetrics,
    NullMoveThreat,
    ReviewScanRecord,
    StepChangeAttribution,
    TopologySnapshot,
    UsiEvalResult,
    VerifiedReviewBranch,
    _PIECE_VALUE_MAP,
)
from coach_core.moves import (
    _parse_kif_score_token,
    apply_move_sequence,
    candidate_to_usi,
    describe_move_direction,
    format_move_with_direction,
    normalize_usi_score_to_sente,
    parse_kif_entries,
    resolve_any_move,
    summarize_hand_events,
    usi_to_candidate,
)
from coach_core.prompts import (
    APP_ASCII_TITLE,
    APP_DISPLAY_NAME,
    COACH_PROTOCOL_BLOCK,
    COLUMN_FIREWALL_BLOCK,
    MARKER_DESPERATE_DELAY,
    MARKER_DESPERATE_SPITE_CHECK,
    MARKER_VALUE_REVERSAL,
    MARKER_VALUE_REVERSAL_PREFIX,
    PHI_COACH_HEADER,
    REPORT_LEGEND_LINE,
    REPORT_TITLE_PREFIX,
    format_protocol_block,
    format_web_copy_prompt,
    strip_protocol_block,
)
from coach_core.resonance import (
    extract_pv_resonance_highlights,
    format_pv_resonance_line,
)
from coach_core import runtime_paths as _runtime_paths
from coach_core.runtime_paths import (
    DEFAULT_USI_ENGINE,
    LOCAL_CONFIG_FILENAME,
    get_local_config_path,
    get_resource_dir,
    get_static_dir,
    get_user_data_dir,
    load_local_config,
    save_local_config,
)


def resolve_engine_path(cli_engine: str, config_path: Path | None = None) -> Path:
    """ファサード名前空間の load_local_config 差し替え（テスト用patch等）を維持してエンジンパスを解決する"""
    return _runtime_paths.resolve_engine_path(
        cli_engine,
        config_path=config_path,
        config_loader=load_local_config,
    )
from coach_core.topology import (
    _build_branch_two_point_diff,
    _collect_step_change_attribution,
    _compact_move_label,
    _compute_sente_material_balance,
    _contact_change_priority,
    _format_escape_delta_note,
    _format_side_balance_summary,
    analyze_king_space,
    classify_ray_pin_restriction,
    compute_topology_snapshot,
    describe_immediate_refutation,
    describe_ray_board_direction,
    detect_pv_transpositions,
    detect_review_branch_insertion_merge,
    format_branch_comparison_summary,
    format_compact_position_summary,
    format_king_escape_absolute,
    format_played_refutation_line,
    format_topology_diff,
    summarize_interval_between_plies,
)
from coach_core.usecases import (
    collect_verified_review_branches,
    extend_pv_if_short,
    format_review_report,
    probe_null_move_threat,
    run_analyze,
    run_review,
    run_what_if,
)
from coach_core.usi_client import (
    UsiEngineClient,
    _load_kif_states,
    build_usi_setoption_commands,
    parse_cli_usi_options,
    parse_usi_handshake,
    parse_usi_info_lines,
)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def _add_common_engine_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--engine", default="", help="USIエンジン実行ファイルパス (省略時は環境変数 SHOGI_USI_ENGINE)")
    p.add_argument("--threads", type=int, default=4, help="USI Threads 数 (デフォルト: 4)")
    p.add_argument("--hash", type=int, default=256, dest="hash_mb", help="USI_Hash MB (デフォルト: 256)")
    p.add_argument("--fv-scale", type=int, default=None, help="FV_SCALE (未指定時はエンジン既定値・eval_options.txt を尊重)")
    p.add_argument(
        "--option",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="任意のUSIオプションを追加指定 (複数指定可: 例 --option EvalDir=eval_suisho)",
    )
    p.add_argument("--movetime", type=int, default=500, help="1局面あたり探索時間 ms (デフォルト: 500)")
    p.add_argument("--no-protocol", action="store_true", help="レポート末尾の @Coach_Protocol (LLM解説ルール) を省略")
    p.add_argument("--out", default="", help="出力レポートの保存先ファイルパス (省略時は標準出力)")


def main(argv: Sequence[str] | None = None, evaluator: EngineEvaluator | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"{APP_DISPLAY_NAME} — 対話型・将棋検討＆感想戦コーチ (USI × 1Dトポロジー差分)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_wi = sub.add_parser("what-if", help="疑問手 (--ask) と比較手 (--vs / 最善手) を構造比較")
    p_wi.add_argument("--sfen", default="", help="基準局面の SFEN")
    p_wi.add_argument("--kif", default="", help="基準局面を読み込む KIF ファイル")
    p_wi.add_argument("--ply", type=int, default=1, help="--kif 指定時の対象手数 (1始まり: その手を指す直前の局面)")
    p_wi.add_argument("--ask", required=True, help="疑問手順 (スペース区切り: 例 '△88歩打 ▲88同銀')")
    p_wi.add_argument("--vs", default="", help="比較手順 (省略時はUSI最善手ルートと自動比較)")
    p_wi.add_argument("--no-ascii", action="store_true", help="@Board_ASCII を省略")
    _add_common_engine_args(p_wi)

    p_an = sub.add_parser("analyze", help="1局面の MultiPV 上位候補を構造比較")
    p_an.add_argument("--sfen", default="", help="基準局面の SFEN")
    p_an.add_argument("--kif", default="", help="基準局面を読み込む KIF ファイル")
    p_an.add_argument("--ply", type=int, default=1, help="--kif 指定時の対象手数 (1始まり)")
    p_an.add_argument("--multipv", type=int, default=3, help="比較する候補手数 (デフォルト: 3)")
    p_an.add_argument("--no-ascii", action="store_true", help="@Board_ASCII を省略")
    _add_common_engine_args(p_an)

    p_rv = sub.add_parser("review", help="1局の KIF から評価値急変 TOP N の感想戦差分レポートを生成")
    p_rv.add_argument("--kif", required=True, help="対象 KIF ファイル")
    p_rv.add_argument("--top", type=int, default=5, help="抽出する重要分岐数 (デフォルト: 5)")
    p_rv.add_argument("--scan-movetime", type=int, default=120, help="生KIF全手スキャン時の1手ms (デフォルト: 120)")
    p_rv.add_argument("--force-full-scan", action="store_true", help="KIF内評価コメントを使わず全手USIスキャン")
    _add_common_engine_args(p_rv)

    args = parser.parse_args(argv)

    def _get_base_state() -> shogi.BoardState:
        if getattr(args, "sfen", ""):
            return shogi.parse_sfen(args.sfen)
        if getattr(args, "kif", ""):
            _, states = _load_kif_states(Path(args.kif))
            idx = max(0, min(len(states) - 1, args.ply - 1))
            return states[idx]
        return shogi.initial_board_state()

    def _run_with(ev: EngineEvaluator) -> str:
        inc_proto = not args.no_protocol
        if args.command == "what-if":
            base_st = _get_base_state()
            ask_toks = [t for t in args.ask.strip().split() if t]
            vs_toks = [t for t in args.vs.strip().split() if t]
            return run_what_if(
                base_st, ask_toks, vs_toks, ev,
                movetime_ms=args.movetime, include_ascii=not args.no_ascii,
                include_protocol=inc_proto,
            )
        if args.command == "analyze":
            base_st = _get_base_state()
            return run_analyze(
                base_st, ev, multipv=args.multipv,
                movetime_ms=args.movetime, include_ascii=not args.no_ascii,
                include_protocol=inc_proto,
            )
        if args.command == "review":
            entries, states = _load_kif_states(Path(args.kif))
            return run_review(
                entries, states, ev, top_n=args.top,
                movetime_ms=args.movetime, scan_movetime_ms=args.scan_movetime,
                use_kif_scores=not args.force_full_scan,
                include_protocol=inc_proto,
            )
        raise ValueError(f"Unknown command: {args.command}")

    try:
        if evaluator is not None:
            report = _run_with(evaluator)
        else:
            opt_res = parse_cli_usi_options(args.option)
            if isinstance(opt_res, shogi.Err):
                raise ValueError(opt_res.error)
            eng_path = resolve_engine_path(args.engine)
            with UsiEngineClient(
                eng_path,
                threads=args.threads,
                hash_mb=args.hash_mb,
                fv_scale=args.fv_scale,
                extra_options=opt_res.value,
            ) as client:
                report = _run_with(client)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(report, encoding="utf-8")
        print(f"[OK] レポートを保存しました: {out_p} ({len(report):,} chars)")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
