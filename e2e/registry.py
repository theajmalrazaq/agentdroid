"""Declarative test registry and public-surface capability probes for e2e/."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import importlib
import inspect
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent


class PendingImplementationError(RuntimeError):
    """Raised in --allow-pending mode when a required M1-M5 capability is not yet implemented."""


class SkipModeError(RuntimeError):
    """Raised when a test cannot execute in the current mode (e.g. live-only in simulated)."""


@dataclass(frozen=True)
class TestContext:
    """Execution context passed to every E2E test function."""

    mode: str  # "simulated" or "live"
    strict: bool
    live_serials: tuple[str, ...] = ()
    boot_ids: dict[str, str] | None = None
    allow_pending: bool = False


@dataclass(frozen=True)
class TestCaseSpec:
    """Metadata and callable for a single registered E2E test case."""

    test_id: str
    title: str
    tier: int
    area: str
    features: tuple[int, ...]
    milestone: str
    modes: tuple[str, ...]
    requires_capabilities: tuple[str, ...]
    fn: Callable[[TestContext], None]


_REGISTRY: list[TestCaseSpec] = []


def register_test(
    *,
    test_id: str,
    title: str,
    tier: int,
    area: str,
    features: tuple[int, ...],
    milestone: str,
    modes: tuple[str, ...] = ("simulated",),
    requires_capabilities: tuple[str, ...] = (),
) -> Callable[[Callable[[TestContext], None]], Callable[[TestContext], None]]:
    """Register an E2E test case in the global suite registry."""

    def decorator(fn: Callable[[TestContext], None]) -> Callable[[TestContext], None]:
        spec = TestCaseSpec(
            test_id=test_id,
            title=title,
            tier=tier,
            area=area,
            features=features,
            milestone=milestone,
            modes=modes,
            requires_capabilities=requires_capabilities,
            fn=fn,
        )
        _REGISTRY.append(spec)
        return fn

    return decorator


def get_registered_tests(*, tier: int | None = None) -> list[TestCaseSpec]:
    """Return all registered tests, optionally filtered by tier (1-4)."""
    if tier is None:
        return list(_REGISTRY)
    return [t for t in _REGISTRY if t.tier == tier]


def _find_rust_bin() -> str | None:
    candidate = REPO_ROOT / "rust" / "target" / "release" / "agentdroid-fast"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("agentdroid-fast")


def _rust_serve_probe(payload: dict[str, Any]) -> dict[str, Any] | None:
    bin_path = _find_rust_bin()
    if not bin_path:
        return None
    try:
        proc = subprocess.run(
            [bin_path, "serve"],
            input=json.dumps(payload) + "\n",
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if line:
                data = json.loads(line)
                return data if isinstance(data, dict) else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return None


def _check_rust_op_supported(op_name: str, extra: dict[str, Any] | None = None) -> bool:
    payload: dict[str, Any] = {"op": op_name}
    if extra:
        payload.update(extra)
    resp = _rust_serve_probe(payload)
    if resp is None:
        return False
    err = str(resp.get("error") or "")
    return not err.startswith("Unknown op:")


def _check_rust_rejects_missing_serial() -> bool:
    resp = _rust_serve_probe({"op": "adb_state"})
    if resp is None:
        return False
    return (not resp.get("ok", True)) and ("serial" in str(resp.get("error") or "").lower())


def _has_module(mod_name: str) -> bool:
    try:
        importlib.import_module(mod_name)
        return True
    except ImportError:
        return False


def _has_attr(mod_name: str, cls_name: str, attr_name: str) -> bool:
    try:
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name, None)
        return cls is not None and hasattr(cls, attr_name)
    except ImportError:
        return False


def _has_kwarg(mod_name: str, cls_name: str, method_name: str, kwarg: str) -> bool:
    try:
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name, None)
        if cls is None:
            return False
        fn = getattr(cls, method_name, None)
        if fn is None:
            return False
        sig = inspect.signature(fn)
        return kwarg in sig.parameters
    except (ImportError, ValueError, TypeError):
        return False


def _first_param_name(mod_name: str, cls_name: str, method_name: str) -> str | None:
    try:
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name, None)
        if cls is None:
            return None
        fn = getattr(cls, method_name, None)
        if fn is None:
            return None
        params = [p for p in inspect.signature(fn).parameters if p != "self"]
        return params[0] if params else None
    except (ImportError, ValueError, TypeError):
        return None


def _module_has_symbol(mod_name: str, symbol: str) -> bool:
    try:
        mod = importlib.import_module(mod_name)
        return hasattr(mod, symbol)
    except ImportError:
        return False


def _method_source_contains(mod_name: str, cls_name: str, method_name: str, needle: str) -> bool:
    try:
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name, None)
        fn = getattr(cls, method_name, None) if cls is not None else None
        if fn is None:
            return False
        return needle in inspect.getsource(fn)
    except (ImportError, OSError, TypeError):
        return False


def _daemon_supports_concurrency() -> bool:
    src = Path(REPO_ROOT / "agentdroid" / "daemon.py").read_text(encoding="utf-8", errors="ignore")
    return any(tok in src for tok in ("Thread(", "Threading", "ThreadPoolExecutor"))


def probe_capability(cap: str) -> bool:
    """Probe whether a public M1-M5 capability is present in the codebase."""
    probes: dict[str, Callable[[], bool]] = {
        # M1: Benchmark & MCP telemetry
        "bench_runner": lambda: _has_module("bench.runner") and _has_module("bench.metrics"),
        "bench_adapter": lambda: _has_module("bench.androidworld_adapter"),
        "mcp_metrics": lambda: _has_attr("agentdroid.mcp", "McpServer", "get_metrics"),
        "mcp_cleaned_count": lambda: "cleaned_count"
        in (Path(REPO_ROOT / "agentdroid" / "mcp.py").read_text(encoding="utf-8", errors="ignore")),
        "cleaned_count": lambda: "cleaned_count"
        in (Path(REPO_ROOT / "agentdroid" / "codemode.py").read_text(encoding="utf-8", errors="ignore")),
        # M2: DeviceProfile, per-serial isolation, event settle, unicode chain, daemon concurrency
        "device_profile": lambda: _has_attr("agentdroid.adb", "AdbDevice", "probe_profile")
        and _module_has_symbol("agentdroid.adb", "DeviceProfile"),
        "serial_required": _check_rust_rejects_missing_serial,
        "daemon_per_serial": _daemon_supports_concurrency,
        "wait_settle": lambda: _check_rust_op_supported("wait_settle", {"serial": "sim-probe"}),
        "session_cache": lambda: _has_attr("agentdroid.adb", "AdbDevice", "probe_profile")
        and _method_source_contains("agentdroid.adb", "AdbDevice", "connect", "_SESSION_CONNECT_CACHE")
        and _method_source_contains("agentdroid.adb", "AdbDevice", "provision_silent", "_SESSION_PROVISION_CACHE"),
        "unicode_chain": lambda: _has_attr("agentdroid.adb", "AdbDevice", "probe_profile")
        and "set_text_quirks"
        in (Path(REPO_ROOT / "agentdroid" / "helper.py").read_text(encoding="utf-8", errors="ignore")),
        # M3: Deterministic helpers, verified actions, StallError, stable refs, diff, modal compression, injection guard
        "deterministic_helpers": lambda: (
            _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "intent")
            and _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "setting")
            and _first_param_name("agentdroid.codemode", "PhoneSandboxAPI", "setting") == "namespace"
            and _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "device_info")
            and _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "content_query")
            and _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "content_query", "sort")
            and _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "dismiss_popups")
            and _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "dismiss_popups", "max_attempts")
        ),
        "verified_actions": lambda: (
            _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "click", "expect")
            and _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "fill", "verify")
            and _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "fill", "submit")
        ),
        "stall_error": lambda: (
            _module_has_symbol("agentdroid.codemode", "StallError")
            and _has_kwarg("agentdroid.codemode", "StallError", "__init__", "last_diffs")
        ),
        "dump_diff_compact": lambda: _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "dump", "diff")
        and _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "dump", "compact"),
        "modal_compression": lambda: "AlertDialog"
        in (Path(REPO_ROOT / "rust" / "src" / "xml_ui.rs").read_text(encoding="utf-8", errors="ignore")),
        "injection_guard": lambda: "device_data_untrusted"
        in (Path(REPO_ROOT / "agentdroid" / "mcp.py").read_text(encoding="utf-8", errors="ignore"))
        or "DEVICE_DATA"
        in (Path(REPO_ROOT / "agentdroid" / "mcp.py").read_text(encoding="utf-8", errors="ignore")),
        "safe_midrun_block": lambda: "safe_blocked"
        in (Path(REPO_ROOT / "agentdroid" / "codemode.py").read_text(encoding="utf-8", errors="ignore")),
        # M4: App Cards 2.0, goto, skill compiler, REBASE subtree_diff
        "app_cards_v2": lambda: _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "learn_tip")
        and _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "save_shortcut"),
        "goto": lambda: (
            _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "goto")
            and _has_kwarg("agentdroid.codemode", "PhoneSandboxAPI", "goto", "package")
        ),
        "skill_compiler": lambda: _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "compile_skill")
        and _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "replay_skill"),
        "subtree_diff": lambda: _check_rust_op_supported("subtree_diff"),
        # M5: CDP WebView, SoM screenshot, virtual display, OmniParser hook
        "cdp_dump": lambda: _check_rust_op_supported("cdp_dump", {"serial": "sim-probe"}),
        "som_screenshot": lambda: _has_attr("agentdroid.codemode", "PhoneSandboxAPI", "som_screenshot"),
        "virtual_display": lambda: _has_attr("agentdroid.adb", "AdbDevice", "create_virtual_display")
        and _has_attr("agentdroid.adb", "AdbDevice", "destroy_virtual_display"),
        "omniparser_hook": lambda: (REPO_ROOT / "plugins" / "omniparser").is_dir()
        and (
            "AGENTDROID_OMNIPARSER_CMD"
            in (Path(REPO_ROOT / "agentdroid" / "engine.py").read_text(encoding="utf-8", errors="ignore"))
            or "AGENTDROID_OMNIPARSER_CMD"
            in (Path(REPO_ROOT / "agentdroid" / "codemode.py").read_text(encoding="utf-8", errors="ignore"))
        ),
    }
    fn = probes.get(cap)
    if fn is None:
        raise ValueError(f"Unknown capability probe: {cap!r}")
    return bool(fn())


def check_capabilities(caps: tuple[str, ...]) -> list[str]:
    """Return list of missing capabilities from ``caps``."""
    return [c for c in caps if not probe_capability(c)]
