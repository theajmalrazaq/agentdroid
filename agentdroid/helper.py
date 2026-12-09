"""Direct client for the on-device Artemis Accessibility Helper (127.0.0.1:18888) with UIAutomator fallback.

Provides sub-second UI hierarchy dumps, semantic element targeting (by text, content-desc,
resource-id, or element index), scrolling, and gesture injection so the host AI agent
(Claude Code, Antigravity, Codex, Cursor, etc.) can drive Android directly with zero API keys.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from agentdroid.adb import (
    AdbDevice,
    DeviceProfile,
    get_cached_session_profile,
    sanitize_serial,
)

logger = logging.getLogger(__name__)

HELPER_PACKAGE = "com.artemis.helper"
HELPER_SERVICE = f"{HELPER_PACKAGE}/.ArtemisAccessibilityService"
HELPER_RECEIVER = f"{HELPER_PACKAGE}/.TokenReceiver"
HELPER_ACTION = f"{HELPER_PACKAGE}.SET_TOKEN"
DEVICE_PORT = 18888

INPUT_DAEMON_PORT = 18889
INPUT_DAEMON_DEX_HOST = (
    Path(__file__).resolve().parent.parent
    / "packages"
    / "agentdroid-input-daemon"
    / "agentdroid-input.dex"
)
INPUT_DAEMON_DEX_DEVICE = "/data/local/tmp/agentdroid-input.dex"
INPUT_DAEMON_DEX_VENDOR = "/vendor/etc/artemis/agentdroid-input.dex"
INPUT_DAEMON_TOKEN_DEVICE = "/data/local/tmp/.agentdroid_input_token"
FAST_DUMP_PORT = 18890
FAST_DUMP_DEX_HOST = (
    Path(__file__).resolve().parent.parent
    / "packages"
    / "agentdroid-fast-dump"
    / "agentdroid-fast-dump.dex"
)
FAST_DUMP_DEX_DEVICE = "/data/local/tmp/agentdroid-fast-dump.dex"

_OVERLAY_PACKAGES = {
    "com.android.systemui",
    "com.android.inputmethod.latin",
    "com.google.android.inputmethod.latin",
    "com.android.inputmethod",
}

_KEYCODE_MAP = {
    "BACK": "KEYCODE_BACK",
    "HOME": "KEYCODE_HOME",
    "RECENTS": "KEYCODE_APP_SWITCH",
    "ENTER": "KEYCODE_ENTER",
    "SEARCH": "KEYCODE_SEARCH",
    "DELETE": "KEYCODE_DEL",
    "TAB": "KEYCODE_TAB",
    "FORWARD_DEL": "KEYCODE_FORWARD_DEL",
    "ESCAPE": "KEYCODE_ESCAPE",
    "MENU": "KEYCODE_MENU",
    "POWER": "KEYCODE_POWER",
    "WAKEUP": "KEYCODE_WAKEUP",
    "SLEEP": "KEYCODE_SLEEP",
    "VOLUME_UP": "KEYCODE_VOLUME_UP",
    "VOLUME_DOWN": "KEYCODE_VOLUME_DOWN",
    "VOLUME_MUTE": "KEYCODE_VOLUME_MUTE",
    "MUTE": "KEYCODE_VOLUME_MUTE",
    "CAMERA": "KEYCODE_CAMERA",
    "CALL": "KEYCODE_CALL",
    "ENDCALL": "KEYCODE_ENDCALL",
    "MOVE_HOME": "KEYCODE_MOVE_HOME",
    "MOVE_END": "KEYCODE_MOVE_END",
    "MOVE_LEFT": "KEYCODE_DPAD_LEFT",
    "MOVE_RIGHT": "KEYCODE_DPAD_RIGHT",
    "MOVE_UP": "KEYCODE_DPAD_UP",
    "MOVE_DOWN": "KEYCODE_DPAD_DOWN",
    "UP": "KEYCODE_DPAD_UP",
    "DOWN": "KEYCODE_DPAD_DOWN",
    "LEFT": "KEYCODE_DPAD_LEFT",
    "RIGHT": "KEYCODE_DPAD_RIGHT",
    "CENTER": "KEYCODE_DPAD_CENTER",
    "SELECT": "KEYCODE_DPAD_CENTER",
    "SPACE": "KEYCODE_SPACE",
    "NOTIFICATION": "KEYCODE_NOTIFICATION",
}


def resolve_keycode(name: str) -> str:
    """Map a key alias (HOME, BACK, VOLUME_UP…) to its Android keycode, rejecting unknowns."""
    act = re.sub(r"\s+", "", str(name or "")).upper()
    if not act:
        raise ValueError("key name is empty")
    if act in _KEYCODE_MAP:
        return _KEYCODE_MAP[act]
    if act.startswith("KEYCODE_") and len(act) > len("KEYCODE_"):
        return act
    raise ValueError(
        f"Unknown key '{name}'. Supported aliases: {', '.join(sorted(_KEYCODE_MAP))}; "
        "or pass a canonical Android name such as KEYCODE_CAMERA."
    )


def _resolve_shared_token_path(serial: str | None = None) -> Path:
    """Resolve the shared Artemis/AgentDroid helper token path (per-serial when provided)."""
    fname = f"{sanitize_serial(serial)}.token" if (serial and serial.strip()) else "session.token"
    candidates = [
        Path(tempfile.gettempdir()) / "agentdroid" / "helper-token" / fname,
        Path.home() / ".cache" / "agentdroid" / "helper-token" / fname,
        Path(tempfile.gettempdir()) / "artemis" / "helper-token" / fname,
        Path.home() / ".cache" / "artemis" / "helper-token" / fname,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def get_or_create_helper_token(serial: str | None = None) -> str:
    """Read or generate the 48-hex-char helper session token (isolated per serial)."""
    env_tok = os.environ.get("AGENTDROID_HELPER_TOKEN")
    if env_tok and re.fullmatch(r"[0-9a-f]{32,128}", env_tok.strip()):
        return env_tok.strip()
    path = _resolve_shared_token_path(serial=serial)
    try:
        if path.is_file():
            text = path.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[0-9a-f]{32,128}", text):
                return text
    except OSError:
        pass
    token = secrets.token_hex(24)
    fname = path.name
    for target in (path, Path.home() / ".cache" / "agentdroid" / "helper-token" / fname):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token)
            break
        except OSError:
            continue
    return token


_FORWARD_LOCK = threading.RLock()
_FORWARD_REGISTRY: dict[tuple[str, int], int] = {}
_INPUT_DAEMON_TEXT_CHUNK = 64
_ADB_INPUT_TEXT_CHUNK = 48


def invalidate_forward_cache(serial: str, remote_port: int | None = None) -> None:
    """Invalidate tracked host forward port(s) for `serial`."""
    with _FORWARD_LOCK:
        if remote_port is None:
            for k in [key for key in _FORWARD_REGISTRY if key[0] == serial]:
                _FORWARD_REGISTRY.pop(k, None)
        else:
            _FORWARD_REGISTRY.pop((serial, remote_port), None)


def _parse_swipe_args(params: dict[str, Any]) -> tuple[float, float, float, float, int]:
    """Normalize swipe coordinate and duration parameter aliases."""
    def _pick(*keys: str, default: float = 0.0) -> float:
        for k in keys:
            if params.get(k) is not None:
                return float(params[k])
        return default

    return (
        _pick("x1", "start_x", "startX"),
        _pick("y1", "start_y", "startY"),
        _pick("x2", "end_x", "endX"),
        _pick("y2", "end_y", "endY"),
        max(1, int(_pick("duration", "duration_ms", default=300))),
    )


def _is_ime_node(package_name: str, short_class: str) -> bool:
    if short_class == "Key":
        return True
    low = package_name.lower()
    return "inputmethod" in low or "latinime" in low or "gboard" in low


def _select_spatial_element(
    elements: list[dict[str, Any]],
    direction: str,
    anchor_sel: str,
    *,
    kind: str = "any",
) -> dict[str, Any] | None:
    """Resolve an element spatially relative to ``anchor_sel`` (below/above/left-of/right-of/near)."""
    anchor = select_ui_element(elements, anchor_sel)
    if not anchor:
        return None
    acenter = anchor.get("center")
    if not isinstance(acenter, (list, tuple)) or len(acenter) != 2:
        return None
    ax, ay = int(acenter[0]), int(acenter[1])
    anchor_id = anchor.get("id")

    best_key: tuple[int, int, int] | None = None
    best_el: dict[str, Any] | None = None
    for pos, el in enumerate(elements):
        if anchor_id is not None and el.get("id") == anchor_id:
            continue
        if el.get("systemui"):
            continue
        cls_name = str(el.get("class") or "")
        clickable = bool(el.get("clickable"))
        editable = bool(el.get("editable"))
        if kind == "btn" and not clickable and "Button" not in cls_name:
            continue
        if kind == "edit" and not editable:
            continue

        center = el.get("center")
        if not isinstance(center, (list, tuple)) or len(center) != 2:
            continue
        cx, cy = int(center[0]), int(center[1])
        dx, dy = cx - ax, cy - ay

        if direction == "below" and cy <= ay:
            continue
        if direction == "above" and cy >= ay:
            continue
        if direction == "right-of" and cx <= ax:
            continue
        if direction == "left-of" and cx >= ax:
            continue

        interactive = 0 if (clickable or editable) else 1
        if direction in ("below", "above"):
            dist = abs(dy) + (abs(dx) * 2)
        elif direction in ("left-of", "right-of"):
            dist = abs(dx) + (abs(dy) * 2)
        else:
            dist = abs(dx) + abs(dy)

        cand_key = (interactive, dist, pos)
        if best_key is None or cand_key < best_key:
            best_key = cand_key
            best_el = el
    return best_el


def select_ui_element(elements: list[dict[str, Any]], selector: str) -> dict[str, Any] | None:
    """Universal interactivity-scored element selector (#idx, #id, btn:, edit:, below:, above:, left-of:, right-of:, near:, exact:, id:, substring)."""
    sel = selector.strip()
    if not sel or not elements:
        return None

    try:
        from agentdroid import rust_bridge

        handled, el = rust_bridge.select_element(elements, sel)
        if handled:
            return el
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug("Rust select_element fallback: %s", exc)

    if sel.startswith("#") and sel[1:].isdigit():
        target_id = int(sel[1:])
        for el in elements:
            if el.get("id") == target_id:
                return el
        return None

    mode = "any"
    needle_raw = sel
    for prefix, m in (("btn:", "btn"), ("edit:", "edit"), ("exact:", "exact"), ("id:", "id"), ("text:", "text")):
        if sel.startswith(prefix):
            mode = m
            needle_raw = sel[len(prefix) :].strip()
            break

    for spatial_dir in ("below:", "above:", "left-of:", "right-of:", "near:"):
        if needle_raw.startswith(spatial_dir):
            anchor_sel = needle_raw[len(spatial_dir) :].strip()
            if anchor_sel:
                return _select_spatial_element(
                    elements,
                    spatial_dir[:-1],
                    anchor_sel,
                    kind=mode if mode in ("btn", "edit") else "any",
                )

    if mode == "any" and sel.startswith("#") and not sel[1:].isdigit():
        mode = "id"
        needle_raw = sel[1:].strip()

    needle = needle_raw.lower()
    if not needle:
        return None

    if mode in ("btn", "edit") and needle_raw.startswith("#") and needle_raw[1:].isdigit():
        nth = int(needle_raw[1:])
        if nth >= 1:
            cnt = 0
            for el in elements:
                cls_name = str(el.get("class") or "")
                is_kind = (
                    (mode == "btn" and (bool(el.get("clickable")) or "Button" in cls_name))
                    or (mode == "edit" and bool(el.get("editable")))
                )
                if is_kind:
                    cnt += 1
                    if cnt == nth:
                        return el
            return None

    best: tuple[int, int, dict[str, Any]] | None = None
    for pos, el in enumerate(elements):
        cls_name = str(el.get("class") or "")
        clickable = bool(el.get("clickable"))
        editable = bool(el.get("editable"))
        if mode == "btn" and not clickable and "Button" not in cls_name:
            continue
        if mode == "edit" and not editable:
            continue

        interactive_bonus = 20 if (clickable or editable) else 0
        non_webview_bonus = 0 if cls_name == "WebView" else 5
        sysui_penalty = -60 if el.get("systemui") else 0

        if mode == "id":
            res_id = str(el.get("resource_id") or "")
            short_id = res_id.split("/")[-1] if "/" in res_id else res_id
            fields = [(res_id, 5), (short_id, 5), (str(el.get("label") or ""), 3)]
        elif mode == "text":
            fields = [
                (str(el.get("label") or ""), 4),
                (str(el.get("full_text") or ""), 4),
            ]
        else:
            fields = [
                (str(el.get("label") or ""), 4),
                (str(el.get("full_text") or ""), 4),
                (str(el.get("desc") or ""), 3),
                (str(el.get("resource_id") or ""), 5),
            ]

        field_score = 0
        for raw_val, weight in fields:
            v = raw_val.strip().lower()
            if not v:
                continue
            if v == needle:
                field_score = max(field_score, 100 + weight)
            elif mode != "exact" and needle in v:
                field_score = max(field_score, 40 + weight)

        if field_score == 0:
            continue

        total_score = field_score + interactive_bonus + non_webview_bonus + sysui_penalty
        if best is None or total_score > best[0]:
            best = (total_score, pos, el)

    if best is not None:
        return best[2]
    if sel.isdigit():
        target_id = int(sel)
        for el in elements:
            if el.get("id") == target_id:
                return el
    return None


class AccessibilityHelperClient:
    """Sub-second UI hierarchy, semantic locator, and gesture client backed by ArtemisAccessibilityHelper.apk and InputDaemon."""

    def __init__(self, adb: AdbDevice) -> None:
        self.adb = adb
        self.serial: str = str(getattr(adb, "serial", "") or "127.0.0.1:5555")
        self._local_port: int | None = None
        self._http_conn: http.client.HTTPConnection | None = None
        self._http_port: int | None = None
        self._http_lock = threading.Lock()
        self._input_local_port: int | None = None
        self._input_sock: socket.socket | None = None
        self._input_rfile: Any = None
        self._input_lock = threading.Lock()
        self._fast_local_port: int | None = None
        self._fast_sock: socket.socket | None = None
        self._fast_rfile: Any = None
        self._fast_lock = threading.Lock()
        self._last_ping: dict[str, Any] | None = None
        self._last_sparse_fallback_at: float = 0.0
        self._display_size: tuple[int, int] | None = None
        self._token: str = get_or_create_helper_token(serial=self.serial)
        self._last_ui_blob: str | None = None

    def get_display_size(self) -> tuple[int, int]:
        if self._display_size is not None:
            return self._display_size
        if isinstance(self.adb, AdbDevice):
            try:
                size = self.adb.get_display_size()
                if isinstance(size, tuple) and len(size) == 2 and size[0] > 0 and size[1] > 0:
                    self._display_size = size
                    return size
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Display size query failed: %s", exc)
        return (1080, 2400)

    def close(self) -> None:
        """Close any cached persistent socket connections."""
        with self._http_lock:
            self._close_http_conn()
        with self._input_lock:
            self._close_input_socket()
        with self._fast_lock:
            self._close_fast_socket()

    def __enter__(self) -> AccessibilityHelperClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _close_http_conn(self) -> None:
        if self._http_conn is not None:
            try:
                self._http_conn.close()
            except OSError as exc:
                logger.debug("Closing HTTP connection failed: %s", exc)
            self._http_conn = None
            self._http_port = None

    def _close_fast_socket(self) -> None:
        if self._fast_rfile is not None:
            try:
                self._fast_rfile.close()
            except OSError as exc:
                logger.debug("Closing fast_dump rfile failed: %s", exc)
            self._fast_rfile = None
        if self._fast_sock is not None:
            try:
                self._fast_sock.close()
            except OSError as exc:
                logger.debug("Closing fast_dump socket failed: %s", exc)
            self._fast_sock = None

    def _close_input_socket(self) -> None:
        if self._input_rfile is not None:
            try:
                self._input_rfile.close()
            except OSError as exc:
                logger.debug("Closing input rfile failed: %s", exc)
            self._input_rfile = None
        if self._input_sock is not None:
            try:
                self._input_sock.close()
            except OSError as exc:
                logger.debug("Closing input socket failed: %s", exc)
            self._input_sock = None

    def _get_instance_forward_port(self, remote_port: int) -> int | None:
        if remote_port == DEVICE_PORT:
            return self._local_port
        if remote_port == INPUT_DAEMON_PORT:
            return self._input_local_port
        if remote_port == FAST_DUMP_PORT:
            return self._fast_local_port
        return None

    def _set_instance_forward_port(self, remote_port: int, local_port: int | None) -> None:
        if remote_port == DEVICE_PORT:
            self._local_port = local_port
        elif remote_port == INPUT_DAEMON_PORT:
            self._input_local_port = local_port
        elif remote_port == FAST_DUMP_PORT:
            self._fast_local_port = local_port
        with _FORWARD_LOCK:
            if local_port is None:
                _FORWARD_REGISTRY.pop((self.serial, remote_port), None)
            else:
                _FORWARD_REGISTRY[(self.serial, remote_port)] = local_port

    def _is_usable_forward_port(self, local_port: int, remote_port: int) -> bool:
        if local_port <= 0 or local_port == remote_port:
            return False
        with _FORWARD_LOCK:
            for (other_serial, _), other_loc in _FORWARD_REGISTRY.items():
                if other_serial != self.serial and other_loc == local_port:
                    return False
        return True

    def _find_all_existing_forwards(self, remote_port: int = DEVICE_PORT) -> list[int]:
        found: list[int] = []
        if isinstance(self.adb, AdbDevice) and self.adb._use_rust_adb():
            try:
                from agentdroid import rust_bridge

                ok, pairs = rust_bridge.adb_forward_list(self.adb.serial)
                if ok:
                    for loc, rem in pairs:
                        if (
                            rem == remote_port
                            and self._is_usable_forward_port(loc, remote_port)
                            and loc not in found
                        ):
                            found.append(loc)
                    if found:
                        return found
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Rust adb_forward_list fallback: %s", exc)
        res = self.adb.run_adb(["forward", "--list"], timeout=5.0)
        stdout = getattr(res, "stdout", None)
        if not isinstance(stdout, str):
            return found
        for line in stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == self.adb.serial:
                local, remote = parts[1], parts[2]
                if remote == f"tcp:{remote_port}" and local.startswith("tcp:"):
                    try:
                        loc = int(local[4:])
                    except ValueError:
                        continue
                    if self._is_usable_forward_port(loc, remote_port) and loc not in found:
                        found.append(loc)
        return found

    def _find_existing_forward(self, remote_port: int = DEVICE_PORT) -> int | None:
        forwards = self._find_all_existing_forwards(remote_port=remote_port)
        return forwards[0] if forwards else None

    def _ensure_forward(self, remote_port: int = DEVICE_PORT, *, force_new: bool = False) -> int:
        if force_new:
            inst_old = self._get_instance_forward_port(remote_port)
            with _FORWARD_LOCK:
                reg_old = _FORWARD_REGISTRY.pop((self.serial, remote_port), None)
            self._set_instance_forward_port(remote_port, None)
            old_ports: list[int] = []
            for cand in (inst_old, reg_old):
                if cand is not None and cand not in old_ports:
                    old_ports.append(cand)
            if "_find_existing_forward" in self.__dict__:
                found_one = self._find_existing_forward(remote_port=remote_port)
                if found_one is not None and found_one not in old_ports:
                    old_ports.append(found_one)
            else:
                for loc in self._find_all_existing_forwards(remote_port=remote_port):
                    if loc not in old_ports:
                        old_ports.append(loc)
            for old_port in old_ports:
                try:
                    self.adb.run_adb(["forward", "--remove", f"tcp:{old_port}"], timeout=3.0)
                except (OSError, RuntimeError, ValueError):
                    pass
        else:
            inst_port = self._get_instance_forward_port(remote_port)
            if inst_port is not None:
                with _FORWARD_LOCK:
                    _FORWARD_REGISTRY[(self.serial, remote_port)] = inst_port
                return inst_port

            existing = self._find_existing_forward(remote_port=remote_port)
            if existing is not None:
                self._set_instance_forward_port(remote_port, existing)
                return existing

        if isinstance(self.adb, AdbDevice) and self.adb._use_rust_adb():
            try:
                from agentdroid import rust_bridge

                ok, local_port = rust_bridge.adb_forward_create(
                    self.adb.serial, remote_port, force_new=force_new
                )
                if ok and local_port is not None:
                    self._set_instance_forward_port(remote_port, local_port)
                    return local_port
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Rust adb_forward_create fallback: %s", exc)

        res = self.adb.run_adb(["forward", "tcp:0", f"tcp:{remote_port}"], timeout=10.0)
        port_str = (res.stdout or "").strip()
        if res.returncode == 0 and port_str.isdigit():
            local_port = int(port_str)
            self._set_instance_forward_port(remote_port, local_port)
            return local_port
        raise RuntimeError(
            f"Could not create adb forward to tcp:{remote_port} on {self.adb.serial}: {res.stderr}"
        )

    def _ensure_input_forward(self) -> int:
        return self._ensure_forward(remote_port=INPUT_DAEMON_PORT)

    def _send_input_cmd_locked(self, cmd_line: str, *, timeout: float = 3.0) -> str:
        if self._input_sock is None or self._input_rfile is None:
            port = self._ensure_input_forward()
            sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            rfile = sock.makefile("r", encoding="utf-8", errors="replace")
            self._input_sock = sock
            self._input_rfile = rfile

        try:
            self._input_sock.settimeout(timeout)
            payload = f"{self._token}\t{cmd_line}\n".encode()
            self._input_sock.sendall(payload)
            line = self._input_rfile.readline()
            if not line:
                self._close_input_socket()
                raise ConnectionResetError("InputDaemon closed connection")
            return line.strip()
        except Exception:
            self._close_input_socket()
            raise

    def _input_daemon_ping(self) -> bool:
        try:
            with self._input_lock:
                resp = self._send_input_cmd_locked("ping", timeout=1.0)
            return resp == "OK pong"
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("InputDaemon ping failed: %s", exc)
            with self._input_lock:
                self._close_input_socket()
            return False

    def _launch_device_daemon(
        self,
        classpath: str,
        main_class: str,
        args: str,
        ping_fn: Any,
        *,
        kill_prefix: str = "",
        retries: int = 25,
    ) -> bool:
        """Spawn a detached app_process daemon via standard adb shell so it survives socket close."""
        inner = f"CLASSPATH={classpath} exec app_process / {main_class} {args}"
        launch_cmd = f'{kill_prefix}nohup sh -c "{inner}" </dev/null >/dev/null 2>&1 &'
        if hasattr(self.adb, "run_adb"):
            self.adb.run_adb(["shell", launch_cmd], timeout=5.0)
        else:
            self.adb.shell(launch_cmd, timeout=5.0)
        for _ in range(retries):
            if ping_fn():
                return True
            time.sleep(0.05)
        return False

    def _ensure_input_daemon(self, *, force: bool = False) -> bool:
        try:
            self._ensure_input_forward()
        except (OSError, RuntimeError) as exc:
            logger.debug("InputDaemon forward setup failed: %s", exc)
            return False

        if not force and self._input_daemon_ping():
            return True

        host_size = INPUT_DAEMON_DEX_HOST.stat().st_size if INPUT_DAEMON_DEX_HOST.is_file() else 0
        token_clean = re.sub(r"[^0-9A-Za-z._-]", "", self._token) or "agentdroid"
        check_cmd = (
            f"umask 077 && printf '%s\\n' '{token_clean}' > {INPUT_DAEMON_TOKEN_DEVICE} && "
            f"chmod 600 {INPUT_DAEMON_TOKEN_DEVICE}; "
            f"if [ -f {INPUT_DAEMON_DEX_VENDOR} ] && [ ! -s {INPUT_DAEMON_DEX_DEVICE} ]; then "
            f"cp -f {INPUT_DAEMON_DEX_VENDOR} {INPUT_DAEMON_DEX_DEVICE}; fi; "
            f"wc -c < {INPUT_DAEMON_DEX_DEVICE} 2>/dev/null || echo 0"
        )
        out = (self.adb.shell(check_cmd, timeout=6.0) or "").strip()
        last_line = out.splitlines()[-1].strip() if out else ""
        dev_size = int(last_line) if last_line.isdigit() else 0

        if host_size and dev_size != host_size:
            push_res = self.adb.run_adb(
                ["push", str(INPUT_DAEMON_DEX_HOST), INPUT_DAEMON_DEX_DEVICE], timeout=15.0
            )
            if push_res.returncode != 0 and dev_size == 0:
                return False
        elif dev_size == 0:
            return False

        with self._input_lock:
            self._close_input_socket()

        kill_prefix = (
            'for p in $(ps -A -o PID,NAME,ARGS | sed -n "s/^[[:space:]]*\\([0-9][0-9]*\\)[[:space:]]\\{1,\\}app_process[^[:space:]]*[[:space:]].*InputDaemon.*/\\1/p"); '
            'do [ "$p" != "$$" ] && kill "$p" 2>/dev/null || true; done; '
            if force
            else ""
        )
        return self._launch_device_daemon(
            INPUT_DAEMON_DEX_DEVICE,
            "com.agentdroid.InputDaemon",
            f"{INPUT_DAEMON_PORT} {INPUT_DAEMON_TOKEN_DEVICE}",
            self._input_daemon_ping,
            kill_prefix=kill_prefix,
        )

    def _input_daemon_exec(self, cmd_line: str, *, timeout: float = 3.0) -> str | None:
        try:
            self._ensure_input_forward()
        except (OSError, RuntimeError) as exc:
            logger.debug("InputDaemon forward unavailable: %s", exc)
            return None

        for attempt in range(2):
            try:
                with self._input_lock:
                    resp = self._send_input_cmd_locked(cmd_line, timeout=timeout)
                if resp.startswith("OK"):
                    return resp
                if resp.startswith("ERR auth") and attempt == 0:
                    if self._ensure_input_daemon(force=True):
                        continue
                return None
            except TimeoutError:
                with self._input_lock:
                    self._close_input_socket()
                return None
            except (OSError, RuntimeError) as exc:
                logger.debug("InputDaemon command failed (attempt %d): %s", attempt + 1, exc)
                with self._input_lock:
                    self._close_input_socket()
                if attempt == 0:
                    try:
                        self._ensure_forward(remote_port=INPUT_DAEMON_PORT, force_new=True)
                    except (OSError, RuntimeError):
                        self._set_instance_forward_port(INPUT_DAEMON_PORT, None)
                    if self._input_daemon_ping():
                        continue
                    if self._ensure_input_daemon(force=True):
                        continue
                return None
        return None

    def _send_input_daemon_text_b64(self, text_str: str) -> bool:
        chunks = (
            [
                text_str[i : i + _INPUT_DAEMON_TEXT_CHUNK]
                for i in range(0, len(text_str), _INPUT_DAEMON_TEXT_CHUNK)
            ]
            if text_str
            else [""]
        )
        for chunk in chunks:
            b64 = base64.b64encode(chunk.encode("utf-8")).decode("ascii")
            resp = self._input_daemon_exec(
                f"text_b64\t{b64}",
                timeout=max(5.0, len(chunk) * 0.1 + 3.0),
            )
            if not resp:
                return False
        return True

    def _input_daemon_action(self, cmd: str, **params: Any) -> dict[str, Any] | None:
        c = cmd.strip().lower()
        if c == "tap":
            x, y = float(params["x"]), float(params["y"])
            resp = self._input_daemon_exec(f"tap\t{x:.2f}\t{y:.2f}", timeout=3.0)
            if resp:
                return {"success": True, "backend": "input_daemon", "center": [round(x), round(y)]}
            return None
        if c == "long_press":
            x, y = float(params["x"]), float(params["y"])
            dur = max(1, int(params.get("duration", 1000)))
            resp = self._input_daemon_exec(
                f"long_press\t{x:.2f}\t{y:.2f}\t{dur}",
                timeout=max(3.0, dur / 1000.0 + 2.0),
            )
            if resp:
                return {"success": True, "backend": "input_daemon", "center": [round(x), round(y)]}
            return None
        if c == "swipe":
            x1, y1, x2, y2, dur = _parse_swipe_args(params)
            resp = self._input_daemon_exec(
                f"swipe\t{x1:.2f}\t{y1:.2f}\t{x2:.2f}\t{y2:.2f}\t{dur}",
                timeout=max(3.0, dur / 1000.0 + 2.0),
            )
            if resp:
                return {"success": True, "backend": "input_daemon"}
            return None
        if c == "global":
            act = re.sub(r"\s+", "", str(params.get("action", "")).upper())
            if not act:
                return None
            try:
                keycode = resolve_keycode(act)
            except ValueError as exc:
                return {"success": False, "error": str(exc)}
            resp = self._input_daemon_exec(f"key\t{keycode}", timeout=3.0)
            if resp:
                return {"success": True, "backend": "input_daemon", "keycode": keycode}
            return None
        if c == "type":
            text_str = str(params.get("text", ""))
            if params.get("append"):
                self._input_daemon_exec("key\tKEYCODE_MOVE_END", timeout=1.5)
            if text_str.isascii() and self._send_input_daemon_text_b64(text_str):
                return {"success": True, "backend": "input_daemon"}
            if hasattr(self.adb, "set_clipboard"):
                try:
                    if self.adb.set_clipboard(text_str):
                        resp = self._input_daemon_exec("key\tKEYCODE_PASTE", timeout=2.0)
                        if resp:
                            return {"success": True, "backend": "input_daemon_paste"}
                except (OSError, RuntimeError) as exc:
                    logger.debug("InputDaemon clipboard paste fallback failed: %s", exc)
            return None
        return None

    def push_token(self) -> bool:
        res = self.adb.run_adb(
            [
                "shell",
                "am",
                "broadcast",
                "-n",
                HELPER_RECEIVER,
                "-a",
                HELPER_ACTION,
                "--es",
                "token",
                self._token,
            ],
            timeout=10.0,
        )
        out = f"{res.stdout or ''}\n{res.stderr or ''}"
        return res.returncode == 0 and "Broadcast completed" in out

    def _http_raw(
        self,
        method: str,
        path: str,
        body_bytes: bytes | None = None,
        *,
        accept: str = "application/json",
        timeout: float = 5.0,
        retry_auth: bool = True,
    ) -> str:
        """Execute an HTTP request over a persistent keep-alive connection to Artemis Helper."""
        port = self._ensure_forward()
        headers: dict[str, str] = {
            "X-Artemis-Token": self._token,
            "Accept": accept,
            "Connection": "keep-alive",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        # Preserve compatibility when tests monkeypatch urllib.request.urlopen
        if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=body_bytes,
                headers=headers,
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and retry_auth:
                    exc.close()
                    self.push_token()
                    return self._http_raw(
                        method,
                        path,
                        body_bytes,
                        accept=accept,
                        timeout=timeout,
                        retry_auth=False,
                    )
                raise

        for attempt in range(2):
            with self._http_lock:
                if self._http_conn is None or self._http_port != port:
                    self._close_http_conn()
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
                    conn.connect()
                    if conn.sock is not None:
                        try:
                            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        except OSError:
                            pass
                    self._http_conn = conn
                    self._http_port = port
                else:
                    self._http_conn.timeout = timeout
                    if self._http_conn.sock is not None:
                        self._http_conn.sock.settimeout(timeout)
                try:
                    self._http_conn.request(method, path, body=body_bytes, headers=headers)
                    resp = self._http_conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    status = resp.status
                    if resp.will_close:
                        self._close_http_conn()
                except (OSError, http.client.HTTPException) as exc:
                    self._close_http_conn()
                    if attempt == 0:
                        logger.debug("Keep-alive HTTP %s %s retry after %s", method, path, exc)
                        continue
                    raise

            if status == 401 and retry_auth:
                self.push_token()
                return self._http_raw(
                    method,
                    path,
                    body_bytes,
                    accept=accept,
                    timeout=timeout,
                    retry_auth=False,
                )
            if status >= 400:
                raise urllib.error.HTTPError(
                    f"http://127.0.0.1:{port}{path}",
                    status,
                    raw or f"HTTP {status}",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=None,
                )
            return raw
        raise RuntimeError(f"HTTP {method} {path} failed")

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
        retry_auth: bool = True,
    ) -> dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        raw = self._http_raw(
            method,
            path,
            data,
            accept="application/json",
            timeout=timeout,
            retry_auth=retry_auth,
        )
        return json.loads(raw)

    def ping(self) -> dict[str, Any] | None:
        try:
            res = self._request("GET", "/ping", timeout=2.5)
            if isinstance(res, dict) and res.get("success"):
                if not res.get("authenticated"):
                    self.push_token()
                    res = self._request("GET", "/ping", timeout=2.5, retry_auth=False)
                self._last_ping = res
                return res
        except (OSError, urllib.error.URLError, http.client.HTTPException, RuntimeError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            logger.debug("Helper /ping failed: %s", exc)
            with self._http_lock:
                self._close_http_conn()
        self._last_ping = None
        return None

    def ensure_ready(self) -> bool:
        """Ensure the helper APK is installed, service is bound, and HTTP server answers."""
        if self.ping() is not None:
            return True
        # Refresh forward before retrying in case cached forward is stale
        if "ping" not in self.__dict__:
            try:
                self._ensure_forward(remote_port=DEVICE_PORT, force_new=True)
            except (OSError, RuntimeError):
                pass
        if self.ping() is not None:
            return True
        prov = self.adb.provision_silent(force=False, quiet=True)
        with self._http_lock:
            self._close_http_conn()
        with self._input_lock:
            self._close_input_socket()
        with self._fast_lock:
            self._close_fast_socket()
        already_prov = isinstance(prov, dict) and prov.get("action") in (
            "already_provisioned",
            "already_provisioned_cached",
        )
        if not already_prov and "ping" not in self.__dict__:
            try:
                self._ensure_forward(remote_port=DEVICE_PORT, force_new=True)
            except (OSError, RuntimeError):
                pass
        for _ in range(5):
            if self.ping() is not None:
                return True
            time.sleep(0.4)
        if already_prov:
            self.adb.provision_silent(force=True, quiet=True)
            if "ping" not in self.__dict__:
                try:
                    self._ensure_forward(remote_port=DEVICE_PORT, force_new=True)
                except (OSError, RuntimeError):
                    pass
            for _ in range(3):
                if self.ping() is not None:
                    return True
                time.sleep(0.4)
        return False

    def _get_device_profile(self) -> DeviceProfile | None:
        if not isinstance(self.adb, AdbDevice):
            return None
        if self.adb._profile is not None:
            return self.adb._profile
        return get_cached_session_profile(self.adb.serial)

    def _move_cursor_to_end(self) -> None:
        resp = self._input_daemon_exec("key\tKEYCODE_MOVE_END", timeout=1.5)
        if not resp:
            self.adb.shell("input keyevent KEYCODE_MOVE_END")

    def _perform_type_action(self, text: str, *, append: bool = False) -> dict[str, Any]:
        """3-tier Unicode text input chain: Artemis SET_TEXT -> InputDaemon/Clipboard -> chunked input text."""
        profile = self._get_device_profile()
        quirks = profile.set_text_quirks if profile is not None else {}
        skip_set_text = bool(quirks.get("set_text_unsupported"))

        # Tier 1: Artemis Accessibility ACTION_SET_TEXT (skipped if SDK < 21 quirk)
        if not skip_set_text and self.ensure_ready():
            try:
                res = self._request(
                    "POST",
                    "/action",
                    {"cmd": "type", "text": text, "append": append},
                    timeout=5.0,
                )
                if res.get("success"):
                    res.setdefault("backend", "helper_ipc")
                    return res
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                logger.debug("Helper /action failed for type: %s", exc)

        moved_end = False
        # Tier 2a: Chunked InputDaemon text_b64 fast path for ASCII
        if text.isascii():
            if append:
                self._move_cursor_to_end()
                moved_end = True
            if self._send_input_daemon_text_b64(text):
                return {"success": True, "backend": "input_daemon"}

        # Tier 2b: Clipboard paste (supports full Unicode: emoji, CJK, accents, quotes, newlines)
        if append and not moved_end:
            self._move_cursor_to_end()
            moved_end = True
        if hasattr(self.adb, "set_clipboard"):
            try:
                if self.adb.set_clipboard(text):
                    resp = self._input_daemon_exec("key\tKEYCODE_PASTE", timeout=2.0)
                    if resp:
                        return {"success": True, "backend": "input_daemon_paste"}
                    self.adb.shell("input keyevent KEYCODE_PASTE")
                    return {"success": True, "backend": "adb_clipboard_paste"}
            except (OSError, RuntimeError) as exc:
                logger.debug("Clipboard paste fallback failed: %s", exc)

        # Tier 3: Bounded chunked `adb shell input text` with shlex.quote
        return self._fallback_adb_action(
            "type",
            text=text,
            append=append,
            _moved_end=moved_end,
            _skip_clipboard=True,
        )

    def action(self, cmd: str, **params: Any) -> dict[str, Any]:
        """Execute a low-latency action via InputDaemon (touch/gesture) or Accessibility Helper (/action)."""
        c = cmd.strip().lower()
        if c in ("tap", "long_press", "swipe"):
            res = self._input_daemon_action(c, **params)
            if res is not None:
                return res
        if c == "type":
            return self._perform_type_action(
                str(params.get("text", "")),
                append=bool(params.get("append", False)),
            )

        if self.ensure_ready():
            payload = {"cmd": cmd, **params}
            try:
                res = self._request("POST", "/action", payload, timeout=5.0)
                if res.get("success"):
                    res.setdefault("backend", "helper_ipc")
                    return res
            except (OSError, urllib.error.URLError, RuntimeError, ValueError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                logger.debug("Helper /action failed for %s: %s", cmd, exc)

        if c == "global":
            res = self._input_daemon_action(c, **params)
            if res is not None:
                return res

        return self._fallback_adb_action(cmd, **params)

    def _fallback_adb_action(self, cmd: str, **params: Any) -> dict[str, Any]:
        c = cmd.lower()
        if c == "tap":
            x, y = int(params["x"]), int(params["y"])
            self.adb.shell(f"input tap {x} {y}")
            return {"success": True, "backend": "adb_input", "center": [x, y]}
        if c == "long_press":
            x, y = int(params["x"]), int(params["y"])
            dur = int(params.get("duration", 1000))
            self.adb.shell(f"input swipe {x} {y} {x} {y} {dur}")
            return {"success": True, "backend": "adb_input", "center": [x, y]}
        if c == "swipe":
            sx1, sy1, sx2, sy2, dur = _parse_swipe_args(params)
            self.adb.shell(f"input swipe {int(sx1)} {int(sy1)} {int(sx2)} {int(sy2)} {dur}")
            return {"success": True, "backend": "adb_input"}
        if c == "type":
            if params.get("append") and not params.get("_moved_end"):
                self._move_cursor_to_end()
            text = str(params.get("text", ""))
            if not params.get("_skip_clipboard") and hasattr(self.adb, "set_clipboard"):
                try:
                    if self.adb.set_clipboard(text):
                        self.adb.shell("input keyevent KEYCODE_PASTE")
                        return {"success": True, "backend": "adb_clipboard_paste"}
                except (OSError, RuntimeError) as exc:
                    logger.debug("ADB clipboard paste fallback failed: %s", exc)
            lines = text.split("\n")
            chunk_count = 0
            for idx, line in enumerate(lines):
                if line:
                    for off in range(0, len(line), _ADB_INPUT_TEXT_CHUNK):
                        chunk = line[off : off + _ADB_INPUT_TEXT_CHUNK].replace(" ", "%s")
                        self.adb.shell(f"input text {shlex.quote(chunk)}")
                        chunk_count += 1
                if idx < len(lines) - 1:
                    self.adb.shell("input keyevent KEYCODE_ENTER")
            return {"success": True, "backend": "adb_input", "chunks": chunk_count}
        if c == "global":
            try:
                keycode = resolve_keycode(str(params.get("action", "")))
            except ValueError as exc:
                return {"success": False, "error": str(exc)}
            self.adb.shell(f"input keyevent {keycode}")
            return {"success": True, "backend": "adb_input"}
        return {"success": False, "error": f"Unsupported fallback action: {cmd}"}

    def find_element(
        self,
        selector: str,
        *,
        max_elements: int = 120,
        include_ime: bool = False,
    ) -> dict[str, Any] | None:
        """Locate a UI element using interactivity-scored matching (#idx, btn:, edit:, exact:, id:, substring)."""
        sel = selector.strip()
        if not sel:
            return None
        ui = self.dump_compact_ui(max_elements=max_elements, include_ime=include_ime)
        elements = ui.get("elements") or []
        return select_ui_element(elements, sel)

    def tap_element(self, selector: str, *, timeout: float = 8.0) -> dict[str, Any]:
        """Wait up to timeout for an element matching selector (text, id, #index) and tap its center."""
        deadline = time.monotonic() + max(0.5, timeout)
        while True:
            el = self.find_element(selector)
            if el is not None:
                cx, cy = el["center"]
                res = self.action("tap", x=float(cx), y=float(cy))
                return {
                    "success": bool(res.get("success", True)),
                    "selector": selector,
                    "matched_element": el,
                    "center": [cx, cy],
                }
            if time.monotonic() >= deadline:
                break
            time.sleep(0.15)
        return {
            "success": False,
            "selector": selector,
            "error": f"Element matching {selector!r} not found on screen",
        }

    def fill_element(self, selector: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        """Tap an input field matching selector, enter text, and optionally press ENTER."""
        tap_res = self.tap_element(selector, timeout=6.0)
        if not tap_res.get("success"):
            return tap_res
        time.sleep(0.05)
        type_res = self.action("type", text=text, append=False)
        if submit:
            time.sleep(0.05)
            self.action("global", action="ENTER")
        return {
            "success": bool(type_res.get("success", True)),
            "selector": selector,
            "text": text,
            "matched_element": tap_res.get("matched_element"),
        }

    def scroll(self, direction: str = "down") -> dict[str, Any]:
        """Perform a resolution-scaled directional scroll gesture on the screen."""
        w, h = self.get_display_size()
        cx, cy = w // 2, h // 2
        y_top, y_bot = int(h * 0.20), int(h * 0.65)
        x_left, x_right = int(w * 0.16), int(w * 0.84)
        d = direction.strip().lower()
        if d == "down":
            return self.action("swipe", x1=cx, y1=y_bot, x2=cx, y2=y_top, duration=300)
        if d == "up":
            return self.action("swipe", x1=cx, y1=y_top, x2=cx, y2=y_bot, duration=300)
        if d == "left":
            return self.action("swipe", x1=x_right, y1=cy, x2=x_left, y2=cy, duration=280)
        if d == "right":
            return self.action("swipe", x1=x_left, y1=cy, x2=x_right, y2=cy, duration=280)
        return {"success": False, "error": f"Unknown scroll direction: {direction!r}"}

    def scroll_to_text(self, text_needle: str, *, max_scrolls: int = 8, direction: str = "down") -> dict[str, Any]:
        """Scroll until an element matching text_needle becomes visible on screen."""
        for attempt in range(max_scrolls + 1):
            el = self.find_element(text_needle)
            if el is not None:
                return {"success": True, "found": True, "scrolls": attempt, "element": el}
            if attempt < max_scrolls:
                self.scroll(direction)
                time.sleep(0.15)
        return {
            "success": False,
            "found": False,
            "scrolls": max_scrolls,
            "error": f"Text {text_needle!r} not found after {max_scrolls} scrolls",
        }

    def _ensure_fast_dump(self, *, force_new: bool = False) -> int | None:
        if not isinstance(self.adb, AdbDevice):
            return None
        try:
            port = self._ensure_forward(remote_port=FAST_DUMP_PORT, force_new=force_new)
        except (OSError, RuntimeError) as exc:
            logger.debug("FastDump forward setup failed: %s", exc)
            return None

        def _ping_fast(p: int) -> bool:
            try:
                with socket.create_connection(("127.0.0.1", p), timeout=0.6) as s:
                    s.settimeout(0.8)
                    s.sendall(f"{self._token}\tping\n".encode())
                    return s.recv(64).startswith(b"OK pong")
            except OSError:
                return False

        if _ping_fast(port):
            return port
        if not force_new:
            try:
                port = self._ensure_forward(remote_port=FAST_DUMP_PORT, force_new=True)
                if _ping_fast(port):
                    return port
            except (OSError, RuntimeError) as exc:
                logger.debug("FastDump forward refresh failed: %s", exc)
        if not FAST_DUMP_DEX_HOST.is_file():
            return None
        host_size = FAST_DUMP_DEX_HOST.stat().st_size
        token_clean = re.sub(r"[^0-9A-Za-z._-]", "", self._token) or "agentdroid"
        check_cmd = (
            f"umask 077 && printf '%s\\n' '{token_clean}' > {INPUT_DAEMON_TOKEN_DEVICE} && "
            f"chmod 600 {INPUT_DAEMON_TOKEN_DEVICE}; "
            f"wc -c < {FAST_DUMP_DEX_DEVICE} 2>/dev/null || echo 0"
        )
        out = (self.adb.shell(check_cmd, timeout=5.0) or "").strip()
        last_line = out.splitlines()[-1].strip() if out else ""
        dev_size = int(last_line) if last_line.isdigit() else 0
        if dev_size != host_size:
            push_res = self.adb.run_adb(["push", str(FAST_DUMP_DEX_HOST), FAST_DUMP_DEX_DEVICE], timeout=10.0)
            if push_res.returncode != 0:
                return None
        launched = self._launch_device_daemon(
            f"/system/framework/uiautomator.jar:{FAST_DUMP_DEX_DEVICE}",
            "com.agentdroid.FastDump",
            f"{FAST_DUMP_PORT} {INPUT_DAEMON_TOKEN_DEVICE}",
            lambda: _ping_fast(port),
        )
        return port if launched else None

    def _send_fast_dump_cmd_locked(self, port: int, cmd_line: str, *, timeout: float = 2.5) -> str:
        if self._fast_sock is None or self._fast_rfile is None or self._fast_local_port != port:
            self._close_fast_socket()
            sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            rfile = sock.makefile("rb")
            self._fast_sock = sock
            self._fast_rfile = rfile
            self._fast_local_port = port

        try:
            self._fast_sock.settimeout(timeout)
            self._fast_sock.sendall(f"{self._token}\t{cmd_line}\n".encode())
            hdr = self._fast_rfile.readline().decode("utf-8", errors="replace").strip()
            if cmd_line == "ping" or cmd_line.startswith("wait_settle"):
                return hdr
            if not hdr.startswith("OK "):
                return ""
            byte_len = int(hdr.split()[1])
            if byte_len <= 0 or byte_len > 8 * 1024 * 1024:
                return ""
            return self._fast_rfile.read(byte_len).decode("utf-8", errors="replace")
        except Exception:
            self._close_fast_socket()
            raise

    def _fast_dump_xml(self) -> str:
        port = self._ensure_fast_dump()
        if port is None:
            return ""
        for attempt in range(2):
            try:
                with self._fast_lock:
                    data = self._send_fast_dump_cmd_locked(port, "dump", timeout=2.5)
                return data if ("<hierarchy" in data or "<displays" in data) else ""
            except (OSError, ValueError) as exc:
                logger.debug("FastDump XML fetch failed (attempt %d): %s", attempt + 1, exc)
                if attempt == 0:
                    port = self._ensure_fast_dump(force_new=True)
                    if port is None:
                        self._set_instance_forward_port(FAST_DUMP_PORT, None)
                        return ""
                    continue
                return ""
        return ""

    def wait_settle(
        self,
        *,
        idle_ms: int = 200,
        timeout_sec: float = 5.0,
        include_ime: bool = False,
    ) -> dict[str, Any]:
        """Wait for UI hierarchy / accessibility events to remain idle for `idle_ms`."""
        idle_i = max(1, int(idle_ms))
        timeout_f = max(0.05, float(timeout_sec))

        # Step 1: Rust IPC (artemis_events -> fast_dump_events -> stable_poll)
        if isinstance(self.adb, AdbDevice) and self.adb._use_rust_adb():
            try:
                from agentdroid import rust_bridge

                res = rust_bridge.wait_settle(
                    self.adb.serial,
                    self._token,
                    idle_ms=idle_i,
                    timeout_sec=timeout_f,
                    include_ime=include_ime,
                )
                if res is not None:
                    return res
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Rust wait_settle fallback: %s", exc)

        # Step 2: Direct FastDump wait_settle listener
        port = self._ensure_fast_dump()
        if port is not None:
            timeout_ms = max(50, int(timeout_f * 1000))
            for attempt in range(2):
                try:
                    with self._fast_lock:
                        line = self._send_fast_dump_cmd_locked(
                            port,
                            f"wait_settle\t{idle_i}\t{timeout_ms}",
                            timeout=max(2.0, timeout_f + 1.5),
                        )
                    if line.startswith("OK "):
                        parts = line.split()
                        if len(parts) >= 4:
                            settled = parts[1] == "1"
                            elapsed_sec = round(int(parts[2]) / 1000.0, 4)
                            ev_count = int(parts[3])
                            return {
                                "success": settled,
                                "settled": settled,
                                "elapsed_sec": elapsed_sec,
                                "idle_ms": idle_i,
                                "event_count": ev_count,
                                "backend": "fast_dump_events",
                            }
                    break
                except (OSError, ValueError) as exc:
                    logger.debug("FastDump wait_settle failed (attempt %d): %s", attempt + 1, exc)
                    if attempt == 0:
                        port = self._ensure_fast_dump(force_new=True)
                        if port is None:
                            self._set_instance_forward_port(FAST_DUMP_PORT, None)
                            break
                        continue
                    break

        # Step 3: Adaptive stable_poll fallback via dump_compact_ui
        started = time.monotonic()
        deadline = started + timeout_f
        idle_sec = idle_i / 1000.0
        last_sig: str | None = None
        stable_since: float | None = None
        changes = 0
        poll_sec = 0.04

        while True:
            ui = self.dump_compact_ui(
                max_elements=80,
                allow_sparse_fallback=False,
                include_ime=include_ime,
            )
            elements = ui.get("elements") or []
            sig = json.dumps(
                [
                    (el.get("label"), el.get("resource_id"), el.get("center"))
                    for el in elements
                    if isinstance(el, dict)
                ],
                separators=(",", ":"),
            )
            now = time.monotonic()
            if last_sig is None:
                last_sig = sig
                stable_since = now
            elif sig != last_sig:
                changes += 1
                last_sig = sig
                stable_since = now
                poll_sec = 0.04

            if stable_since is not None and (now - stable_since) >= idle_sec:
                return {
                    "success": True,
                    "settled": True,
                    "elapsed_sec": round(now - started, 4),
                    "idle_ms": idle_i,
                    "event_count": changes,
                    "backend": "stable_poll",
                }
            if now >= deadline:
                return {
                    "success": False,
                    "settled": False,
                    "elapsed_sec": round(now - started, 4),
                    "idle_ms": idle_i,
                    "event_count": changes,
                    "backend": "stable_poll",
                }
            rem_deadline = max(0.005, deadline - now)
            rem_idle = max(0.01, idle_sec - (now - stable_since)) if stable_since is not None else poll_sec
            time.sleep(min(poll_sec, rem_deadline, rem_idle))
            poll_sec = min(0.12, poll_sec * 1.5)

    @staticmethod
    def _xml_majority_package(xml_str: str) -> str | None:
        """Package owning most positioned nodes in a hierarchy dump (skips systemui/IME)."""
        counts: dict[str, int] = {}
        for chunk in xml_str.split("<node ")[1:]:
            tag = chunk.split(">", 1)[0]
            if 'bounds="[' not in tag:
                continue
            match = re.search(r'package="([^"]+)"', tag)
            if not match:
                continue
            pkg = match.group(1)
            if not pkg or pkg in _OVERLAY_PACKAGES:
                continue
            counts[pkg] = counts.get(pkg, 0) + 1
        if not counts:
            return None
        pkg, hits = max(counts.items(), key=lambda kv: kv[1])
        return pkg if hits >= 3 else None

    def _dump_uiautomator_xml(self) -> str:
        if isinstance(self.adb, AdbDevice):
            fast = self._fast_dump_xml()
            if fast:
                return fast
        self.adb.shell("timeout 4 uiautomator dump /sdcard/agentdroid_ui.xml >/dev/null 2>&1 || true")
        return self.adb.shell("cat /sdcard/agentdroid_ui.xml 2>/dev/null || true")

    @staticmethod
    def _parse_hierarchy_xml(
        xml_str: str,
        max_elements: int,
        *,
        include_ime: bool = False,
    ) -> tuple[list[dict[str, Any]], int, bool, tuple[int, int], str | None]:
        """Parse UI XML via Rust fast-path (or Python fallback) returning (elements, app_count, has_systemui, display_size, error)."""
        if not xml_str or "<" not in xml_str:
            return [], 0, False, (1080, 2400), None

        try:
            from agentdroid import rust_bridge

            r = rust_bridge.parse_xml(xml_str, max_elements=max_elements, include_ime=include_ime)
            if r is not None:
                if not r.get("ok"):
                    return [], 0, False, (1080, 2400), str(r.get("error") or "XML parse error")
                ds = r.get("display_size") or [1080, 2400]
                disp = (int(ds[0]), int(ds[1])) if len(ds) == 2 else (1080, 2400)
                return (
                    list(r.get("elements") or []),
                    int(r.get("non_sysui_count") or 0),
                    bool(r.get("has_systemui")),
                    disp,
                    None,
                )
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Rust parse_xml fallback: %s", exc)

        elements: list[dict[str, Any]] = []
        non_sysui_count = 0
        has_systemui = False
        max_w, max_h = 0, 0
        try:
            xml_clean = xml_str[xml_str.find("<") :]
            root = ET.fromstring(xml_clean)
            idx = 1
            for node in root.iter():
                node_pkg = (node.attrib.get("package") or "").strip()
                if node_pkg == "com.android.systemui":
                    has_systemui = True

                bounds_str = node.attrib.get("bounds") or ""
                m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str)
                if m:
                    x1, y1, x2, y2 = map(int, m.groups())
                    if x2 > max_w:
                        max_w = x2
                    if y2 > max_h:
                        max_h = y2
                else:
                    continue

                if x2 <= x1 or y2 <= y1:
                    continue

                class_raw = node.attrib.get("class") or ""
                short_cls = class_raw.rsplit(".", 1)[-1]
                if not include_ime and _is_ime_node(node_pkg, short_cls):
                    continue

                text = (node.attrib.get("text") or "").strip()
                desc = (node.attrib.get("content-desc") or "").strip()
                res_id = (node.attrib.get("resource-id") or "").strip()
                clickable = node.attrib.get("clickable") == "true"
                editable = "EditText" in class_raw or "AutoComplete" in class_raw

                if not (text or desc or clickable or editable):
                    continue
                if len(elements) >= max_elements:
                    continue

                cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
                short_id = res_id.split("/")[-1] if "/" in res_id else res_id
                raw_label = text or desc or short_id or short_cls
                label = raw_label[:180]
                item: dict[str, Any] = {
                    "id": idx,
                    "label": label,
                    "class": short_cls,
                    "center": [cx, cy],
                }
                if (editable or len(raw_label) > 180) and raw_label != label:
                    item["full_text"] = raw_label
                if text and desc and text != desc:
                    item["desc"] = desc[:120]
                if short_id and short_id != label:
                    item["resource_id"] = short_id
                if clickable:
                    item["clickable"] = True
                if editable:
                    item["editable"] = True
                if node_pkg == "com.android.systemui":
                    item["systemui"] = True
                elements.append(item)
                if node_pkg != "com.android.systemui":
                    non_sysui_count += 1
                idx += 1
        except ET.ParseError as exc:
            return [], 0, has_systemui, (1080, 2400), str(exc)

        disp = (max_w, max_h) if max_w > 0 and max_h > 0 else (1080, 2400)
        return elements, non_sysui_count, has_systemui, disp, None

    def dump_compact_ui(
        self,
        *,
        max_elements: int = 80,
        allow_sparse_fallback: bool = True,
        include_ime: bool = False,
        include_systemui: bool = False,
    ) -> dict[str, Any]:
        """Return compact numbered UI elements for minimal AI agent token consumption."""
        xml_str = ""
        backend = "helper"
        fg: dict[str, str | None] | None = None

        self._last_ping = None
        if self.ensure_ready():
            ping_res = self._last_ping
            if isinstance(ping_res, dict):
                pkg = ping_res.get("package")
                act = ping_res.get("activity")
                if pkg and str(pkg).lower() != "null":
                    pkg_str = str(pkg)
                    act_str = str(act) if act and str(act).lower() != "null" else None
                    is_overlay = (
                        "inputmethod" in pkg_str.lower()
                        or pkg_str == "com.android.systemui"
                        or act_str in ("android.view.View", "android.inputmethodservice.SoftInputWindow")
                    )
                    if not is_overlay:
                        fg = {
                            "package": pkg_str,
                            "activity": act_str,
                            "component": f"{pkg_str}/{act_str}" if act_str else None,
                        }
            try:
                xml_str = self._http_raw(
                    "GET",
                    "/hierarchy.xml",
                    accept="application/xml",
                    timeout=4.0,
                )
            except (OSError, urllib.error.URLError, http.client.HTTPException, RuntimeError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                logger.debug("Helper /hierarchy.xml request failed: %s", exc)
                xml_str = ""

        if fg is None:
            fg = self.adb.foreground_app()

        if not xml_str or ("<hierarchy" not in xml_str and "<displays" not in xml_str):
            # Prioritize fast_dump: works alongside Artemis and is 50x faster than legacy uiautomator
            fast_xml = self._fast_dump_xml()
            if fast_xml:
                backend = "fast_dump"
                xml_str = fast_xml
            elif not allow_sparse_fallback:
                return {
                    "backend": "helper",
                    "foreground": fg,
                    "display_size": list(self.get_display_size()),
                    "element_count": 0,
                    "elements": [],
                }
            else:
                backend = "uiautomator"
                xml_str = self._dump_uiautomator_xml()

        elements, non_sysui_count, has_systemui, disp_size, parse_error = self._parse_hierarchy_xml(
            xml_str, max_elements, include_ime=include_ime
        )
        if elements:
            xml_pkg = self._xml_majority_package(xml_str)
            ping_pkg = str((fg or {}).get("package") or "")
            if xml_pkg and xml_pkg != ping_pkg:
                real = self.adb.foreground_app()
                if str(real.get("package") or "") == xml_pkg:
                    fg = real
                else:
                    fg = {"package": xml_pkg, "activity": None, "component": xml_pkg}
        self._display_size = disp_size
        if isinstance(self.adb, AdbDevice):
            self.adb.set_display_size_hint(disp_size[0], disp_size[1])

        if parse_error is not None:
            return {
                "backend": backend,
                "foreground": fg,
                "display_size": list(disp_size),
                "element_count": 0,
                "elements": [],
                "parse_error": parse_error,
            }

        # Recover rich WebView/multi-window nodes when helper only sees system bar + sparse stub,
        # OR when a WebView is present on screen and helper may lack descendant child text.
        has_webview = any(el.get("class") == "WebView" for el in elements)
        need_rich_dump = (has_systemui and non_sysui_count <= 2) or has_webview
        if (allow_sparse_fallback or has_webview) and backend == "helper" and need_rich_dump:
            fast_xml = self._fast_dump_xml()
            if fast_xml:
                fast_els, fast_non_sysui, _, fast_disp, fast_err = self._parse_hierarchy_xml(
                    fast_xml, max_elements, include_ime=include_ime
                )
                if fast_err is None and (
                    fast_non_sysui > non_sysui_count
                    or (has_webview and len(fast_els) >= len(elements))
                ):
                    backend = "fast_dump"
                    elements = fast_els
                    self._display_size = fast_disp
            elif allow_sparse_fallback and (
                (has_webview and (time.monotonic() - self._last_sparse_fallback_at) >= 0.1)
                or (
                    (time.monotonic() - self._last_sparse_fallback_at) >= 1.5
                    and non_sysui_count <= 2
                )
            ):
                self._last_sparse_fallback_at = time.monotonic()
                uia_xml = self._dump_uiautomator_xml()
                uia_els, uia_non_sysui, _, uia_disp, uia_err = self._parse_hierarchy_xml(
                    uia_xml, max_elements, include_ime=include_ime
                )
                if uia_err is None and (
                    uia_non_sysui > non_sysui_count
                    or (has_webview and len(uia_els) >= len(elements))
                ):
                    backend = "uiautomator"
                    elements = uia_els
                    self._display_size = uia_disp

        if not include_systemui:
            is_sysui_app = (fg.get("package") == "com.android.systemui") if fg else False
            if not is_sysui_app and any(not el.get("systemui") for el in elements):
                elements = [el for el in elements if not el.get("systemui")]
                for i, el in enumerate(elements, 1):
                    el["id"] = i

        parts: list[str] = []
        for el in elements:
            for k in ("full_text", "label", "desc", "resource_id"):
                v = el.get(k)
                if v:
                    parts.append(str(v).strip().lower())
        self._last_ui_blob = "\n".join(parts)

        return {
            "backend": backend,
            "foreground": fg,
            "display_size": list(self.get_display_size()),
            "element_count": len(elements),
            "elements": elements,
        }
