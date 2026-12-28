"""
coach_core/usi_client.py
USIプロトコル純粋パーサ群・UsiEngineClient アダプタ・KIFファイル読込（不純層）。
"""

from __future__ import annotations

import ctypes
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Sequence

from coach_core import shogi
from coach_core.models import KifMoveEntry, UsiEvalResult
from coach_core.moves import normalize_usi_score_to_sente, parse_kif_entries, resolve_any_move


_WIN_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _create_kill_on_close_job(proc: subprocess.Popen[str]) -> int | None:
    """Windows 環境で親プロセス終了時に子プロセスを OS カーネルが確実に道連れ終了させる Job Object を作成する"""
    if sys.platform != "win32":
        return None
    proc_handle = getattr(proc, "_handle", None)
    if not proc_handle:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        ok_info = kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        ok_assign = kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc_handle))) if ok_info else 0
        if not ok_assign:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        return int(job)
    except Exception:
        return None


def _close_job_handle(job_handle: int | None) -> None:
    if job_handle and sys.platform == "win32":
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job_handle))
        except Exception:
            pass


def validate_usi_engine_path(engine_path: str | Path) -> shogi.Result[Path, str]:
    """USIエンジン実行ファイルパスを検証する純粋に近いガード関数（UNC・デバイスパス・危険拡張子を拒否）"""
    raw = str(engine_path or "").strip()
    if not raw:
        return shogi.Err("USIエンジン実行ファイルパスが空です")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return shogi.Err("USIエンジンパスに制御文字・改行は指定できません")
    if raw.startswith("\\\\") or raw.startswith("//"):
        return shogi.Err("ネットワークパス (UNC) およびデバイスパスはセキュリティ上指定できません")
    if ".." in Path(raw).parts:
        return shogi.Err("相対参照 ('..') を含むエンジンパスは指定できません")

    if sys.platform == "win32":
        if not _WIN_DRIVE_ABS_RE.match(raw):
            return shogi.Err("Windows ではドライブレター付きの絶対パス (例: C:\\Shogi\\YaneuraOu.exe) を指定してください")
        if Path(raw).suffix.lower() != ".exe":
            return shogi.Err("Windows では .exe 形式の USI エンジンのみ指定できます")
        drive_root = f"{raw[0]}:\\"
        try:
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive_root)
            if drive_type == 4:  # DRIVE_REMOTE
                return shogi.Err("ネットワークドライブ上の実行ファイルはセキュリティ上指定できません")
        except Exception:
            pass

    return shogi.Ok(Path(raw))


def parse_usi_info_lines(
    info_lines: Sequence[str],
    turn: str,
    multipv: int = 1,
) -> list[UsiEvalResult]:
    """USI 出力行群から各 MultiPV の最終評価結果を抽出・正規化する純粋関数"""
    by_mpv: dict[int, UsiEvalResult] = {}
    for ln in info_lines:
        if not ln.startswith("info ") or " score " not in ln or " pv " not in ln:
            continue
        m_sc = re.search(r"\bscore\s+(cp|mate)\s+([+\-]?\d+|[+\-])", ln)
        m_pv = re.search(r"\bpv\s+(.+)$", ln)
        if not m_sc or not m_pv:
            continue
        m_mpv = re.search(r"\bmultipv\s+(\d+)", ln)
        mpv_idx = int(m_mpv.group(1)) if m_mpv else 1
        m_dep = re.search(r"\bdepth\s+(\d+)", ln)
        m_nod = re.search(r"\bnodes\s+(\d+)", ln)
        m_nps = re.search(r"\bnps\s+(\d+)", ln)
        cp_s, mate_s = normalize_usi_score_to_sente(turn, m_sc.group(1), m_sc.group(2))
        pv_toks = tuple(t for t in m_pv.group(1).strip().split() if t)
        by_mpv[mpv_idx] = UsiEvalResult(
            score_sente_cp=cp_s,
            mate_sente_plies=mate_s,
            pv_usi=pv_toks,
            depth=int(m_dep.group(1)) if m_dep else 0,
            nodes=int(m_nod.group(1)) if m_nod else 0,
            nps=int(m_nps.group(1)) if m_nps else 0,
            multipv=mpv_idx,
        )
    return [by_mpv[k] for k in sorted(by_mpv.keys())[:multipv]]


def parse_usi_handshake(lines: Sequence[str]) -> tuple[str, frozenset[str]]:
    """USI 起動応答 (usi -> usiok) からエンジン名と対応オプション名集合を抽出する純粋関数"""
    engine_name = ""
    options: set[str] = set()
    for raw in lines:
        ln = raw.strip()
        if ln.startswith("id name "):
            engine_name = ln[len("id name ") :].strip()
            continue
        m_opt = re.match(r"^option\s+name\s+(.+?)\s+type\s+", ln)
        if m_opt:
            options.add(m_opt.group(1).strip())
    return engine_name, frozenset(options)


def parse_cli_usi_options(
    raw_options: Sequence[str],
) -> shogi.Result[tuple[tuple[str, str], ...], str]:
    """CLI の --option KEY=VALUE リストを検証・パースする純粋関数"""
    parsed: list[tuple[str, str]] = []
    for item in raw_options:
        if "\n" in item or "\r" in item:
            return shogi.Err(f"--option に改行文字は指定できません: '{item!r}'")
        if "=" not in item:
            return shogi.Err(f"--option は KEY=VALUE 形式で指定してください: '{item}'")
        key, val = item.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            return shogi.Err(f"--option のキーが空です: '{item}'")
        parsed.append((key, val))
    return shogi.Ok(tuple(parsed))


def build_usi_setoption_commands(
    supported_options: frozenset[str],
    threads: int = 4,
    hash_mb: int = 256,
    fv_scale: int | None = None,
    own_book: bool = False,
    extra_options: Sequence[tuple[str, str]] = (),
) -> tuple[list[str], list[str]]:
    """エンジンの対応オプションに基づき送信すべき setoption コマンド列を構築する純粋関数"""
    extra_keys = {k for k, _ in extra_options}
    defaults: list[tuple[str, str]] = [
        ("Threads", str(threads)),
        ("USI_Hash", str(hash_mb)),
        ("OwnBook", "true" if own_book else "false"),
    ]
    if fv_scale is not None:
        defaults.append(("FV_SCALE", str(fv_scale)))

    cmds: list[str] = []
    warnings: list[str] = []

    for k, v in defaults:
        if k in extra_keys:
            continue
        if not supported_options or k in supported_options:
            cmds.append(f"setoption name {k} value {v}")

    for k, v in extra_options:
        if supported_options and k not in supported_options:
            warnings.append(f"警告: オプション '{k}' はエンジンの usi 応答に未記載ですが送信します。")
        cmds.append(f"setoption name {k} value {v}")

    return cmds, warnings


class UsiEngineClient:
    """任意の USI エンジン (やねうら王・水匠・dlshogi 等) と対話するアダプタ"""

    def __init__(
        self,
        engine_path: str | Path,
        threads: int = 4,
        hash_mb: int = 256,
        fv_scale: int | None = None,
        extra_options: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.engine_path = Path(engine_path)
        self.threads = threads
        self.hash_mb = hash_mb
        self.fv_scale = fv_scale
        self.extra_options = tuple(extra_options)
        self.engine_name: str = self.engine_path.stem
        self.supported_options: frozenset[str] = frozenset()
        self._proc: subprocess.Popen[str] | None = None
        self._job_handle: int | None = None
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._current_multipv: int = 1

    def _start_stdout_reader(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        q = self._stdout_queue
        stream = self._proc.stdout

        def _reader() -> None:
            try:
                for line in stream:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        self._reader_thread = t

    def __enter__(self) -> UsiEngineClient:
        val_res = validate_usi_engine_path(self.engine_path)
        if isinstance(val_res, shogi.Err):
            raise ValueError(val_res.error)
        self.engine_path = val_res.value
        if not self.engine_path.is_file():
            raise FileNotFoundError(
                f"USIエンジン実行ファイルが見つかりません: {self.engine_path} "
                f"(--engine または環境変数 SHOGI_USI_ENGINE で実行ファイルを指定してください)"
            )
        self._stdout_queue = queue.Queue()
        self._proc = subprocess.Popen(
            [str(self.engine_path)],
            cwd=self.engine_path.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._job_handle = _create_kill_on_close_job(self._proc)
        self._start_stdout_reader()
        try:
            self._send("usi")
            handshake_lines = self._wait_until("usiok", timeout_sec=10.0)
            detected_name, supported = parse_usi_handshake(handshake_lines)
            if detected_name:
                self.engine_name = detected_name
            self.supported_options = supported

            opt_cmds, opt_warnings = build_usi_setoption_commands(
                supported_options=self.supported_options,
                threads=self.threads,
                hash_mb=self.hash_mb,
                fv_scale=self.fv_scale,
                own_book=False,
                extra_options=self.extra_options,
            )
            for w in opt_warnings:
                print(f"[WARN] {w}", file=sys.stderr)
            for cmd in opt_cmds:
                self._send(cmd)

            self._send("isready")
            self._wait_until("readyok", timeout_sec=30.0)
            self._send("usinewgame")
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._send("quit")
                    self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            finally:
                self._proc = None
                _close_job_handle(self._job_handle)
                self._job_handle = None

    def _send(self, cmd: str) -> None:
        if "\n" in cmd or "\r" in cmd:
            raise ValueError(f"USIコマンドに改行文字は含められません: {cmd!r}")
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(cmd + "\n")
        self._proc.stdin.flush()

    def _wait_until(self, prefix: str, timeout_sec: float = 30.0) -> list[str]:
        if self._reader_thread is None and self._proc is not None and self._proc.stdout is not None:
            self._start_stdout_reader()
        out: list[str] = []
        found = False
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.__exit__(None, None, None)
                raise TimeoutError(
                    f"USIエンジンが '{prefix}' を返す前にタイムアウト ({int(timeout_sec)}秒) しました。"
                )
            try:
                raw = self._stdout_queue.get(timeout=remaining)
            except queue.Empty:
                self.__exit__(None, None, None)
                raise TimeoutError(
                    f"USIエンジンが '{prefix}' を返す前にタイムアウト ({int(timeout_sec)}秒) しました。"
                )
            if raw is None:
                break
            ln = raw.strip()
            out.append(ln)
            if ln.startswith(prefix):
                found = True
                break
        if not found:
            tail = " | ".join(out[-5:]) if out else "(出力なし)"
            raise RuntimeError(
                f"USIエンジンが '{prefix}' を返す前に終了しました。"
                f"評価関数(eval)の配置やオプション設定を確認してください。直近出力: {tail}"
            )
        return out

    def evaluate(
        self,
        sfen: str,
        movetime_ms: int = 500,
        multipv: int = 1,
    ) -> list[UsiEvalResult]:
        if multipv != self._current_multipv:
            if not self.supported_options or "MultiPV" in self.supported_options:
                self._send(f"setoption name MultiPV value {multipv}")
                self._send("isready")
                self._wait_until("readyok", timeout_sec=30.0)
            self._current_multipv = multipv
        parts = sfen.strip().split()
        turn = shogi.SENTE if (len(parts) > 1 and parts[1] == "b") else shogi.GOTE
        self._send(f"position sfen {sfen}")
        self._send(f"go movetime {movetime_ms}")
        out = self._wait_until("bestmove", timeout_sec=max(30.0, movetime_ms / 1000.0 + 30.0))
        return parse_usi_info_lines(out, turn=turn, multipv=multipv)


def _load_kif_states(kif_path: Path) -> tuple[list[KifMoveEntry], list[shogi.BoardState]]:
    raw = kif_path.read_bytes()
    text = ""
    for enc in ("utf-8-sig", "utf-8", "cp932", "shift_jis"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            pass
    if not text:
        raise ValueError(f"KIFファイルのデコードに失敗しました: {kif_path}")
    entries = parse_kif_entries(text)
    states = [shogi.initial_board_state()]
    for e in entries:
        res = resolve_any_move(states[-1], e.move_raw)
        if isinstance(res, shogi.Err):
            raise ValueError(f"KIF {e.ply}手目 '{e.move_raw}' の再生に失敗: {res.error}")
        states.append(shogi.apply_candidate_move(states[-1], res.value))
    return entries, states
