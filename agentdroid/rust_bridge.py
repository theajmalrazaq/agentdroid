"""Thread-safe persistent bridge to the native Rust `agentdroid-fast` engine."""

from __future__ import annotations

import atexit
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUST_BIN = REPO_ROOT / "rust" / "target" / "release" / "agentdroid-fast"


def find_rust_binary() -> str | None:
    """Locate the compiled `agentdroid-fast` binary unless disabled via `AGENTDROID_NO_RUST=1`."""
    if os.environ.get("AGENTDROID_NO_RUST") == "1":
        return None
    env_bin = os.environ.get("AGENTDROID_FAST_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    if DEFAULT_RUST_BIN.is_file():
        return str(DEFAULT_RUST_BIN)
    return shutil.which("agentdroid-fast")


class RustWorker:
    """Persistent `agentdroid-fast serve` stdio JSON-line subprocess worker."""

    def __init__(self, bin_path: str | None = None) -> None:
        self._bin_path = bin_path or find_rust_binary()
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def _ensure_started(self) -> subprocess.Popen[str] | None:
        if not self._bin_path:
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        try:
            self._proc = subprocess.Popen(
                [self._bin_path, "serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            return self._proc
        except OSError:
            self._proc = None
            return None

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("Failed killing Rust worker: %s", exc)
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass

    def call(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if os.environ.get("AGENTDROID_NO_RUST") == "1":
            return None
        if not self._bin_path:
            self._bin_path = find_rust_binary()
        if not self._bin_path:
            return None

        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            for attempt in range(2):
                proc = self._ensure_started()
                if proc is None or proc.stdin is None or proc.stdout is None:
                    return None
                try:
                    proc.stdin.write(line)
                    proc.stdin.flush()
                    resp_line = proc.stdout.readline()
                    if not resp_line:
                        self._close_locked()
                        if attempt == 0:
                            continue
                        return None
                    parsed = json.loads(resp_line)
                    return parsed if isinstance(parsed, dict) else None
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    logger.debug("Rust worker call attempt %d failed: %s", attempt + 1, exc)
                    self._close_locked()
                    if attempt == 0:
                        continue
                    return None
        return None


_DEFAULT_WORKER = RustWorker()
_WORKERS_LOCK = threading.Lock()
_WORKERS: dict[str, RustWorker] = {}


def close_all_workers() -> None:
    _DEFAULT_WORKER.close()
    with _WORKERS_LOCK:
        workers = list(_WORKERS.values())
        _WORKERS.clear()
    for w in workers:
        w.close()


atexit.register(close_all_workers)


def _require_serial(serial: str) -> str:
    s = serial.strip() if isinstance(serial, str) else ""
    if not s:
        raise ValueError("Missing required 'serial' field")
    return s


def get_worker(serial: str | None = None) -> RustWorker:
    if serial is None or not isinstance(serial, str) or not serial.strip():
        return _DEFAULT_WORKER
    key = serial.strip()
    with _WORKERS_LOCK:
        worker = _WORKERS.get(key)
        if worker is None:
            worker = RustWorker()
            _WORKERS[key] = worker
        return worker


def adb_devices() -> tuple[bool, str]:
    resp = _DEFAULT_WORKER.call({"op": "adb_devices"})
    if resp and resp.get("ok"):
        return True, str(resp.get("output") or "")
    return False, ""


def adb_state(serial: str) -> tuple[bool, str]:
    s = _require_serial(serial)
    resp = get_worker(s).call({"op": "adb_state", "serial": s})
    if resp is not None:
        if resp.get("ok"):
            return True, str(resp.get("state") or "")
        return True, ""
    return False, ""


def adb_shell(serial: str, cmd: str, *, timeout_ms: int = 30000) -> tuple[bool, str]:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {"op": "adb_shell", "serial": s, "cmd": cmd, "timeout_ms": int(timeout_ms)}
    )
    if resp and resp.get("ok"):
        return True, str(resp.get("output") or "")
    return False, ""


def adb_forward_list(serial: str) -> tuple[bool, list[tuple[int, int]]]:
    s = _require_serial(serial)
    resp = get_worker(s).call({"op": "adb_forward_list", "serial": s})
    if resp and resp.get("ok"):
        pairs = [
            (int(item["local"]), int(item["remote"]))
            for item in (resp.get("forwards") or [])
            if "local" in item and "remote" in item
        ]
        return True, pairs
    return False, []


def adb_forward_create(
    serial: str, remote_port: int, *, force_new: bool = False
) -> tuple[bool, int | None]:
    s = _require_serial(serial)
    payload: dict[str, Any] = {
        "op": "adb_forward_create",
        "serial": s,
        "remote": int(remote_port),
    }
    if force_new:
        payload["force_new"] = True
    resp = get_worker(s).call(payload)
    if resp and resp.get("ok") and resp.get("port") is not None:
        return True, int(resp["port"])
    return False, None


def parse_xml(
    xml: str,
    *,
    max_elements: int = 80,
    include_ime: bool = False,
) -> dict[str, Any] | None:
    resp = _DEFAULT_WORKER.call(
        {
            "op": "parse_xml",
            "xml": xml,
            "max_elements": int(max_elements),
            "include_ime": bool(include_ime),
        }
    )
    return resp


def select_element(
    elements: list[dict[str, Any]],
    selector: str,
) -> tuple[bool, dict[str, Any] | None]:
    resp = _DEFAULT_WORKER.call(
        {"op": "select", "elements": elements, "selector": selector}
    )
    if resp and resp.get("ok"):
        el = resp.get("element")
        return True, (el if isinstance(el, dict) else None)
    return False, None


def ping_helper(
    serial: str,
    token: str,
    *,
    timeout_ms: int = 1500,
) -> tuple[bool, dict[str, Any] | None]:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "ping_helper",
            "serial": s,
            "token": token,
            "timeout_ms": int(timeout_ms),
        }
    )
    if resp is None:
        return False, None
    if resp.get("ok") and isinstance(resp.get("ping"), dict):
        return True, resp["ping"]
    return True, None


def dump_ui(
    serial: str,
    token: str,
    *,
    max_elements: int = 80,
    include_ime: bool = False,
    allow_sparse_fallback: bool = True,
    include_systemui: bool = False,
) -> dict[str, Any] | None:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "dump_ui",
            "serial": s,
            "token": token,
            "max_elements": int(max_elements),
            "include_ime": bool(include_ime),
            "allow_sparse_fallback": bool(allow_sparse_fallback),
            "include_systemui": bool(include_systemui),
        }
    )
    if resp and resp.get("ok") and isinstance(resp.get("ui"), dict):
        return resp["ui"]
    return None


def wait_condition(
    serial: str,
    token: str,
    *,
    mode: str,
    patterns: list[str],
    timeout_sec: float = 25.0,
    include_ime: bool = False,
    prev_sig: str | None = None,
    idle_ms: int = 200,
) -> dict[str, Any] | None:
    s = _require_serial(serial)
    payload: dict[str, Any] = {
        "op": "wait",
        "serial": s,
        "token": token,
        "mode": mode,
        "patterns": patterns,
        "timeout_sec": float(timeout_sec),
        "include_ime": bool(include_ime),
    }
    if mode == "settle":
        payload["idle_ms"] = int(idle_ms)
    if prev_sig is not None:
        payload["prev_sig"] = prev_sig
    resp = get_worker(s).call(payload)
    if resp and resp.get("ok") and isinstance(resp.get("result"), dict):
        return resp["result"]
    return None


def wait_settle(
    serial: str,
    token: str,
    *,
    idle_ms: int = 200,
    timeout_sec: float = 5.0,
    include_ime: bool = False,
) -> dict[str, Any] | None:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "wait_settle",
            "serial": s,
            "token": token,
            "idle_ms": int(idle_ms),
            "timeout_sec": float(timeout_sec),
            "include_ime": bool(include_ime),
        }
    )
    if resp and resp.get("ok"):
        return {
            "success": bool(resp.get("success", resp.get("settled", False))),
            "settled": bool(resp.get("settled", False)),
            "elapsed_sec": float(resp.get("elapsed_sec", 0.0)),
            "idle_ms": int(resp.get("idle_ms", idle_ms)),
            "event_count": int(resp.get("event_count", 0)),
            "backend": str(resp.get("backend") or "stable_poll"),
        }
    return None


def input_cmd(
    serial: str,
    token: str,
    cmd_line: str,
    *,
    timeout_ms: int = 3000,
) -> tuple[bool, str | None]:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "input_cmd",
            "serial": s,
            "token": token,
            "cmd_line": cmd_line,
            "timeout_ms": int(timeout_ms),
        }
    )
    if resp is None:
        return False, None
    if resp.get("ok"):
        return True, str(resp.get("resp") or "OK")
    return False, str(resp.get("error") or "")


def helper_action(
    serial: str,
    token: str,
    body: dict[str, Any],
    *,
    timeout_ms: int = 5000,
) -> dict[str, Any] | None:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "helper_action",
            "serial": s,
            "token": token,
            "body": body,
            "timeout_ms": int(timeout_ms),
        }
    )
    if resp and resp.get("ok") and isinstance(resp.get("result"), dict):
        return resp["result"]
    return None


def get_profile(
    serial: str,
    *,
    token: str = "",
    refresh: bool = False,
    probe: bool = True,
) -> dict[str, Any] | None:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "get_profile",
            "serial": s,
            "token": token,
            "refresh": bool(refresh),
            "probe": bool(probe),
        }
    )
    if resp and resp.get("ok"):
        prof = resp.get("profile")
        return prof if isinstance(prof, dict) else None
    return None


def set_profile(serial: str, profile: dict[str, Any]) -> dict[str, Any] | None:
    s = _require_serial(serial)
    resp = get_worker(s).call(
        {
            "op": "set_profile",
            "serial": s,
            "profile": dict(profile),
        }
    )
    if resp and resp.get("ok") and isinstance(resp.get("profile"), dict):
        return resp["profile"]
    return None
