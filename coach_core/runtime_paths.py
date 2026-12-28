"""
coach_core/runtime_paths.py
通常Python実行および PyInstaller (--onedir) 凍結実行の双方に対応する
リソースパス・ユーザー設定ファイル (shogi_local_config.json) 解決アダプタ。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Callable, Mapping

from coach_core import shogi


DEFAULT_USI_ENGINE = ""
LOCAL_CONFIG_FILENAME = "shogi_local_config.json"


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def lockdown_frozen_sys_path() -> None:
    """PyInstaller 凍結実行時に .exe 横やカレントディレクトリからの未署名 .py サイドローディングを遮断する"""
    if not getattr(sys, "frozen", False):
        return
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return
    allowed_root = Path(str(meipass)).resolve()
    safe_paths: list[str] = []
    for entry in sys.path:
        if not entry or entry in (".", "./", ".\\"):
            continue
        try:
            resolved = Path(entry).resolve()
        except Exception:
            continue
        if resolved == allowed_root or allowed_root in resolved.parents:
            safe_paths.append(entry)
    if str(allowed_root) not in safe_paths:
        safe_paths.insert(0, str(allowed_root))
    sys.path[:] = safe_paths


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_resource_dir() -> Path:
    """同梱リソース（static/ や辞書ファイル等）の基準ディレクトリを返す"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(str(getattr(sys, "_MEIPASS"))).resolve()
    return _repo_root()


def get_user_data_dir() -> Path:
    """ユーザー設定ファイル（shogi_local_config.json 等）を配置するディレクトリを返す"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return _repo_root()


def get_fallback_user_data_dir() -> Path:
    """書込不可フォルダ配置時のフォールバック設定ディレクトリを返す"""
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return Path(local_app) / "Kikyo"
    return Path.home() / ".local" / "share" / "kikyo"


def get_static_dir() -> Path:
    """GUI 静的ファイルディレクトリ (coach_gui/static) を返す"""
    return get_resource_dir() / "coach_gui" / "static"


def get_local_config_path(config_path: Path | None = None) -> Path:
    """ローカル設定ファイルのパスを解決する"""
    if config_path is not None:
        return Path(config_path)
    return get_user_data_dir() / LOCAL_CONFIG_FILENAME


def load_local_config(config_path: Path | None = None) -> dict[str, object]:
    """ローカル設定ファイル (shogi_local_config.json) を安全に読み込む（存在しない場合は空辞書）"""
    candidates = [get_local_config_path(config_path)]
    if config_path is None and getattr(sys, "frozen", False):
        fb = get_fallback_user_data_dir() / LOCAL_CONFIG_FILENAME
        if fb != candidates[0]:
            candidates.append(fb)
    for target in candidates:
        if not target.exists():
            continue
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(raw, dict):
            return raw
    return {}


def save_local_config(
    payload: Mapping[str, object],
    config_path: Path | None = None,
) -> shogi.Result[Path, str]:
    """ローカル設定ファイルを UTF-8 JSON として安全に保存する（frozen書込不可時は %LOCALAPPDATA%\\Kikyo へ自動フォールバック）"""
    primary = get_local_config_path(config_path)
    content = json.dumps(dict(payload), ensure_ascii=False, indent=2)
    try:
        primary.parent.mkdir(parents=True, exist_ok=True)
        primary.write_text(content, encoding="utf-8")
        return shogi.Ok(primary)
    except OSError as exc:
        if config_path is None and getattr(sys, "frozen", False):
            fallback = get_fallback_user_data_dir() / LOCAL_CONFIG_FILENAME
            try:
                fallback.parent.mkdir(parents=True, exist_ok=True)
                fallback.write_text(content, encoding="utf-8")
                return shogi.Ok(fallback)
            except Exception as fb_exc:
                return shogi.Err(f"設定ファイルの保存に失敗しました: {fb_exc}")
        return shogi.Err(f"設定ファイルの保存に失敗しました: {exc}")
    except Exception as exc:
        return shogi.Err(f"設定ファイルの保存に失敗しました: {exc}")


def resolve_engine_path(
    cli_engine: str,
    config_path: Path | None = None,
    *,
    config_loader: Callable[[Path | None], dict[str, object]] | None = None,
) -> Path:
    """CLI引数 -> 環境変数 -> shogi_local_config.json の優先順で USI エンジンパスを解決する"""
    if cli_engine and cli_engine.strip():
        return Path(cli_engine.strip())
    env_p = os.environ.get("SHOGI_USI_ENGINE", "").strip()
    if env_p:
        return Path(env_p)
    loader = config_loader if config_loader is not None else load_local_config
    cfg = loader(config_path)
    cfg_p = str(cfg.get("usi_engine_path", "") or "").strip()
    if cfg_p:
        return Path(cfg_p)
    if DEFAULT_USI_ENGINE:
        return Path(DEFAULT_USI_ENGINE)
    raise ValueError(
        "USIエンジンが指定されていません。"
        "--engine <実行ファイルパス>、環境変数 SHOGI_USI_ENGINE、"
        f"または {LOCAL_CONFIG_FILENAME} の usi_engine_path を設定してください。"
    )


def resolve_initial_engine_settings(
    cli_engine: str = "",
    threads: int | None = None,
    hash_mb: int | None = None,
    fv_scale: int | None = None,
    config_path: Path | None = None,
) -> dict[str, object]:
    """GUI起動用の初期エンジン設定（未設定でも起動可）を解決して辞書で返す"""
    local_cfg = load_local_config(config_path)
    if cli_engine and cli_engine.strip():
        engine_path = cli_engine.strip()
    elif os.environ.get("SHOGI_USI_ENGINE", "").strip():
        engine_path = os.environ["SHOGI_USI_ENGINE"].strip()
    else:
        engine_path = str(local_cfg.get("usi_engine_path", "") or "").strip()

    resolved_threads = threads if threads is not None else int(local_cfg.get("threads", 4) or 4)
    resolved_hash = hash_mb if hash_mb is not None else int(local_cfg.get("hash_mb", 256) or 256)
    resolved_fv = fv_scale if fv_scale is not None else local_cfg.get("fv_scale")
    if resolved_fv is not None:
        try:
            resolved_fv = max(1, min(100, int(resolved_fv)))
        except Exception:
            resolved_fv = None

    raw_opts = local_cfg.get("options", {})
    extra_opts: list[tuple[str, str]] = []
    if isinstance(raw_opts, dict):
        for k, v in raw_opts.items():
            ks = str(k).strip()
            vs = str(v).strip()
            if ks and not _has_control_chars(ks) and not _has_control_chars(vs):
                extra_opts.append((ks, vs))

    if _has_control_chars(engine_path):
        engine_path = ""

    return {
        "engine_path": engine_path,
        "threads": max(1, min(64, resolved_threads)),
        "hash_mb": max(16, min(16384, resolved_hash)),
        "fv_scale": resolved_fv,
        "extra_options": tuple(extra_opts),
    }
