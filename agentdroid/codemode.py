"""Cloudflare-style Code Mode sandbox for AgentDroid.

Exposes a single minimal ``execute`` interface where the LLM writes compact
Python logic (loops, conditionals, regexes, error recovery) against a typed
``phone`` SDK instead of burning tokens on multi-turn tool calls or verbose
tool schemas. Intermediate UI dumps stay inside the sandbox; only the final
return value and explicit logs re-enter the LLM context.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import time
from typing import Any

from agentdroid import deviceops
from agentdroid.adb import AdbDevice
from agentdroid.app_cards import load_app_cards, record_app_card
from agentdroid.engine import AndroidEngine, parse_do_step
from agentdroid.watcher import LiveWatcher


class VerifiedActionError(RuntimeError):
    """An action ran but the screen did not prove it did what was asked."""

    def __init__(
        self,
        message: str,
        *,
        expected: Any = None,
        actual: Any = None,
        action: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected = expected
        self.actual = actual
        self.action = action


class StallError(RuntimeError):
    """The same action kept succeeding against an unchanged screen."""

    def __init__(
        self,
        message: str,
        *,
        action: str,
        signature: str,
        repeats: int,
        diff: str,
        history: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.action = action
        self.signature = signature
        self.repeats = repeats
        self.diff = diff
        self.history = history or []


# Actions that never change the screen, so the stall watchdog must ignore them.
_STALL_EXEMPT = frozenset({
    "sleep",
    "dump",
    "capture",
    "wait_text",
    "wait_any",
    "wait_gone",
    "wait_stable",
    "wait_for_human",
    "notifications",
    "app_cards",
    "apps",
    "clipboard",
    "clean",
    "device_info",
    "setting",
})


def _screen_diff(before: str, after: str, *, limit: int = 8) -> str:
    """Summarize what changed between two screen blobs for stall/failure reports."""
    old_lines = [ln.strip() for ln in before.splitlines() if ln.strip()]
    new_lines = [ln.strip() for ln in after.splitlines() if ln.strip()]
    removed = [ln for ln in old_lines if ln not in new_lines]
    added = [ln for ln in new_lines if ln not in old_lines]
    if not removed and not added:
        return "(screen unchanged)"
    parts = [f"- {ln}" for ln in removed[:limit]]
    parts += [f"+ {ln}" for ln in added[:limit]]
    dropped = max(0, len(removed) - limit) + max(0, len(added) - limit)
    if dropped:
        parts.append(f"... (+{dropped} more changed lines)")
    return "\n".join(parts)


def _normalize_field_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _is_masked(value: str) -> bool:
    return bool(value) and set(value) <= set("•*· \u2022")

CODEMODE_TOOL_DEFINITION: dict[str, Any] = {
    "name": "mobile_codemode",
    "description": (
        "CLOUDFLARE CODE MODE (1-shot Python sandbox — lowest token spend & full control flow). "
        "Write a Python snippet using `phone` (plus stdlib `re`, `json`, `math`, `time`) to drive "
        "Android locally with real if/else, loops, and regexes; intermediate UI dumps stay in "
        "sandbox memory and only your `return` value / `print()` logs are returned.\n\n"
        "SDK (`phone`):\n"
        "- phone.launch(pkg) / phone.open_url(url, pkg=None) / phone.install(src)\n"
        "- phone.dump(max_elements=80) -> {foreground, element_count, elements, formatted_text}\n"
        "- phone.click(sel, expect=None, timeout=8) / phone.fill(sel, text, verify=True) — verified actions:\n"
        "  results carry ui_changed; click(expect='Saved|Dashboard') waits for that text/id; fill reads the field\n"
        "  back and retries once. Failures raise VerifiedActionError with .expected and .actual (real screen text).\n"
        "- phone.tap(x, y) / phone.type(text) / phone.append(text)\n"
        "  Selectors: '#idx', '#res_id', 'id:res_id', 'btn:Text', 'edit:below:Label', 'right-of:Label', 'exact:OK'\n"
        "- Deterministic helpers (no visual guessing):\n"
        "  phone.device_info() -> model/sdk/locale/screen/foreground; phone.setting(key, value=None, namespace='system')\n"
        "  phone.intent(action=None, data=None, package=None, component=None, extras={}, flags=None)\n"
        "  phone.content_query(uri, projection=None, where=None) -> [{column: value}]\n"
        "  phone.dismiss_popups() -> {dismissed, count}\n"
        "- phone.wait_any(patterns, timeout=10) / phone.wait_text(text, timeout=10) / phone.wait_stable(timeout=5)\n"
        "- phone.wait_for_human(reason='', until_text=None, until_gone=None, timeout=90) -> unlocks live scrcpy for human input (CAPTCHA/2FA/login), auto-locks & resumes when done (never import modules; re/json/math/time are pre-injected)\n"
        "- phone.capture(regex, selector=None, all=False) -> str | list[str]\n"
        "- phone.scroll('down'|'up'|'left'|'right') / phone.swipe(x1, y1, x2, y2) / phone.scroll_to(text) / phone.key('BACK'|'HOME'|'ENTER') / phone.hide_keyboard()\n"
        "- phone.apps() / phone.app_cards() / phone.clipboard(text=None) / phone.notifications() / phone.clean()\n"
        "- phone.run(launch=..., open_url=..., do=[...], assert_text=...) -> dict\n"
        "Stall guard: repeating the same action against an unchanged screen raises StallError (with .diff); "
        "exclude an action deliberately with stall_guard=False."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "Python body executed inside `def main(phone, re, json, math, time):`. "
                    "Use `return {...}` to send the final result back."
                ),
            },
            "watch": {
                "type": "boolean",
                "default": False,
                "description": "Open/reuse live scrcpy watch window during execution (locked read-only while agent acts).",
            },
            "interactive": {
                "type": "boolean",
                "default": False,
                "description": "Unlock scrcpy for human mouse/touch input (e.g., when handing off control to the user).",
            },
            "clean_after": {
                "type": "boolean",
                "default": True,
                "description": "Force-stop opened apps and trim idle background processes after execution.",
            },
            "stall_guard": {
                "type": "boolean",
                "default": True,
                "description": "Raise StallError when the same action repeats against an unchanged screen.",
            },
        },
        "required": ["code"],
    },
}

_SAFE_BUILTINS: dict[str, Any] = {
    "None": None,
    "True": True,
    "False": False,
    "bool": bool,
    "int": int,
    "float": float,
    "str": str,
    "list": list,
    "dict": dict,
    "set": set,
    "tuple": tuple,
    "len": len,
    "range": range,
    "enumerate": enumerate,
    "zip": zip,
    "min": min,
    "max": max,
    "sum": sum,
    "abs": abs,
    "round": round,
    "sorted": sorted,
    "reversed": reversed,
    "iter": iter,
    "next": next,
    "map": map,
    "filter": filter,
    "slice": slice,
    "repr": repr,
    "any": any,
    "all": all,
    "isinstance": isinstance,
    "Exception": Exception,
    "ValueError": ValueError,
    "RuntimeError": RuntimeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "TypeError": TypeError,
    "StopIteration": StopIteration,
}


class PhoneSandboxAPI:
    """Typed, sandboxed Android control surface exposed as ``phone`` in Code Mode."""

    def __init__(
        self,
        adb: AdbDevice,
        engine: AndroidEngine,
        watcher: LiveWatcher | None = None,
        *,
        stall_guard: bool = True,
        stall_limit: int = 3,
    ) -> None:
        self._adb = adb
        self._engine = engine
        self._watcher = watcher
        self.opened_packages: set[str] = set()
        self.keep_interactive_on_exit: bool = False
        self.stall_guard = stall_guard
        self.stall_limit = max(2, int(stall_limit))
        self._screen_history: list[str] = []
        self._last_signature: str | None = None
        self._last_action: str | None = None
        self._stall_count: int = 0

    def _screen_text(self) -> str:
        try:
            ui = self._engine.get_screen_data(max_elements=80)
        except Exception:  # noqa: BLE001 - observation must never mask the real action
            return ""
        return str(ui.get("formatted_text") or "")

    def _current_screen(self) -> str:
        if self._screen_history:
            return self._screen_history[-1]
        return self._screen_text()

    def _action_key(self, step: dict[str, Any]) -> str:
        kind = str(step.get("type") or "")
        target = step.get("selector") or step.get("text") or ""
        if kind in ("tap", "swipe", "scroll"):
            target = f"{step.get('x')},{step.get('y')},{step.get('direction') or ''}"
        return f"{kind}:{target}"

    def _observe(self, step: dict[str, Any]) -> None:
        """Watchdog: same action + same screen signature repeated means we are stuck."""
        kind = str(step.get("type") or "")
        if not self.stall_guard or kind in _STALL_EXEMPT:
            return
        key = self._action_key(step)
        text = self._screen_text()
        signature = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]
        before = self._screen_history[-1] if self._screen_history else None
        self._screen_history.append(text)
        del self._screen_history[: max(0, len(self._screen_history) - 4)]

        if signature == self._last_signature and key == self._last_action:
            self._stall_count += 1
        else:
            self._stall_count = 1
        self._last_signature, self._last_action = signature, key

        if self._stall_count >= self.stall_limit:
            raise StallError(
                f"Stalled: {key} ran {self._stall_count}x with an unchanged screen "
                f"(signature {signature}). Read the diff, change the target or dump the screen again.",
                action=key,
                signature=signature,
                repeats=self._stall_count,
                diff=_screen_diff(before or "", text),
                history=[sig for sig in self._screen_history[-2:]],
            )

    def _exec(self, step: dict[str, Any]) -> dict[str, Any]:
        res = self._engine.execute_action(step)
        if not res.get("success", True):
            raise RuntimeError(res.get("error") or f"Action failed: {step}")
        self._observe(step)
        return res

    def _verified(self, step: dict[str, Any], before: str) -> dict[str, Any]:
        res = self._exec(step)
        after = self._current_screen()
        res["ui_changed"] = _normalize_field_text(before) != _normalize_field_text(after)
        return res

    def launch(self, package_or_component: str) -> dict[str, Any]:
        pkg = package_or_component.split("/", 1)[0].strip()
        if pkg:
            self.opened_packages.add(pkg)
        return self._adb.launch_app(package_or_component)

    def open_url(self, uri: str, pkg: str | None = None) -> dict[str, Any]:
        if pkg:
            self.opened_packages.add(pkg)
        return self._adb.open_url(uri, package=pkg)

    def install(self, source: str) -> dict[str, Any]:
        info = self._adb.install_apk(source)
        if info.package:
            self.opened_packages.add(info.package)
        return info.to_dict()

    def dump(
        self,
        max_elements: int = 80,
        include_systemui: bool = False,
        include_ime: bool = False,
    ) -> dict[str, Any]:
        ui = self._engine.get_screen_data(
            max_elements=max_elements,
            include_ime=include_ime,
            include_systemui=include_systemui,
        )
        record_app_card(ui)
        return ui

    def click(self, selector: str) -> dict[str, Any]:
        return self._exec({"type": "click", "selector": selector})

    def fill(self, selector: str, text: str) -> dict[str, Any]:
        return self._exec({"type": "fill", "selector": selector, "text": text})

    def type(self, text: str) -> dict[str, Any]:
        return self._exec({"type": "type", "text": text})

    def append(self, text: str) -> dict[str, Any]:
        return self._exec({"type": "append", "text": text})

    def wait_text(self, text: str, timeout: float = 10.0) -> dict[str, Any]:
        return self._exec({"type": "wait_text", "text": text, "timeout": float(timeout)})

    def wait_any(self, patterns: list[str] | str, timeout: float = 10.0) -> dict[str, Any]:
        pats = [p.strip() for p in patterns.split("|") if p.strip()] if isinstance(patterns, str) else list(patterns)
        return self._exec({"type": "wait_any", "patterns": pats, "timeout": float(timeout)})

    def wait_gone(self, text: str, timeout: float = 10.0) -> dict[str, Any]:
        return self._exec({"type": "wait_gone", "text": text, "timeout": float(timeout)})

    def wait_stable(self, timeout: float = 5.0) -> dict[str, Any]:
        return self._exec({"type": "wait_stable", "timeout": float(timeout)})

    def wait_for_human(
        self,
        reason: str = "",
        until_text: str | None = None,
        until_gone: str | None = None,
        timeout: float = 90.0,
    ) -> dict[str, Any]:
        """Unlock scrcpy for human input (CAPTCHA/2FA/login), wait until condition clears, then re-lock."""
        import shutil
        import subprocess

        if self._watcher is not None:
            self._watcher.set_interactive(True)

        if reason and shutil.which("notify-send"):
            try:
                subprocess.Popen(
                    ["notify-send", "AgentDroid · Your Turn", reason],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass

        initial_ui = self.dump()
        initial_text = str(initial_ui.get("formatted_text") or "")
        pos_needles = [p.strip().lower() for p in (until_text or "").split("|") if p.strip()]
        neg_needles = [p.strip().lower() for p in (until_gone or "").split("|") if p.strip()]

        # Cap below 120s so MCP clients with a 3-minute tool deadline never abort mid-wait
        capped_timeout = min(max(1.0, float(timeout)), 120.0)
        started = time.monotonic()
        deadline = started + capped_timeout
        completed = False
        try:
            while time.monotonic() < deadline:
                time.sleep(0.5)
                ui = self.dump()
                blob = str(ui.get("formatted_text") or "").lower()
                if pos_needles and any(n in blob for n in pos_needles):
                    completed = True
                    return {"completed": True, "elapsed_sec": round(time.monotonic() - started, 2), "ui": ui}
                if neg_needles and blob and not any(n in blob for n in neg_needles):
                    completed = True
                    return {"completed": True, "elapsed_sec": round(time.monotonic() - started, 2), "ui": ui}
                if not pos_needles and not neg_needles and str(ui.get("formatted_text") or "") != initial_text:
                    completed = True
                    return {"completed": True, "elapsed_sec": round(time.monotonic() - started, 2), "ui": ui}
            self.keep_interactive_on_exit = True
            return {
                "completed": False,
                "waiting_for_human": True,
                "elapsed_sec": round(time.monotonic() - started, 2),
                "message": f"Interactive scrcpy window kept open for user ({reason or 'manual action'}). Ask user to reply when finished.",
            }
        finally:
            if completed and self._watcher is not None:
                self._watcher.set_interactive(False)

    def if_visible(self, needle: str, step_str: str) -> dict[str, Any]:
        return self._engine.execute_action({
            "type": "if_visible",
            "needle": needle,
            "step": parse_do_step(step_str),
        })

    def capture(self, pattern: str, selector: str | None = None, all: bool = False) -> str | list[str]:
        res = self._exec({
            "type": "capture",
            "var": "_cm_tmp",
            "pattern": pattern,
            "selector": selector,
            "all": all,
        })
        val = str(res.get("value") or "")
        return val.splitlines() if all else val

    def scroll(self, direction: str = "down") -> dict[str, Any]:
        return self._exec({"type": "scroll", "direction": direction})

    def tap(self, x: float, y: float) -> dict[str, Any]:
        return self._exec({"type": "tap", "x": float(x), "y": float(y)})

    def tap_pct(self, x: float, y: float) -> dict[str, Any]:
        return self._exec({"type": "tap_pct", "x": float(x), "y": float(y)})

    def swipe(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 300,
    ) -> dict[str, Any]:
        return self._exec({
            "type": "swipe",
            "x1": float(x1),
            "y1": float(y1),
            "x2": float(x2),
            "y2": float(y2),
            "duration_ms": int(duration_ms),
        })

    def scroll_to(self, text: str) -> dict[str, Any]:
        return self._exec({"type": "scroll_to", "text": text})

    def key(self, key_name: str) -> dict[str, Any]:
        return self._exec({"type": "key", "key": key_name})

    def hide_keyboard(self) -> dict[str, Any]:
        return self._exec({"type": "hide_keyboard"})

    def sleep(self, seconds: float) -> None:
        time.sleep(float(seconds))

    def apps(self) -> list[dict[str, str]]:
        return self._adb.list_launcher_apps()

    def app_cards(self) -> dict[str, dict[str, Any]]:
        return load_app_cards()

    def clipboard(self, text: str | None = None) -> str | bool:
        if text is not None:
            return self._adb.set_clipboard(text)
        return self._adb.get_clipboard()

    def notifications(self) -> list[dict[str, Any]]:
        return self._adb.get_notifications()

    def clean(self, keep: list[str] | None = None) -> list[str]:
        return self._adb.trim_background_apps(keep_packages=set(keep or []))

    def run(self, **kwargs: Any) -> dict[str, Any]:
        from agentdroid.pipeline import CompoundPipeline, PipelineSpec

        spec_dict = dict(kwargs)
        spec_dict.setdefault("serial", self._adb.serial)
        spec_dict.setdefault("auto_provision", False)
        spec_dict.setdefault("check_crashes", False)
        spec = PipelineSpec.from_dict(spec_dict)
        if spec.launch_target and spec.launch_target != "auto":
            self.opened_packages.add(spec.launch_target.split("/", 1)[0].strip())
        if spec.locked_app_package:
            self.opened_packages.add(spec.locked_app_package.split("/", 1)[0].strip())
        if self._adb.safe_mode:
            spec.safe_mode = True
            spec.shell_allowlist = list(self._adb.shell_allowlist)
        return CompoundPipeline(spec).run()


def _compact_codemode_result(val: Any, _depth: int = 0) -> Any:
    """Prevent raw element arrays or huge dumps from bloating MCP context."""
    if _depth > 4:
        return val
    if isinstance(val, dict):
        compacted: dict[str, Any] = {}
        for k, v in val.items():
            if (k == "elements" or k.endswith("_elements")) and isinstance(v, list) and len(v) > 8:
                compacted[k] = f"[{len(v)} raw elements omitted — analyze elements inside Python instead of returning them]"
            else:
                compacted[k] = _compact_codemode_result(v, _depth + 1)
        return compacted
    if isinstance(val, list) and len(val) > 25:
        if all(isinstance(item, dict) and "center" in item and "class" in item for item in val[:3]):
            return f"[{len(val)} raw elements omitted — analyze elements inside Python instead of returning them]"
        return [_compact_codemode_result(item, _depth + 1) for item in val[:25]] + [f"... (+{len(val) - 25} more)"]
    if isinstance(val, str) and len(val) > 4000:
        return val[:4000] + f"\n... [truncated {len(val) - 4000} chars]"
    return val


def execute_codemode(
    adb: AdbDevice,
    engine: AndroidEngine,
    code: str,
    *,
    watch: bool = False,
    interactive: bool = False,
    clean_after: bool = True,
) -> dict[str, Any]:
    """Execute agent-supplied Python inside a restricted sandbox against ``phone``."""
    started = time.monotonic()
    log_buf = io.StringIO()
    watcher = LiveWatcher(adb.serial, watch=watch or interactive, interactive_control=interactive)
    phone = PhoneSandboxAPI(adb, engine, watcher=watcher)

    def _sandbox_print(*args: Any, **kwargs: Any) -> None:
        kwargs["file"] = log_buf
        print(*args, **kwargs)

    _preinjected_modules = {"re": re, "json": json, "math": math, "time": time}

    def _safe_import(name: str, *_args: Any, **_kwargs: Any) -> Any:
        if name in _preinjected_modules:
            return _preinjected_modules[name]
        raise ImportError(f"Import of '{name}' is blocked in Code Mode sandbox")

    builtins_env = dict(_SAFE_BUILTINS)
    builtins_env["print"] = _sandbox_print
    builtins_env["__import__"] = _safe_import

    indented = "\n".join(f"    {line}" for line in (code or "pass").splitlines()) or "    pass"
    wrapped = f"def _codemode_main(phone, re, json, math, time):\n{indented}\n"

    ns: dict[str, Any] = {"__builtins__": builtins_env}
    out: dict[str, Any] = {"ok": True, "mode": "codemode", "device": adb.serial}

    try:
        adb.connect(timeout=10.0)
        adb.provision_silent(force=False, quiet=True)
        if watch or interactive:
            watcher.start(force_restart=interactive)
        compiled = compile(wrapped, "<codemode>", "exec")
        exec(compiled, ns, ns)  # noqa: S102 - intentionally runs inside restricted _SAFE_BUILTINS sandbox
        result = ns["_codemode_main"](phone, re, json, math, time)
        if result is not None:
            out["result"] = _compact_codemode_result(result)
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"
        try:
            ui = engine.get_screen_data(max_elements=60)
            if ui.get("formatted_text"):
                out["ui_formatted"] = ui["formatted_text"]
        except Exception:
            pass
    finally:
        if clean_after:
            for pkg in sorted(phone.opened_packages):
                try:
                    adb.stop_app(pkg)
                except Exception:
                    pass
            try:
                trimmed = adb.trim_background_apps()
                if trimmed:
                    out["cleaned_processes"] = trimmed
            except Exception:
                pass
        watcher.stop(force=not (interactive or phone.keep_interactive_on_exit))
        engine.helper.close()
        logs = log_buf.getvalue().strip()
        if logs:
            out["logs"] = logs
        out["duration_sec"] = round(time.monotonic() - started, 2)

    return out
