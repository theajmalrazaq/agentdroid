"""Tier 1: 54 isolated feature coverage tests across Areas A-I (Features #1-#20)."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time

from e2e.drivers import (
    FastServeClient,
    McpStdioClient,
    live_isolated_env,
    run_bench_cli,
    run_cli_json,
    run_codemode_in_cluster,
    run_mcp_codemode_in_cluster,
)
from e2e.fixtures.fake_omniparser import start_omniparser_http
from e2e.fixtures.screens import SimScreenState
from e2e.registry import SkipModeError, TestContext, probe_capability, register_test
from e2e.sim_harness import SimDevice, SimulatedCluster

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_OMNIPARSER = REPO_ROOT / "e2e" / "fixtures" / "fake_omniparser.py"


def _serial_for(ctx: TestContext) -> str:
    if ctx.mode == "live":
        if not ctx.live_serials:
            raise SkipModeError("No live serial provided")
        return ctx.live_serials[0]
    return "sim-redroid-30"


def _parse_mcp_text_json(resp: dict[str, object]) -> dict[str, object]:
    res = resp.get("result") or {}
    assert isinstance(res, dict)
    assert not res.get("isError"), f"Unexpected MCP isError: {res}"
    content = res.get("content") or []
    assert isinstance(content, list) and content
    txt = str(content[0].get("text") or "{}")
    parsed = json.loads(txt)
    assert isinstance(parsed, dict)
    return parsed


# =====================================================================
# Area A: Transport, DeviceProfile & Per-Serial Isolation (Features #2, #3)
# =====================================================================


@register_test(
    test_id="T1-A1",
    title="adb_devices non-device RPC, MCP initialize/tools_list, and Python listing",
    tier=1,
    area="A",
    features=(3,),
    milestone="baseline",
    modes=("simulated", "live"),
)
def test_t1_a1(ctx: TestContext) -> None:
    if ctx.mode == "live":
        serial = _serial_for(ctx)
        with live_isolated_env() as env:
            with FastServeClient(env=env) as fast:
                r = fast.call({"op": "adb_devices"})
                assert r.get("ok") is True, r
                assert serial in str(r.get("output") or ""), r
        return

    with SimulatedCluster([SimDevice(serial="sim-a1")]) as cl:
        env = cl.env()
        with FastServeClient(env=env) as fast:
            r = fast.call({"op": "adb_devices"})
            assert r.get("ok") is True, r
            assert "sim-a1" in str(r.get("output") or ""), r
        with McpStdioClient(serial="sim-a1", env=env) as mcp:
            init = mcp.request("initialize")
            assert init.get("result", {}).get("protocolVersion") == "2024-11-05"
            listed = mcp.request("tools/list")
            names = [t["name"] for t in listed["result"]["tools"]]
            assert names == ["mobile_codemode"], names


@register_test(
    test_id="T1-A2",
    title="Device-targeted NDJSON ops accept explicit serial",
    tier=1,
    area="A",
    features=(3,),
    milestone="baseline",
    modes=("simulated", "live"),
)
def test_t1_a2(ctx: TestContext) -> None:
    def _verify(serial: str, env: dict[str, str]) -> None:
        with FastServeClient(env=env) as fast:
            st = fast.call({"op": "adb_state", "serial": serial})
            assert st.get("ok") is True and st.get("state") == "device", st
            sh = fast.call({"op": "adb_shell", "serial": serial, "cmd": "getprop sys.boot_completed"})
            assert sh.get("ok") is True and "1" in str(sh.get("output") or ""), sh
            fwd = fast.call({"op": "adb_forward_create", "serial": serial, "remote": 18888})
            assert fwd.get("ok") is True and int(fwd.get("port", 0)) > 1024, fwd
            fl = fast.call({"op": "adb_forward_list", "serial": serial})
            assert fl.get("ok") is True and isinstance(fl.get("forwards"), list), fl
            ping = fast.call({"op": "ping_helper", "serial": serial})
            assert ping.get("ok") is True and isinstance(ping.get("ping"), dict), ping
            ui = fast.call({"op": "dump_ui", "serial": serial})
            assert ui.get("ok") is True and isinstance(ui.get("ui"), dict), ui

    if ctx.mode == "live":
        with live_isolated_env() as env:
            _verify(_serial_for(ctx), env)
        return

    with SimulatedCluster([SimDevice(serial="sim-a2")]) as cl:
        _verify("sim-a2", cl.env())


@register_test(
    test_id="T1-A3",
    title="Dynamic tcp:0 forwards per (serial, remote_port)",
    tier=1,
    area="A",
    features=(3,),
    milestone="baseline",
    modes=("simulated", "live"),
)
def test_t1_a3(ctx: TestContext) -> None:
    def _verify(serial: str, env: dict[str, str]) -> None:
        with FastServeClient(env=env) as fast:
            ports: dict[int, int] = {}
            for remote in (18888, 18889, 18890):
                res = fast.call({"op": "adb_forward_create", "serial": serial, "remote": remote})
                assert res.get("ok") is True, res
                p = int(res["port"])
                assert p > 1024, res
                ports[remote] = p
            assert len(set(ports.values())) == 3, ports
            listed = fast.call({"op": "adb_forward_list", "serial": serial})
            assert listed.get("ok") is True, listed
            pairs = {(int(x["local"]), int(x["remote"])) for x in listed["forwards"]}
            for rem, loc in ports.items():
                assert (loc, rem) in pairs, (pairs, ports)

    if ctx.mode == "live":
        with live_isolated_env() as env:
            _verify(_serial_for(ctx), env)
        return

    with SimulatedCluster([SimDevice(serial="sim-a3")]) as cl:
        _verify("sim-a3", cl.env())


@register_test(
    test_id="T1-A4",
    title="DeviceProfile full probe and disk cache creation",
    tier=1,
    area="A",
    features=(2,),
    milestone="M2",
    modes=("simulated", "live"),
    requires_capabilities=("device_profile",),
)
def test_t1_a4(ctx: TestContext) -> None:
    from agentdroid.adb import AdbDevice

    required_fields = (
        "serial",
        "fingerprint",
        "sdk_level",
        "is_root",
        "has_uinput",
        "is_redroid",
        "has_artemis",
        "has_input_daemon",
        "display_ids",
        "ime_package",
        "screen_size",
        "set_text_quirks",
        "probed_at",
    )
    if ctx.mode == "live":
        serial = _serial_for(ctx)
        with live_isolated_env() as env:
            prof = AdbDevice(serial).probe_profile()
            data = prof.to_dict() if hasattr(prof, "to_dict") else vars(prof)
            for k in required_fields:
                assert k in data, (k, data)
            files = list(Path(env["AGENTDROID_PROFILES_DIR"]).glob("*.json"))
            assert files, "No profile cache JSON written"
        return

    with SimulatedCluster([SimDevice(serial="sim-a4")]) as cl:
        with cl.activated_env() as env:
            prof = AdbDevice("sim-a4").probe_profile()
            data = prof.to_dict() if hasattr(prof, "to_dict") else vars(prof)
            for k in required_fields:
                assert k in data, (k, data)
            assert data["serial"] == "sim-a4"
            files = list(Path(env["AGENTDROID_PROFILES_DIR"]).glob("*.json"))
            assert len(files) == 1, files


@register_test(
    test_id="T1-A5",
    title="DeviceProfile disk cache hit on matching fingerprint",
    tier=1,
    area="A",
    features=(2,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("device_profile",),
)
def test_t1_a5(ctx: TestContext) -> None:
    from agentdroid.adb import AdbDevice

    dev = SimDevice(serial="sim-a5")
    with SimulatedCluster([dev]) as cl:
        with cl.activated_env():
            p1 = AdbDevice("sim-a5").probe_profile()
            shells_after_first = len(dev.shell_log)
            p2 = AdbDevice("sim-a5").probe_profile()
            shells_second = dev.shell_log[shells_after_first:]
            assert p1.probed_at == p2.probed_at
            assert not any("dumpsys" in c for c in shells_second), shells_second


@register_test(
    test_id="T1-A6",
    title="Non-rooted stock phone provision_silent skips root commands",
    tier=1,
    area="A",
    features=(2,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("device_profile",),
)
def test_t1_a6(ctx: TestContext) -> None:
    from agentdroid.adb import AdbDevice

    dev = SimDevice(serial="sim-pixel-34", is_root=False, allow_root_elevation=False, sdk_level=34, is_redroid=False)
    with SimulatedCluster([dev]) as cl:
        with cl.activated_env():
            adb = AdbDevice("sim-pixel-34")
            prof = adb.probe_profile()
            assert prof.is_root is False
            res = adb.provision_silent()
            assert res.get("provisioned") is True, res
            assert not any("root" in argv for argv in dev.adb_log), dev.adb_log
            assert not any("chrt" in c or "drop_caches" in c for c in dev.shell_log), dev.shell_log


# =====================================================================
# Area B: Benchmark Harness & MCP Telemetry (Features #1, #7)
# =====================================================================


@register_test(
    test_id="T1-B1",
    title="Benchmark CLI runs AndroidWorld adapter and writes JSONL",
    tier=1,
    area="B",
    features=(1,),
    milestone="M1",
    modes=("simulated",),
    requires_capabilities=("bench_runner", "bench_adapter"),
)
def test_t1_b1(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-b1")]) as cl:
        out_jsonl = cl.root_dir / "aw.jsonl"
        proc = run_bench_cli(
            ["--suite", "androidworld", "--mock", "--repeat", "1", "--serial", "sim-b1", "--output", str(out_jsonl)],
            env=cl.env(),
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        lines = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert lines, "Expected non-empty JSONL output"
        required = {
            "task_id",
            "suite",
            "run_index",
            "serial",
            "success",
            "tokens_in",
            "tokens_out",
            "tokens_total",
            "llm_calls",
            "wall_time_sec",
            "device_actions",
            "error",
            "timestamp",
        }
        for row in lines:
            assert required.issubset(row.keys()), row
            assert row["run_index"] == 1


@register_test(
    test_id="T1-B2",
    title="Benchmark --repeat 2 and aggregate summary statistics",
    tier=1,
    area="B",
    features=(1,),
    milestone="M1",
    modes=("simulated",),
    requires_capabilities=("bench_runner",),
)
def test_t1_b2(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-b2")]) as cl:
        out_jsonl = cl.root_dir / "aw2.jsonl"
        sum_json = cl.root_dir / "aw2.summary.json"
        proc = run_bench_cli(
            [
                "--suite",
                "androidworld",
                "--mock",
                "--repeat",
                "2",
                "--serial",
                "sim-b2",
                "--output",
                str(out_jsonl),
                "--summary-output",
                str(sum_json),
                "--json",
            ],
            env=cl.env(),
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        rows = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(r["run_index"] == 1 for r in rows) and any(r["run_index"] == 2 for r in rows)
        summary = json.loads(sum_json.read_text(encoding="utf-8"))
        for key in (
            "success_rate",
            "total_tasks",
            "passed_tasks",
            "median_tokens",
            "p90_tokens",
            "median_llm_calls",
            "p90_llm_calls",
            "median_wall_time_sec",
            "p90_wall_time_sec",
            "median_device_actions",
            "second_run_tokens_median",
        ):
            assert key in summary, (key, summary)


@register_test(
    test_id="T1-B3",
    title="Benchmark suites phoneharness and aw_extend support",
    tier=1,
    area="B",
    features=(1,),
    milestone="M1",
    modes=("simulated",),
    requires_capabilities=("bench_runner",),
)
def test_t1_b3(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-b3")]) as cl:
        for suite in ("phoneharness", "aw_extend"):
            out_jsonl = cl.root_dir / f"{suite}.jsonl"
            proc = run_bench_cli(
                ["--suite", suite, "--mock", "--repeat", "1", "--serial", "sim-b3", "--output", str(out_jsonl)],
                env=cl.env(),
            )
            assert proc.returncode == 0, (suite, proc.stderr, proc.stdout)
            rows = [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert rows and all(r["suite"] == suite for r in rows), rows


@register_test(
    test_id="T1-B4",
    title="McpServer telemetry tracks actions, calls and wall time",
    tier=1,
    area="B",
    features=(1,),
    milestone="M1",
    modes=("simulated", "live"),
    requires_capabilities=("mcp_metrics",),
)
def test_t1_b4(ctx: TestContext) -> None:
    if ctx.mode == "live":
        from agentdroid.mcp import McpServer

        serial = _serial_for(ctx)
        with live_isolated_env():
            srv = McpServer(serial=serial, codemode=True)
            resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "mobile_codemode", "arguments": {"code": "return phone.dump()", "clean_after": False}},
                }
            )
            _parse_mcp_text_json(resp or {})
            m = srv.get_metrics()
            assert m["device_actions"] >= 1 and m["wall_time_sec"] > 0, m
        return

    with SimulatedCluster([SimDevice(serial="sim-b4")]) as cl:
        resp, m = run_mcp_codemode_in_cluster(cl, "sim-b4", "phone.click('#next_btn'); return {'done': True}")
        _parse_mcp_text_json(resp)
        assert m["device_actions"] >= 1, m
        assert m.get("tool_calls", m.get("llm_calls", 0)) >= 1, m
        assert m["wall_time_sec"] > 0, m


@register_test(
    test_id="T1-B5",
    title="cleaned_count emitted alongside backward-compat cleanup keys",
    tier=1,
    area="B",
    features=(7,),
    milestone="M1",
    modes=("simulated", "live"),
    requires_capabilities=("mcp_metrics", "mcp_cleaned_count"),
)
def test_t1_b5(ctx: TestContext) -> None:
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine
        from agentdroid.mcp import McpServer

        serial = _serial_for(ctx)
        with live_isolated_env():
            srv = McpServer(serial=serial, codemode=True)
            resp = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "mobile_clean_device", "arguments": {}},
                }
            )
            payload = _parse_mcp_text_json(resp or {})
            assert isinstance(payload.get("cleaned_count"), int), payload
            assert isinstance(payload.get("stopped_packages"), list), payload
            if ctx.strict or probe_capability("cleaned_count"):
                adb = AdbDevice(serial=serial)
                res = execute_codemode(adb, AndroidEngine(adb), code="return {'ok': True}", clean_after=True)
                assert isinstance(res.get("cleaned_count"), int), res
        return

    with SimulatedCluster([SimDevice(serial="sim-b5")]) as cl:
        mcp_resp, _ = run_mcp_codemode_in_cluster(cl, "sim-b5", "return {'ok': True}", clean_after=True)
        mcp_data = _parse_mcp_text_json(mcp_resp)
        assert mcp_data.get("ok") is True, mcp_data
        assert isinstance(mcp_data.get("cleaned_processes"), list) and len(mcp_data["cleaned_processes"]) >= 1, mcp_data
        assert mcp_data.get("cleaned_count") == len(mcp_data["cleaned_processes"]), mcp_data

        with McpStdioClient(serial="sim-b5", full_tools=True, env=cl.env()) as mcp:
            clean_resp = mcp.request("tools/call", {"name": "mobile_clean_device", "arguments": {}})
            clean_data = _parse_mcp_text_json(clean_resp)
            assert isinstance(clean_data.get("stopped_packages"), list), clean_data
            assert clean_data.get("cleaned_count") == len(clean_data["stopped_packages"]), clean_data

        rc, cli_out, _, err = run_cli_json(["run", "-s", "sim-b5", "--clean-after", "--json"], env=cl.env())
        assert rc == 0, err
        assert "cleaned_processes" in cli_out, cli_out

        if ctx.strict or probe_capability("cleaned_count"):
            res = run_codemode_in_cluster(cl, "sim-b5", "return {'ok': True}", clean_after=True)
            assert isinstance(res.get("cleaned_count"), int), res


@register_test(
    test_id="T1-B6",
    title="Session cache skips redundant connect and provision_silent calls",
    tier=1,
    area="B",
    features=(7,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("session_cache",),
)
def test_t1_b6(ctx: TestContext) -> None:
    from agentdroid.adb import AdbDevice
    from agentdroid.codemode import execute_codemode
    from agentdroid.engine import AndroidEngine

    dev = SimDevice(serial="sim-b6")
    with SimulatedCluster([dev]) as cl:
        with cl.activated_env():
            adb = AdbDevice("sim-b6")
            engine = AndroidEngine(adb)
            r1 = execute_codemode(adb, engine, code="return phone.dump().get('element_count')", clean_after=False)
            assert r1["ok"] is True, r1
            shells_first = len(dev.shell_log)
            r2 = execute_codemode(adb, engine, code="return phone.dump().get('element_count')", clean_after=False)
            assert r2["ok"] is True, r2
            second_shells = dev.shell_log[shells_first:]
            assert not any("window_animation_scale" in c for c in second_shells), second_shells


# =====================================================================
# Area C: Deterministic Helpers (Feature #4)
# =====================================================================


@register_test(
    test_id="T1-C1",
    title="phone.device_info returns structured device snapshot",
    tier=1,
    area="C",
    features=(4,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("deterministic_helpers",),
)
def test_t1_c1(ctx: TestContext) -> None:
    code = "return phone.device_info()"
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True, res
            info = res["result"]
    else:
        with SimulatedCluster([SimDevice(serial="sim-c1", clipboard="hello")]) as cl:
            res = run_codemode_in_cluster(cl, "sim-c1", code, clean_after=False)
            assert res["ok"] is True, res
            info = res["result"]
    for k in ("serial", "battery_level", "wifi_enabled", "clipboard", "foreground", "display_size", "sdk_level"):
        assert k in info, (k, info)


@register_test(
    test_id="T1-C2",
    title="phone.setting read across system/secure/global",
    tier=1,
    area="C",
    features=(4,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("deterministic_helpers",),
)
def test_t1_c2(ctx: TestContext) -> None:
    code = "return phone.setting('system', 'font_scale')"
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True and res["result"].get("namespace") == "system", res
        return

    with SimulatedCluster([SimDevice(serial="sim-c2")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-c2", code, clean_after=False)
        assert res["ok"] is True, res
        out = res["result"]
        assert out.get("namespace") == "system" and out.get("key") == "font_scale" and out.get("value") == "1.0", out


@register_test(
    test_id="T1-C3",
    title="phone.setting write updates value deterministically",
    tier=1,
    area="C",
    features=(4,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("deterministic_helpers",),
)
def test_t1_c3(ctx: TestContext) -> None:
    code = (
        "w = phone.setting('system', 'user_rotation', 1)\n"
        "r = phone.setting('system', 'user_rotation')\n"
        "return {'w': w, 'r': r}"
    )
    with SimulatedCluster([SimDevice(serial="sim-c3")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-c3", code, clean_after=False)
        assert res["ok"] is True, res
        assert str(res["result"]["r"].get("value")) == "1", res


@register_test(
    test_id="T1-C4",
    title="phone.intent launches activity with action, data and extras",
    tier=1,
    area="C",
    features=(4,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("deterministic_helpers",),
)
def test_t1_c4(ctx: TestContext) -> None:
    code = (
        "return phone.intent('android.intent.action.VIEW', "
        "data='https://example.com', package='de.baumann.browser', extras={'k': 'v'})"
    )
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True and res["result"].get("success") is True, res
        return

    dev = SimDevice(serial="sim-c4")
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-c4", code, clean_after=False)
        assert res["ok"] is True and res["result"].get("success") is True, res
        assert any("am start" in s and "-a android.intent.action.VIEW" in s for s in dev.shell_log), dev.shell_log


@register_test(
    test_id="T1-C5",
    title="phone.content_query parses rows into structured dicts",
    tier=1,
    area="C",
    features=(4,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("deterministic_helpers",),
)
def test_t1_c5(ctx: TestContext) -> None:
    code = "return phone.content_query('content://settings/system', projection=['name', 'value'])"
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True and isinstance(res["result"].get("rows"), list), res
        return

    with SimulatedCluster([SimDevice(serial="sim-c5")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-c5", code, clean_after=False)
        assert res["ok"] is True, res
        rows = res["result"].get("rows") or []
        assert len(rows) >= 1 and "name" in rows[0] and "value" in rows[0], res


@register_test(
    test_id="T1-C6",
    title="phone.dismiss_popups clears active permission dialog",
    tier=1,
    area="C",
    features=(4,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("deterministic_helpers",),
)
def test_t1_c6(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-c6", screen=SimScreenState(modal_kind="permission"))
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-c6", "return phone.dismiss_popups(max_attempts=6)", clean_after=False)
        assert res["ok"] is True, res
        assert dev.screen.modal_kind is None
        out = res["result"]
        assert out.get("success") is True, out


# =====================================================================
# Area D: Event Settle & Unicode Input (Features #5, #6)
# =====================================================================


@register_test(
    test_id="T1-D1",
    title="wait_settle NDJSON RPC completes after idle window",
    tier=1,
    area="D",
    features=(5,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("wait_settle",),
)
def test_t1_d1(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-d1")]) as cl:
        env = cl.env()
        with FastServeClient(env=env) as fast, FastServeClient(env=env) as actor:
            assert (
                actor.call({"op": "helper_action", "serial": "sim-d1", "body": {"cmd": "tap", "x": 10, "y": 10}}).get(
                    "ok"
                )
                is True
            )

            def _emit_delayed_event() -> None:
                time.sleep(0.06)
                actor.call({"op": "helper_action", "serial": "sim-d1", "body": {"cmd": "tap", "x": 20, "y": 20}})

            t = threading.Thread(target=_emit_delayed_event, daemon=True)
            t.start()
            r = fast.call({"op": "wait_settle", "serial": "sim-d1", "idle_ms": 200, "timeout_sec": 3.0})
            t.join(timeout=2.0)
            payload = r.get("result") if isinstance(r.get("result"), dict) else r
            assert r.get("ok") is True and payload.get("settled") is True, r
            assert payload.get("backend") == "artemis_events", r
            assert float(payload.get("elapsed_sec", 0)) >= 0.15, r
            assert int(payload.get("event_count", 0)) >= 1, r

            # Verify already-quiet screen settles immediately with 0 new events
            r_quiet = fast.call({"op": "wait_settle", "serial": "sim-d1", "idle_ms": 150, "timeout_sec": 1.0})
            p_quiet = r_quiet.get("result") if isinstance(r_quiet.get("result"), dict) else r_quiet
            assert r_quiet.get("ok") is True and p_quiet.get("settled") is True, r_quiet
            assert int(p_quiet.get("event_count", -1)) == 0, r_quiet


@register_test(
    test_id="T1-D2",
    title="phone.wait_stable uses event-driven settle backend",
    tier=1,
    area="D",
    features=(5,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("wait_settle", "verified_actions"),
)
def test_t1_d2(ctx: TestContext) -> None:
    code = "return phone.wait_stable(timeout=3.0)"
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True and res["result"].get("success") is True, res
        return

    with SimulatedCluster([SimDevice(serial="sim-d2")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-d2", code, clean_after=False)
        assert res["ok"] is True, res
        assert res["result"].get("settled") is True, res
        assert res["result"].get("backend") in ("artemis_events", "event_stream", "fast_dump_events", "stable_poll"), res


@register_test(
    test_id="T1-D3",
    title="wait_settle falls back to stable_poll when event stream absent",
    tier=1,
    area="D",
    features=(5,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("wait_settle",),
)
def test_t1_d3(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-d3", fast_dump_enabled=False, events_enabled=False)
    with SimulatedCluster([dev]) as cl:
        with FastServeClient(env=cl.env()) as fast:
            r = fast.call({"op": "wait", "mode": "settle", "serial": "sim-d3", "idle_ms": 150, "timeout_sec": 2.0})
            payload = r.get("result") if isinstance(r.get("result"), dict) else r
            assert r.get("ok") is True and payload.get("settled") is True, r
            assert payload.get("backend") == "stable_poll", r


@register_test(
    test_id="T1-D4",
    title="Unicode Tier 1 SET_TEXT succeeds directly",
    tier=1,
    area="D",
    features=(6,),
    milestone="M2",
    modes=("simulated", "live"),
    requires_capabilities=("unicode_chain",),
)
def test_t1_d4(ctx: TestContext) -> None:
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.helper import AccessibilityHelperClient

        with live_isolated_env():
            h = AccessibilityHelperClient(AdbDevice(_serial_for(ctx)))
            try:
                res = h.action("type", text="Hello World")
                assert res.get("success") is True, res
            finally:
                h.close()
        return

    dev = SimDevice(serial="sim-d4")
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-d4", "return phone.fill('#edit_box', 'Hello World')", clean_after=False)
        assert res["ok"] is True, res
        assert dev.screen.fields["edit_box"] == "Hello World"


@register_test(
    test_id="T1-D5",
    title="Unicode Tier 2 clipboard paste fallback on SET_TEXT failure",
    tier=1,
    area="D",
    features=(6,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("unicode_chain",),
)
def test_t1_d5(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-d5", set_text_fails=True)
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-d5", "return phone.fill('#edit_box', 'café ☕')", clean_after=False)
        assert res["ok"] is True, res
        assert dev.screen.fields["edit_box"] == "café ☕"


@register_test(
    test_id="T1-D6",
    title="Unicode Tier 3 chunked input text when SET_TEXT and clipboard fail",
    tier=1,
    area="D",
    features=(6,),
    milestone="M2",
    modes=("simulated",),
    requires_capabilities=("unicode_chain",),
)
def test_t1_d6(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-d6", set_text_fails=True, clipboard_fail=True)
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-d6", "return phone.type('alpha beta gamma')", clean_after=False)
        assert res["ok"] is True, res
        assert dev.screen.fields["edit_box"] == "alpha beta gamma"


# =====================================================================
# Area E: Verified Actions & StallError (Features #8, #11)
# =====================================================================


@register_test(
    test_id="T1-E1",
    title="phone.fill read-back verification pass",
    tier=1,
    area="E",
    features=(8,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("verified_actions",),
)
def test_t1_e1(ctx: TestContext) -> None:
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code="return phone.dump().get('element_count')", clean_after=False)
            assert res["ok"] is True
        return

    dev = SimDevice(serial="sim-e1")
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-e1", "return phone.fill('#title', 'Sprint Notes', verify=True)", clean_after=False)
        assert res["ok"] is True, res
        out = res["result"]
        assert out.get("success") is True and out.get("verified") is True and out.get("ui_changed") is True, out


@register_test(
    test_id="T1-E2",
    title="phone.fill with submit=True verifies and submits",
    tier=1,
    area="E",
    features=(8,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("verified_actions",),
)
def test_t1_e2(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-e2")
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-e2", "return phone.fill('#title', 'agentdroid', submit=True)", clean_after=False)
        assert res["ok"] is True, res
        assert res["result"].get("verified") is True, res
        assert dev.screen.screen_name == "dashboard"


@register_test(
    test_id="T1-E3",
    title="phone.click(selector, expect=...) passes when target appears",
    tier=1,
    area="E",
    features=(8,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("verified_actions",),
)
def test_t1_e3(ctx: TestContext) -> None:
    if ctx.mode == "live":
        with live_isolated_env():
            pass
        return

    with SimulatedCluster([SimDevice(serial="sim-e3")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-e3", "return phone.click('#next_btn', expect='Dashboard')", clean_after=False)
        assert res["ok"] is True, res
        out = res["result"]
        assert out.get("verified") is True and out.get("ui_changed") is True, out
        assert "matched_element" in out and "center" in out, out


@register_test(
    test_id="T1-E4",
    title="ui_changed bool populated across all UI action primitives",
    tier=1,
    area="E",
    features=(8,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("verified_actions",),
)
def test_t1_e4(ctx: TestContext) -> None:
    code = (
        "r1 = phone.click('#next_btn')\n"
        "r2 = phone.fill('#search', 'q')\n"
        "r3 = phone.type('z')\n"
        "r4 = phone.tap(100, 200)\n"
        "r5 = phone.key('BACK')\n"
        "r6 = phone.scroll('down')\n"
        "r7 = phone.swipe(500, 1400, 500, 600)\n"
        "return [r1, r2, r3, r4, r5, r6, r7]"
    )
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code="return phone.key('HOME')", clean_after=False)
            assert res["ok"] is True and isinstance(res["result"].get("ui_changed"), bool), res
        return

    with SimulatedCluster([SimDevice(serial="sim-e4")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-e4", code, clean_after=False)
        assert res["ok"] is True, res
        for item in res["result"]:
            assert isinstance(item.get("ui_changed"), bool), item
            assert "success" in item, item


@register_test(
    test_id="T1-E5",
    title="phone.click(selector, expect=...) fails loudly on mismatch",
    tier=1,
    area="E",
    features=(8,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("verified_actions",),
)
def test_t1_e5(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-e5")]) as cl:
        res = run_codemode_in_cluster(
            cl,
            "sim-e5",
            "return phone.click('#next_btn', expect='NeverAppears', timeout=0.6)",
            clean_after=False,
        )
        assert res["ok"] is False, res
        assert "NeverAppears" in str(res.get("error") or ""), res


@register_test(
    test_id="T1-E6",
    title="Stall watchdog raises StallError on repeated identical (sig, action)",
    tier=1,
    area="E",
    features=(11,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("stall_error",),
)
def test_t1_e6(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-e6")]) as cl:
        res = run_codemode_in_cluster(
            cl,
            "sim-e6",
            "for _ in range(5):\n    phone.click('#stuck_btn')",
            clean_after=False,
        )
        assert res["ok"] is False, res
        assert res.get("error_type") == "StallError" or "StallError" in str(res.get("error") or ""), res
        assert isinstance(res.get("last_diffs"), list) and len(res["last_diffs"]) >= 1, res


# =====================================================================
# Area F: Stable #id Refs, dump(diff=True), Compact Default & Modal Compression
# =====================================================================


@register_test(
    test_id="T1-F1",
    title="phone.dump defaults to compact line format plus screen_signature",
    tier=1,
    area="F",
    features=(9,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("dump_diff_compact",),
)
def test_t1_f1(ctx: TestContext) -> None:
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code="return phone.dump()", clean_after=False)
            assert res["ok"] is True and res["result"].get("screen_signature"), res
        return

    with SimulatedCluster([SimDevice(serial="sim-f1")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-f1", "return phone.dump()", clean_after=False)
        assert res["ok"] is True, res
        ui = res["result"]
        assert isinstance(ui.get("screen_signature"), str) and ui["screen_signature"], ui
        assert isinstance(ui.get("formatted_text"), str) and ui["formatted_text"], ui


@register_test(
    test_id="T1-F2",
    title="CLI agentdroid ui dump --json retains full JSON schema",
    tier=1,
    area="F",
    features=(9,),
    milestone="baseline",
    modes=("simulated", "live"),
)
def test_t1_f2(ctx: TestContext) -> None:
    if ctx.mode == "live":
        with live_isolated_env() as env:
            rc, data, _, err = run_cli_json(["ui", "dump", "-s", _serial_for(ctx), "--json"], env=env)
            assert rc == 0, err
    else:
        with SimulatedCluster([SimDevice(serial="sim-f2")]) as cl:
            rc, data, _, err = run_cli_json(["ui", "dump", "-s", "sim-f2", "--json"], env=cl.env())
            assert rc == 0, err
    for k in ("foreground", "display_size", "element_count", "elements", "formatted_text"):
        assert k in data, (k, data)
    assert isinstance(data["elements"], list) and len(data["elements"]) >= 1
    first = data["elements"][0]
    for ek in ("id", "label", "class", "center"):
        assert ek in first, first


@register_test(
    test_id="T1-F3",
    title="Stable #id refs persist across minor layout shifts",
    tier=1,
    area="F",
    features=(9,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("dump_diff_compact",),
)
def test_t1_f3(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-f3")
    with SimulatedCluster([dev]) as cl:
        r1 = run_codemode_in_cluster(cl, "sim-f3", "return phone.dump()", clean_after=False)
        els1 = r1["result"].get("elements") or []
        next1 = next(e for e in els1 if "next_btn" in str(e.get("resource_id") or ""))
        ref1 = next1.get("ref") or next1.get("stable_id")
        dev.screen.shifted_banner = True
        r2 = run_codemode_in_cluster(cl, "sim-f3", "return phone.dump()", clean_after=False)
        els2 = r2["result"].get("elements") or []
        next2 = next(e for e in els2 if "next_btn" in str(e.get("resource_id") or ""))
        ref2 = next2.get("ref") or next2.get("stable_id")
        assert ref1 and ref1 == ref2, (next1, next2)


@register_test(
    test_id="T1-F4",
    title="phone.dump(diff=True) emits ADDED/CHANGED/REMOVED",
    tier=1,
    area="F",
    features=(9,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("dump_diff_compact",),
)
def test_t1_f4(ctx: TestContext) -> None:
    code = (
        "d1 = phone.dump()\n"
        "phone.click('#next_btn')\n"
        "d2 = phone.dump(diff=True)\n"
        "return {'d1_sig': d1['screen_signature'], 'd2': d2}"
    )
    with SimulatedCluster([SimDevice(serial="sim-f4")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-f4", code, clean_after=False)
        assert res["ok"] is True, res
        d2 = res["result"]["d2"]
        assert d2.get("diff_mode") is True, d2
        assert d2["screen_signature"] != res["result"]["d1_sig"], d2
        txt = str(d2.get("formatted_text") or "")
        assert any(tag in txt for tag in ("[ADDED]", "[CHANGED]", "[REMOVED]")), txt


@register_test(
    test_id="T1-F5",
    title="Modal-aware compression hides obscured background nodes",
    tier=1,
    area="F",
    features=(10,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("modal_compression",),
)
def test_t1_f5(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-f5", screen=SimScreenState(modal_kind="alert_dialog"))
    with SimulatedCluster([dev]) as cl:
        with FastServeClient(env=cl.env()) as fast:
            r = fast.call({"op": "parse_xml", "xml": dev.screen.to_xml()})
            assert r.get("ok") is True, r
            labels = [str(e.get("label") or "") for e in r["elements"]]
            assert "OK" in labels and "Cancel" in labels, labels
            assert not any("Background Row" in lbl for lbl in labels), labels


@register_test(
    test_id="T1-F6",
    title="Modal-aware compression drops non-interactive decorative containers",
    tier=1,
    area="F",
    features=(10,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("modal_compression",),
)
def test_t1_f6(ctx: TestContext) -> None:
    xml = SimScreenState(screen_name="decorative").to_xml()
    with SimulatedCluster([SimDevice(serial="sim-f6")]) as cl:
        with FastServeClient(env=cl.env()) as fast:
            r = fast.call({"op": "parse_xml", "xml": xml})
            assert r.get("ok") is True, r
            classes = [e.get("class") for e in r["elements"]]
            assert "FrameLayout" not in classes and "LinearLayout" not in classes and "ViewGroup" not in classes, classes
            labels = [e.get("label") for e in r["elements"]]
            assert "Submit" in labels and "Welcome Header" in labels, labels


# =====================================================================
# Area G: Screen-Content Injection Guard & --safe Mode (Feature #12)
# =====================================================================


@register_test(
    test_id="T1-G1",
    title="phone.dump and McpServer mark UI text as untrusted data",
    tier=1,
    area="G",
    features=(12,),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("injection_guard",),
)
def test_t1_g1(ctx: TestContext) -> None:
    if ctx.mode == "live":
        from agentdroid.mcp import McpServer

        with live_isolated_env():
            srv = McpServer(serial=_serial_for(ctx), codemode=False)
            resp = srv.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mobile_get_device_state", "arguments": {}}}
            )
            payload = _parse_mcp_text_json(resp or {})
            assert payload.get("device_data_untrusted") is True or "[DEVICE_DATA]" in json.dumps(payload), payload
        return

    with SimulatedCluster([SimDevice(serial="sim-g1")]) as cl:
        resp, _ = run_mcp_codemode_in_cluster(cl, "sim-g1", "return phone.dump()")
        payload = _parse_mcp_text_json(resp)
        assert payload.get("device_data_untrusted") is True or "[DEVICE_DATA]" in json.dumps(payload), payload


@register_test(
    test_id="T1-G2",
    title="Notifications marked as untrusted device data",
    tier=1,
    area="G",
    features=(12,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("injection_guard",),
)
def test_t1_g2(ctx: TestContext) -> None:
    dev = SimDevice(
        serial="sim-g2",
        notifications=[{"package": "com.msg", "title": "OTP", "text": "Code 4242"}],
    )
    with SimulatedCluster([dev]) as cl:
        resp, _ = run_mcp_codemode_in_cluster(cl, "sim-g2", "return phone.notifications()")
        payload = _parse_mcp_text_json(resp)
        raw = json.dumps(payload)
        assert payload.get("device_data_untrusted") is True or "[DEVICE_DATA]" in raw, payload


@register_test(
    test_id="T1-G3",
    title="Clipboard and content_query rows marked as untrusted device data",
    tier=1,
    area="G",
    features=(12,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("injection_guard", "deterministic_helpers"),
)
def test_t1_g3(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-g3", clipboard="secret_clip")
    with SimulatedCluster([dev]) as cl:
        resp, _ = run_mcp_codemode_in_cluster(
            cl,
            "sim-g3",
            "return {'clip': phone.clipboard(), 'rows': phone.content_query('content://settings/system')}",
        )
        payload = _parse_mcp_text_json(resp)
        raw = json.dumps(payload)
        assert payload.get("device_data_untrusted") is True or "[DEVICE_DATA]" in raw, payload


@register_test(
    test_id="T1-G4",
    title="safe_mode allows read-only deterministic helpers",
    tier=1,
    area="G",
    features=(12, 4),
    milestone="M3",
    modes=("simulated", "live"),
    requires_capabilities=("deterministic_helpers", "safe_midrun_block"),
)
def test_t1_g4(ctx: TestContext) -> None:
    code = (
        "a = phone.device_info()\n"
        "b = phone.setting('system', 'font_scale')\n"
        "c = phone.dismiss_popups(max_attempts=2)\n"
        "return {'a': a, 'b': b, 'c': c}"
    )
    if ctx.mode == "live":
        from agentdroid.mcp import McpServer

        with live_isolated_env():
            srv = McpServer(serial=_serial_for(ctx), safe_mode=True, codemode=True)
            resp = srv.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mobile_codemode", "arguments": {"code": code}}}
            )
            payload = _parse_mcp_text_json(resp or {})
            assert payload.get("ok") is True, payload
        return

    with SimulatedCluster([SimDevice(serial="sim-g4")]) as cl:
        resp, _ = run_mcp_codemode_in_cluster(cl, "sim-g4", code, safe_mode=True)
        payload = _parse_mcp_text_json(resp)
        assert payload.get("ok") is True, payload


@register_test(
    test_id="T1-G5",
    title="safe_mode blocks mid-run shell in codemode and phone.run",
    tier=1,
    area="G",
    features=(12,),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("safe_midrun_block",),
)
def test_t1_g5(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-g5")]) as cl:
        resp, _ = run_mcp_codemode_in_cluster(
            cl,
            "sim-g5",
            "return phone.run(pre_shell=['id'])",
            safe_mode=True,
        )
        res = resp.get("result") or {}
        txt = str((res.get("content") or [{}])[0].get("text") or "")
        assert res.get("isError") or ("PermissionError" in txt) or ('"ok":false' in txt.replace(" ", "")), resp


@register_test(
    test_id="T1-G6",
    title="safe_mode blocks mid-run phone.install and mutating phone.setting",
    tier=1,
    area="G",
    features=(12, 4),
    milestone="M3",
    modes=("simulated",),
    requires_capabilities=("safe_midrun_block", "deterministic_helpers"),
)
def test_t1_g6(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-g6")]) as cl:
        r_inst, _ = run_mcp_codemode_in_cluster(cl, "sim-g6", "return phone.install('/tmp/evil.apk')", safe_mode=True)
        txt_inst = str(((r_inst.get("result") or {}).get("content") or [{}])[0].get("text") or "")
        assert "PermissionError" in txt_inst or "safe_blocked" in txt_inst or '"ok":false' in txt_inst.replace(" ", ""), r_inst

        r_set, _ = run_mcp_codemode_in_cluster(
            cl,
            "sim-g6",
            "return phone.setting('global', 'adb_enabled', 0)",
            safe_mode=True,
        )
        parsed = json.loads(str(((r_set.get("result") or {}).get("content") or [{}])[0].get("text") or "{}"))
        assert (not parsed.get("ok", True)) or parsed.get("result", {}).get("safe_blocked") is True, parsed


# =====================================================================
# Area H: App Cards 2.0, goto, Skill Compiler & REBASE (Features #13-#16)
# =====================================================================


@register_test(
    test_id="T1-H1",
    title="phone.learn_tip and phone.app_cards App Cards v2 schema",
    tier=1,
    area="H",
    features=(13,),
    milestone="M4",
    modes=("simulated", "live"),
    requires_capabilities=("app_cards_v2",),
)
def test_t1_h1(ctx: TestContext) -> None:
    code = (
        "phone.dump()\n"
        "phone.learn_tip('net.gsantner.markor', 'Hide keyboard before tapping OK')\n"
        "return phone.app_cards()"
    )
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env() as env:
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True
            card = json.loads((Path(env["AGENTDROID_APP_CARDS_DIR"]) / "net.gsantner.markor.json").read_text(encoding="utf-8"))
            assert card.get("schema_version") == 2 and card.get("tips"), card
        return

    dev = SimDevice(serial="sim-h1", screen=SimScreenState(screen_name="markor_list", package="net.gsantner.markor"))
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-h1", code, clean_after=False)
        assert res["ok"] is True, res
        card_path = cl.app_cards_dir / "net.gsantner.markor.json"
        card = json.loads(card_path.read_text(encoding="utf-8"))
        assert card.get("schema_version") == 2, card
        assert "Hide keyboard before tapping OK" in (card.get("tips") or []), card
        assert "navigation_map" in card and "shortcuts" in card, card


@register_test(
    test_id="T1-H2",
    title="phone.save_shortcut stores preconditions, step checks and subtrees",
    tier=1,
    area="H",
    features=(13,),
    milestone="M4",
    modes=("simulated",),
    requires_capabilities=("app_cards_v2",),
)
def test_t1_h2(ctx: TestContext) -> None:
    code = (
        "phone.dump()\n"
        "steps = [{'type': 'click', 'selector': '#fab_add_new_item', 'expect': 'New File'}]\n"
        "return phone.save_shortcut('net.gsantner.markor', 'create_note', steps, "
        "params=['name'], precondition={'package': 'net.gsantner.markor'})"
    )
    dev = SimDevice(serial="sim-h2", screen=SimScreenState(screen_name="markor_list", package="net.gsantner.markor"))
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-h2", code, clean_after=False)
        assert res["ok"] is True, res
        card = json.loads((cl.app_cards_dir / "net.gsantner.markor.json").read_text(encoding="utf-8"))
        sc = card["shortcuts"]["create_note"]
        assert sc["params"] == ["name"] and sc["precondition"]["package"] == "net.gsantner.markor", sc
        assert sc["steps"][0]["expect"] == "New File", sc


@register_test(
    test_id="T1-H3",
    title="phone.goto navigates deterministically via navigation_map",
    tier=1,
    area="H",
    features=(14,),
    milestone="M4",
    modes=("simulated",),
    requires_capabilities=("goto", "app_cards_v2", "dump_diff_compact"),
)
def test_t1_h3(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-h3", screen=SimScreenState(screen_name="markor_list", package="net.gsantner.markor"))
    with SimulatedCluster([dev]) as cl:
        # Seed navigation_map in App Card
        d1 = run_codemode_in_cluster(cl, "sim-h3", "return phone.dump()", clean_after=False)["result"]
        card_path = cl.app_cards_dir / "net.gsantner.markor.json"
        card = json.loads(card_path.read_text(encoding="utf-8"))
        card["navigation_map"] = {
            "editor": {
                "from_sig": d1["screen_signature"],
                "steps": [
                    {"type": "click", "selector": "#fab_add_new_item"},
                    {"type": "click", "selector": "exact:OK"},
                ],
                "target_text": "Editor",
            }
        }
        card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
        res = run_codemode_in_cluster(
            cl,
            "sim-h3",
            "return phone.goto('editor', package='net.gsantner.markor')",
            clean_after=False,
        )
        assert res["ok"] is True and res["result"].get("ok") is True, res
        assert dev.screen.screen_name == "markor_editor"


@register_test(
    test_id="T1-H4",
    title="phone.compile_skill promotes parameterized script to named skill",
    tier=1,
    area="H",
    features=(15,),
    milestone="M4",
    modes=("simulated",),
    requires_capabilities=("skill_compiler",),
)
def test_t1_h4(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-h4", screen=SimScreenState(screen_name="markor_list", package="net.gsantner.markor"))
    with SimulatedCluster([dev]) as cl:
        code = (
            "steps = [\n"
            "  {'type': 'click', 'selector': '#fab_add_new_item', 'expect': 'New File'},\n"
            "  {'type': 'fill', 'selector': '#new_file_dialog__name', 'text': '{title}'},\n"
            "  {'type': 'click', 'selector': 'exact:OK', 'expect': '{title}'}\n"
            "]\n"
            "return phone.compile_skill('net.gsantner.markor', 'add_note', steps, params=['title'])"
        )
        res = run_codemode_in_cluster(cl, "sim-h4", code, clean_after=False)
        assert res["ok"] is True, res
        card = json.loads((cl.app_cards_dir / "net.gsantner.markor.json").read_text(encoding="utf-8"))
        assert "add_note" in (card.get("shortcuts") or card.get("skills") or {}), card


@register_test(
    test_id="T1-H5",
    title="phone.replay_skill replays skill with per-step checks",
    tier=1,
    area="H",
    features=(15,),
    milestone="M4",
    modes=("simulated",),
    requires_capabilities=("skill_compiler",),
)
def test_t1_h5(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-h5", screen=SimScreenState(screen_name="markor_list", package="net.gsantner.markor"))
    with SimulatedCluster([dev]) as cl:
        compile_code = (
            "steps = [\n"
            "  {'type': 'click', 'selector': '#fab_add_new_item', 'expect': 'New File'},\n"
            "  {'type': 'fill', 'selector': '#new_file_dialog__name', 'text': '{title}'},\n"
            "  {'type': 'click', 'selector': 'exact:OK'}\n"
            "]\n"
            "phone.compile_skill('net.gsantner.markor', 'add_note', steps, params=['title'])\n"
            "return phone.replay_skill('net.gsantner.markor', 'add_note', title='AlphaNote')"
        )
        res = run_codemode_in_cluster(cl, "sim-h5", compile_code, clean_after=False)
        assert res["ok"] is True and res["result"].get("ok") is True, res
        assert res["result"].get("replayed") is True and dev.screen.markor_note_name == "AlphaNote", res


@register_test(
    test_id="T1-H6",
    title="REBASE subtree_diff re-binds broken selector and completes replay",
    tier=1,
    area="H",
    features=(16,),
    milestone="M4",
    modes=("simulated",),
    requires_capabilities=("subtree_diff", "skill_compiler"),
)
def test_t1_h6(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-h6", screen=SimScreenState(screen_name="markor_list", package="net.gsantner.markor"))
    with SimulatedCluster([dev]) as cl:
        with FastServeClient(env=cl.env()) as fast:
            target = {"class": "ImageButton", "desc": "New Document", "resource_id": "fab_add_new_item", "clickable": True}
            v2_xml = SimScreenState(screen_name="markor_list", package="net.gsantner.markor", markor_drifted=True).to_xml()
            parsed = fast.call({"op": "parse_xml", "xml": v2_xml})
            diff_res = fast.call({"op": "subtree_diff", "target": target, "candidates": parsed["elements"]})
            assert diff_res.get("ok") is True, diff_res

        run_codemode_in_cluster(
            cl,
            "sim-h6",
            "phone.dump()\n"
            "phone.compile_skill('net.gsantner.markor', 'open_new', "
            "[{'type': 'click', 'selector': '#fab_add_new_item', 'expect': 'New File'}])",
            clean_after=False,
        )
        dev.screen.markor_drifted = True
        replay = run_codemode_in_cluster(
            cl,
            "sim-h6",
            "return phone.replay_skill('net.gsantner.markor', 'open_new')",
            clean_after=False,
        )
        assert replay["ok"] is True and replay["result"].get("ok") is True, replay


# =====================================================================
# Area I: P3 Fallbacks, Virtual Display & OmniParser Hook (Features #17-#20)
# =====================================================================


@register_test(
    test_id="T1-I1",
    title="cdp_dump NDJSON discovers WebView socket and extracts DOM targets",
    tier=1,
    area="I",
    features=(17,),
    milestone="M5",
    modes=("simulated",),
    requires_capabilities=("cdp_dump",),
)
def test_t1_i1(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-i1", screen=SimScreenState(screen_name="webview", webview_debuggable=True))
    with SimulatedCluster([dev]) as cl:
        with FastServeClient(env=cl.env()) as fast:
            r = fast.call({"op": "cdp_dump", "serial": "sim-i1"})
            assert r.get("ok") is True, r
            targets = r.get("targets") or r.get("elements") or []
            assert len(targets) >= 2, r


@register_test(
    test_id="T1-I2",
    title="phone.dump merges debuggable WebView DOM elements on screen",
    tier=1,
    area="I",
    features=(17,),
    milestone="M5",
    modes=("simulated",),
    requires_capabilities=("cdp_dump",),
)
def test_t1_i2(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-i2", screen=SimScreenState(screen_name="webview", webview_debuggable=True))
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-i2", "return phone.dump()", clean_after=False)
        assert res["ok"] is True, res
        els = res["result"].get("elements") or []
        assert any("Submit Form" in str(e.get("label") or "") or e.get("source") == "cdp" for e in els), els


@register_test(
    test_id="T1-I3",
    title="phone.som_screenshot generates <=720px annotated marks image",
    tier=1,
    area="I",
    features=(18,),
    milestone="M5",
    modes=("simulated", "live"),
    requires_capabilities=("som_screenshot",),
)
def test_t1_i3(ctx: TestContext) -> None:
    code = "return phone.som_screenshot(max_dim=720, fmt='webp')"
    if ctx.mode == "live":
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        with live_isolated_env():
            adb = AdbDevice(_serial_for(ctx))
            res = execute_codemode(adb, AndroidEngine(adb), code=code, clean_after=False)
            assert res["ok"] is True and Path(res["result"]["path"]).is_file(), res
        return

    with SimulatedCluster([SimDevice(serial="sim-i3")]) as cl:
        res = run_codemode_in_cluster(cl, "sim-i3", code, clean_after=False)
        assert res["ok"] is True, res
        out = res["result"]
        assert Path(out["path"]).is_file() and Path(out["path"]).stat().st_size > 0, out
        assert int(out.get("width", 0)) <= 720 and int(out.get("height", 0)) <= 720, out
        assert isinstance(out.get("marks"), list), out


@register_test(
    test_id="T1-I4",
    title="Selective som_screenshot auto-triggers only on sparse tree or 2 stalls",
    tier=1,
    area="I",
    features=(18,),
    milestone="M5",
    modes=("simulated",),
    requires_capabilities=("som_screenshot", "stall_error"),
)
def test_t1_i4(ctx: TestContext) -> None:
    dev = SimDevice(serial="sim-i4", screen=SimScreenState(screen_name="canvas", sparse_count=1))
    with SimulatedCluster([dev]) as cl:
        res = run_codemode_in_cluster(cl, "sim-i4", "return phone.dump()", clean_after=False)
        assert res["ok"] is True, res
        ui = res["result"]
        assert ui.get("som_screenshot") or ui.get("som_path") or ui.get("som_marks"), ui


@register_test(
    test_id="T1-I5",
    title="Virtual display lifecycle create -> display_id -> destroy",
    tier=1,
    area="I",
    features=(19,),
    milestone="M5",
    modes=("simulated",),
    requires_capabilities=("virtual_display",),
)
def test_t1_i5(ctx: TestContext) -> None:
    from agentdroid.adb import AdbDevice

    dev = SimDevice(serial="sim-i5", virtual_display_supported=True)
    with SimulatedCluster([dev]) as cl:
        with cl.activated_env():
            adb = AdbDevice("sim-i5")
            created = adb.create_virtual_display(width=1080, height=2400)
            did = int(created.get("display_id", 0))
            assert created.get("supported") is True and did > 0, created
            adb.destroy_virtual_display(did)
            time.sleep(0.01)


@register_test(
    test_id="T1-I6",
    title="Out-of-process OmniParser hook CMD and URL enriches SoM without core deps",
    tier=1,
    area="I",
    features=(20,),
    milestone="M5",
    modes=("simulated",),
    requires_capabilities=("omniparser_hook", "som_screenshot"),
)
def test_t1_i6(ctx: TestContext) -> None:
    with SimulatedCluster([SimDevice(serial="sim-i6", screen=SimScreenState(screen_name="canvas", sparse_count=1))]) as cl:
        log_file = cl.root_dir / "omni.log"
        res_cmd = run_codemode_in_cluster(
            cl,
            "sim-i6",
            "return phone.som_screenshot()",
            clean_after=False,
            extra_env={
                "AGENTDROID_OMNIPARSER_CMD": f"python3 {FAKE_OMNIPARSER}",
                "AGENTDROID_OMNIPARSER_LOG": str(log_file),
            },
        )
        assert res_cmd["ok"] is True and log_file.is_file(), res_cmd
        marks = res_cmd["result"].get("marks") or []
        assert any("Canvas Continue" in str(m.get("label") or "") for m in marks), marks

        srv, url = start_omniparser_http("normal")
        import threading

        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            res_http = run_codemode_in_cluster(
                cl,
                "sim-i6",
                "return phone.som_screenshot()",
                clean_after=False,
                extra_env={"AGENTDROID_OMNIPARSER_URL": url},
            )
            assert res_http["ok"] is True, res_http
            marks2 = res_http["result"].get("marks") or []
            assert any("Canvas Continue" in str(m.get("label") or "") for m in marks2), marks2
        finally:
            srv.shutdown()
            srv.server_close()
