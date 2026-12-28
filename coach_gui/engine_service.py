"""
coach_gui/engine_service.py
USIエンジンの常駐管理・排他制御・LRUキャッシュ・構造化解析(analyze / what-if / review)を担う不純層アダプタ。
"""

from __future__ import annotations

import atexit
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from coach_core import shogi
import shogi_coach as coach
from coach_core import runtime_paths
from coach_core.usi_client import validate_usi_engine_path
from coach_gui.game_tree import CandidateArrow, EvalSummary


@dataclass(frozen=True)
class EngineConfig:
    """USIエンジン接続設定"""

    engine_path: str = ""
    threads: int = 4
    hash_mb: int = 256
    fv_scale: int | None = None
    extra_options: tuple[tuple[str, str], ...] = ()


class _CachedEvaluatorAdapter:
    """EngineService のロック内キャッシュ探索へ委譲する EngineEvaluator アダプタ"""

    def __init__(self, service: EngineService, engine_name: str) -> None:
        self._service = service
        self.engine_name = engine_name

    def evaluate(
        self,
        sfen: str,
        movetime_ms: int = 500,
        multipv: int = 1,
    ) -> list[coach.UsiEvalResult]:
        return self._service._evaluate_cached_locked(sfen, movetime_ms, multipv)


class _StaticResultEvaluator:
    """既に確定・拡張済みの MultiPV 結果をそのまま返すレポート整形用アダプタ"""

    def __init__(self, results: Sequence[coach.UsiEvalResult], engine_name: str) -> None:
        self._results = list(results)
        self.engine_name = engine_name

    def evaluate(
        self,
        _sfen: str,
        movetime_ms: int = 500,
        multipv: int = 1,
    ) -> list[coach.UsiEvalResult]:
        return list(self._results[:multipv])


class EngineService:
    """
    UsiEngineClient のライフサイクル管理・スレッド直列化・評価キャッシュを提供するサービス。
    テスト時は evaluator を直接注入してフェイク動作させることも可能。
    """

    def __init__(
        self,
        config: EngineConfig | None = None,
        evaluator: coach.EngineEvaluator | None = None,
        cache_size: int = 1024,
    ) -> None:
        self._lock = threading.RLock()
        self._config = config or EngineConfig()
        self._injected_evaluator = evaluator
        self._client: coach.UsiEngineClient | None = None
        self._cache: OrderedDict[tuple[str, int, int], list[coach.UsiEvalResult]] = OrderedDict()
        self._cache_size = max(16, cache_size)
        self._last_error: str = ""
        atexit.register(self.close)

    @property
    def _uses_managed_engine(self) -> bool:
        """テスト用フェイク評価器ではなく実管理クライアントを使用しているか"""
        return self._injected_evaluator is None

    def status(self) -> dict[str, object]:
        """現在のエンジン接続状態を返す"""
        with self._lock:
            if not self._uses_managed_engine:
                return {
                    "connected": True,
                    "engine_name": getattr(self._injected_evaluator, "engine_name", "InjectedUSI"),
                    "engine_path": "(injected)",
                    "threads": self._config.threads,
                    "hash_mb": self._config.hash_mb,
                    "fv_scale": self._config.fv_scale,
                    "last_error": "",
                }
            connected = self._client is not None and self._client._proc is not None and self._client._proc.poll() is None
            return {
                "connected": connected,
                "engine_name": self._client.engine_name if (connected and self._client is not None) else "",
                "engine_path": self._config.engine_path,
                "threads": self._config.threads,
                "hash_mb": self._config.hash_mb,
                "fv_scale": self._config.fv_scale,
                "last_error": self._last_error,
            }

    def configure(
        self,
        engine_path: str,
        threads: int = 4,
        hash_mb: int = 256,
        fv_scale: int | None = None,
        extra_options: Sequence[tuple[str, str]] = (),
        save_local: bool = False,
        config_file: Path | None = None,
    ) -> shogi.Result[dict[str, object], str]:
        """USIエンジン設定を更新し、接続・ハンドシェイクを検証する"""
        cleaned_path = engine_path.strip()
        clamped_threads = max(1, min(64, int(threads)))
        clamped_hash = max(16, min(16384, int(hash_mb)))
        clamped_fv = max(1, min(100, int(fv_scale))) if fv_scale is not None else None
        if not cleaned_path:
            with self._lock:
                self.close()
                self._config = EngineConfig(
                    engine_path="",
                    threads=clamped_threads,
                    hash_mb=clamped_hash,
                    fv_scale=clamped_fv,
                    extra_options=tuple(extra_options),
                )
                self._cache.clear()
                self._last_error = ""
            return shogi.Ok(self.status())

        path_res = validate_usi_engine_path(cleaned_path)
        if isinstance(path_res, shogi.Err):
            return path_res

        new_cfg = EngineConfig(
            engine_path=str(path_res.value),
            threads=clamped_threads,
            hash_mb=clamped_hash,
            fv_scale=clamped_fv,
            extra_options=tuple(extra_options),
        )
        with self._lock:
            self.close()
            self._injected_evaluator = None
            self._config = new_cfg
            self._cache.clear()
            try:
                self._ensure_client_locked()
                self._last_error = ""
            except (FileNotFoundError, ValueError, TimeoutError) as exc:
                self._last_error = str(exc)
                self.close()
                return shogi.Err(str(exc))
            except Exception as exc:
                print(f"[WARN] USIエンジン接続失敗: {exc}", file=sys.stderr)
                safe_msg = "USIエンジンとして起動・応答しませんでした（パス・評価関数配置・USI対応を確認してください）"
                self._last_error = safe_msg
                self.close()
                return shogi.Err(safe_msg)

            if save_local:
                payload = {
                    "usi_engine_path": new_cfg.engine_path,
                    "threads": new_cfg.threads,
                    "hash_mb": new_cfg.hash_mb,
                    "fv_scale": new_cfg.fv_scale,
                    "options": {k: v for k, v in new_cfg.extra_options},
                }
                save_res = runtime_paths.save_local_config(payload, config_path=config_file)
                if isinstance(save_res, shogi.Err):
                    return shogi.Err(f"エンジン接続には成功しましたが{save_res.error}")

            return shogi.Ok(self.status())

    def close(self) -> None:
        """常駐USIプロセスを安全に終了する"""
        with self._lock:
            if self._client is not None:
                try:
                    self._client.__exit__(None, None, None)
                except Exception:
                    pass
                finally:
                    self._client = None

    def _ensure_client_locked(self) -> coach.EngineEvaluator:
        if self._injected_evaluator is not None:
            return self._injected_evaluator
        if self._client is not None:
            if self._client._proc is not None and self._client._proc.poll() is None:
                return self._client
            self.close()

        if not self._config.engine_path:
            raise RuntimeError(
                "USIエンジンが未設定です。画面右上の「エンジン設定」からUSI実行ファイルを指定するか、"
                "--engine / 環境変数 SHOGI_USI_ENGINE / shogi_local_config.json を設定してください。"
            )
        client = coach.UsiEngineClient(
            engine_path=self._config.engine_path,
            threads=self._config.threads,
            hash_mb=self._config.hash_mb,
            fv_scale=self._config.fv_scale,
            extra_options=self._config.extra_options,
        )
        client.__enter__()
        self._client = client
        return client

    def _evaluate_cached_locked(
        self,
        sfen: str,
        movetime_ms: int,
        multipv: int,
    ) -> list[coach.UsiEvalResult]:
        key = (sfen, movetime_ms, multipv)
        if key in self._cache:
            self._cache.move_to_end(key)
            return list(self._cache[key])
        ev = self._ensure_client_locked()
        results = ev.evaluate(sfen, movetime_ms=movetime_ms, multipv=multipv)
        self._cache[key] = list(results)
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)
        return list(results)

    @staticmethod
    def _build_score_only_summary(
        ev: coach.UsiEvalResult,
        engine_name: str,
    ) -> EvalSummary:
        """候補手矢印を付けずに評価値・depth のみを同期する EvalSummary を構築する純粋関数"""
        return EvalSummary(
            score_sente_cp=ev.score_sente_cp,
            mate_sente_plies=ev.mate_sente_plies,
            score_text=ev.format_score(),
            depth=ev.depth,
            nps=ev.nps,
            engine_name=engine_name,
            candidates=(),
        )

    def _build_eval_summary(
        self,
        state: shogi.BoardState,
        results: Sequence[coach.UsiEvalResult],
        engine_name: str,
    ) -> EvalSummary:
        arrows: list[CandidateArrow] = []
        legals = shogi.generate_legal_candidates(state)
        for r in results:
            if not r.pv_usi:
                continue
            first_usi = r.pv_usi[0]
            cand_res = coach.usi_to_candidate(state, first_usi, legals)
            if isinstance(cand_res, shogi.Err):
                continue
            cand = cand_res.value
            pv_res = coach.apply_move_sequence(state, r.pv_usi[:10])
            pv_jp = tuple(pv_res.value[1]) if isinstance(pv_res, shogi.Ok) else tuple(r.pv_usi[:10])
            arrows.append(
                CandidateArrow(
                    rank=r.multipv,
                    usi=first_usi,
                    jp=pv_jp[0] if pv_jp else cand.token,
                    src=cand.src,
                    dst=cand.dst,
                    is_drop=cand.is_drop,
                    piece_kind=cand.piece_kind,
                    score_text=r.format_score(),
                    score_cp=r.score_sente_cp,
                    mate_plies=r.mate_sente_plies,
                    pv_jp=pv_jp,
                    pv_usi=tuple(r.pv_usi[:10]),
                )
            )
        top = results[0] if results else coach.UsiEvalResult(None, None, ())
        return EvalSummary(
            score_sente_cp=top.score_sente_cp,
            mate_sente_plies=top.mate_sente_plies,
            score_text=top.format_score(),
            depth=top.depth,
            nps=top.nps,
            engine_name=engine_name,
            candidates=tuple(arrows),
        )

    def analyze_position(
        self,
        state: shogi.BoardState,
        movetime_ms: int = 500,
        multipv: int = 3,
        use_resonance: bool = True,
        extend_short_pv: bool = True,
        include_ascii: bool = True,
        include_protocol: bool = False,
    ) -> shogi.Result[tuple[EvalSummary, str], str]:
        """現在局面の MultiPV 解析を実行し、(EvalSummary, 構造化レポート) を返す"""
        mt = max(50, min(30000, int(movetime_ms)))
        mpv = max(1, min(5, int(multipv)))
        with self._lock:
            try:
                ev = self._ensure_client_locked()
                engine_name = getattr(ev, "engine_name", "") or "USIエンジン"
                sfen = shogi.to_sfen(state)
                raw_results = self._evaluate_cached_locked(sfen, mt, mpv)

                results: list[coach.UsiEvalResult] = []
                if extend_short_pv and self._uses_managed_engine:
                    ext_ev = _CachedEvaluatorAdapter(self, engine_name)
                    for r in raw_results:
                        ext_pv = coach.extend_pv_if_short(state, r.pv_usi, ext_ev, movetime_ms=mt)
                        if ext_pv != r.pv_usi:
                            results.append(
                                coach.UsiEvalResult(
                                    score_sente_cp=r.score_sente_cp,
                                    mate_sente_plies=r.mate_sente_plies,
                                    pv_usi=ext_pv,
                                    depth=r.depth,
                                    nodes=r.nodes,
                                    nps=r.nps,
                                    multipv=r.multipv,
                                )
                            )
                        else:
                            results.append(r)
                else:
                    results = list(raw_results)

                summary = self._build_eval_summary(state, results, engine_name)
                report = coach.run_analyze(
                    state,
                    _StaticResultEvaluator(results, engine_name),
                    multipv=mpv,
                    movetime_ms=mt,
                    include_ascii=include_ascii,
                    include_protocol=include_protocol,
                    use_resonance=use_resonance,
                    extend_short_pv=False,
                )
                return shogi.Ok((summary, report))
            except Exception as exc:
                self._last_error = str(exc)
                return shogi.Err(str(exc))

    def compare_what_if(
        self,
        base_state: shogi.BoardState,
        ask_moves: Sequence[str],
        vs_moves: Sequence[str] = (),
        movetime_ms: int = 500,
        use_resonance: bool = True,
        include_ascii: bool = True,
        include_protocol: bool = False,
        include_null_move: bool | None = None,
    ) -> shogi.Result[dict[str, object], str]:
        """What-If 比較を実行し、レポート・評価値差・矢印情報を返す"""
        mt = max(50, min(30000, int(movetime_ms)))
        if not ask_moves:
            return shogi.Err("比較対象の変化手順 (ask_moves) が空です")
        with self._lock:
            try:
                ev = self._ensure_client_locked()
                engine_name = getattr(ev, "engine_name", "") or "USIエンジン"
                proxy = _CachedEvaluatorAdapter(self, engine_name)
                use_null = self._uses_managed_engine if include_null_move is None else bool(include_null_move)
                report = coach.run_what_if(
                    base_state=base_state,
                    ask_moves=ask_moves,
                    vs_moves=vs_moves,
                    evaluator=proxy,
                    movetime_ms=mt,
                    include_ascii=include_ascii,
                    include_protocol=include_protocol,
                    use_resonance=use_resonance,
                    include_null_move=use_null,
                )
                return shogi.Ok(
                    {
                        "report": report,
                        "ask_moves": list(ask_moves),
                        "vs_moves": list(vs_moves),
                        "base_sfen": shogi.to_sfen(base_state),
                    }
                )
            except Exception as exc:
                self._last_error = str(exc)
                return shogi.Err(str(exc))

    def review_game(
        self,
        entries: Sequence[coach.KifMoveEntry],
        states: Sequence[shogi.BoardState],
        mainline_ids: Sequence[str],
        top_n: int = 5,
        movetime_ms: int = 400,
        scan_movetime_ms: int = 120,
        use_kif_scores: bool = True,
        include_null_move: bool | None = None,
    ) -> shogi.Result[dict[str, object], str]:
        """1局ハイライト感想戦を実行し、評価値推移・急変カード・総括レポートを返す"""
        if not entries or len(states) < 2:
            return shogi.Err("感想戦を行うための棋譜手順が読み込まれていません")

        mt = max(50, min(15000, int(movetime_ms)))
        scan_mt = max(30, min(5000, int(scan_movetime_ms)))
        top = max(1, min(15, int(top_n)))

        with self._lock:
            try:
                ev = self._ensure_client_locked()
                engine_name = getattr(ev, "engine_name", "") or "USIエンジン"
                proxy = _CachedEvaluatorAdapter(self, engine_name)
                use_null = self._uses_managed_engine if include_null_move is None else bool(include_null_move)
                branches, scan_scores = coach.collect_verified_review_branches(
                    entries=entries,
                    states=states,
                    evaluator=proxy,
                    top_n=top,
                    movetime_ms=mt,
                    scan_movetime_ms=scan_mt,
                    use_kif_scores=use_kif_scores,
                    extend_short_pv=self._uses_managed_engine,
                    include_null_move=use_null,
                )

                node_scores: dict[str, int] = {}
                for ply, sc in scan_scores.items():
                    if 1 <= ply < len(mainline_ids):
                        node_scores[mainline_ids[ply]] = sc

                highlights: list[dict[str, object]] = []
                reviewed_node_evals: dict[str, EvalSummary] = {}

                for br in branches:
                    played_nid = mainline_ids[br.ply] if br.ply < len(mainline_ids) else "root"
                    if played_nid != "root" and br.ev_played.format_score() != "不明":
                        reviewed_node_evals[played_nid] = self._build_score_only_summary(br.ev_played, engine_name)

                for br in branches:
                    base_st = states[br.ply - 1]
                    base_nid = mainline_ids[br.ply - 1] if (br.ply - 1) < len(mainline_ids) else "root"
                    played_nid = mainline_ids[br.ply] if br.ply < len(mainline_ids) else "root"

                    best_arrow: dict[str, object] | None = None
                    if br.best_pv_usi:
                        c_res = coach.usi_to_candidate(base_st, br.best_pv_usi[0])
                        if isinstance(c_res, shogi.Ok):
                            c = c_res.value
                            best_arrow = {
                                "src": list(c.src) if c.src is not None else None,
                                "dst": list(c.dst),
                                "usi": br.best_pv_usi[0],
                                "jp": br.best_pv_jp[0] if br.best_pv_jp else c.token,
                            }

                    if br.ev_best.format_score() != "不明":
                        reviewed_node_evals[base_nid] = self._build_eval_summary(
                            base_st, [br.ev_best], engine_name
                        )

                    highlights.append(
                        {
                            "ply": br.ply,
                            "base_node_id": base_nid,
                            "played_node_id": played_nid,
                            "turn_jp": "先手(▲)" if br.turn == shogi.SENTE else "後手(△)",
                            "gap_cp": br.mover_loss_cp,
                            "winrate_drop_pct": br.wr_delta_pct,
                            "verdict": br.verdict,
                            "played_jp": br.played_jp,
                            "played_score": br.ev_played.format_score(),
                            "best_jp": br.best_pv_jp[0] if br.best_pv_jp else "?",
                            "best_score": br.ev_best.format_score(),
                            "best_pv_jp": list(br.best_pv_jp[:8]),
                            "best_pv_usi": list(br.best_pv_usi[:8]),
                            "best_arrow": best_arrow,
                            "is_desperate_check": br.is_desperate_check,
                        }
                    )

                report = coach.format_review_report(
                    entries=entries,
                    states=states,
                    branches=branches,
                    engine_name=engine_name,
                    include_protocol=False,
                )

                return shogi.Ok(
                    {
                        "report": report,
                        "highlights": highlights,
                        "node_scores": node_scores,
                        "reviewed_node_evals": reviewed_node_evals,
                        "engine_name": engine_name,
                    }
                )
            except Exception as exc:
                self._last_error = str(exc)
                return shogi.Err(str(exc))
