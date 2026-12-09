"""Deterministic Android operations that replace guessing from screen dumps.

Everything here is a fixed, quoted shell template: the LLM supplies values, never
shell syntax. Each function returns plain JSON-ready data so Code Mode snippets
can branch on it instead of re-reading the UI.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from typing import Any

_SETTINGS_NAMESPACES = frozenset({"system", "secure", "global", "user", "all"})
_ROW_RE = re.compile(r"^Row:\s*\d+\s*(.*)$")
_FIELD_RE = re.compile(r"([A-Za-z0-9_]+)=(.*?)(?=,\s+[A-Za-z0-9_]+=|$)")


def _namespace(namespace: str) -> str:
    ns = str(namespace or "system").strip().lower()
    if ns not in _SETTINGS_NAMESPACES:
        raise ValueError(
            f"Unknown settings namespace {namespace!r}; expected one of {sorted(_SETTINGS_NAMESPACES)}"
        )
    return ns


def _prop(adb: Any, key: str) -> str | None:
    try:
        out = adb.shell(f"getprop {shlex.quote(key)}").strip()
    except Exception:  # noqa: BLE001 - a missing property must not break device_info
        return None
    return out or None


def device_info(adb: Any) -> dict[str, Any]:
    """Static/identity facts for this device: model, SDK, locale, screen, foreground."""
    profile: Any = None
    if hasattr(adb, "probe_profile"):
        try:
            profile = adb.probe_profile()
        except Exception:  # noqa: BLE001 - fall back to live probes below
            profile = None

    screen_size: list[int] = [0, 0]
    density: int | None = None
    try:
        out = adb.shell("wm size").strip()
        for line in out.splitlines():
            if "Physical size:" in line or "Override size:" in line:
                spec = line.split(":", 1)[1].strip()
                w, _, h = spec.partition("x")
                if w.strip().isdigit() and h.strip().isdigit():
                    screen_size = [int(w), int(h)]
                    break
        if screen_size == [0, 0]:
            w, h = adb.get_display_size()
            screen_size = [int(w), int(h)]
    except Exception:  # noqa: BLE001
        pass
    try:
        m = re.search(r"(\d+)", adb.shell("wm density"))
        density = int(m.group(1)) if m else None
    except Exception:  # noqa: BLE001
        density = None

    info: dict[str, Any] = {
        "serial": str(getattr(adb, "serial", "") or ""),
        "model": _prop(adb, "ro.product.model"),
        "manufacturer": _prop(adb, "ro.product.manufacturer"),
        "android_release": _prop(adb, "ro.build.version.release"),
        "sdk_level": int(_prop(adb, "ro.build.version.sdk") or 0),
        "locale": _prop(adb, "persist.sys.locale") or _prop(adb, "ro.product.locale"),
        "screen_size": screen_size,
        "density_dpi": density,
    }
    if profile is not None:
        info["fingerprint"] = getattr(profile, "fingerprint", None)
        info["is_root"] = bool(getattr(profile, "is_root", False))
        info["is_redroid"] = bool(getattr(profile, "is_redroid", False))
        info["ime_package"] = getattr(profile, "ime_package", None)
        info["sdk_level"] = info["sdk_level"] or int(getattr(profile, "sdk_level", 0) or 0)
    try:
        info["foreground"] = adb.foreground_app()
    except Exception:  # noqa: BLE001
        info["foreground"] = None
    return info


def get_setting(adb: Any, key: str, namespace: str = "system") -> str | None:
    """Read an Android settings value; returns None when the key is unset."""
    ns = _namespace(namespace)
    out = adb.shell(f"settings get {ns} {shlex.quote(str(key))}").strip()
    return None if out in ("", "null", "None") else out


def set_setting(adb: Any, key: str, value: str | int | bool | None, namespace: str = "system") -> dict[str, Any]:
    """Write (or delete, when value is None) an Android setting."""
    ns = _namespace(namespace)
    if value is None:
        out = adb.shell(f"settings delete {ns} {shlex.quote(str(key))}").strip()
        return {"success": "Error" not in out, "namespace": ns, "key": str(key), "value": None, "output": out}
    if isinstance(value, bool):
        raw = "1" if value else "0"
    else:
        raw = str(value)
    out = adb.shell(f"settings put {ns} {shlex.quote(str(key))} {shlex.quote(raw)}").strip()
    return {"success": "Error" not in out, "namespace": ns, "key": str(key), "value": raw, "output": out}


def start_intent(
    adb: Any,
    action: str | None = None,
    *,
    data: str | None = None,
    package: str | None = None,
    component: str | None = None,
    extras: dict[str, Any] | None = None,
    flags: int | None = None,
    wait: bool = False,
    extra_args: Iterable[str] = (),
) -> dict[str, Any]:
    """Launch an activity/intent generically (deep links, system panels, settings pages)."""
    argv: list[str] = ["am", "start"]
    if wait:
        argv.append("-W")
    if action:
        argv += ["-a", str(action)]
    if data:
        argv += ["-d", str(data)]
    if component:
        argv += ["-n", str(component)]
    elif package:
        argv += ["-p", str(package)]
    if flags is not None:
        argv += ["-f", str(int(flags))]
    for key, value in (extras or {}).items():
        if isinstance(value, bool):
            argv += ["--ez", str(key), "true" if value else "false"]
        elif isinstance(value, int):
            argv += ["--ei", str(key), str(value)]
        else:
            argv += ["--es", str(key), str(value)]
    argv += [str(a) for a in extra_args]
    if len(argv) <= 2 + (1 if wait else 0):
        raise ValueError("start_intent needs at least one of action, data, package or component")

    out = adb.shell(" ".join(shlex.quote(token) for token in argv), timeout=30.0)
    low = out.lower()
    failed = "error:" in low or "exception" in low or "unable to" in low
    result: dict[str, Any] = {
        "success": not failed,
        "output": out,
        "action": action,
        "data": data,
        "package": package,
        "component": component,
    }
    m = re.search(r"(?:Component|Activity):\s*(\S+)", out)
    if m:
        result["resolved_component"] = m.group(1)
    return result


def content_query(
    adb: Any,
    uri: str,
    *,
    projection: Iterable[str] | None = None,
    where: str | None = None,
    sort: str | None = None,
) -> list[dict[str, str]]:
    """Query a content provider (SMS, contacts, calendar, media) and get parsed rows."""
    if not str(uri).startswith("content://"):
        raise ValueError(f"content_query expects a content:// uri, got {uri!r}")
    argv: list[str] = ["content", "query", "--uri", str(uri)]
    cols = [str(c) for c in (projection or []) if str(c)]
    if cols:
        argv += ["--projection", ":".join(cols)]
    if where:
        argv += ["--where", str(where)]
    if sort:
        argv += ["--sort", str(sort)]

    out = adb.shell(" ".join(shlex.quote(token) for token in argv), timeout=30.0)
    rows: list[dict[str, str]] = []
    for line in out.splitlines():
        m = _ROW_RE.match(line.strip())
        if not m:
            continue
        rows.append({k: v for k, v in _FIELD_RE.findall(m.group(1))})
    return rows
