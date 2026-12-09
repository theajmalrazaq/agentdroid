"""Comprehensive P0/M2 unit & integration tests for universal transport, DeviceProfile,
per-serial isolation, event-driven settle waiting, and 3-tier Unicode text input.
"""

from __future__ import annotations

import base64
import gc
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import MagicMock, patch
import warnings

from agentdroid import daemon as daemon_mod
from agentdroid import rust_bridge
from agentdroid.adb import (
    AdbDevice,
    DeviceProfile,
    clear_session_cache,
    compute_set_text_quirks,
    get_profiles_dir,
    load_cached_profile,
    sanitize_serial,
    save_cached_profile,
)
from agentdroid.helper import (
    DEVICE_PORT,
    FAST_DUMP_PORT,
    INPUT_DAEMON_PORT,
    AccessibilityHelperClient,
    _FORWARD_LOCK,
    _FORWARD_REGISTRY,
    get_or_create_helper_token,
    invalidate_forward_cache,
)
from agentdroid.pipeline import PipelineSpec


def _record_shell_calls(sink: list[str]) -> MagicMock:
    def _side_effect(cmd: str, *, timeout: float = 30.0) -> str:
        sink.append(cmd)
        return ""

    return MagicMock(side_effect=_side_effect)


class TestDeviceProfileAndCaching(unittest.TestCase):
    def setUp(self) -> None:
        clear_session_cache()

    def tearDown(self) -> None:
        clear_session_cache()

    def test_sanitize_serial_and_set_text_quirks(self) -> None:
        self.assertEqual(sanitize_serial("127.0.0.1:5555"), "127.0.0.1_5555")
        self.assertEqual(sanitize_serial("emulator-5554"), "emulator-5554")
        self.assertEqual(sanitize_serial("R58M123/ABC"), "R58M123_ABC")
        self.assertEqual(sanitize_serial(".."), "default")
        self.assertEqual(sanitize_serial(""), "default")

        q19 = compute_set_text_quirks(19)
        self.assertTrue(q19["set_text_unsupported"])
        self.assertTrue(q19["needs_focus_before_set_text"])

        q23 = compute_set_text_quirks(23)
        self.assertFalse(q23["set_text_unsupported"])
        self.assertTrue(q23["needs_focus_before_set_text"])

        q33 = compute_set_text_quirks(33)
        self.assertFalse(q33["set_text_unsupported"])
        self.assertFalse(q33["needs_focus_before_set_text"])

    def test_probe_profile_disk_cache_hit_and_fingerprint_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"AGENTDROID_PROFILES_DIR": td}
        ):
            self.assertEqual(get_profiles_dir(), Path(td))

            probe_out_v1 = "\n".join(
                [
                    "__FP__=google/panther/panther:14/AP2A:user/release-keys",
                    "__SDK__=34",
                    "__UID__=2000",
                    "__DBG__=0",
                    "__SEC__=1",
                    "__HW__=tensor",
                    "__BHW__=panther",
                    "__RDR__=",
                    "__PROD__=panther",
                    "__CHARS__=nosdcard",
                    "__UINPUT__=0",
                    "__ARTEMIS_PKG__=package:/data/app/com.artemis.helper/base.apk",
                    "__ACC_SVCS__=com.artemis.helper/.ArtemisAccessibilityService",
                    "__ACC_ON__=1",
                    "__INP_DEX__=1",
                    "__INP_PID__=1",
                    "__IME__=com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME",
                    "__WMSIZE__=Physical size: 1080x2400",
                    "__DISPLAYS__=DisplayDeviceInfo{mDisplayId=0};DisplayId=2",
                ]
            )
            adb1: Any = AdbDevice("R58M123ABC", use_rust=False)
            adb1.shell = MagicMock(return_value=probe_out_v1)

            p1 = adb1.probe_profile()
            self.assertEqual(p1.serial, "R58M123ABC")
            self.assertEqual(p1.sdk_level, 34)
            self.assertFalse(p1.is_root)
            self.assertFalse(p1.is_redroid)
            self.assertFalse(p1.has_uinput)
            self.assertTrue(p1.has_artemis)
            self.assertTrue(p1.has_input_daemon)
            self.assertEqual(p1.display_ids, [0, 2])
            self.assertEqual(p1.ime_package, "com.google.android.inputmethod.latin")
            self.assertEqual(p1.screen_size, (1080, 2400))
            self.assertFalse(p1.set_text_quirks["set_text_unsupported"])
            self.assertTrue((Path(td) / "R58M123ABC.json").is_file())

            loaded = load_cached_profile("R58M123ABC")
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.fingerprint, p1.fingerprint)

            # Clear in-memory cache; fresh AdbDevice should hit disk cache after lightweight fp check
            clear_session_cache()
            adb2: Any = AdbDevice("R58M123ABC", use_rust=False)
            adb2.shell = MagicMock(
                return_value="google/panther/panther:14/AP2A:user/release-keys"
            )
            p2 = adb2.probe_profile()
            self.assertEqual(p2.fingerprint, p1.fingerprint)
            self.assertEqual(adb2.shell.call_count, 1)
            self.assertIn("getprop ro.build.fingerprint", adb2.shell.call_args.args[0])

            # Fingerprint mismatch invalidates disk cache and forces a full re-probe
            clear_session_cache()
            probe_out_v2 = probe_out_v1.replace("AP2A", "AP3A").replace("__SDK__=34", "__SDK__=35")
            adb3: Any = AdbDevice("R58M123ABC", use_rust=False)
            adb3.shell = MagicMock(
                side_effect=[
                    "google/panther/panther:15/AP3A:user/release-keys",
                    probe_out_v2,
                ]
            )
            p3 = adb3.probe_profile()
            self.assertEqual(p3.sdk_level, 35)
            self.assertIn("AP3A", p3.fingerprint)
            self.assertEqual(adb3.shell.call_count, 2)

            # refresh=True bypasses memory & disk cache
            adb3.shell = MagicMock(return_value=probe_out_v2)
            p4 = adb3.probe_profile(refresh=True)
            self.assertEqual(p4.sdk_level, 35)
            adb3.shell.assert_called_once()


class TestNonRootAndSessionCaching(unittest.TestCase):
    def setUp(self) -> None:
        clear_session_cache()

    def tearDown(self) -> None:
        clear_session_cache()

    def test_ensure_root_skips_stock_non_debuggable_device(self) -> None:
        adb: Any = AdbDevice("stock-phone", use_rust=False)
        adb.shell = MagicMock(side_effect=["2000", "0\n1"])
        adb.run_adb = MagicMock()

        with patch("time.sleep") as mock_sleep:
            self.assertFalse(adb.ensure_root())
        adb.run_adb.assert_not_called()
        mock_sleep.assert_not_called()

    def test_provision_silent_non_root_skips_script_and_root_cmds(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"AGENTDROID_PROFILES_DIR": td}
        ):
            adb: Any = AdbDevice("stock-pixel", use_rust=False)
            adb.connect = MagicMock(return_value=True)
            adb.is_provisioned_silent = MagicMock(return_value=False)
            adb.wait_for_boot = MagicMock(return_value=True)
            adb.is_package_installed = MagicMock(return_value=True)
            adb.ensure_root = MagicMock(side_effect=AssertionError("ensure_root must not run"))
            adb.run_adb = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

            non_root_profile = DeviceProfile(
                serial="stock-pixel",
                fingerprint="google/oriole:14/UQ1A:user/release-keys",
                sdk_level=34,
                is_root=False,
                is_redroid=False,
            )
            adb.probe_profile = MagicMock(return_value=non_root_profile)
            shell_cmds: list[str] = []
            adb.shell = _record_shell_calls(shell_cmds)

            with patch("subprocess.run") as mock_subproc, patch(
                "agentdroid.helper.AccessibilityHelperClient"
            ) as mock_helper_cls:
                helper_inst = MagicMock()
                helper_inst._ensure_input_daemon.return_value = True
                helper_inst._ensure_fast_dump.return_value = 41234
                mock_helper_cls.return_value = helper_inst

                res = adb.provision_silent(force=False, quiet=True)

            self.assertTrue(res["provisioned"])
            self.assertEqual(res["action"], "provisioned_inline")
            self.assertFalse(res["is_root"])
            self.assertTrue(res["input_daemon"])
            self.assertTrue(res["fast_dump"])
            mock_subproc.assert_not_called()
            helper_inst.push_token.assert_called_once()
            helper_inst._ensure_input_daemon.assert_called_once()
            helper_inst._ensure_fast_dump.assert_called_once()
            helper_inst.close.assert_called_once()

            joined = "\n".join(shell_cmds)
            self.assertNotIn("chrt -o -p", joined)
            self.assertNotIn("locksettings", joined)
            self.assertIn("|| true", joined)

    def test_trim_background_apps_respects_is_root(self) -> None:
        adb_non_root: Any = AdbDevice("stock-1", use_rust=False)
        adb_non_root._profile = DeviceProfile(serial="stock-1", fingerprint="fp", is_root=False)
        adb_non_root.list_third_party_packages = MagicMock(return_value={"org.example.app"})
        cmds_nr: list[str] = []
        adb_non_root.shell = _record_shell_calls(cmds_nr)

        stopped = adb_non_root.trim_background_apps()
        self.assertEqual(stopped, ["org.example.app"])
        self.assertNotIn("chrt -o -p", cmds_nr[0])
        self.assertNotIn("drop_caches", cmds_nr[0])

        adb_root: Any = AdbDevice("redroid-1", use_rust=False)
        adb_root._profile = DeviceProfile(serial="redroid-1", fingerprint="fp", is_root=True)
        adb_root.list_third_party_packages = MagicMock(return_value={"org.example.app"})
        cmds_r: list[str] = []
        adb_root.shell = _record_shell_calls(cmds_r)

        adb_root.trim_background_apps()
        self.assertIn("chrt -o -p", cmds_r[0])
        self.assertIn("drop_caches", cmds_r[0])

    def test_connect_and_provision_session_caching_and_invalidation(self) -> None:
        adb = AdbDevice("emulator-5554", use_rust=False)
        with patch.object(AdbDevice, "is_connected", return_value=True) as mock_conn, patch.object(
            AdbDevice, "is_provisioned_silent", return_value=True
        ) as mock_prov:
            self.assertTrue(adb.connect())
            self.assertTrue(adb.connect())
            self.assertEqual(mock_conn.call_count, 1)

            # force=True invalidates connect cache
            self.assertTrue(adb.connect(force=True))
            self.assertEqual(mock_conn.call_count, 2)

            # provision_silent caches after first success
            r1 = adb.provision_silent()
            r2 = adb.provision_silent()
            self.assertEqual(r1["action"], "already_provisioned")
            self.assertEqual(r2["action"], "already_provisioned_cached")
            self.assertEqual(mock_prov.call_count, 1)

            # Transport error via shell() clears session cache
            with patch.object(
                AdbDevice,
                "run_adb",
                return_value=subprocess.CompletedProcess(
                    ["adb"], returncode=1, stdout="", stderr="error: device 'emulator-5554' not found"
                ),
            ):
                adb.shell("echo hi")

            self.assertTrue(adb.connect())
            self.assertEqual(mock_conn.call_count, 3)

        # Mock bypass when instance overrides is_connected
        adb_inst: Any = AdbDevice("emulator-5554", use_rust=False)
        clear_session_cache("emulator-5554")
        adb_inst.is_connected = MagicMock(return_value=True)
        adb_inst.connect()
        adb_inst.connect()
        self.assertEqual(adb_inst.is_connected.call_count, 2)


class TestPerSerialIsolationAndDaemon(unittest.TestCase):
    def setUp(self) -> None:
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY.clear()

    def tearDown(self) -> None:
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY.clear()

    def test_per_serial_helper_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"TMPDIR": td}, clear=False
        ), patch("tempfile.tempdir", td):
            os.environ.pop("AGENTDROID_HELPER_TOKEN", None)
            t1 = get_or_create_helper_token(serial="127.0.0.1:5555")
            t2 = get_or_create_helper_token(serial="R58M123ABC")
            t_glob = get_or_create_helper_token()
            self.assertNotEqual(t1, t2)
            self.assertNotEqual(t1, t_glob)
            self.assertEqual(t1, get_or_create_helper_token(serial="127.0.0.1:5555"))
            token_dir = Path(td) / "agentdroid" / "helper-token"
            self.assertTrue((token_dir / "127.0.0.1_5555.token").is_file())
            self.assertTrue((token_dir / "R58M123ABC.token").is_file())
            self.assertTrue((token_dir / "session.token").is_file())

            # Env override still takes precedence
            override = "a" * 48
            with patch.dict(os.environ, {"AGENTDROID_HELPER_TOKEN": override}):
                self.assertEqual(get_or_create_helper_token(serial="127.0.0.1:5555"), override)

    def test_forward_isolation_rejects_static_and_cross_serial_and_force_new(self) -> None:
        adb_a: Any = AdbDevice("dev-A", use_rust=False)
        adb_b: Any = AdbDevice("dev-B", use_rust=False)

        # Reject legacy static port (local == remote_port) and allocate tcp:0
        adb_a.run_adb = MagicMock(
            side_effect=[
                MagicMock(returncode=0, stdout=f"dev-A tcp:{DEVICE_PORT} tcp:{DEVICE_PORT}\n"),
                MagicMock(returncode=0, stdout="41111\n", stderr=""),
            ]
        )
        helper_a = AccessibilityHelperClient(adb_a)
        port_a = helper_a._ensure_forward(DEVICE_PORT)
        self.assertEqual(port_a, 41111)

        # Device B must ignore port 41111 owned by dev-A even if adb forward --list shows it
        adb_b.run_adb = MagicMock(
            side_effect=[
                MagicMock(returncode=0, stdout=f"dev-B tcp:41111 tcp:{DEVICE_PORT}\n"),
                MagicMock(returncode=0, stdout="42222\n", stderr=""),
            ]
        )
        helper_b = AccessibilityHelperClient(adb_b)
        port_b = helper_b._ensure_forward(DEVICE_PORT)
        self.assertEqual(port_b, 42222)

        # force_new=True removes old forward and allocates fresh tcp:0 port
        adb_a.run_adb = MagicMock(
            side_effect=[
                MagicMock(returncode=0, stdout=f"dev-A tcp:41111 tcp:{DEVICE_PORT}\n", stderr=""),
                MagicMock(returncode=0, stdout="", stderr=""),  # forward --remove tcp:41111
                MagicMock(returncode=0, stdout="43333\n", stderr=""),  # forward tcp:0 tcp:18888
            ]
        )
        port_a2 = helper_a._ensure_forward(DEVICE_PORT, force_new=True)
        self.assertEqual(port_a2, 43333)
        adb_a.run_adb.assert_any_call(["forward", "--list"], timeout=5.0)
        adb_a.run_adb.assert_any_call(["forward", "--remove", "tcp:41111"], timeout=3.0)
        adb_a.run_adb.assert_any_call(["forward", "tcp:0", f"tcp:{DEVICE_PORT}"], timeout=10.0)

        invalidate_forward_cache("dev-A", DEVICE_PORT)
        invalidate_forward_cache("dev-B")

    def test_rust_bridge_requires_serial_and_isolates_workers(self) -> None:
        with self.assertRaises(ValueError):
            rust_bridge.adb_state("")
        with self.assertRaises(ValueError):
            rust_bridge.wait_settle("   ", "tok")
        with self.assertRaises(ValueError):
            rust_bridge.adb_shell("", "id")

        w1 = rust_bridge.get_worker("dev-1")
        w2 = rust_bridge.get_worker("dev-2")
        w1_again = rust_bridge.get_worker("dev-1")
        self.assertIs(w1, w1_again)
        self.assertIsNot(w1, w2)
        rust_bridge.close_all_workers()

    def test_daemon_concurrent_across_serials_serialized_per_serial(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "daemon.sock"
            pid_path = Path(td) / "daemon.pid"
            with patch.object(daemon_mod, "DAEMON_SOCK_PATH", sock_path), patch.object(
                daemon_mod, "DAEMON_PID_PATH", pid_path
            ), patch.object(daemon_mod, "CACHE_DIR", Path(td)):
                srv_thread = threading.Thread(target=daemon_mod.serve_daemon, daemon=True)
                srv_thread.start()
                for _ in range(50):
                    if daemon_mod.daemon_status()["running"]:
                        break
                    time.sleep(0.03)
                self.assertTrue(daemon_mod.daemon_status()["running"])

                lock = threading.Lock()
                active_by_serial: dict[str, int] = {}
                same_serial_overlap = False
                max_global_concurrent = 0
                global_active = 0

                def fake_run(pipeline_self: object) -> dict[str, object]:
                    nonlocal same_serial_overlap, max_global_concurrent, global_active
                    serial = str(getattr(getattr(pipeline_self, "spec", None), "serial", ""))
                    with lock:
                        cur = active_by_serial.get(serial, 0) + 1
                        active_by_serial[serial] = cur
                        if cur > 1:
                            same_serial_overlap = True
                        global_active += 1
                        max_global_concurrent = max(max_global_concurrent, global_active)
                    time.sleep(0.15)
                    with lock:
                        active_by_serial[serial] -= 1
                        global_active -= 1
                    return {"ok": True, "serial": serial}

                with patch.object(daemon_mod.CompoundPipeline, "run", fake_run):
                    results: list[dict[str, object] | None] = []

                    def invoke(serial: str) -> None:
                        results.append(
                            daemon_mod.run_via_daemon(
                                PipelineSpec(serial=serial, dump_ui=False),
                                timeout=5.0,
                            )
                        )

                    # Two different serials + duplicate serial-A + ping while busy
                    t_a1 = threading.Thread(target=invoke, args=("serial-A",))
                    t_a2 = threading.Thread(target=invoke, args=("serial-A",))
                    t_b1 = threading.Thread(target=invoke, args=("serial-B",))
                    t_a1.start()
                    t_b1.start()
                    time.sleep(0.05)
                    status_while_busy = daemon_mod.daemon_status()
                    t_a2.start()
                    t_a1.join(timeout=5.0)
                    t_a2.join(timeout=5.0)
                    t_b1.join(timeout=5.0)

                self.assertTrue(status_while_busy["running"])
                self.assertFalse(same_serial_overlap)
                self.assertGreaterEqual(max_global_concurrent, 2)
                self.assertEqual(len(results), 3)
                self.assertTrue(all(r and r.get("ok") for r in results))

                stopped = daemon_mod.stop_daemon()
                self.assertTrue(stopped["stopped"])
                srv_thread.join(timeout=2.0)


class TestWaitSettleAndUnicodeInput(unittest.TestCase):
    def setUp(self) -> None:
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY.clear()

    def tearDown(self) -> None:
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY.clear()

    def test_rust_bridge_wait_settle_and_helper_fast_dump_and_stable_poll(self) -> None:
        # 1. Rust bridge wait_settle
        fake_worker = MagicMock()
        fake_worker.call.return_value = {
            "ok": True,
            "success": True,
            "settled": True,
            "elapsed_sec": 0.21,
            "idle_ms": 200,
            "event_count": 2,
            "backend": "fast_dump_events",
        }
        with patch("agentdroid.rust_bridge.get_worker", return_value=fake_worker):
            res_rust = rust_bridge.wait_settle("dev-1", "tok", idle_ms=200, timeout_sec=3.0)
        self.assertIsNotNone(res_rust)
        assert res_rust is not None
        self.assertTrue(res_rust["settled"])
        self.assertEqual(res_rust["backend"], "fast_dump_events")

        # 2. Helper wait_settle -> FastDump socket tier (use_rust=False)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv_port = srv.getsockname()[1]
        stop_flag = threading.Event()
        seen_cmds: list[str] = []

        def serve_fd() -> None:
            srv.settimeout(0.1)
            while not stop_flag.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    f = conn.makefile("r", encoding="utf-8")
                    for line in f:
                        seen_cmds.append(line.strip())
                        parts = line.strip().split("\t")
                        if len(parts) >= 2 and parts[1] == "ping":
                            conn.sendall(b"OK pong\n")
                        elif len(parts) >= 2 and parts[1] == "wait_settle":
                            conn.sendall(b"OK 1 180 4\n")
                        else:
                            conn.sendall(b"ERR unknown_cmd\n")

        t = threading.Thread(target=serve_fd, daemon=True)
        t.start()
        try:
            adb: Any = AdbDevice("dev-fd", use_rust=False)
            adb.run_adb = MagicMock(
                return_value=MagicMock(returncode=0, stdout=f"dev-fd tcp:{srv_port} tcp:{FAST_DUMP_PORT}\n")
            )
            helper = AccessibilityHelperClient(adb)
            helper._token = "deadbeef" * 6
            res_fd = helper.wait_settle(idle_ms=180, timeout_sec=2.0)
            self.assertTrue(res_fd["settled"])
            self.assertEqual(res_fd["backend"], "fast_dump_events")
            self.assertEqual(res_fd["event_count"], 4)
            self.assertTrue(any("\twait_settle\t180\t2000" in c for c in seen_cmds))
            helper.close()
        finally:
            stop_flag.set()
            srv.close()
            t.join(timeout=1.0)

        # 3. Helper wait_settle -> stable_poll fallback
        mock_adb = MagicMock()
        mock_adb.serial = "dev-poll"
        helper_poll: Any = AccessibilityHelperClient(mock_adb)
        helper_poll._ensure_fast_dump = MagicMock(return_value=None)
        ui_1 = {"elements": [{"label": "Loading", "center": [100, 100]}]}
        ui_2 = {"elements": [{"label": "Ready", "center": [100, 100]}]}
        helper_poll.dump_compact_ui = MagicMock(side_effect=[ui_1, ui_2, ui_2, ui_2, ui_2])
        res_poll = helper_poll.wait_settle(idle_ms=60, timeout_sec=1.0)
        self.assertTrue(res_poll["settled"])
        self.assertEqual(res_poll["backend"], "stable_poll")
        self.assertEqual(res_poll["event_count"], 1)

    def test_unicode_three_tier_input_fallback_and_quirks(self) -> None:
        # Tier 1 skipped when set_text_unsupported=True -> Tier 2a chunked ASCII text_b64
        adb_old = AdbDevice("old-sdk19", use_rust=False)
        adb_old._profile = DeviceProfile(
            serial="old-sdk19",
            fingerprint="old/19",
            sdk_level=19,
            set_text_quirks=compute_set_text_quirks(19),
        )
        helper_old: Any = AccessibilityHelperClient(adb_old)
        helper_old.ensure_ready = MagicMock(side_effect=AssertionError("Tier 1 must be skipped on SDK<21"))
        sent_cmds: list[str] = []

        def fake_exec(cmd_line: str, *, timeout: float = 3.0) -> str | None:
            sent_cmds.append(cmd_line)
            return "OK"

        helper_old._input_daemon_exec = fake_exec
        long_ascii = "A" * 130  # > 64 chars -> 3 chunks (64 + 64 + 2)
        res_ascii = helper_old.action("type", text=long_ascii, append=False)
        self.assertEqual(res_ascii["backend"], "input_daemon")
        b64_cmds = [c for c in sent_cmds if c.startswith("text_b64\t")]
        self.assertEqual(len(b64_cmds), 3)
        decoded = "".join(base64.b64decode(c.split("\t", 1)[1]).decode("utf-8") for c in b64_cmds)
        self.assertEqual(decoded, long_ascii)

        # Tier 2b: Unicode text (emoji, CJK, accents, quotes, newlines) with append=True -> clipboard paste
        unicode_text = "café ☕ 日本語 'hi' \"there\"\nnext"
        adb_uni: Any = AdbDevice("uni-dev", use_rust=False)
        adb_uni.set_clipboard = MagicMock(return_value=True)
        helper_uni: Any = AccessibilityHelperClient(adb_uni)
        helper_uni.ensure_ready = MagicMock(return_value=False)
        uni_cmds: list[str] = []

        def fake_uni_exec(cmd_line: str, *, timeout: float = 3.0) -> str | None:
            uni_cmds.append(cmd_line)
            return "OK"

        helper_uni._input_daemon_exec = fake_uni_exec
        res_uni = helper_uni.action("type", text=unicode_text, append=True)
        self.assertEqual(res_uni["backend"], "input_daemon_paste")
        self.assertEqual(uni_cmds, ["key\tKEYCODE_MOVE_END", "key\tKEYCODE_PASTE"])
        adb_uni.set_clipboard.assert_called_once_with(unicode_text)

        # Tier 3: Clipboard failure -> bounded chunked shlex.quote `input text` with KEYCODE_ENTER
        adb_t3: Any = AdbDevice("t3-dev", use_rust=False)
        adb_t3.set_clipboard = MagicMock(return_value=False)
        t3_shells: list[str] = []
        adb_t3.shell = _record_shell_calls(t3_shells)
        helper_t3: Any = AccessibilityHelperClient(adb_t3)
        helper_t3.ensure_ready = MagicMock(return_value=False)
        helper_t3._input_daemon_exec = MagicMock(return_value=None)

        tricky_text = "hello 'world' $HOME & \"test\" " + ("x" * 60) + "\nsecond line"
        res_t3 = helper_t3.action("type", text=tricky_text, append=True)
        self.assertEqual(res_t3["backend"], "adb_input")
        self.assertEqual(t3_shells[0], "input keyevent KEYCODE_MOVE_END")
        self.assertIn("input keyevent KEYCODE_ENTER", t3_shells)
        input_text_cmds = [c for c in t3_shells if c.startswith("input text ")]
        self.assertGreaterEqual(len(input_text_cmds), 3)
        for cmd in input_text_cmds:
            if "second" in cmd or "world" in cmd:
                self.assertIn("%s", cmd)
            self.assertNotIn(" ; ", cmd)

        # Tier 2b ADB clipboard paste when InputDaemon is unavailable
        adb_clip: Any = AdbDevice("clip-dev", use_rust=False)
        adb_clip.set_clipboard = MagicMock(return_value=True)
        clip_shells: list[str] = []
        adb_clip.shell = _record_shell_calls(clip_shells)
        helper_clip: Any = AccessibilityHelperClient(adb_clip)
        helper_clip.ensure_ready = MagicMock(return_value=False)
        helper_clip._input_daemon_exec = MagicMock(return_value=None)
        res_clip = helper_clip.action("type", text="日本語テスト", append=False)
        self.assertEqual(res_clip["backend"], "adb_clipboard_paste")
        self.assertEqual(clip_shells, ["input keyevent KEYCODE_PASTE"])


class TestM2RegressionFixes(unittest.TestCase):
    def setUp(self) -> None:
        clear_session_cache()
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY.clear()

    def tearDown(self) -> None:
        clear_session_cache()
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY.clear()

    @staticmethod
    def _dead_tcp_port() -> int:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
        s.close()
        return port

    def _make_forward_adb(
        self, serial: str, dead_port: int, live_port: int, remote_port: int
    ) -> tuple[Any, list[tuple[int, int]], list[list[str]]]:
        forwards: list[tuple[int, int]] = [(dead_port, remote_port)]
        adb_calls: list[list[str]] = []

        def fake_run_adb(
            args: list[str], *, timeout: float = 30.0
        ) -> subprocess.CompletedProcess[str]:
            del timeout
            adb_calls.append(list(args))
            if args == ["forward", "--list"]:
                out = "\n".join(f"{serial} tcp:{loc} tcp:{rem}" for loc, rem in forwards)
                return subprocess.CompletedProcess(["adb", *args], 0, stdout=out, stderr="")
            if len(args) == 3 and args[0] == "forward" and args[1] == "--remove":
                rem_port = int(args[2].removeprefix("tcp:"))
                forwards[:] = [(loc, rem) for loc, rem in forwards if loc != rem_port]
                return subprocess.CompletedProcess(["adb", *args], 0, stdout="", stderr="")
            if args == ["forward", "tcp:0", f"tcp:{remote_port}"]:
                forwards.append((live_port, remote_port))
                return subprocess.CompletedProcess(
                    ["adb", *args], 0, stdout=f"{live_port}\n", stderr=""
                )
            return subprocess.CompletedProcess(["adb", *args], 0, stdout="", stderr="")

        adb: Any = AdbDevice(serial, use_rust=False)
        adb.run_adb = MagicMock(side_effect=fake_run_adb)
        return adb, forwards, adb_calls

    def _assert_removed_before_create(
        self, adb_calls: list[list[str]], dead_port: int, remote_port: int
    ) -> None:
        rm_cmd = ["forward", "--remove", f"tcp:{dead_port}"]
        mk_cmd = ["forward", "tcp:0", f"tcp:{remote_port}"]
        self.assertIn(rm_cmd, adb_calls)
        self.assertIn(mk_cmd, adb_calls)
        self.assertLess(adb_calls.index(rm_cmd), adb_calls.index(mk_cmd))

    def test_force_new_recovery_removes_stale_forwards_across_all_sites(self) -> None:
        # 1. _input_daemon_exec (INPUT_DAEMON_PORT)
        dead_inp = self._dead_tcp_port()
        srv_inp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_inp.bind(("127.0.0.1", 0))
        srv_inp.listen(4)
        live_inp = int(srv_inp.getsockname()[1])
        stop_inp = threading.Event()

        def serve_inp() -> None:
            srv_inp.settimeout(0.1)
            while not stop_inp.is_set():
                try:
                    conn, _ = srv_inp.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    f = conn.makefile("r", encoding="utf-8")
                    for line in f:
                        parts = line.strip().split("\t")
                        if len(parts) >= 2 and parts[1] == "ping":
                            conn.sendall(b"OK pong\n")
                        else:
                            conn.sendall(b"OK\n")

        t_inp = threading.Thread(target=serve_inp, daemon=True)
        t_inp.start()
        try:
            adb_inp, fw_inp, calls_inp = self._make_forward_adb(
                "dev-inp-rec", dead_inp, live_inp, INPUT_DAEMON_PORT
            )
            h1 = AccessibilityHelperClient(adb_inp)
            h1._input_local_port = dead_inp
            with _FORWARD_LOCK:
                _FORWARD_REGISTRY[("dev-inp-rec", INPUT_DAEMON_PORT)] = dead_inp
            self.assertEqual(h1._input_daemon_exec("tap\t10\t20"), "OK")
            self._assert_removed_before_create(calls_inp, dead_inp, INPUT_DAEMON_PORT)
            self.assertNotIn((dead_inp, INPUT_DAEMON_PORT), fw_inp)
            invalidate_forward_cache("dev-inp-rec", INPUT_DAEMON_PORT)
            h2 = AccessibilityHelperClient(adb_inp)
            self.assertEqual(h2._ensure_forward(INPUT_DAEMON_PORT), live_inp)
            h1.close()
            h2.close()
        finally:
            stop_inp.set()
            srv_inp.close()
            t_inp.join(timeout=1.0)

        # 2. ensure_ready / ping (DEVICE_PORT)
        dead_art = self._dead_tcp_port()
        srv_art = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_art.bind(("127.0.0.1", 0))
        srv_art.listen(4)
        live_art = int(srv_art.getsockname()[1])
        stop_art = threading.Event()

        def serve_art() -> None:
            srv_art.settimeout(0.1)
            body = b'{"success":true,"authenticated":true}'
            while not stop_art.is_set():
                try:
                    conn, _ = srv_art.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.recv(1024)
                    conn.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                        + body
                    )

        t_art = threading.Thread(target=serve_art, daemon=True)
        t_art.start()
        try:
            adb_art, fw_art, calls_art = self._make_forward_adb(
                "dev-art-rec", dead_art, live_art, DEVICE_PORT
            )
            h1 = AccessibilityHelperClient(adb_art)
            h1._local_port = dead_art
            with _FORWARD_LOCK:
                _FORWARD_REGISTRY[("dev-art-rec", DEVICE_PORT)] = dead_art
            self.assertTrue(h1.ensure_ready())
            self._assert_removed_before_create(calls_art, dead_art, DEVICE_PORT)
            self.assertNotIn((dead_art, DEVICE_PORT), fw_art)
            invalidate_forward_cache("dev-art-rec", DEVICE_PORT)
            h2 = AccessibilityHelperClient(adb_art)
            self.assertEqual(h2._ensure_forward(DEVICE_PORT), live_art)
            h1.close()
            h2.close()
        finally:
            stop_art.set()
            srv_art.close()
            t_art.join(timeout=1.0)

        # 3 & 4. _fast_dump_xml and wait_settle (FAST_DUMP_PORT)
        for site in ("dump", "wait_settle"):
            dead_fd = self._dead_tcp_port()
            srv_fd = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_fd.bind(("127.0.0.1", 0))
            srv_fd.listen(4)
            live_fd = int(srv_fd.getsockname()[1])
            stop_fd = threading.Event()

            def serve_fd(
                srv: socket.socket = srv_fd, stop: threading.Event = stop_fd
            ) -> None:
                srv.settimeout(0.1)
                while not stop.is_set():
                    try:
                        conn, _ = srv.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    with conn:
                        f = conn.makefile("r", encoding="utf-8")
                        for line in f:
                            parts = line.strip().split("\t")
                            cmd = parts[1] if len(parts) >= 2 else ""
                            if cmd == "ping":
                                conn.sendall(b"OK pong\n")
                            elif cmd == "dump":
                                xml_bytes = b"<hierarchy><node text=\"OK\"/></hierarchy>"
                                conn.sendall(f"OK {len(xml_bytes)}\n".encode() + xml_bytes)
                            elif cmd == "wait_settle":
                                conn.sendall(b"OK 1 160 2\n")
                            else:
                                conn.sendall(b"ERR unknown\n")

            t_fd = threading.Thread(target=serve_fd, daemon=True)
            t_fd.start()
            try:
                serial = f"dev-fd-{site}"
                adb_fd, fw_fd, calls_fd = self._make_forward_adb(
                    serial, dead_fd, live_fd, FAST_DUMP_PORT
                )
                h1 = AccessibilityHelperClient(adb_fd)
                h1._fast_local_port = dead_fd
                with _FORWARD_LOCK:
                    _FORWARD_REGISTRY[(serial, FAST_DUMP_PORT)] = dead_fd
                if site == "dump":
                    xml = h1._fast_dump_xml()
                    self.assertIn("<hierarchy>", xml)
                else:
                    res = h1.wait_settle(idle_ms=160, timeout_sec=1.0)
                    self.assertTrue(res["settled"])
                    self.assertEqual(res["backend"], "fast_dump_events")
                self._assert_removed_before_create(calls_fd, dead_fd, FAST_DUMP_PORT)
                self.assertNotIn((dead_fd, FAST_DUMP_PORT), fw_fd)
                invalidate_forward_cache(serial, FAST_DUMP_PORT)
                h2 = AccessibilityHelperClient(adb_fd)
                self.assertEqual(h2._ensure_forward(FAST_DUMP_PORT), live_fd)
                h1.close()
                h2.close()
            finally:
                stop_fd.set()
                srv_fd.close()
                t_fd.join(timeout=1.0)

    def test_force_new_discovers_and_removes_uncached_existing_forward(self) -> None:
        dead_port = self._dead_tcp_port()
        live_port = self._dead_tcp_port()
        adb, forwards, adb_calls = self._make_forward_adb(
            "dev-uncached-fw", dead_port, live_port, DEVICE_PORT
        )
        helper = AccessibilityHelperClient(adb)
        # Neither instance nor _FORWARD_REGISTRY has dead_port yet
        self.assertIsNone(helper._local_port)
        port = helper._ensure_forward(DEVICE_PORT, force_new=True)
        self.assertEqual(port, live_port)
        self.assertIn(["forward", "--list"], adb_calls)
        self._assert_removed_before_create(adb_calls, dead_port, DEVICE_PORT)
        self.assertNotIn((dead_port, DEVICE_PORT), forwards)

        # Second client must not pick dead_port
        invalidate_forward_cache("dev-uncached-fw", DEVICE_PORT)
        helper2 = AccessibilityHelperClient(adb)
        self.assertEqual(helper2._ensure_forward(DEVICE_PORT), live_port)
        helper.close()
        helper2.close()

    def test_ensure_ready_reprovisions_on_already_provisioned_cached(self) -> None:
        adb = AdbDevice("dev-cached-prov", use_rust=False)
        helper_alive = False
        prov_forces: list[bool] = []
        prov_actions: list[str] = []
        orig_provision = AdbDevice.provision_silent

        with patch.object(AdbDevice, "is_connected", return_value=True), patch.object(
            AdbDevice, "is_provisioned_silent", return_value=True
        ):
            warm = adb.provision_silent(force=False, quiet=True)
            self.assertEqual(warm["action"], "already_provisioned")

            def wrapped_provision(
                self_adb: AdbDevice, *, force: bool = False, quiet: bool = False
            ) -> dict[str, Any]:
                nonlocal helper_alive
                prov_forces.append(force)
                if force:
                    clear_session_cache(self_adb.serial)
                    helper_alive = True
                    res: dict[str, Any] = {
                        "provisioned": True,
                        "action": "provisioned_inline",
                        "serial": self_adb.serial,
                    }
                else:
                    res = orig_provision(self_adb, force=False, quiet=quiet)
                prov_actions.append(str(res.get("action") or ""))
                return res

            helper: Any = AccessibilityHelperClient(adb)
            helper._ensure_forward = MagicMock(return_value=18888)
            helper.ping = MagicMock(
                side_effect=lambda: (
                    {"success": True, "authenticated": True} if helper_alive else None
                )
            )

            with patch.object(AdbDevice, "provision_silent", wrapped_provision), patch(
                "time.sleep"
            ):
                self.assertTrue(helper.ensure_ready())
            helper.close()

        self.assertEqual(prov_forces, [False, True])
        self.assertEqual(prov_actions, ["already_provisioned_cached", "provisioned_inline"])

    def test_ensure_ready_force_reprovision_removes_previous_forward(self) -> None:
        dead_port = self._dead_tcp_port()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        live_port = int(srv.getsockname()[1])
        stop_ev = threading.Event()
        helper_up = False

        def serve() -> None:
            srv.settimeout(0.1)
            body = b'{"success":true,"authenticated":true}'
            while not stop_ev.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.recv(1024)
                    if helper_up:
                        conn.sendall(
                            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                            + body
                        )
                    else:
                        conn.sendall(
                            b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                        )

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            next_ports = [live_port, live_port]
            forwards: list[tuple[int, int]] = [(dead_port, DEVICE_PORT)]
            adb_calls: list[list[str]] = []

            def fake_run_adb(
                args: list[str], *, timeout: float = 30.0
            ) -> subprocess.CompletedProcess[str]:
                del timeout
                adb_calls.append(list(args))
                if args == ["forward", "--list"]:
                    out = "\n".join(
                        f"dev-reprov-fw tcp:{loc} tcp:{rem}" for loc, rem in forwards
                    )
                    return subprocess.CompletedProcess(["adb", *args], 0, stdout=out, stderr="")
                if len(args) == 3 and args[0] == "forward" and args[1] == "--remove":
                    rem_p = int(args[2].removeprefix("tcp:"))
                    forwards[:] = [(loc, rem) for loc, rem in forwards if loc != rem_p]
                    return subprocess.CompletedProcess(["adb", *args], 0, stdout="", stderr="")
                if args == ["forward", "tcp:0", f"tcp:{DEVICE_PORT}"]:
                    p = next_ports.pop(0)
                    forwards.append((p, DEVICE_PORT))
                    return subprocess.CompletedProcess(["adb", *args], 0, stdout=f"{p}\n", stderr="")
                return subprocess.CompletedProcess(["adb", *args], 0, stdout="", stderr="")

            adb: Any = AdbDevice("dev-reprov-fw", use_rust=False)
            adb.run_adb = MagicMock(side_effect=fake_run_adb)

            def fake_provision(*, force: bool = False, quiet: bool = False) -> dict[str, Any]:
                nonlocal helper_up
                del quiet
                if force:
                    helper_up = True
                    return {"provisioned": True, "action": "provisioned_inline"}
                return {"provisioned": True, "action": "already_provisioned_cached"}

            adb.provision_silent = MagicMock(side_effect=fake_provision)
            helper = AccessibilityHelperClient(adb)
            helper._local_port = dead_port
            with _FORWARD_LOCK:
                _FORWARD_REGISTRY[("dev-reprov-fw", DEVICE_PORT)] = dead_port

            with patch("time.sleep"):
                self.assertTrue(helper.ensure_ready())
            self._assert_removed_before_create(adb_calls, dead_port, DEVICE_PORT)
            self.assertNotIn((dead_port, DEVICE_PORT), forwards)
            helper.close()
        finally:
            stop_ev.set()
            srv.close()
            t.join(timeout=1.0)

    def test_rust_worker_close_produces_no_resource_warning(self) -> None:
        bin_path = rust_bridge.find_rust_binary()
        if bin_path is None:
            self.skipTest("agentdroid-fast binary not built")
        rust_bridge.close_all_workers()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            worker = rust_bridge.get_worker("dev-rw-clean")
            resp = worker.call({"op": "parse_xml", "xml": "<hierarchy/>"})
            self.assertIsNotNone(resp)
            assert resp is not None
            self.assertTrue(resp.get("ok"))
            worker.close()
            rust_bridge.close_all_workers()
            del worker
            gc.collect()
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_save_and_load_cached_profile_concurrent_threads(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"AGENTDROID_PROFILES_DIR": td}
        ):
            serial = "race:5555"
            seed = DeviceProfile(
                serial=serial,
                fingerprint="fp/seed/1",
                sdk_level=34,
                has_artemis=True,
                has_input_daemon=True,
                probed_at=1,
            )
            target = save_cached_profile(seed)
            n_writers = 6
            n_readers = 3
            barrier = threading.Barrier(n_writers + n_readers)
            errors: list[BaseException] = []
            err_lock = threading.Lock()

            def writer(wid: int) -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for step in range(30):
                        save_cached_profile(
                            DeviceProfile(
                                serial=serial,
                                fingerprint=f"fp/writer/{wid}/{step}",
                                sdk_level=30 + ((wid + step) % 5),
                                has_artemis=True,
                                has_input_daemon=True,
                                probed_at=wid * 100 + step,
                            )
                        )
                except BaseException as exc:
                    with err_lock:
                        errors.append(exc)

            def reader() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    for _ in range(40):
                        raw = target.read_text(encoding="utf-8")
                        parsed = json.loads(raw)
                        self.assertEqual(parsed["serial"], serial)
                        prof = load_cached_profile(serial)
                        self.assertIsNotNone(prof)
                        assert prof is not None
                        self.assertEqual(prof.serial, serial)
                except BaseException as exc:
                    with err_lock:
                        errors.append(exc)

            threads = [
                threading.Thread(target=writer, args=(idx,)) for idx in range(n_writers)
            ] + [threading.Thread(target=reader) for _ in range(n_readers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(errors, [])
            leftovers = list(Path(td).glob("*.tmp"))
            self.assertEqual(leftovers, [])
            final_prof = load_cached_profile(serial)
            self.assertIsNotNone(final_prof)
            assert final_prof is not None
            self.assertEqual(final_prof.serial, serial)
            self.assertTrue(final_prof.fingerprint.startswith("fp/writer/"))

    def test_force_new_removes_both_tracked_and_untracked_dual_forwards(self) -> None:
        untracked_dead = self._dead_tcp_port()
        tracked_dead = self._dead_tcp_port()
        live_port = self._dead_tcp_port()
        other_remote_port = self._dead_tcp_port()

        forwards: list[tuple[int, int]] = [
            (untracked_dead, DEVICE_PORT),
            (tracked_dead, DEVICE_PORT),
            (other_remote_port, INPUT_DAEMON_PORT),
        ]
        adb_calls: list[list[str]] = []

        def fake_run_adb(
            args: list[str], *, timeout: float = 30.0
        ) -> subprocess.CompletedProcess[str]:
            del timeout
            adb_calls.append(list(args))
            if args == ["forward", "--list"]:
                out = "\n".join(f"dual-dev tcp:{loc} tcp:{rem}" for loc, rem in forwards)
                return subprocess.CompletedProcess(["adb", *args], 0, stdout=out, stderr="")
            if len(args) == 3 and args[0] == "forward" and args[1] == "--remove":
                rem_port = int(args[2].removeprefix("tcp:"))
                forwards[:] = [(loc, rem) for loc, rem in forwards if loc != rem_port]
                return subprocess.CompletedProcess(["adb", *args], 0, stdout="", stderr="")
            if args == ["forward", "tcp:0", f"tcp:{DEVICE_PORT}"]:
                forwards.append((live_port, DEVICE_PORT))
                return subprocess.CompletedProcess(
                    ["adb", *args], 0, stdout=f"{live_port}\n", stderr=""
                )
            return subprocess.CompletedProcess(["adb", *args], 0, stdout="", stderr="")

        adb: Any = AdbDevice("dual-dev", use_rust=False)
        adb.run_adb = MagicMock(side_effect=fake_run_adb)

        c1 = AccessibilityHelperClient(adb)
        c1._local_port = tracked_dead
        with _FORWARD_LOCK:
            _FORWARD_REGISTRY[("dual-dev", DEVICE_PORT)] = tracked_dead

        new_port = c1._ensure_forward(DEVICE_PORT, force_new=True)
        self.assertEqual(new_port, live_port)
        self._assert_removed_before_create(adb_calls, tracked_dead, DEVICE_PORT)
        self._assert_removed_before_create(adb_calls, untracked_dead, DEVICE_PORT)
        self.assertNotIn((tracked_dead, DEVICE_PORT), forwards)
        self.assertNotIn((untracked_dead, DEVICE_PORT), forwards)
        self.assertIn((live_port, DEVICE_PORT), forwards)
        self.assertIn((other_remote_port, INPUT_DAEMON_PORT), forwards)

        # Second client must pick live_port rather than an orphaned dead port
        invalidate_forward_cache("dual-dev", DEVICE_PORT)
        c2 = AccessibilityHelperClient(adb)
        self.assertEqual(c2._ensure_forward(DEVICE_PORT), live_port)
        c1.close()
        c2.close()


if __name__ == "__main__":
    unittest.main()
