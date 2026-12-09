"""Native Model Context Protocol (MCP) Server for AgentDroid.

Connects Claude Code, Codex, Antigravity, and Cursor directly to the
connected Android device via standard MCP over stdio JSON-RPC.
Requires zero external dependencies.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any

from agentdroid.adb import AdbDevice
from agentdroid.codemode import CODEMODE_TOOL_DEFINITION, execute_codemode
from agentdroid.engine import AndroidEngine

logger = logging.getLogger(__name__)

MCP_VERSION = "2024-11-05"
SERVER_NAME = "agentdroid"
SERVER_VERSION = "0.3.0"

_PASSIVE_ACTION_TYPES = frozenset({
    "sleep",
    "wait",
    "pause",
    "wait_text",
    "wait-text",
    "wait_any",
    "wait-any",
    "wait_gone",
    "wait-gone",
    "wait_stable",
    "wait-stable",
    "wait_change",
    "wait-change",
    "capture",
    "capture-all",
    "capture_all",
    "extract",
    "extract-all",
    "extract_all",
})
_CONTAINER_ACTION_TYPES = frozenset({
    "if_visible",
    "if-visible",
    "if_missing",
    "if-missing",
})


def _coerce_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        try:
            if isinstance(value, float) and not math.isfinite(value):
                return default
            return max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            return default
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return default
    return default


def _is_passive_step_str(step_str: str) -> bool:
    s = step_str.strip().lower()
    if not s:
        return True
    head = s.split(":", 1)[0].split("@", 1)[0].strip()
    if head in _PASSIVE_ACTION_TYPES:
        return True
    if head in _CONTAINER_ACTION_TYPES and "->" in s:
        inner = s.split("->", 1)[1].strip()
        return _is_passive_step_str(inner)
    return False


def _extract_telemetry(
    params: dict[str, Any] | None,
    args: dict[str, Any] | None,
) -> tuple[dict[str, int] | None, dict[str, Any]]:
    """Extract optional call telemetry from params/_meta/args without mutating caller dicts."""
    clean_args: dict[str, Any] = dict(args) if isinstance(args, dict) else {}
    arg_tel = clean_args.pop("_telemetry", None)

    candidates: list[dict[str, Any]] = []
    if isinstance(params, dict):
        meta = params.get("_meta")
        if isinstance(meta, dict):
            meta_tel = meta.get("telemetry")
            if isinstance(meta_tel, dict):
                candidates.append(meta_tel)
            elif any(k in meta for k in ("tokens_in", "tokens_out", "llm_calls")):
                candidates.append(meta)
        param_tel = params.get("telemetry")
        if isinstance(param_tel, dict):
            candidates.append(param_tel)
    if isinstance(arg_tel, dict):
        candidates.append(arg_tel)

    if not candidates:
        return None, clean_args

    extracted: dict[str, int] = {}
    for src in candidates:
        for key in ("tokens_in", "tokens_out", "llm_calls"):
            if key not in extracted and key in src:
                extracted[key] = _coerce_nonneg_int(src.get(key), default=0)

    if not extracted:
        return None, clean_args
    return extracted, clean_args


def _payload_failure(payload: Any) -> str | None:
    """Return the error of a tool result that reports its own failure, else None.

    Code Mode returns script failures as a normal JSON result (`{"ok": false}`) instead of
    raising, so exception-only bookkeeping scores them as successful calls.
    """
    if not isinstance(payload, str):
        return None
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or parsed.get("ok") is not False:
        return None
    return str(parsed.get("error") or "tool reported ok=false")


def _compact_workflow_report(report: dict[str, Any]) -> dict[str, Any]:
    """Strip bulky intermediate UI dumps from MCP workflow reports (both success and failure) to save LLM tokens."""
    ok = bool(report.get("ok"))
    out: dict[str, Any] = {
        "ok": ok,
        "mode": report.get("mode"),
        "device": report.get("device"),
        "duration_sec": report.get("duration_sec"),
    }
    if report.get("errors"):
        out["errors"] = report["errors"]
    if report.get("captured_vars"):
        out["captured_vars"] = report["captured_vars"]
    if report.get("assertions"):
        out["assertions"] = report["assertions"]
    if report.get("clipboard") is not None:
        out["clipboard"] = report["clipboard"]
    if report.get("notifications") is not None:
        out["notifications"] = report["notifications"]
    if report.get("pulled_files"):
        out["pulled_files"] = report["pulled_files"]
    if report.get("screenshot"):
        out["screenshot"] = report["screenshot"]
    cleaned = report.get("cleaned_processes")
    if isinstance(cleaned, list):
        out["cleaned_count"] = len(cleaned)
        if cleaned:
            out["cleaned_processes"] = cleaned
    if not ok and isinstance(report.get("crashes"), dict) and report["crashes"].get("has_crashes"):
        out["crashes"] = report["crashes"]

    raw_steps = report.get("ui_actions_executed") or []
    steps = []
    for idx, item in enumerate(raw_steps):
        act = item.get("action") or {}
        res = item.get("result") or {}
        compact_step: dict[str, Any] = {
            "step": item.get("step"),
            "type": act.get("type"),
            "success": res.get("success", True),
        }
        for k in ("matched", "var", "value", "skipped", "error", "selector"):
            if k in res and res[k] is not None:
                compact_step[k] = res[k]
        # On failure, preserve formatted UI only for the failing step
        if not ok and (not res.get("success", True) or idx == len(raw_steps) - 1):
            step_ui = res.get("ui")
            if isinstance(step_ui, dict) and step_ui.get("formatted_text"):
                compact_step["ui_formatted"] = step_ui["formatted_text"]
        steps.append(compact_step)
    if steps:
        out["steps_executed"] = len(steps)
        out["steps"] = steps

    ui_summary = report.get("ui_summary")
    if isinstance(ui_summary, dict):
        compact_ui: dict[str, Any] = {
            "foreground": ui_summary.get("foreground"),
            "display_size": ui_summary.get("display_size"),
            "element_count": ui_summary.get("element_count"),
        }
        if ui_summary.get("formatted_text"):
            compact_ui["formatted_text"] = ui_summary["formatted_text"]
        elif ui_summary.get("elements"):
            compact_ui["elements"] = ui_summary["elements"]
        out["ui_summary"] = compact_ui

    return out

TOOL_DEFINITIONS = [
    {
        "name": "mobile_run_workflow",
        "description": (
            "RECOMMENDED: Run a complete, compound Android task in ONE single call (zero token waste, "
            "no turn-by-turn latency). Handles app installation (F-Droid/URL/APK), pushing files, "
            "opening URLs/files, launching activities, executing chained UI steps ('click:#1', "
            "'fill:field=text', 'scroll:down', 'key:ENTER'), asserting text, taking screenshots, "
            "setting/reading clipboard, and pulling files back to the host machine. Returns structured "
            "JSON report with compact UI hierarchy."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "install": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "APKs or F-Droid package refs to install (e.g. ['fdroid:net.gsantner.markor']).",
                },
                "push": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files to push in 'LOCAL:REMOTE' format (e.g. ['./test.md:/sdcard/Download/test.md']).",
                },
                "open_url": {
                    "type": "string",
                    "description": "URL, deep link, or local file to open (e.g. 'file:///sdcard/Download/test.md').",
                },
                "locked_app_package": {
                    "type": "string",
                    "description": "Optional Android package name to force-handle open_url intents (e.g. 'com.android.chrome').",
                },
                "launch": {
                    "type": "string",
                    "description": "App package or component to launch (e.g. 'net.gsantner.markor').",
                },
                "do": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered UI steps: 'click:<target|#id|btn:X|edit:X|exact:X>', 'fill:<sel>=<txt>', 'type:<txt>', 'append:<txt>', 'wait-text:<txt>[@sec]', 'wait-any:<a|b>[@sec]', 'wait-gone:<txt>[@sec]', 'wait-stable[@sec]', 'wait-change[@sec]', 'if-visible:<needle>-><step>', 'capture:<var>=<regex>', 'capture-all:<var>=<regex>', 'hide-keyboard', 'scroll:down', 'scroll-to:<txt>', 'key:<KEY>', 'tap:x,y', 'sleep:<sec>'. Supports {{var}} interpolation.",
                },
                "pull": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files to pull back in 'REMOTE:LOCAL' format.",
                },
                "set_clipboard": {
                    "type": "string",
                    "description": "Text to write to the Android clipboard.",
                },
                "get_clipboard": {
                    "type": "boolean",
                    "description": "Whether to return the Android clipboard contents.",
                },
                "screenshot": {
                    "type": "string",
                    "description": "Optional host path for final screenshot. DO NOT pass unless hierarchy returned zero readable controls or user explicitly requested an image.",
                },
                "wait_text": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Wait (polling UI hierarchy every 0.2s, zero screenshots) for text strings to appear before assertions and UI dump.",
                },
                "assert_text": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Text strings that must be visible on screen before finishing.",
                },
                "notifications": {
                    "type": "boolean",
                    "description": "Whether to read active Android notifications.",
                },
                "watch": {
                    "type": "boolean",
                    "default": False,
                    "description": "If True, opens the live floating simulator overlay window for user viewing.",
                },
                "stop_after": {
                    "type": "boolean",
                    "default": False,
                    "description": "If True, force-stops all launched/opened applications after the workflow completes.",
                },
                "clean_after": {
                    "type": "boolean",
                    "default": True,
                    "description": "If True (default for AI agents), force-stops all opened apps and trims idle background processes + kernel caches to minimize container RAM/CPU.",
                },
            },
        },
    },
    {
        "name": "mobile_get_device_state",
        "description": (
            "Retrieve real-time Android device state. ALWAYS prefer view_type='hierarchy' "
            "([#1] Button 'Settings' | Center: (x, y), ~5ms, ~150 tokens). NEVER request "
            "'screenshot' unless 'hierarchy' shows 0 actionable controls after settling "
            "(raw image/Canvas/game) or the user explicitly asked for an image."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "view_type": {
                    "type": "string",
                    "enum": ["hierarchy", "screenshot", "both"],
                    "default": "hierarchy",
                    "description": "Observation type: 'hierarchy' (mandatory default: compact numbered elements), 'screenshot' (Canvas/image fallback only), or 'both'.",
                },
                "max_elements": {
                    "type": "integer",
                    "default": 80,
                    "description": "Maximum number of interactive elements to return.",
                },
                "include_ime": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include soft-keyboard IME keys in hierarchy (default: False to filter noise).",
                },
                "include_systemui": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include Android SystemUI status bar icons (clock, battery, ethernet) in hierarchy (default: False to prevent LLM distractions).",
                },
            },
        },
    },
    {
        "name": "mobile_perform_action",
        "description": (
            "Perform a precise UI action on the Android device using Artemis's 'Dynamic-First, "
            "Coordinate-Fallback' pattern. Targets can be an element index ('#1'), exact/substring "
            "text ('Login'), resource ID ('btn_submit'), or coordinates ('540, 960')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["click", "tap", "fill", "type", "key", "scroll", "swipe", "scroll_to"],
                    "description": "Action type to execute.",
                },
                "target": {
                    "type": "string",
                    "description": "Element selector: index ('#3'), text ('Sign In'), or coordinates ('500, 800').",
                },
                "coordinates": {
                    "description": "Optional coordinates for 'tap' as [x, y] or 'x, y', or for 'swipe' as [x1, y1, x2, y2].",
                },
                "text": {
                    "type": "string",
                    "description": "Text to type or fill (required for 'fill' and 'type').",
                },
                "direction": {
                    "type": "string",
                    "enum": ["down", "up"],
                    "default": "down",
                    "description": "Direction for 'scroll' or 'scroll_to'.",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "mobile_action_burst",
        "description": (
            "Execute a sequence of multiple UI actions in one fast burst without round-trip "
            "LLM latency. Example: ['click:#2', 'sleep:0.3', 'type:test@user.com', 'key:ENTER']."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of action strings: 'click:<sel|#id|btn:X|edit:X>', 'tap:x,y', 'fill:<sel>=<txt>', 'type:<txt>', 'append:<txt>', 'wait-text:<txt>[@sec]', 'wait-any:<a|b>[@sec]', 'wait-gone:<txt>[@sec]', 'wait-stable[@sec]', 'wait-change[@sec]', 'if-visible:<needle>-><step>', 'capture:<var>=<regex>', 'hide-keyboard', 'key:<KEY>', 'scroll:down', 'scroll-to:<txt>', 'sleep:<sec>'.",
                },
                "do": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for actions. Ordered list of action strings.",
                },
            },
        },
    },
    {
        "name": "mobile_auto_dismiss_dialogs",
        "description": (
            "Detect and automatically dismiss standard Android system dialogs (permission "
            "prompts: 'Allow' / 'While using the app', ANR alerts: 'Wait' / 'Close app', etc.)."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mobile_launch_app",
        "description": "Launch an installed Android app by its package name or component.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "package": {
                    "type": "string",
                    "description": "Android package name (e.g. 'com.android.settings'). Also accepts 'package_name'.",
                },
                "package_name": {
                    "type": "string",
                    "description": "Alias for package.",
                },
            },
        },
    },
    {
        "name": "mobile_install_app",
        "description": "Install an APK from F-Droid ('fdroid:<pkg>'), an HTTPS URL, or a local file with optional SHA-256 verification and runtime permissions auto-granted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "App source: 'fdroid:<pkg>', 'https://...apk', 'sha256:<hex>@https://...apk', or local file path.",
                },
                "sha256": {
                    "type": "string",
                    "description": "Optional expected 64-character lowercase SHA-256 hex checksum.",
                },
            },
            "required": ["source"],
        },
    },
    {
        "name": "mobile_open_url",
        "description": "Open a web URL or deep link (e.g. https://..., mailto:..., geo:...) in Android.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL or URI to open.",
                }
            },
            "required": ["url"],
        },
    },
    {
        "name": "mobile_read_notifications",
        "description": "Read active Android notifications (e.g. 2FA verification codes, SMS, OTPs).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mobile_clipboard",
        "description": "Read from or write to the Android device clipboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "If provided, copies this text to the device clipboard. If omitted, reads clipboard.",
                }
            },
        },
    },
    {
        "name": "mobile_diagnose",
        "description": "Diagnose ADB connection status, root access, silent provisioner, and accessibility helper reachability.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mobile_clean_device",
        "description": "Force-stop idle background applications, terminate headless Android bloat daemons, and reclaim container RAM/CPU.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keep_packages": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of package names to keep alive (system UI, launcher, IME, and Artemis helper are always preserved).",
                },
                "include_system_bloat": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether to force-stop idle headless daemons (Bluetooth, calendar, print spooler, webview shell).",
                },
            },
        },
    },
    CODEMODE_TOOL_DEFINITION,
]


class McpServer:
    """Stdio JSON-RPC MCP Server."""

    def __init__(
        self,
        serial: str | None = None,
        *,
        safe_mode: bool | None = None,
        shell_allowlist: list[str] | tuple[str, ...] | str | None = None,
        codemode: bool = True,
    ) -> None:
        self.adb = AdbDevice(
            serial=serial,
            safe_mode=safe_mode,
            shell_allowlist=shell_allowlist,
        )
        self.engine = AndroidEngine(self.adb)
        self.codemode = bool(codemode)
        self._metrics_lock = threading.Lock()
        self._tool_calls: int = 0
        self._device_actions: int = 0
        self._wall_time_sec: float = 0.0
        self._tokens_in: int = 0
        self._tokens_out: int = 0
        self._llm_calls: int = 0
        self._errors: int = 0
        self._last_call_metrics: dict[str, Any] | None = None
        self._call_history: list[dict[str, Any]] = []
        self._codemode_hook_lock = threading.Lock()
        self._codemode_active_hooks: int = 0
        self._codemode_saved_attrs: list[tuple[Any, str, bool, Any]] = []
        self._codemode_tl = threading.local()

    def _get_codemode_counter_stack(self) -> list[dict[str, int]]:
        stack: list[dict[str, int]] | None = getattr(self._codemode_tl, "stack", None)
        if stack is None:
            stack = []
            self._codemode_tl.stack = stack
        return stack

    def _install_codemode_hooks_locked(self) -> None:
        self._codemode_saved_attrs.clear()

        def _install_wrapper(obj: Any, attr: str, wrapper_factory: Any) -> None:
            if obj is None or not hasattr(obj, attr):
                return
            obj_dict = getattr(obj, "__dict__", None)
            if not isinstance(obj_dict, dict):
                return
            had_own = attr in obj_dict
            own_val = obj_dict[attr] if had_own else None
            orig = getattr(obj, attr)
            self._codemode_saved_attrs.append((obj, attr, had_own, own_val))
            setattr(obj, attr, wrapper_factory(orig))

        def _wrap_execute_action(orig: Any) -> Any:
            def _wrapped(*a: Any, **kw: Any) -> Any:
                stack = getattr(self._codemode_tl, "stack", None)
                if stack:
                    step = a[0] if a else (kw["step"] if "step" in kw else kw.get("act"))
                    act_type = ""
                    if isinstance(step, dict):
                        act_type = str(step.get("type") or step.get("cmd") or "").strip().lower()
                    if act_type not in _PASSIVE_ACTION_TYPES and act_type not in _CONTAINER_ACTION_TYPES:
                        stack[-1]["count"] += 1
                return orig(*a, **kw)

            return _wrapped

        def _wrap_simple_action(orig: Any) -> Any:
            def _wrapped(*a: Any, **kw: Any) -> Any:
                stack = getattr(self._codemode_tl, "stack", None)
                if stack:
                    stack[-1]["count"] += 1
                return orig(*a, **kw)

            return _wrapped

        _install_wrapper(self.engine, "execute_action", _wrap_execute_action)
        for adb_method in ("launch_app", "open_url", "install_apk", "set_clipboard"):
            _install_wrapper(self.adb, adb_method, _wrap_simple_action)

    def _restore_codemode_hooks_locked(self) -> None:
        for obj, attr, had_own, own_val in reversed(self._codemode_saved_attrs):
            if had_own:
                obj.__dict__[attr] = own_val
            else:
                obj.__dict__.pop(attr, None)
        self._codemode_saved_attrs.clear()

    def _metrics_snapshot_locked(self) -> dict[str, Any]:
        return {
            "serial": self.adb.serial,
            "tool_calls": self._tool_calls,
            "device_actions": self._device_actions,
            "wall_time_sec": round(self._wall_time_sec, 6),
            "tokens_in": self._tokens_in,
            "tokens_out": self._tokens_out,
            "tokens_total": self._tokens_in + self._tokens_out,
            "llm_calls": self._llm_calls,
            "errors": self._errors,
            "last_call": dict(self._last_call_metrics) if self._last_call_metrics is not None else None,
            "calls": [dict(c) for c in self._call_history],
        }

    def get_metrics(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of per-session and per-call telemetry."""
        with self._metrics_lock:
            return self._metrics_snapshot_locked()

    def reset_metrics(self) -> dict[str, Any]:
        """Reset all per-session and per-call telemetry counters and return the zeroed snapshot."""
        with self._metrics_lock:
            self._tool_calls = 0
            self._device_actions = 0
            self._wall_time_sec = 0.0
            self._tokens_in = 0
            self._tokens_out = 0
            self._llm_calls = 0
            self._errors = 0
            self._last_call_metrics = None
            self._call_history = []
            return self._metrics_snapshot_locked()

    def record_llm_usage(
        self,
        tokens_in: int = 0,
        tokens_out: int = 0,
        llm_calls: int = 1,
        *,
        wall_time_sec: float = 0.0,
        device_actions: int = 0,
    ) -> dict[str, Any]:
        """Record external LLM token/call usage into session telemetry."""
        t_in = _coerce_nonneg_int(tokens_in, default=0)
        t_out = _coerce_nonneg_int(tokens_out, default=0)
        t_llm = _coerce_nonneg_int(llm_calls, default=0)
        d_act = _coerce_nonneg_int(device_actions, default=0)
        w_sec = 0.0
        if isinstance(wall_time_sec, (int, float)) and not isinstance(wall_time_sec, bool):
            try:
                f_sec = float(wall_time_sec)
            except OverflowError:
                f_sec = math.inf
            if math.isfinite(f_sec) and f_sec > 0.0:
                w_sec = f_sec

        with self._metrics_lock:
            self._tokens_in += t_in
            self._tokens_out += t_out
            self._llm_calls += t_llm
            self._device_actions += d_act
            self._wall_time_sec += w_sec
            return self._metrics_snapshot_locked()

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "notifications/initialized":
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            tools = [CODEMODE_TOOL_DEFINITION] if self.codemode else TOOL_DEFINITIONS
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            raw_args = params.get("arguments") or {}
            telemetry, clean_args = _extract_telemetry(
                params if isinstance(params, dict) else None,
                raw_args if isinstance(raw_args, dict) else None,
            )
            try:
                result_str = self._call_tool(tool_name, clean_args, telemetry=telemetry)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": result_str}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        # Unknown method
        if req_id is not None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method '{method}' not found"},
            }
        return None

    def _call_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        telemetry: dict[str, int] | None = None,
    ) -> str:
        arg_tel, clean_args = _extract_telemetry(None, args if isinstance(args, dict) else None)
        merged_tel = telemetry if telemetry is not None else arg_tel
        t_in = _coerce_nonneg_int((merged_tel or {}).get("tokens_in", 0))
        t_out = _coerce_nonneg_int((merged_tel or {}).get("tokens_out", 0))
        t_llm = _coerce_nonneg_int((merged_tel or {}).get("llm_calls", 0))

        started = time.monotonic()
        action_counter: dict[str, int] = {"count": 0}
        ok = True
        err_msg: str | None = None
        try:
            payload = self._dispatch_tool(name, clean_args, action_counter=action_counter)
        except Exception as exc:
            ok = False
            err_msg = str(exc)
            raise
        else:
            failure = _payload_failure(payload)
            if failure is not None:
                ok = False
                err_msg = failure
            return payload
        finally:
            elapsed = max(0.0, time.monotonic() - started)
            call_entry: dict[str, Any] = {
                "tool": name,
                "ok": ok,
                "wall_time_sec": round(elapsed, 6),
                "device_actions": action_counter["count"],
                "tokens_in": t_in,
                "tokens_out": t_out,
                "llm_calls": t_llm,
                "error": err_msg,
                "timestamp": time.time(),
            }
            with self._metrics_lock:
                self._tool_calls += 1
                self._device_actions += action_counter["count"]
                self._wall_time_sec += elapsed
                self._tokens_in += t_in
                self._tokens_out += t_out
                self._llm_calls += t_llm
                if not ok:
                    self._errors += 1
                self._last_call_metrics = dict(call_entry)
                self._call_history.append(call_entry)

    def _dispatch_tool(
        self,
        name: str,
        args: dict[str, Any],
        *,
        action_counter: dict[str, int] | None = None,
    ) -> str:
        counter = action_counter if action_counter is not None else {"count": 0}

        if name == "mobile_codemode":
            observed = {"count": 0}
            stack = self._get_codemode_counter_stack()
            stack.append(observed)
            try:
                with self._codemode_hook_lock:
                    if self._codemode_active_hooks == 0:
                        try:
                            self._install_codemode_hooks_locked()
                        except Exception:
                            self._restore_codemode_hooks_locked()
                            raise
                    self._codemode_active_hooks += 1

                try:
                    res = execute_codemode(
                        self.adb,
                        self.engine,
                        code=str(args.get("code") or ""),
                        watch=bool(args.get("watch", False)),
                        interactive=bool(args.get("interactive", False)),
                        clean_after=bool(args.get("clean_after", not bool(self.adb.safe_mode))),
                        stall_guard=bool(args.get("stall_guard", True)),
                    )
                finally:
                    with self._codemode_hook_lock:
                        self._codemode_active_hooks -= 1
                        if self._codemode_active_hooks == 0:
                            self._restore_codemode_hooks_locked()
            finally:
                stack.pop()

            if (
                isinstance(res, dict)
                and isinstance(res.get("device_actions"), int)
                and not isinstance(res.get("device_actions"), bool)
            ):
                counter["count"] += max(0, int(res["device_actions"]))
            else:
                counter["count"] += observed["count"]

            if (
                isinstance(res, dict)
                and isinstance(res.get("cleaned_processes"), list)
                and "cleaned_count" not in res
            ):
                res = {**res, "cleaned_count": len(res["cleaned_processes"])}

            return json.dumps(res, separators=(",", ":"), ensure_ascii=False)

        if name == "mobile_run_workflow":
            from agentdroid.pipeline import CompoundPipeline, PipelineSpec

            args_copy = dict(args)
            if "clean_after" not in args_copy and "stop_after" not in args_copy:
                args_copy["clean_after"] = not bool(self.adb.safe_mode)
            spec = PipelineSpec.from_dict(args_copy)
            if self.adb.safe_mode:
                spec.safe_mode = True
                spec.shell_allowlist = list(self.adb.shell_allowlist)
            pipeline = CompoundPipeline(spec)
            report = pipeline.run()

            wf_actions = 0
            for item in report.get("ui_actions_executed") or []:
                act = item.get("action") or {}
                step_res = item.get("result") or {}
                if step_res.get("skipped"):
                    continue
                act_type = str(act.get("type") or act.get("cmd") or "").strip().lower()
                if act_type in _PASSIVE_ACTION_TYPES:
                    continue
                if act_type in _CONTAINER_ACTION_TYPES:
                    inner = act.get("step") or {}
                    inner_type = str(inner.get("type") or inner.get("cmd") or "").strip().lower()
                    if inner_type in _PASSIVE_ACTION_TYPES:
                        continue
                wf_actions += 1
            if isinstance(report.get("launched_app"), dict) and report["launched_app"]:
                wf_actions += 1
            wf_actions += len(report.get("opened_urls") or [])
            wf_actions += len(report.get("installed_apks") or [])
            wf_actions += len(report.get("pushed_files") or [])
            wf_actions += len(report.get("pulled_files") or [])
            wf_actions += len(report.get("pre_shell_outputs") or [])
            wf_actions += len(report.get("post_shell_outputs") or [])
            if args.get("set_clipboard") is not None:
                wf_actions += 1
            counter["count"] += wf_actions

            return json.dumps(_compact_workflow_report(report), separators=(",", ":"), ensure_ascii=False)

        if name == "mobile_get_device_state":
            vtype = args.get("view_type", "hierarchy")
            max_el = int(args.get("max_elements", 80))
            inc_ime = bool(args.get("include_ime", False))
            inc_sysui = bool(args.get("include_systemui", False))
            out: dict[str, Any] = {}

            if vtype in ("hierarchy", "both"):
                ui = self.engine.get_screen_data(
                    max_elements=max_el,
                    include_ime=inc_ime,
                    include_systemui=inc_sysui,
                )
                out["foreground"] = ui.get("foreground")
                out["display_size"] = ui.get("display_size")
                out["element_count"] = ui.get("element_count")
                out["elements_formatted"] = ui.get("formatted_text")

            if vtype in ("screenshot", "both"):
                artifacts_dir = Path("./artifacts")
                artifacts_dir.mkdir(parents=True, exist_ok=True)
                dest = artifacts_dir / f"screen_{int(time.time())}.png"
                self.adb.screenshot(str(dest))
                out["screenshot_path"] = str(dest.resolve())

            return json.dumps(out, indent=2, ensure_ascii=False)

        if name == "mobile_perform_action":
            act = args.get("action", "").lower()
            target = str(args.get("target") or "")
            text = str(args.get("text") or "")
            direction = args.get("direction", "down")
            action_dict: dict[str, Any] = {"type": act}
            if act in ("click", "fill"):
                action_dict["selector"] = target or text
                if text:
                    action_dict["text"] = text
            elif act == "tap":
                coords = args.get("coordinates")
                if coords is not None:
                    if isinstance(coords, (list, tuple)) and len(coords) >= 2:
                        action_dict["x"], action_dict["y"] = float(coords[0]), float(coords[1])
                    elif isinstance(coords, dict):
                        action_dict["x"], action_dict["y"] = float(coords.get("x", 0)), float(coords.get("y", 0))
                    elif isinstance(coords, str):
                        parts = [float(p.strip()) for p in coords.split(",") if p.strip()]
                        if len(parts) >= 2:
                            action_dict["x"], action_dict["y"] = parts[0], parts[1]
                elif "x" in args and "y" in args:
                    action_dict["x"], action_dict["y"] = float(args["x"]), float(args["y"])
                else:
                    parts = [float(p.strip()) for p in target.split(",") if p.strip()]
                    if len(parts) >= 2:
                        action_dict["x"], action_dict["y"] = parts[0], parts[1]
                    elif target:
                        action_dict["type"] = "click"
                        action_dict["selector"] = target
                if "x" not in action_dict and target:
                    action_dict["type"] = "click"
                    action_dict["selector"] = target
            elif act == "type":
                action_dict["text"] = text or target
                if target and target != action_dict["text"]:
                    action_dict["selector"] = target
            elif act == "key":
                action_dict["key"] = target or args.get("key") or text
            elif act in ("scroll", "scroll_to"):
                action_dict["direction"] = direction
                action_dict["text"] = target or text
            elif act == "swipe":
                coords = args.get("coordinates")
                pts: list[float] = []
                if isinstance(coords, (list, tuple)):
                    pts = [float(c) for c in coords]
                else:
                    pts = [float(p.strip()) for p in target.split(",") if p.strip()]
                if len(pts) >= 4:
                    action_dict["x1"], action_dict["y1"], action_dict["x2"], action_dict["y2"] = pts[:4]

            res = self.engine.execute_action(action_dict)
            if str(action_dict.get("type") or "").lower() not in _PASSIVE_ACTION_TYPES:
                counter["count"] += 1
            return json.dumps(res, indent=2, ensure_ascii=False)

        if name == "mobile_action_burst":
            actions = args.get("actions") or args.get("do") or []
            if isinstance(actions, str):
                actions = [actions]
            res_list = self.engine.execute_action_burst(actions)
            for item in res_list or []:
                if not isinstance(item, dict):
                    continue
                step_str = str(item.get("step") or "")
                step_res = item.get("result")
                if isinstance(step_res, dict) and step_res.get("skipped"):
                    continue
                if not _is_passive_step_str(step_str):
                    counter["count"] += 1
            return json.dumps(res_list, indent=2, ensure_ascii=False)

        if name == "mobile_auto_dismiss_dialogs":
            res = self.engine.auto_dismiss_dialogs()
            if isinstance(res, dict):
                counter["count"] += _coerce_nonneg_int(res.get("count", 0))
            return json.dumps(res, indent=2, ensure_ascii=False)

        if name == "mobile_launch_app":
            package = args.get("package") or args.get("package_name") or args.get("pkg")
            if not package:
                raise ValueError("Missing 'package' parameter in mobile_launch_app")
            res = self.adb.launch_app(str(package))
            counter["count"] += 1
            return json.dumps(res, indent=2, ensure_ascii=False)

        if name == "mobile_install_app":
            installed = self.adb.install_apk(
                args["source"],
                grant_permissions=True,
                expected_sha256=args.get("sha256"),
            )
            counter["count"] += 1
            return json.dumps(installed.to_dict(), indent=2, ensure_ascii=False)

        if name == "mobile_open_url":
            res = self.adb.open_url(args["url"])
            counter["count"] += 1
            return json.dumps(res, indent=2, ensure_ascii=False)

        if name == "mobile_read_notifications":
            notifs = self.adb.get_notifications()
            return json.dumps(notifs, indent=2, ensure_ascii=False)

        if name == "mobile_clipboard":
            clip_text = args.get("text")
            if clip_text:
                ok_clip = self.adb.set_clipboard(str(clip_text))
                counter["count"] += 1
                return json.dumps({"action": "set", "result": ok_clip}, indent=2)
            else:
                clip = self.adb.get_clipboard()
                return json.dumps({"clipboard": clip}, indent=2)

        if name == "mobile_diagnose":
            from agentdroid.app_cards import load_app_cards

            conn = self.adb.connect(timeout=5.0)
            is_root = self.adb.ensure_root() if conn else False
            silent_ok = self.adb.is_provisioned_silent() if conn else False
            ping = self.engine.helper.ping() if conn else None
            launcher_apps = self.adb.list_launcher_apps() if conn else []
            payload: dict[str, Any] = {
                "serial": self.adb.serial,
                "connected": conn,
                "root_adb": is_root,
                "silent_provisioned": silent_ok,
                "accessibility_helper": ping or {"reachable": False},
                "installed_apps": launcher_apps,
            }
            cards = load_app_cards()
            if cards:
                payload["app_cards"] = cards
            return json.dumps(payload, indent=2, ensure_ascii=False)

        if name == "mobile_clean_device":
            keep = set(args.get("keep_packages") or [])
            inc_bloat = bool(args.get("include_system_bloat", True))
            stopped = self.adb.trim_background_apps(
                keep_packages=keep,
                include_system_bloat=inc_bloat,
            )
            counter["count"] += 1
            return json.dumps(
                {"ok": True, "stopped_packages": stopped, "cleaned_count": len(stopped)},
                indent=2,
                ensure_ascii=False,
            )

        raise ValueError(f"Unknown tool '{name}'")

    def run_stdio(self) -> None:
        """Run MCP stdio JSON-RPC loop reading from stdin and writing to stdout."""
        try:
            # Ensure stdout is unbuffered utf-8
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue

                # Support Content-Length prefix if present
                if line.startswith("Content-Length:"):
                    # Read header and empty line
                    try:
                        length = int(line.split(":", 1)[1].strip())
                        sys.stdin.readline()  # consume empty line
                        raw_data = sys.stdin.read(length)
                        req = json.loads(raw_data)
                    except (ValueError, json.JSONDecodeError) as exc:
                        logger.debug("Skipping malformed Content-Length MCP frame: %s", exc)
                        continue
                else:
                    try:
                        req = json.loads(line)
                    except json.JSONDecodeError as exc:
                        logger.debug("Skipping malformed JSON-RPC line: %s", exc)
                        continue

                resp = self.handle_request(req)
                if resp is not None:
                    out_bytes = json.dumps(resp, ensure_ascii=False) + "\n"
                    sys.stdout.write(out_bytes)
                    sys.stdout.flush()
        finally:
            self.engine.helper.close()


def install_mcp_config(target_agent: str = "all") -> dict[str, list[str]]:
    """Configure Claude Code, Codex, Antigravity, and Cursor to use agentdroid MCP."""
    home = Path.home()
    installed = []

    # 1. Antigravity / Gemini CLI (`agy`) & Gemini Config
    if target_agent in ("all", "antigravity", "gemini", "agy"):
        import shutil
        import subprocess
        agy_bin = shutil.which("agy")
        if agy_bin:
            try:
                proc = subprocess.run(
                    [agy_bin, "mcp", "add", "agentdroid", "agentdroid", "mcp"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if proc.returncode == 0:
                    installed.append("agy mcp (Antigravity CLI)")
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("Failed registering agy mcp: %s", exc)

        gemini_cfg = home / ".gemini" / "config" / "mcp_config.json"
        try:
            gemini_cfg.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {}
            if gemini_cfg.is_file():
                try:
                    data = json.loads(gemini_cfg.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    data = {}
            servers = data.setdefault("mcpServers", {})
            servers["agentdroid"] = {
                "command": "agentdroid",
                "args": ["mcp"],
                "env": {"PYTHONUNBUFFERED": "1"},
            }
            gemini_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            installed.append(str(gemini_cfg))

            # Sync schema caches for Antigravity lazy-loaded tools (single Code Mode tool only)
            for mcp_cache_dir in [
                home / ".gemini" / "antigravity-cli" / "mcp" / "agentdroid",
                home / ".gemini" / "antigravity" / "mcp" / "agentdroid",
            ]:
                if mcp_cache_dir.is_dir():
                    for stale in mcp_cache_dir.glob("*.json"):
                        if stale.name != f"{CODEMODE_TOOL_DEFINITION['name']}.json":
                            stale.unlink(missing_ok=True)
                    tool_file = mcp_cache_dir / f"{CODEMODE_TOOL_DEFINITION['name']}.json"
                    t_data = {
                        "name": CODEMODE_TOOL_DEFINITION["name"],
                        "description": CODEMODE_TOOL_DEFINITION["description"],
                        "parameters": CODEMODE_TOOL_DEFINITION["inputSchema"],
                    }
                    tool_file.write_text(json.dumps(t_data, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            logger.debug("Failed writing %s: %s", gemini_cfg, exc)

    # 2. Codex CLI (~/.codex/config.toml)
    if target_agent in ("all", "codex"):
        codex_cfg = home / ".codex" / "config.toml"
        try:
            codex_cfg.parent.mkdir(parents=True, exist_ok=True)
            text = codex_cfg.read_text(encoding="utf-8") if codex_cfg.is_file() else ""
            if "[mcp_servers.agentdroid]" not in text:
                block = '\n[mcp_servers.agentdroid]\ncommand = "agentdroid"\nargs = ["mcp"]\n'
                codex_cfg.write_text(text + block, encoding="utf-8")
            installed.append(str(codex_cfg))
        except OSError as exc:
            logger.debug("Failed writing %s: %s", codex_cfg, exc)

    # 3. Claude Code (~/.claude.json)
    if target_agent in ("all", "claude"):
        claude_cfg = home / ".claude.json"
        try:
            data = {}
            if claude_cfg.is_file():
                try:
                    data = json.loads(claude_cfg.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    data = {}
            mcp_srv = data.setdefault("mcpServers", {})
            mcp_srv["agentdroid"] = {
                "command": "agentdroid",
                "args": ["mcp"],
            }
            claude_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            installed.append(str(claude_cfg))
        except OSError as exc:
            logger.debug("Failed writing %s: %s", claude_cfg, exc)

    # 4. Cursor (.cursor/mcp.json)
    if target_agent in ("all", "cursor"):
        cursor_cfg = home / ".cursor" / "mcp.json"
        try:
            cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if cursor_cfg.is_file():
                try:
                    data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    data = {}
            mcp_srv = data.setdefault("mcpServers", {})
            mcp_srv["agentdroid"] = {
                "command": "agentdroid",
                "args": ["mcp"],
            }
            cursor_cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            installed.append(str(cursor_cfg))
        except OSError as exc:
            logger.debug("Failed writing %s: %s", cursor_cfg, exc)

    return {"installed": installed}
