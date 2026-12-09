"""Opaque-box multi-device simulation harness for E2E testing."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import socket
import socketserver
import struct
import threading
import time
from typing import Any
from urllib.parse import urlparse

from e2e.fixtures.screens import SimScreenState, minimal_png_bytes

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "e2e" / "fixtures"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _TcpForwardProxy:
    """Ephemeral loopback TCP proxy simulating `adb forward tcp:0 <remote>`."""

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self._srv.settimeout(0.25)
        self.local_port: int = int(self._srv.getsockname()[1])
        self._running = True
        self._conns: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    @staticmethod
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass

    def _accept_loop(self) -> None:
        while self._running:
            try:
                client, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                upstream = socket.create_connection(("127.0.0.1", self.target_port), timeout=2.0)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._conns.extend([client, upstream])
            threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, client), daemon=True).start()

    def close(self) -> None:
        self._running = False
        try:
            self._srv.close()
        except OSError:
            pass
        with self._lock:
            for s in self._conns:
                try:
                    s.close()
                except OSError:
                    pass
            self._conns.clear()


class _ThreadingTcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _ThreadingHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _ws_read_frame(conn: socket.socket) -> tuple[int, bytes] | None:
    hdr = conn.recv(2)
    if len(hdr) < 2:
        return None
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = conn.recv(2)
        if len(ext) < 2:
            return None
        length = struct.unpack(">H", ext)[0]
    elif length == 127:
        ext = conn.recv(8)
        if len(ext) < 8:
            return None
        length = struct.unpack(">Q", ext)[0]
    mask_key = conn.recv(4) if masked else b""
    payload = bytearray()
    while len(payload) < length:
        chunk = conn.recv(length - len(payload))
        if not chunk:
            return None
        payload.extend(chunk)
    if masked and len(mask_key) == 4:
        for i in range(length):
            payload[i] ^= mask_key[i % 4]
    return opcode, bytes(payload)


def _ws_send_text(conn: socket.socket, text: str) -> None:
    data = text.encode("utf-8")
    n = len(data)
    if n < 126:
        hdr = bytes([0x81, n])
    elif n < 65536:
        hdr = struct.pack(">BBH", 0x81, 126, n)
    else:
        hdr = struct.pack(">BBQ", 0x81, 127, n)
    conn.sendall(hdr + data)


@dataclass
class SimDevice:
    """Stateful simulated Android device running Artemis, InputDaemon, FastDump, and CDP servers."""

    serial: str = "sim-redroid-30"
    is_root: bool = True
    allow_root_elevation: bool = True
    sdk_level: int = 30
    fingerprint: str = "redroid/redroid_x86_64/redroid_x86_64:11/RD2A.211001.002/1:userdebug/test-keys"
    is_redroid: bool = True
    has_uinput: bool = True
    boot_id: str = "11111111-2222-3333-4444-555555555555"
    token: str = "0123456789abcdef0123456789abcdef0123456789abcdef"
    connected: bool = True
    helper_enabled: bool = True
    input_daemon_enabled: bool = True
    fast_dump_enabled: bool = True
    events_enabled: bool = True
    event_churn: bool = False
    set_text_fails: bool = False
    clipboard_fail: bool = False
    adb_input_fail: bool = False
    screencap_fail: bool = False
    virtual_display_supported: bool = True
    wifi_enabled: bool = True
    wifi_ssid: str = "AgentDroidSim"
    clipboard: str = ""
    screen: SimScreenState = field(default_factory=SimScreenState)
    settings: dict[tuple[str, str], str] = field(default_factory=dict)
    notifications: list[dict[str, str]] = field(default_factory=list)
    content_rows: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    installed_packages: set[str] = field(
        default_factory=lambda: {
            "com.artemis.helper",
            "com.example.notes",
            "net.gsantner.markor",
            "de.baumann.browser",
        }
    )
    vfs: dict[str, bytes] = field(default_factory=dict)
    virtual_displays: dict[int, dict[str, Any]] = field(default_factory=dict)
    next_display_id: int = 2
    shell_log: list[str] = field(default_factory=list)
    adb_log: list[list[str]] = field(default_factory=list)
    input_log: list[str] = field(default_factory=list)
    helper_action_log: list[dict[str, Any]] = field(default_factory=list)
    _forwards: dict[str, _TcpForwardProxy] = field(default_factory=dict)
    _servers: list[Any] = field(default_factory=list)
    _threads: list[threading.Thread] = field(default_factory=list)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    helper_port: int = 0
    input_port: int = 0
    fast_port: int = 0
    cdp_port: int = 0
    adbd_port: int = 0

    def __post_init__(self) -> None:
        if not self.settings:
            self.settings = {
                ("global", "window_animation_scale"): "0.0",
                ("global", "transition_animation_scale"): "0.0",
                ("global", "animator_duration_scale"): "0.0",
                ("global", "airplane_mode_on"): "0",
                ("global", "adb_enabled"): "1",
                ("secure", "enabled_accessibility_services"): (
                    "com.artemis.helper/.ArtemisAccessibilityService"
                    if self.helper_enabled
                    else ""
                ),
                ("secure", "accessibility_enabled"): "1" if self.helper_enabled else "0",
                ("system", "font_scale"): "1.0",
                ("system", "user_rotation"): "0",
                ("system", "screen_brightness"): "128",
            }
        if not self.content_rows:
            self.content_rows = {
                "content://settings/system": [
                    {"name": "font_scale", "value": "1.0"},
                    {"name": "screen_brightness", "value": "128"},
                ],
                "content://empty": [],
            }
        self.screen.sync_mutation_event()
        self._start_servers()

    def _start_servers(self) -> None:
        dev = self

        class _ArtemisHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                tok = (self.headers.get("X-Artemis-Token") or "").strip()
                if dev.token and tok != dev.token:
                    self._send_json(401, {"success": False, "error": "Invalid X-Artemis-Token"})
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not dev.helper_enabled:
                    self._send_json(503, {"success": False, "error": "helper disabled"})
                    return
                if not self._check_auth():
                    return
                path = urlparse(self.path).path
                if path == "/ping":
                    self._send_json(
                        200,
                        {
                            "success": True,
                            "authenticated": True,
                            "version_name": "2.4.0",
                            "package": dev.screen.package,
                            "activity": dev.screen.activity,
                        },
                    )
                    return
                if path == "/hierarchy.xml":
                    xml = dev.screen.to_xml().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml; charset=utf-8")
                    self.send_header("Content-Length", str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)
                    return
                if path == "/snapshot":
                    if dev.screencap_fail:
                        self._send_json(500, {"success": False, "error": "snapshot failed"})
                        return
                    png = minimal_png_bytes(1080, 2400) if False else minimal_png_bytes(32, 64)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return
                if path == "/events":
                    if not dev.events_enabled:
                        self._send_json(404, {"success": False, "error": "events disabled"})
                        return
                    with dev._lock:
                        now_ms = int(time.time() * 1000)
                        if dev.event_churn:
                            dev.screen.record_event(now_ms)
                            quiet_ms = 0
                        else:
                            dev.screen.sync_mutation_event(now_ms)
                            quiet_ms = max(0, now_ms - dev.screen.last_event_ms)
                        payload = {
                            "success": True,
                            "event_count": dev.screen.event_count,
                            "last_event_ms": dev.screen.last_event_ms,
                            "quiet_ms": quiet_ms,
                        }
                    self._send_json(200, payload)
                    return
                self._send_json(404, {"success": False, "error": f"Unknown path {path}"})

            def do_POST(self) -> None:  # noqa: N802
                if not dev.helper_enabled:
                    self._send_json(503, {"success": False, "error": "helper disabled"})
                    return
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    self._send_json(400, {"success": False, "error": "invalid json"})
                    return
                cmd = str(body.get("cmd") or "").strip().lower()
                with dev._lock:
                    dev.helper_action_log.append(body)
                    if cmd == "type":
                        if dev.set_text_fails:
                            self._send_json(200, {"success": False, "error": "SET_TEXT failed"})
                            return
                        text = str(body.get("text") or "")
                        key = dev.screen.focused_field_key()
                        if body.get("append"):
                            text = dev.screen.fields.get(key, "") + text
                        dev.screen.set_field(key, text)
                        self._send_json(200, {"success": True, "backend": "helper_set_text"})
                        return
                    if cmd == "click":
                        sel = str(body.get("selector") or body.get("text") or "")
                        dev.screen.handle_click_id(sel.lstrip("#"))
                        self._send_json(200, {"success": True, "backend": "helper_ipc"})
                        return
                    if cmd == "tap":
                        dev.screen.handle_tap_xy(float(body.get("x", 0)), float(body.get("y", 0)))
                        self._send_json(200, {"success": True, "backend": "helper_ipc"})
                        return
                    if cmd == "clipboard":
                        if dev.clipboard_fail:
                            self._send_json(200, {"success": False, "error": "clipboard unavailable"})
                            return
                        dev.clipboard = str(body.get("text") or "")
                        self._send_json(200, {"success": True})
                        return
                    if cmd == "get_clipboard":
                        self._send_json(200, {"success": True, "clipboard": dev.clipboard})
                        return
                    if cmd == "global":
                        act = str(body.get("action") or "").upper()
                        if act == "PASTE":
                            key = dev.screen.focused_field_key()
                            dev.screen.set_field(key, dev.clipboard)
                        elif act == "BACK" and dev.screen.modal_kind not in (None, "stubborn"):
                            dev.screen.modal_kind = None
                            dev.screen.record_event()
                        else:
                            dev.screen.record_event()
                        self._send_json(200, {"success": True, "action": act})
                        return
                    if cmd == "scroll":
                        dev.screen.record_event()
                    self._send_json(200, {"success": True, "cmd": cmd})

        class _InputHandler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                if not dev.input_daemon_enabled:
                    return
                while True:
                    line = self.rfile.readline()
                    if not line:
                        break
                    raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if "\t" not in raw:
                        self.wfile.write(b"ERR malformed\n")
                        self.wfile.flush()
                        continue
                    tok, cmd_line = raw.split("\t", 1)
                    if dev.token and tok != dev.token:
                        self.wfile.write(b"ERR auth\n")
                        self.wfile.flush()
                        continue
                    parts = cmd_line.split("\t")
                    op = parts[0].strip().lower()
                    with dev._lock:
                        dev.input_log.append(cmd_line)
                        if op == "ping":
                            self.wfile.write(b"OK pong\n")
                        elif op == "tap" and len(parts) >= 3:
                            dev.screen.handle_tap_xy(float(parts[1]), float(parts[2]))
                            self.wfile.write(b"OK\n")
                        elif op == "tap_display" and len(parts) >= 4:
                            dev.screen.handle_tap_xy(float(parts[2]), float(parts[3]))
                            self.wfile.write(b"OK\n")
                        elif op in ("long_press", "swipe"):
                            dev.screen.record_event()
                            self.wfile.write(b"OK\n")
                        elif op == "key" and len(parts) >= 2:
                            keycode = parts[1].strip().upper()
                            if keycode in ("KEYCODE_PASTE", "PASTE"):
                                key = dev.screen.focused_field_key()
                                dev.screen.set_field(key, dev.clipboard)
                            elif keycode in ("KEYCODE_ENTER", "ENTER") and dev.screen.screen_name == "login":
                                dev.screen.screen_name = "dashboard"
                                dev.screen.record_event()
                            elif keycode in ("KEYCODE_BACK", "BACK") and dev.screen.modal_kind not in (
                                None,
                                "stubborn",
                            ):
                                dev.screen.modal_kind = None
                                dev.screen.record_event()
                            else:
                                dev.screen.record_event()
                            self.wfile.write(b"OK\n")
                        elif op == "text_b64" and len(parts) >= 2:
                            if dev.input_daemon_enabled and not dev.adb_input_fail:
                                txt = base64.b64decode(parts[1]).decode("utf-8", errors="replace")
                                key = dev.screen.focused_field_key()
                                dev.screen.set_field(key, txt)
                                self.wfile.write(b"OK\n")
                            else:
                                self.wfile.write(b"ERR input_failed\n")
                        else:
                            self.wfile.write(b"OK\n")
                        self.wfile.flush()

        class _FastDumpHandler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                if not dev.fast_dump_enabled:
                    return
                while True:
                    line = self.rfile.readline()
                    if not line:
                        break
                    raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if "\t" not in raw:
                        self.wfile.write(b"ERR malformed\n")
                        self.wfile.flush()
                        continue
                    tok, cmd_line = raw.split("\t", 1)
                    if dev.token and tok != dev.token:
                        self.wfile.write(b"ERR auth\n")
                        self.wfile.flush()
                        continue
                    parts = cmd_line.split("\t")
                    op = parts[0].strip().lower()
                    if op == "ping":
                        self.wfile.write(b"OK pong\n")
                    elif op == "dump":
                        xml = dev.screen.to_xml().encode("utf-8")
                        self.wfile.write(f"OK {len(xml)}\n".encode("ascii") + xml)
                    elif op == "wait_settle":
                        idle_ms = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
                        timeout_ms = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 3000
                        t_start = time.monotonic()
                        start_count = dev.screen.event_count
                        if dev.event_churn:
                            time.sleep(min(timeout_ms / 1000.0, 2.0))
                            elapsed_ms = int((time.monotonic() - t_start) * 1000)
                            self.wfile.write(
                                f"OK 0 {elapsed_ms} {max(20, dev.screen.event_count - start_count)}\n".encode("ascii")
                            )
                        else:
                            deadline = t_start + (timeout_ms / 1000.0)
                            start_wall_ms = int(time.time() * 1000)
                            settled = False
                            delta = 0
                            while True:
                                with dev._lock:
                                    now_ms = int(time.time() * 1000)
                                    dev.screen.sync_mutation_event(now_ms)
                                    ref_ms = max(dev.screen.last_event_ms, start_wall_ms)
                                    quiet = max(0, now_ms - ref_ms)
                                    delta = max(0, dev.screen.event_count - start_count)
                                if quiet >= idle_ms:
                                    settled = True
                                    break
                                if time.monotonic() >= deadline:
                                    break
                                time.sleep(min(0.02, max(0.005, (idle_ms - quiet) / 1000.0)))
                            elapsed_ms = int((time.monotonic() - t_start) * 1000)
                            self.wfile.write(f"OK {1 if settled else 0} {elapsed_ms} {delta}\n".encode("ascii"))
                    else:
                        self.wfile.write(b"ERR unknown\n")
                    self.wfile.flush()

        class _CdpHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                upgrade = (self.headers.get("Upgrade") or "").lower()
                if upgrade == "websocket":
                    key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
                    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
                    self.send_response(101, "Switching Protocols")
                    self.send_header("Upgrade", "websocket")
                    self.send_header("Connection", "Upgrade")
                    self.send_header("Sec-WebSocket-Accept", accept)
                    self.end_headers()
                    while True:
                        frame = _ws_read_frame(self.connection)
                        if frame is None:
                            break
                        opcode, payload = frame
                        if opcode == 0x8:
                            break
                        if opcode != 0x1:
                            continue
                        try:
                            req = json.loads(payload.decode("utf-8"))
                        except json.JSONDecodeError:
                            continue
                        rid = req.get("id", 1)
                        method = req.get("method", "")
                        if method == "DOM.getDocument":
                            res = {
                                "id": rid,
                                "result": {
                                    "root": {
                                        "nodeId": 1,
                                        "nodeName": "#document",
                                        "children": [
                                            {"nodeId": idx + 10, "nodeName": el["tag"].upper(), "attributes": ["id", el["id"]]}
                                            for idx, el in enumerate(dev.screen.cdp_targets())
                                        ],
                                    }
                                },
                            }
                        else:
                            res = {"id": rid, "result": {"result": {"type": "string", "value": json.dumps(dev.screen.cdp_targets())}}}
                        _ws_send_text(self.connection, json.dumps(res))
                    return

                path = urlparse(self.path).path
                if path in ("/json", "/json/list"):
                    pages = [
                        {
                            "id": "page1",
                            "type": "page",
                            "title": "Hybrid Form",
                            "url": "https://example.test/form",
                            "webSocketDebuggerUrl": f"ws://127.0.0.1:{dev.cdp_port}/devtools/page/page1",
                        }
                    ]
                    raw = json.dumps(pages).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        class _AdbdHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    self.request.recv(64)
                    hdr = struct.pack("<6I", 0x4E584E43, 0x01000001, 256 * 1024, 0, 0, 0x4E584E43 ^ 0xFFFFFFFF)
                    self.request.sendall(hdr)
                except OSError:
                    pass

        for attr, cls, args in (
            ("helper_port", _ThreadingHttpServer, (_ArtemisHandler,)),
            ("input_port", _ThreadingTcpServer, (_InputHandler,)),
            ("fast_port", _ThreadingTcpServer, (_FastDumpHandler,)),
            ("cdp_port", _ThreadingHttpServer, (_CdpHandler,)),
            ("adbd_port", _ThreadingTcpServer, (_AdbdHandler,)),
        ):
            srv = cls(("127.0.0.1", 0), *args)
            setattr(self, attr, int(srv.server_address[1]))
            self._servers.append(srv)
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            t.start()
            self._threads.append(t)

    def create_forward(self, remote_spec: str) -> int:
        with self._lock:
            existing = self._forwards.get(remote_spec)
            if existing is not None:
                return existing.local_port
            if remote_spec == "tcp:18888":
                target = self.helper_port
            elif remote_spec == "tcp:18889":
                target = self.input_port
            elif remote_spec == "tcp:18890":
                target = self.fast_port
            elif remote_spec.startswith("localabstract:webview_devtools_remote_"):
                target = self.cdp_port
            else:
                target = self.helper_port
            proxy = _TcpForwardProxy(target)
            self._forwards[remote_spec] = proxy
            return proxy.local_port

    def list_forwards(self) -> list[tuple[int, str]]:
        with self._lock:
            return [(p.local_port, rem) for rem, p in self._forwards.items()]

    def kill_forward(self, remote_spec: str) -> int | None:
        with self._lock:
            proxy = self._forwards.pop(remote_spec, None)
        if proxy is not None:
            port = proxy.local_port
            proxy.close()
            return port
        return None

    def remove_forward_by_local(self, local_port: int) -> None:
        with self._lock:
            target_key = next((k for k, v in self._forwards.items() if v.local_port == local_port), None)
            if target_key is not None:
                proxy = self._forwards.pop(target_key)
                proxy.close()

    def close(self) -> None:
        with self._lock:
            for proxy in self._forwards.values():
                proxy.close()
            self._forwards.clear()
        for srv in self._servers:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        self._servers.clear()

    def _exec_single_shell(self, cmd: str) -> str:
        c = cmd.strip()
        if not c or c == "true":
            return ""
        # Strip redirection noise
        c_clean = re.sub(r"\s*2>/dev/null", "", c)
        c_clean = re.sub(r"\s*>/dev/null\s*2>&1", "", c_clean)
        c_clean = re.sub(r"\s*\|\|\s*true\s*$", "", c_clean).strip()

        if c_clean == "id -u":
            return "0" if self.is_root else "2000"
        if c_clean == "cat /proc/sys/kernel/random/boot_id":
            return self.boot_id
        if c_clean.startswith("getprop "):
            prop = c_clean.split(None, 1)[1].strip()
            props = {
                "ro.build.fingerprint": self.fingerprint,
                "ro.build.version.sdk": str(self.sdk_level),
                "ro.product.model": "SimRedroid" if self.is_redroid else "SimPixel",
                "ro.product.name": "redroid_x86_64" if self.is_redroid else "sim_pixel",
                "ro.boot.redroid_width": "1080" if self.is_redroid else "",
                "ro.hardware": "redroid" if self.is_redroid else "ranchu",
                "ro.boot.hardware": "redroid" if self.is_redroid else "qcom",
                "ro.build.characteristics": "tablet" if self.is_redroid else "default",
                "ro.debuggable": "1" if (self.is_root or self.allow_root_elevation) else "0",
                "ro.secure": "0" if (self.is_root or self.allow_root_elevation) else "1",
                "sys.boot_completed": "1",
                "ro.kernel.qemu": "1" if self.is_redroid else "0",
            }
            return props.get(prop, "")
        if c_clean == "wm size":
            return "Physical size: 1080x2400"
        if c_clean == "ime list -s":
            return "com.android.inputmethod.latin/.LatinIME"
        if "dumpsys input" in c_clean:
            return "Device 1: VirtualTouch\nSources: 0x00001002"
        if "dumpsys window displays" in c_clean:
            return f"  mCurrentFocus=Window{{101 u0 {self.screen.package}/{self.screen.activity}}}"
        if "dumpsys display" in c_clean:
            lines = ["Display 0 (HWC): DisplayDeviceInfo{\"Built-in Screen\"} 1080 x 2400"]
            for did, meta in sorted(self.virtual_displays.items()):
                lines.append(f"Display {did} (VIRTUAL): DisplayDeviceInfo{{\"{meta.get('name', 'agentdroid')}\"}} {meta.get('width', 1080)} x {meta.get('height', 2400)}")
            return "\n".join(lines)
        if "dumpsys battery" in c_clean:
            return "  level: 87\n  status: 2\n  powered: true"
        if "dumpsys wifi" in c_clean or "cmd wifi status" in c_clean:
            if self.wifi_enabled:
                return f'Wi-Fi is enabled\nmWifiInfo SSID: "{self.wifi_ssid}"'
            return "Wi-Fi is disabled"
        if "dumpsys notification" in c_clean:
            out_lines: list[str] = []
            for idx, n in enumerate(self.notifications):
                out_lines.append(
                    f"NotificationRecord(0x{idx + 1:x}: pkg={n.get('package', 'com.msg.app')})\n"
                    f"  android.title=String ({n.get('title', '')})\n"
                    f"  android.text=String ({n.get('text', '')})"
                )
            return "\n".join(out_lines)
        if "pm list packages -3" in c_clean:
            return "\n".join(f"package:{p}" for p in sorted(self.installed_packages))
        if c_clean.startswith("pm path "):
            pkg = c_clean.split(None, 2)[2].strip()
            return f"package:/data/app/{pkg}/base.apk" if pkg in self.installed_packages else ""
        if "cmd package query-activities" in c_clean:
            return "\n".join(
                [
                    "net.gsantner.markor/.activity.MainActivity",
                    "com.example.notes/.MainActivity",
                    "de.baumann.browser/.activity.BrowserActivity",
                    "com.android.settings/.Settings",
                ]
            )
        if "cmd package resolve-activity" in c_clean:
            pkg = c_clean.split()[-1]
            if pkg == "net.gsantner.markor":
                return "net.gsantner.markor/.activity.MainActivity"
            return f"{pkg}/.MainActivity"
        if c_clean.startswith("settings get "):
            parts = c_clean.split()
            if len(parts) >= 4:
                if (parts[2], parts[3]) == ("secure", "default_input_method"):
                    return "com.android.inputmethod.latin/.LatinIME"
                return self.settings.get((parts[2], parts[3]), "null")
        if c_clean.startswith("settings put "):
            parts = c_clean.split(None, 4)
            if len(parts) >= 5:
                self.settings[(parts[2], parts[3])] = parts[4]
                return ""
        if c_clean.startswith("content query"):
            m = re.search(r"--uri\s+([^\s]+)", c_clean)
            uri = m.group(1) if m else ""
            rows = self.content_rows.get(uri)
            if not rows:
                return "No result found."
            return "\n".join(
                f"Row: {idx} " + ", ".join(f"{k}={v}" for k, v in row.items())
                for idx, row in enumerate(rows)
            )
        if c_clean.startswith("cmd clipboard get-primary-clip"):
            if self.clipboard_fail:
                return "No shell command"
            return self.clipboard
        if c_clean.startswith("cmd clipboard set-primary-clip "):
            if self.clipboard_fail:
                return "No shell command"
            val = c_clean[len("cmd clipboard set-primary-clip ") :].strip()
            if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
                val = val[1:-1]
            self.clipboard = val.replace("'\\''", "'")
            return ""
        if c_clean == "cat /sdcard/.agentdroid_clip":
            return "" if self.clipboard_fail else self.clipboard
        if c_clean == "cat /proc/net/unix":
            if self.screen.screen_name == "webview" and self.screen.webview_debuggable:
                return "00000000: 00000002 00000000 00010000 0001 01 12345 @webview_devtools_remote_4242"
            return "00000000: 00000002 00000000 00010000 0001 01 10000 @zygote"
        if c_clean.startswith("am broadcast") and "SET_TOKEN" in c_clean:
            m = re.search(r"--es\s+token\s+([^\s]+)", c_clean)
            if m:
                self.token = m.group(1).strip("'\"")
            return "Broadcast completed: result=0"
        if c_clean.startswith("am start"):
            if "net.gsantner.markor" in c_clean:
                self.screen.package = "net.gsantner.markor"
                self.screen.activity = ".activity.MainActivity"
                self.screen.screen_name = "markor_list"
            elif "com.android.settings" in c_clean:
                self.screen.package = "com.android.settings"
                self.screen.activity = ".Settings"
                self.screen.screen_name = "settings_display"
            elif "de.baumann.browser" in c_clean:
                self.screen.package = "de.baumann.browser"
                self.screen.activity = ".activity.BrowserActivity"
                self.screen.screen_name = "webview"
            self.screen.record_event()
            return f"Starting: Intent {{ {c_clean} }}\nStatus: ok"
        if c_clean.startswith("am force-stop"):
            return ""
        if c_clean.startswith("input "):
            if self.adb_input_fail:
                return "Error: input injection failed"
            self.input_log.append(c_clean)
            if c_clean.startswith("input text "):
                raw_txt = c_clean[len("input text ") :].strip().strip("'\"")
                raw_txt = raw_txt.replace("%s", " ")
                key = self.screen.focused_field_key()
                self.screen.set_field(key, raw_txt)
            elif c_clean.startswith("input keyevent "):
                kc = c_clean.split()[-1].upper()
                if "PASTE" in kc:
                    key = self.screen.focused_field_key()
                    self.screen.set_field(key, self.clipboard)
                else:
                    self.screen.record_event()
            else:
                self.screen.record_event()
            return ""
        if c_clean.startswith("cat /sdcard/agentdroid_ui.xml"):
            return self.screen.to_xml()
        if "virtual-display" in c_clean or "create-virtual-display" in c_clean:
            if not self.virtual_display_supported:
                return "SecurityException: Creating virtual display requires CAPTURE_VIDEO_OUTPUT"
            did = self.next_display_id
            self.next_display_id += 1
            self.virtual_displays[did] = {"name": "agentdroid", "width": 1080, "height": 2400}
            return f"display_id={did}"
        return ""

    def exec_shell(self, command: str) -> str:
        with self._lock:
            self.shell_log.append(command)
            if "__FP__=" in command and "__SDK__=" in command:
                artemis_pkg = (
                    "package:/data/app/com.artemis.helper/base.apk"
                    if "com.artemis.helper" in self.installed_packages
                    else ""
                )
                displays = ['DisplayDeviceInfo{"Built-in Screen"};mDisplayId=0']
                for did, meta in sorted(self.virtual_displays.items()):
                    displays.append(
                        f'DisplayDeviceInfo{{"{meta.get("name", "agentdroid")}"}};mDisplayId={did}'
                    )
                return "\n".join(
                    [
                        f"__FP__={self.fingerprint}",
                        f"__SDK__={self.sdk_level}",
                        f"__UID__={'0' if self.is_root else '2000'}",
                        f"__DBG__={'1' if (self.is_root or self.allow_root_elevation) else '0'}",
                        f"__SEC__={'0' if (self.is_root or self.allow_root_elevation) else '1'}",
                        f"__HW__={'redroid' if self.is_redroid else 'ranchu'}",
                        f"__BHW__={'redroid' if self.is_redroid else 'qcom'}",
                        f"__RDR__={'1080' if self.is_redroid else ''}",
                        f"__PROD__={'redroid_x86_64' if self.is_redroid else 'sim_pixel'}",
                        f"__CHARS__={'tablet' if self.is_redroid else 'default'}",
                        f"__UINPUT__={'1' if self.has_uinput else '0'}",
                        f"__ARTEMIS_PKG__={artemis_pkg}",
                        f"__ACC_SVCS__={self.settings.get(('secure', 'enabled_accessibility_services'), '')}",
                        f"__ACC_ON__={self.settings.get(('secure', 'accessibility_enabled'), '0')}",
                        f"__INP_DEX__={'1' if self.input_daemon_enabled else '0'}",
                        f"__INP_PID__={'1' if self.input_daemon_enabled else '0'}",
                        "__IME__=com.android.inputmethod.latin/.LatinIME",
                        "__WMSIZE__=Physical size: 1080x2400",
                        f"__DISPLAYS__={';'.join(displays)}",
                    ]
                )
            if "ro.debuggable" in command and "ro.secure" in command and "printf" in command:
                dbg = "1" if (self.is_root or self.allow_root_elevation) else "0"
                sec = "0" if (self.is_root or self.allow_root_elevation) else "1"
                return f"{dbg}\n{sec}"
            if 'printf "%s\\n%s\\n%s\\n"' in command or "settings get global window_animation_scale" in command:
                if "enabled_accessibility_services" in command:
                    return "\n".join(
                        [
                            self.settings.get(("global", "window_animation_scale"), "0.0"),
                            self.settings.get(("secure", "enabled_accessibility_services"), ""),
                            self.settings.get(("secure", "accessibility_enabled"), "0"),
                        ]
                    )
            if "logcat -d -b crash" in command:
                return "__AGENTDROID_ANR_SEP__"
            if 'boot=$(getprop sys.boot_completed)' in command:
                return "BOOT=1\npackage:/system/framework/framework-res.apk"
            if "echo -n" in command and "/sdcard/.agentdroid_clip" in command:
                m = re.search(r"echo -n '([^']*)' > /sdcard/\.agentdroid_clip", command)
                if m and not self.clipboard_fail:
                    self.clipboard = m.group(1)
                return ""
            if command.startswith("for p in ") or "settings put global window_animation_scale" in command:
                self.settings[("global", "window_animation_scale")] = "0.0"
                self.settings[("secure", "enabled_accessibility_services")] = (
                    "com.artemis.helper/.ArtemisAccessibilityService"
                )
                self.settings[("secure", "accessibility_enabled")] = "1"
                return ""
            outputs: list[str] = []
            for part in command.split(";"):
                res = self._exec_single_shell(part)
                if res:
                    outputs.append(res)
            return "\n".join(outputs)


def _adb_pkt(payload: str) -> bytes:
    data = payload.encode("utf-8")
    return f"{len(data):04x}".encode("ascii") + data


class SimulatedCluster:
    """Isolated multi-device E2E cluster with fake ADB SmartSocket server, HTTP control, and PATH shims."""

    def __init__(self, devices: list[SimDevice] | None = None) -> None:
        self._devices: dict[str, SimDevice] = {}
        self._init_devices = devices or [SimDevice(serial="sim-redroid-30", is_root=True, sdk_level=30)]
        self._tmpdir_obj = None
        self.root_dir: Path | None = None
        self.bin_dir: Path | None = None
        self.home_dir: Path | None = None
        self.profiles_dir: Path | None = None
        self.app_cards_dir: Path | None = None
        self.adb_server_port: int = 0
        self.ctl_port: int = 0
        self._adb_srv: _ThreadingTcpServer | None = None
        self._ctl_srv: _ThreadingHttpServer | None = None
        self.scrcpy_log_path: Path | None = None

    def __enter__(self) -> SimulatedCluster:
        import tempfile

        self._tmpdir_obj = tempfile.TemporaryDirectory(prefix="agentdroid_e2e_")
        self.root_dir = Path(self._tmpdir_obj.name)
        self.bin_dir = self.root_dir / "bin"
        self.home_dir = self.root_dir / "home"
        self.profiles_dir = self.root_dir / "profiles"
        self.app_cards_dir = self.root_dir / "app_cards"
        self.scrcpy_log_path = self.root_dir / "scrcpy.log"
        for d in (self.bin_dir, self.home_dir, self.profiles_dir, self.app_cards_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Install executable PATH shims (`adb`, `scrcpy`, `notify-send`)
        adb_shim = self.bin_dir / "adb"
        adb_shim.write_text((FIXTURES_DIR / "fake_adb.py").read_text(encoding="utf-8"), encoding="utf-8")
        adb_shim.chmod(0o755)
        for name in ("scrcpy", "notify-send"):
            p = self.bin_dir / name
            p.write_text((FIXTURES_DIR / "fake_scrcpy.py").read_text(encoding="utf-8"), encoding="utf-8")
            p.chmod(0o755)

        for dev in self._init_devices:
            self._devices[dev.serial] = dev

        self._start_adb_and_ctl_servers()
        return self

    def __exit__(self, *args: object) -> None:
        for srv in (self._adb_srv, self._ctl_srv):
            if srv is not None:
                try:
                    srv.shutdown()
                except Exception:
                    pass
                try:
                    srv.server_close()
                except Exception:
                    pass
        for dev in self._devices.values():
            dev.close()
        if self._tmpdir_obj is not None:
            self._tmpdir_obj.cleanup()

    def get_device(self, serial: str) -> SimDevice:
        return self._devices[serial]

    def _first_connected(self) -> SimDevice | None:
        for d in self._devices.values():
            if d.connected:
                return d
        return None

    def _start_adb_and_ctl_servers(self) -> None:
        cluster = self

        class _SmartSocketHandler(socketserver.BaseRequestHandler):
            @staticmethod
            def _read_exact(sock: socket.socket, n: int) -> bytes:
                buf = bytearray()
                while len(buf) < n:
                    chunk = sock.recv(n - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                return bytes(buf)

            def _read_packet(self) -> str | None:
                hdr = self._read_exact(self.request, 4)
                if len(hdr) < 4:
                    return None
                n = int(hdr.decode("ascii"), 16)
                if n <= 0:
                    return ""
                return self._read_exact(self.request, n).decode("utf-8", errors="replace")

            def _fail(self, msg: str) -> None:
                self.request.sendall(b"FAIL" + _adb_pkt(msg))

            def handle(self) -> None:
                cmd = self._read_packet()
                if cmd is None:
                    return
                if cmd == "host:version":
                    self.request.sendall(b"OKAY" + _adb_pkt("0029"))
                    return
                if cmd in ("host:devices", "host:devices-l"):
                    lines: list[str] = []
                    for idx, dev in enumerate(cluster._devices.values()):
                        if not dev.connected:
                            continue
                        if cmd == "host:devices-l":
                            lines.append(
                                f"{dev.serial}          device product:sim model:SimAndroid transport_id:{idx + 1}"
                            )
                        else:
                            lines.append(f"{dev.serial}\tdevice")
                    body = "\n".join(lines) + ("\n" if lines else "")
                    self.request.sendall(b"OKAY" + _adb_pkt(body))
                    return
                if cmd.startswith("host-serial:") and cmd.endswith(":get-state"):
                    serial = cmd[len("host-serial:") : -len(":get-state")]
                    dev = cluster._devices.get(serial)
                    if dev and dev.connected:
                        self.request.sendall(b"OKAY" + _adb_pkt("device"))
                    else:
                        self._fail(f"device '{serial}' not found")
                    return
                if cmd.startswith("host-serial:") and cmd.endswith(":list-forward"):
                    serial = cmd[len("host-serial:") : -len(":list-forward")]
                    dev = cluster._devices.get(serial)
                    if not dev or not dev.connected:
                        self._fail(f"device '{serial}' not found")
                        return
                    lines = [f"{serial} tcp:{loc} {rem}" for loc, rem in dev.list_forwards()]
                    body = "\n".join(lines) + ("\n" if lines else "")
                    self.request.sendall(b"OKAY" + _adb_pkt(body))
                    return
                if cmd.startswith("host-serial:") and ":forward:" in cmd:
                    rest = cmd[len("host-serial:") :]
                    serial, fwd = rest.split(":forward:", 1)
                    dev = cluster._devices.get(serial)
                    if not dev or not dev.connected:
                        self._fail(f"device '{serial}' not found")
                        return
                    remote_spec = fwd.split(";", 1)[1] if ";" in fwd else fwd
                    port = dev.create_forward(remote_spec)
                    self.request.sendall(b"OKAYOKAY" + _adb_pkt(str(port)))
                    return
                if cmd.startswith("host:transport:"):
                    serial = cmd[len("host:transport:") :]
                    dev = cluster._devices.get(serial)
                    if not dev or not dev.connected:
                        self._fail(f"device '{serial}' not found")
                        return
                    self.request.sendall(b"OKAY")
                    sub = self._read_packet()
                    if sub is None:
                        return
                    if sub.startswith("shell:"):
                        self.request.sendall(b"OKAY")
                        out = dev.exec_shell(sub[len("shell:") :])
                        if out:
                            self.request.sendall((out + "\n").encode("utf-8"))
                        return
                    self._fail(f"unsupported transport cmd: {sub}")
                    return
                self._fail(f"unknown cmd: {cmd}")

        class _CtlHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                argv: list[str] = list(body.get("argv") or [])
                res = cluster._handle_adb_cli(argv)
                raw = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._adb_srv = _ThreadingTcpServer(("127.0.0.1", 0), _SmartSocketHandler)
        self.adb_server_port = int(self._adb_srv.server_address[1])
        threading.Thread(target=self._adb_srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

        self._ctl_srv = _ThreadingHttpServer(("127.0.0.1", 0), _CtlHandler)
        self.ctl_port = int(self._ctl_srv.server_address[1])
        threading.Thread(target=self._ctl_srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def _handle_adb_cli(self, argv: list[str]) -> dict[str, Any]:
        args = list(argv)
        serial: str | None = None
        if len(args) >= 2 and args[0] == "-s":
            serial = args[1]
            args = args[2:]

        dev = self._devices.get(serial) if serial else self._first_connected()
        if dev is not None:
            dev.adb_log.append(list(argv))

        if not args or args[0] == "start-server":
            return {"returncode": 0, "stdout": "", "stderr": ""}
        if args[0] == "devices":
            long_fmt = "-l" in args
            lines = ["List of devices attached"]
            for idx, d in enumerate(self._devices.values()):
                if not d.connected:
                    continue
                if long_fmt:
                    lines.append(f"{d.serial} device product:sim model:SimAndroid transport_id:{idx + 1}")
                else:
                    lines.append(f"{d.serial}\tdevice")
            return {"returncode": 0, "stdout": "\n".join(lines) + "\n", "stderr": ""}
        if args[0] == "connect" and len(args) >= 2:
            target = args[1]
            if target in self._devices:
                self._devices[target].connected = True
                return {"returncode": 0, "stdout": f"connected to {target}\n", "stderr": ""}
            return {"returncode": 1, "stdout": "", "stderr": f"unable to connect to {target}\n"}
        if args[0] == "disconnect" and len(args) >= 2:
            target = args[1]
            if target in self._devices:
                self._devices[target].connected = False
            return {"returncode": 0, "stdout": f"disconnected {target}\n", "stderr": ""}
        if dev is None or not dev.connected:
            return {"returncode": 1, "stdout": "", "stderr": f"error: device '{serial}' not found\n"}

        sub = args[0]
        if sub == "get-state":
            return {"returncode": 0, "stdout": "device\n", "stderr": ""}
        if sub == "root":
            if dev.is_root or dev.allow_root_elevation:
                dev.is_root = True
                return {"returncode": 0, "stdout": "restarting adbd as root\n", "stderr": ""}
            return {"returncode": 1, "stdout": "adbd cannot run as root in production builds\n", "stderr": ""}
        if sub == "shell":
            cmd = " ".join(args[1:]) if len(args) > 1 else ""
            return {"returncode": 0, "stdout": dev.exec_shell(cmd) + "\n", "stderr": ""}
        if sub == "exec-out" and args[1:3] == ["screencap", "-p"]:
            if dev.screencap_fail:
                return {"returncode": 1, "stdout": "", "stderr": "screencap failed\n"}
            png = minimal_png_bytes(32, 64)
            return {"returncode": 0, "stdout_b64": base64.b64encode(png).decode("ascii"), "stderr": ""}
        if sub == "forward":
            if "--list" in args:
                lines = [f"{dev.serial} tcp:{loc} {rem}" for loc, rem in dev.list_forwards()]
                return {"returncode": 0, "stdout": "\n".join(lines) + ("\n" if lines else ""), "stderr": ""}
            if "--remove" in args and len(args) >= 3:
                rem_arg = args[2]
                if rem_arg.startswith("tcp:") and rem_arg[4:].isdigit():
                    dev.remove_forward_by_local(int(rem_arg[4:]))
                return {"returncode": 0, "stdout": "", "stderr": ""}
            if len(args) >= 3 and args[1] == "tcp:0":
                port = dev.create_forward(args[2])
                return {"returncode": 0, "stdout": f"{port}\n", "stderr": ""}
        if sub == "push" and len(args) >= 3:
            src, dst = Path(args[1]), args[2]
            if src.is_file():
                dev.vfs[dst] = src.read_bytes()
                return {"returncode": 0, "stdout": "1 file pushed.\n", "stderr": ""}
            return {"returncode": 1, "stdout": "", "stderr": f"cannot stat '{src}'\n"}
        if sub == "pull" and len(args) >= 3:
            src, dst = args[1], Path(args[2])
            if src in dev.vfs:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(dev.vfs[src])
                return {"returncode": 0, "stdout": "1 file pulled.\n", "stderr": ""}
            return {"returncode": 1, "stdout": "", "stderr": f"remote object '{src}' does not exist\n"}
        if sub == "install":
            apk_arg = args[-1]
            pkg_guess = Path(apk_arg).stem.split("_")[0]
            if "." in pkg_guess:
                dev.installed_packages.add(pkg_guess)
            return {"returncode": 0, "stdout": "Success\n", "stderr": ""}
        if sub == "logcat":
            return {"returncode": 0, "stdout": "", "stderr": ""}
        return {"returncode": 0, "stdout": shlex.join(args) + "\n", "stderr": ""}

    def env(self, *, include_token: bool = True, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Build an isolated subprocess environment (ADB_BIN intentionally omitted)."""
        assert self.bin_dir and self.home_dir and self.profiles_dir and self.app_cards_dir
        out = dict(os.environ)
        out.pop("ADB_BIN", None)
        out.pop("AGENTDROID_SAFE_MODE", None)
        out.pop("AGENTDROID_SHELL_ALLOWLIST", None)
        out.pop("AGENTDROID_NO_RUST", None)
        out["PATH"] = f"{self.bin_dir}:{out.get('PATH', '')}"
        out["ANDROID_ADB_SERVER_PORT"] = str(self.adb_server_port)
        out["ADB_SERVER_PORT"] = str(self.adb_server_port)
        out["AGENTDROID_SIM_CTL_URL"] = f"http://127.0.0.1:{self.ctl_port}"
        out["AGENTDROID_SIM_SCRCPY_LOG"] = str(self.scrcpy_log_path)
        out["HOME"] = str(self.home_dir)
        out["AGENTDROID_PROFILES_DIR"] = str(self.profiles_dir)
        out["AGENTDROID_APP_CARDS_DIR"] = str(self.app_cards_dir)
        out["AGENTDROID_NO_DAEMON"] = "1"
        out["DISPLAY"] = ":99"
        if include_token:
            first = self._init_devices[0]
            out["AGENTDROID_HELPER_TOKEN"] = first.token
        else:
            out.pop("AGENTDROID_HELPER_TOKEN", None)
        if extra:
            out.update(extra)
        return out

    @contextmanager
    def activated_env(
        self,
        *,
        include_token: bool = True,
        extra: dict[str, str] | None = None,
    ) -> Iterator[dict[str, str]]:
        """Temporarily apply isolated cluster env to ``os.environ`` for in-process public API calls."""
        def _reset_inproc() -> None:
            try:
                from agentdroid import adb as adb_mod
                from agentdroid import rust_bridge

                if hasattr(rust_bridge, "close_all_workers"):
                    rust_bridge.close_all_workers()
                else:
                    rust_bridge.get_worker().close()
                if hasattr(adb_mod, "clear_session_cache"):
                    adb_mod.clear_session_cache()
            except Exception:
                pass

        new_env = self.env(include_token=include_token, extra=extra)
        old_env = dict(os.environ)
        _reset_inproc()
        try:
            os.environ.clear()
            os.environ.update(new_env)
            yield new_env
        finally:
            _reset_inproc()
            os.environ.clear()
            os.environ.update(old_env)
