"""Opaque-box test drivers for AgentDroid CLI, MCP stdio, Rust NDJSON serve, Code Mode, and bench."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from e2e.sim_harness import SimulatedCluster

REPO_ROOT = Path(__file__).resolve().parent.parent


def find_fast_bin() -> str:
    """Locate compiled `agentdroid-fast` binary."""
    env_bin = os.environ.get("AGENTDROID_FAST_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    rel = REPO_ROOT / "rust" / "target" / "release" / "agentdroid-fast"
    if rel.is_file():
        return str(rel)
    found = shutil.which("agentdroid-fast")
    if found:
        return found
    raise FileNotFoundError("agentdroid-fast binary not found")


def run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    """Run `python3 -m agentdroid.cli <args>` as an opaque-box subprocess."""
    run_env = dict(env if env is not None else os.environ)
    run_env["PYTHONPATH"] = f"{REPO_ROOT}:{run_env['PYTHONPATH']}" if run_env.get("PYTHONPATH") else str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "agentdroid.cli", *args],
        cwd=str(REPO_ROOT),
        env=run_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def run_cli_json(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any], str, str]:
    """Run `agentdroid` CLI with JSON output and parse stdout."""
    proc = run_cli(args, env=env, timeout=timeout)
    raw = (proc.stdout or "").strip()
    parsed: dict[str, Any] = {}
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            pass
    return proc.returncode, parsed, proc.stdout or "", proc.stderr or ""


def run_bench_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Run `python3 -m bench.runner <args>` as an opaque-box subprocess."""
    run_env = dict(env if env is not None else os.environ)
    run_env["PYTHONPATH"] = f"{REPO_ROOT}:{run_env['PYTHONPATH']}" if run_env.get("PYTHONPATH") else str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "bench.runner", *args],
        cwd=str(REPO_ROOT),
        env=run_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class FastServeClient:
    """Persistent stdio NDJSON client for `agentdroid-fast serve`."""

    def __init__(self, *, env: dict[str, str] | None = None, bin_path: str | None = None) -> None:
        self._bin = bin_path or find_fast_bin()
        self._env = dict(env if env is not None else os.environ)
        self._proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> FastServeClient:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            [self._bin, "serve"],
            cwd=str(REPO_ROOT),
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.start()
        assert self._proc and self._proc.stdin and self._proc.stdout
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._proc.stdin.write(line)
        self._proc.stdin.flush()
        resp = self._proc.stdout.readline()
        if not resp:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"agentdroid-fast serve exited unexpectedly: {err}")
        data = json.loads(resp)
        assert isinstance(data, dict)
        return data

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            try:
                self._proc.kill()
            except OSError:
                pass
        for pipe in (self._proc.stdout, self._proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        self._proc = None


class McpStdioClient:
    """Opaque-box stdio JSON-RPC client for `python3 -m agentdroid.cli mcp`."""

    def __init__(
        self,
        *,
        serial: str | None = None,
        safe_mode: bool = False,
        shell_allowlist: list[str] | None = None,
        full_tools: bool = False,
        env: dict[str, str] | None = None,
    ) -> None:
        self._serial = serial
        self._safe_mode = safe_mode
        self._shell_allowlist = shell_allowlist or []
        self._full_tools = full_tools
        self._env = dict(env if env is not None else os.environ)
        self._env["PYTHONPATH"] = (
            f"{REPO_ROOT}:{self._env['PYTHONPATH']}" if self._env.get("PYTHONPATH") else str(REPO_ROOT)
        )
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0

    def __enter__(self) -> McpStdioClient:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = [sys.executable, "-m", "agentdroid.cli", "mcp"]
        if self._serial:
            cmd.extend(["-s", self._serial])
        if self._safe_mode:
            cmd.append("--safe")
        if self._shell_allowlist:
            cmd.extend(["--shell-allowlist", ",".join(self._shell_allowlist)])
        if self._full_tools:
            cmd.append("--full-tools")
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=self._env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        content_length_frame: bool = False,
    ) -> dict[str, Any]:
        self.start()
        assert self._proc and self._proc.stdin and self._proc.stdout
        self._req_id += 1
        msg = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
        body = json.dumps(msg, ensure_ascii=False)
        if content_length_frame:
            wire = f"Content-Length: {len(body.encode('utf-8'))}\r\n\r\n{body}"
        else:
            wire = body + "\n"
        self._proc.stdin.write(wire)
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"MCP server exited unexpectedly: {err}")
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
        return parsed

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            try:
                self._proc.kill()
            except OSError:
                pass
        for pipe in (self._proc.stdout, self._proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        self._proc = None


def _reset_rust_worker() -> None:
    """Close shared Rust worker(s) and clear session cache before switching env ports."""
    from agentdroid import adb as adb_mod
    from agentdroid import rust_bridge

    if hasattr(rust_bridge, "close_all_workers"):
        rust_bridge.close_all_workers()
    else:
        rust_bridge.get_worker().close()
    if hasattr(adb_mod, "clear_session_cache"):
        adb_mod.clear_session_cache()


def run_codemode_in_cluster(
    cluster: SimulatedCluster,
    serial: str,
    code: str,
    *,
    safe_mode: bool = False,
    shell_allowlist: list[str] | None = None,
    watch: bool = False,
    interactive: bool = False,
    clean_after: bool = True,
    include_token: bool = True,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute Code Mode snippet via public AdbDevice/AndroidEngine/execute_codemode in isolated cluster env."""
    from agentdroid.adb import AdbDevice
    from agentdroid.codemode import execute_codemode
    from agentdroid.engine import AndroidEngine

    with cluster.activated_env(include_token=include_token, extra=extra_env):
        _reset_rust_worker()
        try:
            adb = AdbDevice(
                serial=serial,
                safe_mode=safe_mode if safe_mode else None,
                shell_allowlist=shell_allowlist,
            )
            engine = AndroidEngine(adb)
            return execute_codemode(
                adb,
                engine,
                code=code,
                watch=watch,
                interactive=interactive,
                clean_after=clean_after,
            )
        finally:
            _reset_rust_worker()


def run_mcp_codemode_in_cluster(
    cluster: SimulatedCluster,
    serial: str,
    code: str,
    *,
    safe_mode: bool = False,
    shell_allowlist: list[str] | None = None,
    clean_after: bool = True,
    extra_env: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run `mobile_codemode` through public `McpServer.handle_request` and return (rpc_resp, metrics)."""
    from agentdroid.mcp import McpServer

    with cluster.activated_env(extra=extra_env):
        _reset_rust_worker()
        try:
            srv = McpServer(
                serial=serial,
                safe_mode=safe_mode if safe_mode else None,
                shell_allowlist=shell_allowlist,
                codemode=True,
            )
            resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "mobile_codemode",
                        "arguments": {"code": code, "clean_after": clean_after},
                    },
                }
            )
            metrics = srv.get_metrics() if hasattr(srv, "get_metrics") else {}
            return resp or {}, metrics
        finally:
            _reset_rust_worker()


@contextmanager
def live_isolated_env() -> Iterator[dict[str, str]]:
    """Create temporary isolated profiles/app_cards/HOME dirs for --mode live runs."""
    with tempfile.TemporaryDirectory(prefix="agentdroid_live_e2e_") as tmp:
        root = Path(tmp)
        profiles = root / "profiles"
        cards = root / "app_cards"
        home = root / "home"
        for d in (profiles, cards, home):
            d.mkdir(parents=True, exist_ok=True)
        new_env = dict(os.environ)
        new_env["AGENTDROID_PROFILES_DIR"] = str(profiles)
        new_env["AGENTDROID_APP_CARDS_DIR"] = str(cards)
        new_env["HOME"] = str(home)
        old = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(new_env)
            _reset_rust_worker()
            yield new_env
        finally:
            _reset_rust_worker()
            os.environ.clear()
            os.environ.update(old)
