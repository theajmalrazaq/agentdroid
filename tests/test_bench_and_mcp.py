"""Unit and integration tests for Milestone M1: bench/ harness and agentdroid/mcp.py telemetry."""

from __future__ import annotations

from collections.abc import Sequence
import contextlib
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
from typing import Any, cast
import unittest
from unittest.mock import MagicMock, patch

from agentdroid.engine import AndroidEngine
from agentdroid.mcp import MCP_VERSION, McpServer, _compact_workflow_report
from bench import (
    AgentTurnResult,
    AndroidWorldAdapter,
    BenchmarkSummary,
    BenchmarkTask,
    MetricsLogger,
    TaskEvalLike,
    TaskMetrics,
    append_jsonl,
    load_tasks,
    median,
    normalize_task,
    percentile,
    read_jsonl,
    summarize_metrics,
    write_jsonl,
)
from bench import runner as bench_runner


class TestBenchMetricsSchemaAndMath(unittest.TestCase):
    def test_task_metrics_validation_and_tokens_total_autocompute(self) -> None:
        rec = TaskMetrics(
            task_id="contacts_add",
            suite="androidworld",
            run_index=1,
            serial="emulator-5554",
            success=True,
            tokens_in=300,
            tokens_out=120,
            llm_calls=2,
            wall_time_sec=1.25,
            device_actions=4,
        )
        self.assertEqual(rec.tokens_total, 420)
        self.assertTrue(rec.timestamp.endswith("Z"))

        explicit = TaskMetrics(
            task_id="contacts_add",
            suite="phoneharness",
            run_index=2,
            serial="127.0.0.1:5555",
            success=False,
            tokens_in=100,
            tokens_out=50,
            tokens_total=190,
            timestamp=cast(Any, 1700000000),
            error="timeout",
        )
        self.assertEqual(explicit.tokens_total, 190)
        self.assertEqual(explicit.timestamp, "2023-11-14T22:13:20Z")

        iso_rec = TaskMetrics(
            task_id="t_iso",
            suite="aw_extend",
            run_index=1,
            serial="mock:5555",
            success=True,
            timestamp="2026-12-05T15:00:00Z",
        )
        self.assertEqual(iso_rec.timestamp, "2026-12-05T15:00:00Z")

        invalid_cases: list[dict[str, Any]] = [
            {"task_id": "", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True},
            {"task_id": "  ", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True},
            {"task_id": "t", "suite": "invalid_suite", "run_index": 1, "serial": "s", "success": True},
            {"task_id": "t", "suite": "androidworld", "run_index": 0, "serial": "s", "success": True},
            {"task_id": "t", "suite": "androidworld", "run_index": True, "serial": "s", "success": True},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "", "success": True},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": 1},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "tokens_in": True},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "tokens_out": -1},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "tokens_total": -5},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "llm_calls": False},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "device_actions": -2},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "wall_time_sec": -0.1},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "wall_time_sec": math.nan},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "wall_time_sec": math.inf},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "wall_time_sec": True},
            {"task_id": "t", "suite": "androidworld", "run_index": 1, "serial": "s", "success": True, "timestamp": "bad-ts"},
        ]
        for kwargs in invalid_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    TaskMetrics(**kwargs)

    def test_percentile_and_summary_edge_cases(self) -> None:
        self.assertEqual(percentile([], 90.0), 0.0)
        self.assertEqual(median([42]), 42.0)
        self.assertEqual(percentile([42], 90.0), 42.0)
        self.assertEqual(median([10, 20, 30]), 20.0)
        self.assertAlmostEqual(percentile([10, 20, 30], 90.0), 28.0)
        self.assertEqual(median([10, 20, 30, 40]), 25.0)
        self.assertAlmostEqual(percentile([10, 20, 30, 40], 90.0), 37.0)

        for bad_pct in (-0.1, 100.1, True, math.nan):
            with self.assertRaises(ValueError):
                percentile([1, 2], bad_pct)

        empty_summary = summarize_metrics([])
        self.assertEqual(empty_summary.total_tasks, 0)
        self.assertEqual(empty_summary.passed_tasks, 0)
        self.assertEqual(empty_summary.success_rate, 0.0)
        self.assertEqual(empty_summary.median_tokens, 0.0)
        self.assertIsNone(empty_summary.second_run_tokens_median)

        run1_only = [
            TaskMetrics("t1", "androidworld", 1, "s1", True, tokens_in=400, tokens_out=100, llm_calls=2, wall_time_sec=1.0, device_actions=3)
        ]
        s1 = summarize_metrics(run1_only)
        self.assertEqual(s1.median_tokens, 500.0)
        self.assertEqual(s1.p90_tokens, 500.0)
        self.assertIsNone(s1.second_run_tokens_median)

        mixed = run1_only + [
            TaskMetrics("t1", "androidworld", 2, "s1", True, tokens_in=0, tokens_out=0, llm_calls=0, wall_time_sec=0.4, device_actions=2),
            TaskMetrics("t2", "androidworld", 2, "s1", False, tokens_in=150, tokens_out=50, llm_calls=1, wall_time_sec=0.8, device_actions=4),
        ]
        s_mixed = summarize_metrics(mixed)
        self.assertEqual(s_mixed.total_tasks, 3)
        self.assertEqual(s_mixed.passed_tasks, 2)
        self.assertAlmostEqual(s_mixed.success_rate, 2 / 3, places=5)
        self.assertEqual(s_mixed.second_run_tokens_median, 100.0)

        zero_second_run = [
            TaskMetrics("t1", "phoneharness", 2, "s1", True, tokens_in=0, tokens_out=0, llm_calls=0),
        ]
        self.assertEqual(summarize_metrics(zero_second_run).second_run_tokens_median, 0.0)

    def test_jsonl_streaming_logger_and_roundtrip(self) -> None:
        r1 = TaskMetrics("t1", "androidworld", 1, "mock:1", True, tokens_in=100, tokens_out=50, llm_calls=1, wall_time_sec=0.5, device_actions=2)
        r2 = TaskMetrics("t2", "phoneharness", 2, "mock:1", False, tokens_in=80, tokens_out=20, llm_calls=1, wall_time_sec=0.9, device_actions=1, error="failed")

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "sub" / "metrics.jsonl"
            self.assertEqual(read_jsonl(log_path, missing_ok=True), [])
            with self.assertRaises(FileNotFoundError):
                read_jsonl(log_path, missing_ok=False)

            with MetricsLogger(log_path) as logger:
                logger.log(r1)
                # Immediate flush: visible before context exit
                streamed = read_jsonl(log_path)
                self.assertEqual(len(streamed), 1)
                self.assertEqual(streamed[0].task_id, "t1")
                self.assertEqual(logger.summarize().passed_tasks, 1)

            append_jsonl(log_path, r2)
            loaded = read_jsonl(log_path)
            self.assertEqual([r.to_dict() for r in loaded], [r1.to_dict(), r2.to_dict()])

            roundtrip_path = Path(tmp) / "roundtrip.jsonl"
            write_jsonl(roundtrip_path, loaded)
            self.assertEqual(len(read_jsonl(roundtrip_path)), 2)

            # Blank line + malformed line handling
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("\n{bad json\n")
            with self.assertRaises(ValueError):
                read_jsonl(log_path, strict=True)
            lenient = read_jsonl(log_path, strict=False)
            self.assertEqual(len(lenient), 2)


class TestMcpTelemetryAndCleanedCount(unittest.TestCase):
    def test_mcp_initial_metrics_reset_and_record_llm_usage(self) -> None:
        server = McpServer(serial="mock:5555", codemode=True)
        m0 = server.get_metrics()
        self.assertEqual(m0["serial"], "mock:5555")
        self.assertEqual(m0["tool_calls"], 0)
        self.assertEqual(m0["device_actions"], 0)
        self.assertEqual(m0["wall_time_sec"], 0.0)
        self.assertEqual(m0["tokens_in"], 0)
        self.assertEqual(m0["tokens_out"], 0)
        self.assertEqual(m0["tokens_total"], 0)
        self.assertEqual(m0["llm_calls"], 0)
        self.assertEqual(m0["errors"], 0)
        self.assertIsNone(m0["last_call"])
        self.assertEqual(m0["calls"], [])

        m1 = server.record_llm_usage(300, 120, 2, wall_time_sec=0.5, device_actions=1)
        self.assertEqual(m1["tokens_in"], 300)
        self.assertEqual(m1["tokens_out"], 120)
        self.assertEqual(m1["tokens_total"], 420)
        self.assertEqual(m1["llm_calls"], 2)
        self.assertEqual(m1["device_actions"], 1)
        self.assertAlmostEqual(m1["wall_time_sec"], 0.5, places=5)

        m_reset = server.reset_metrics()
        self.assertEqual(m_reset["tokens_total"], 0)
        self.assertEqual(m_reset["llm_calls"], 0)
        self.assertEqual(m_reset["device_actions"], 0)
        self.assertEqual(m_reset["calls"], [])

    def test_mcp_codemode_device_actions_and_passive_skipping(self) -> None:
        server = McpServer(serial="mock:5555", codemode=True)
        adb_any: Any = server.adb
        engine_any: Any = server.engine
        adb_any.connect = MagicMock(return_value=True)
        adb_any.provision_silent = MagicMock(return_value={"provisioned": True})
        adb_any.launch_app = MagicMock(return_value={"launched": True, "package": "org.fossify.math"})
        adb_any.set_clipboard = MagicMock(return_value=True)
        adb_any.get_clipboard = MagicMock(return_value="copied")
        adb_any.stop_app = MagicMock(return_value=True)
        adb_any.trim_background_apps = MagicMock(return_value=["org.fossify.math", "com.android.bluetooth"])
        engine_any.helper.close = MagicMock()
        engine_any.get_screen_data = MagicMock(
            return_value={
                "foreground": {"package": "org.fossify.math"},
                "elements": [{"id": 1, "label": "42", "resource_id": "result"}],
                "formatted_text": "[#1] | TextView: '42' | ID: result",
            }
        )

        # Preserve original class method check (not in instance __dict__) and MagicMock check (in __dict__)
        self.assertNotIn("execute_action", server.engine.__dict__)
        orig_launch_mock = server.adb.launch_app

        def _fake_exec(step: dict[str, Any]) -> dict[str, Any]:
            t = str(step.get("type") or "")
            if t == "if_visible":
                if step.get("needle") == "Allow":
                    inner = step.get("step")
                    if isinstance(inner, dict):
                        return server.engine.execute_action(dict(inner))
                return {"success": True, "matched": False, "skipped": True}
            if t == "capture":
                return {"success": True, "var": "_cm_tmp", "value": "42"}
            return {"success": True, "type": t}

        engine_any.execute_action = MagicMock(side_effect=_fake_exec)
        orig_exec_mock = server.engine.execute_action

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AGENTDROID_APP_CARDS_DIR": tmp}):
                resp = server.handle_request({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "mobile_codemode",
                        "arguments": {
                            "code": (
                                "phone.launch('org.fossify.math')\n"  # +1
                                "phone.dump()\n"  # +0
                                "phone.click('#btn_1')\n"  # +1
                                "phone.fill('#input', 'hi')\n"  # +1
                                "phone.wait_text('42', timeout=0.1)\n"  # +0
                                "phone.sleep(0.0)\n"  # +0
                                "phone.capture('([0-9]+)')\n"  # +0
                                "phone.if_visible('Allow', 'click:Allow')\n"  # +1 (inner click)
                                "phone.if_visible('Missing', 'click:Noop')\n"  # +0 (skipped)
                                "phone.clipboard('abc')\n"  # +1 (write)
                                "phone.clipboard()\n"  # +0 (read)
                                "return {'ok': True}"
                            ),
                            "clean_after": True,
                        },
                    },
                })

        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["cleaned_processes"], ["org.fossify.math", "com.android.bluetooth"])
        self.assertEqual(payload["cleaned_count"], 2)

        # Instance attributes restored accurately
        self.assertIs(server.engine.execute_action, orig_exec_mock)
        self.assertIs(server.adb.launch_app, orig_launch_mock)

        metrics = server.get_metrics()
        self.assertEqual(metrics["tool_calls"], 1)
        self.assertEqual(metrics["device_actions"], 5)
        self.assertEqual(metrics["errors"], 0)
        self.assertIsNotNone(metrics["last_call"])
        self.assertEqual(metrics["last_call"]["tool"], "mobile_codemode")
        self.assertEqual(metrics["last_call"]["device_actions"], 5)

        # Explicit device_actions in execute_codemode return dict is honored
        with patch("agentdroid.mcp.execute_codemode", return_value={"ok": True, "mode": "codemode", "device": "mock:5555", "device_actions": 9}):
            server.handle_request({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "mobile_codemode", "arguments": {"code": "return 1"}},
            })
        self.assertEqual(server.get_metrics()["last_call"]["device_actions"], 9)

    def test_mcp_legacy_tools_device_actions_and_error_counting(self) -> None:
        server = McpServer(serial="mock:5555", codemode=False)
        adb_any: Any = server.adb
        engine_any: Any = server.engine
        engine_any.execute_action = MagicMock(return_value={"success": True})
        engine_any.execute_action_burst = MagicMock(
            return_value=[
                {"step": "click:#1", "result": {"success": True}},
                {"step": "sleep:0.1", "result": {"success": True}},
                {"step": "wait-text:Done", "result": {"success": True}},
                {"step": "if-visible:Popup->click:OK", "result": {"success": True, "skipped": True}},
                {"step": "fill:#2=abc", "result": {"success": True}},
            ]
        )
        engine_any.auto_dismiss_dialogs = MagicMock(return_value={"count": 3, "dismissed": ["Allow"]})
        engine_any.helper.dump_compact_ui = MagicMock(return_value={"foreground": "com.app", "element_count": 0, "elements": []})
        adb_any.launch_app = MagicMock(return_value={"launched": True})
        adb_any.open_url = MagicMock(return_value={"opened": True})
        adb_any.set_clipboard = MagicMock(return_value=True)
        adb_any.get_clipboard = MagicMock(return_value="hi")
        adb_any.get_notifications = MagicMock(return_value=[])
        adb_any.trim_background_apps = MagicMock(return_value=["com.app"])

        # 1. mobile_perform_action: click (+1) and wait_text (+0)
        server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mobile_perform_action", "arguments": {"action": "click", "target": "#1"}}})
        server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "mobile_perform_action", "arguments": {"action": "wait_text", "target": "Done"}}})
        # 2. mobile_action_burst (+2)
        server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mobile_action_burst", "arguments": {"actions": ["click:#1", "sleep:0.1", "wait-text:Done", "if-visible:Popup->click:OK", "fill:#2=abc"]}}})
        # 3. mobile_auto_dismiss_dialogs (+3)
        server.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "mobile_auto_dismiss_dialogs", "arguments": {}}})
        # 4. launch (+1), open_url (+1), clean_device (+1), clipboard set (+1), clipboard get (+0), state (+0), notifs (+0)
        server.handle_request({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "mobile_launch_app", "arguments": {"package": "com.app"}}})
        server.handle_request({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "mobile_open_url", "arguments": {"url": "https://example.com"}}})
        server.handle_request({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "mobile_clean_device", "arguments": {}}})
        server.handle_request({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "mobile_clipboard", "arguments": {"text": "hello"}}})
        server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "mobile_clipboard", "arguments": {}}})
        server.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "mobile_get_device_state", "arguments": {}}})
        server.handle_request({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "mobile_read_notifications", "arguments": {}}})

        # 5. mobile_run_workflow: mock CompoundPipeline.run()
        fake_report = {
            "ok": True,
            "mode": "headless",
            "device": "mock:5555",
            "duration_sec": 0.3,
            "launched_app": {"launched": True},
            "opened_urls": [{"opened": True}],
            "ui_actions_executed": [
                {"step": 1, "action": {"type": "click"}, "result": {"success": True}},
                {"step": 2, "action": {"type": "wait_text"}, "result": {"success": True}},
                {"step": 3, "action": {"type": "if_visible", "step": {"type": "click"}}, "result": {"success": True, "skipped": True}},
            ],
            "cleaned_processes": ["com.app"],
        }
        with patch("agentdroid.pipeline.CompoundPipeline") as mock_cls:
            mock_cls.return_value.run.return_value = fake_report
            wf_resp = server.handle_request({
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "mobile_run_workflow", "arguments": {"launch": "com.app", "set_clipboard": "x"}},
            })
        assert wf_resp is not None
        wf_payload = json.loads(wf_resp["result"]["content"][0]["text"])
        self.assertEqual(wf_payload["cleaned_count"], 1)
        self.assertEqual(wf_payload["cleaned_processes"], ["com.app"])

        # 6. Error call increments errors
        err_resp = server.handle_request({
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        })
        assert err_resp is not None
        self.assertTrue(err_resp["result"]["isError"])

        m = server.get_metrics()
        # 1 + 0 + 2 + 3 + 1 + 1 + 1 + 1 + 0 + 0 + 0 + (1 click + 1 launch + 1 open_url + 1 clipboard = 4) + 0 = 14
        self.assertEqual(m["device_actions"], 14)
        self.assertEqual(m["tool_calls"], 13)
        self.assertEqual(m["errors"], 1)
        self.assertFalse(m["last_call"]["ok"])

    def test_mcp_telemetry_extraction_without_arg_pollution(self) -> None:
        server = McpServer(serial="mock:5555", codemode=False)
        engine_any: Any = server.engine
        engine_any.execute_action = MagicMock(return_value={"success": True})

        # 1. params._meta.telemetry
        server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "mobile_perform_action",
                "arguments": {"action": "click", "target": "#1"},
                "_meta": {"telemetry": {"tokens_in": 100, "tokens_out": 40, "llm_calls": 1}},
            },
        })

        # 2. params.telemetry
        server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "mobile_perform_action",
                "arguments": {"action": "click", "target": "#2"},
                "telemetry": {"tokens_in": 50, "tokens_out": 25, "llm_calls": 1},
            },
        })

        # 3. arguments._telemetry stripped before handler
        captured_spec_args: list[dict[str, object]] = []

        def _check_args(name: str, args: dict[str, object], *, action_counter: dict[str, int] | None = None) -> str:
            captured_spec_args.append(dict(args))
            return "{}"

        with patch.object(server, "_dispatch_tool", side_effect=_check_args):
            server.handle_request({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "mobile_codemode",
                    "arguments": {"code": "return 1", "_telemetry": {"tokens_in": 20, "tokens_out": 10, "llm_calls": 1}},
                },
            })
            # Direct 2-arg _call_tool compatibility + _telemetry stripping
            server._call_tool("mobile_codemode", {"code": "return 2", "_telemetry": {"tokens_in": 5, "tokens_out": 5, "llm_calls": 1}})

        self.assertEqual(len(captured_spec_args), 2)
        for d in captured_spec_args:
            self.assertNotIn("_telemetry", d)

        m = server.get_metrics()
        self.assertEqual(m["tokens_in"], 175)
        self.assertEqual(m["tokens_out"], 80)
        self.assertEqual(m["tokens_total"], 255)
        self.assertEqual(m["llm_calls"], 4)

    def test_mcp_thread_safety_concurrent_calls(self) -> None:
        server = McpServer(serial="mock:5555", codemode=False)
        engine_any: Any = server.engine
        engine_any.execute_action = MagicMock(return_value={"success": True})

        errors: list[Exception] = []

        def _worker(idx: int) -> None:
            try:
                for _ in range(25):
                    server.handle_request({
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {
                            "name": "mobile_perform_action",
                            "arguments": {"action": "click", "target": "#1"},
                            "_meta": {"telemetry": {"tokens_in": 10, "tokens_out": 5, "llm_calls": 1}},
                        },
                    })
                    _ = server.get_metrics()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(errors, [])
        m = server.get_metrics()
        self.assertEqual(m["tool_calls"], 100)
        self.assertEqual(m["device_actions"], 100)
        self.assertEqual(m["tokens_in"], 1000)
        self.assertEqual(m["tokens_out"], 500)
        self.assertEqual(m["llm_calls"], 100)

    def test_cleaned_count_backward_compatibility_and_mcp_protocol(self) -> None:
        raw_with_cleaned = {"ok": True, "mode": "headless", "device": "s", "duration_sec": 0.1, "cleaned_processes": ["a", "b"]}
        comp_with = _compact_workflow_report(raw_with_cleaned)
        self.assertEqual(comp_with["cleaned_processes"], ["a", "b"])
        self.assertEqual(comp_with["cleaned_count"], 2)

        raw_empty_cleaned = {"ok": True, "mode": "headless", "device": "s", "duration_sec": 0.1, "cleaned_processes": []}
        comp_empty = _compact_workflow_report(raw_empty_cleaned)
        self.assertEqual(comp_empty["cleaned_count"], 0)
        self.assertNotIn("cleaned_processes", comp_empty)

        raw_without_cleaned = {"ok": True, "mode": "headless", "device": "s", "duration_sec": 0.1}
        comp_without = _compact_workflow_report(raw_without_cleaned)
        self.assertNotIn("cleaned_count", comp_without)
        self.assertNotIn("cleaned_processes", comp_without)

        server = McpServer(serial="mock:5555", codemode=True)
        init_resp = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["protocolVersion"], MCP_VERSION)
        tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert tools_resp is not None
        self.assertEqual([t["name"] for t in tools_resp["result"]["tools"]], ["mobile_codemode"])

        adb_any: Any = server.adb
        adb_any.trim_background_apps = MagicMock(return_value=["p1", "p2", "p3"])
        clean_text = server._call_tool("mobile_clean_device", {})
        clean_payload = json.loads(clean_text)
        self.assertEqual(clean_payload["stopped_packages"], ["p1", "p2", "p3"])
        self.assertEqual(clean_payload["cleaned_count"], 3)


class TestAndroidWorldAdapterAndRunner(unittest.TestCase):
    def test_adapter_with_duck_typed_task_eval_lifecycle(self) -> None:
        events: list[str] = []

        class FakeTaskEval:
            name = "ContactsAddContact"
            goal = "Add a contact"
            app_names: Sequence[str] = ["com.android.contacts"]
            complexity = 1.5

            def __init__(self, score: float | bool = 1.0, fail_init: bool = False) -> None:
                self._score = score
                self._fail_init = fail_init

            def initialize_task(self, env: object) -> None:
                events.append(f"init:{env}")
                if self._fail_init:
                    raise RuntimeError("init exploded")

            def is_successful(self, env: object) -> float | bool:
                events.append(f"eval:{env}")
                return self._score

            def tear_down(self, env: object) -> None:
                events.append(f"teardown:{env}")

        te = FakeTaskEval(score=1.0)
        self.assertIsInstance(te, TaskEvalLike)

        adapter = AndroidWorldAdapter(
            serial="mock:5555",
            mock=True,
            agent_fn=lambda task, ctx: AgentTurnResult(
                code="phone.launch('com.android.contacts')\nphone.click('#save')\nreturn {'done': True}",
                tokens_in=250,
                tokens_out=60,
                llm_calls=1,
            ),
            env="fake_env",
        )
        m_ok = adapter.run_task(te, run_index=1)
        self.assertTrue(m_ok.success)
        self.assertEqual(m_ok.task_id, "ContactsAddContact")
        self.assertEqual(m_ok.tokens_in, 250)
        self.assertEqual(m_ok.tokens_out, 60)
        self.assertEqual(m_ok.tokens_total, 310)
        self.assertEqual(m_ok.device_actions, 2)
        self.assertEqual(events, ["init:fake_env", "eval:fake_env", "teardown:fake_env"])

        events.clear()
        m_zero = adapter.run_task(FakeTaskEval(score=0.0), run_index=1)
        self.assertFalse(m_zero.success)
        self.assertEqual(events, ["init:fake_env", "eval:fake_env", "teardown:fake_env"])

        events.clear()
        m_fail_init = adapter.run_task(FakeTaskEval(score=1.0, fail_init=True), run_index=1)
        self.assertFalse(m_fail_init.success)
        self.assertIn("init exploded", m_fail_init.error or "")
        self.assertEqual(events, ["init:fake_env", "teardown:fake_env"])

    def test_adapter_repeat_2_warm_cache_and_cold_app_cards(self) -> None:
        observed_contexts: list[dict[str, Any]] = []

        def _agent(task: BenchmarkTask, ctx: dict[str, Any]) -> AgentTurnResult:
            observed_contexts.append(dict(ctx))
            if int(ctx["run_index"]) == 1:
                return AgentTurnResult(
                    code="phone.launch('com.example.warm')\nphone.dump()\nphone.click('#primary_action')\nreturn {'ok': True}",
                    tokens_in=800,
                    tokens_out=200,
                    llm_calls=2,
                )
            return AgentTurnResult(
                code="phone.launch('com.example.warm')\nphone.click('#primary_action')\nreturn {'ok': True}",
                tokens_in=220,
                tokens_out=60,
                llm_calls=1,
            )

        task = BenchmarkTask(
            task_id="warm_cache_demo",
            suite="phoneharness",
            goal="Verify warm cache on run 2",
            app_names=("com.example.warm",),
        )
        sentinel_prev = os.environ.get("AGENTDROID_APP_CARDS_DIR")
        adapter = AndroidWorldAdapter(serial="mock:5555", mock=True, agent_fn=_agent)
        records, summary = adapter.run_suite([task], repeat=2, cold_app_cards=True)

        self.assertEqual(os.environ.get("AGENTDROID_APP_CARDS_DIR"), sentinel_prev)
        self.assertEqual(len(records), 2)
        self.assertFalse(observed_contexts[0]["warm_cache"])
        self.assertEqual(observed_contexts[0]["app_cards"], {})
        self.assertTrue(observed_contexts[1]["warm_cache"])
        self.assertIn("com.example.warm", observed_contexts[1]["app_cards"])
        self.assertEqual(summary.second_run_tokens_median, 280.0)
        self.assertLess(records[1].tokens_total, records[0].tokens_total)

    def test_adapter_serial_propagation_and_android_world_registry_hook(self) -> None:
        adapter = AndroidWorldAdapter(serial="emulator-5556", mock=True)
        self.assertEqual(adapter.server.adb.serial, "emulator-5556")
        tasks = load_tasks("androidworld", mock=True, max_tasks=1)
        m = adapter.run_task(tasks[0], run_index=1)
        self.assertEqual(m.serial, "emulator-5556")

        with patch.dict(sys.modules, {"android_world": None, "android_world.registry": None}):
            with self.assertRaises(RuntimeError) as ctx:
                load_tasks("androidworld", mock=False)
            self.assertIn("--mock", str(ctx.exception))

        class FakeRegistryTask:
            goal = "Registry task goal"
            app_names = ["com.android.settings"]
            complexity = 2.0

            def initialize_task(self, env: object) -> None:
                pass

            def is_successful(self, env: object) -> float:
                return 1.0

            def tear_down(self, env: object) -> None:
                pass

        fake_mod = types.ModuleType("android_world.registry")

        class FakeTaskRegistry:
            ANDROID_WORLD_FAMILY = "android_world"

            def get_registry(self, family: str = "android_world") -> dict[str, object]:
                return {"SettingsCheck": FakeRegistryTask}

        fake_mod.TaskRegistry = FakeTaskRegistry  # type: ignore[attr-defined]

        # Test direct registry injection and sys.modules import hook
        reg_tasks = load_tasks("androidworld", registry=fake_mod)
        self.assertEqual(len(reg_tasks), 1)
        self.assertEqual(reg_tasks[0].task_id, "SettingsCheck")
        self.assertEqual(reg_tasks[0].goal, "Registry task goal")

        with patch.dict(sys.modules, {"android_world.registry": fake_mod}):
            imported_tasks = load_tasks("androidworld", mock=False)
            self.assertEqual(len(imported_tasks), 1)
            self.assertEqual(imported_tasks[0].task_id, "SettingsCheck")

        # Test --tasks JSON and JSONL loading
        with tempfile.TemporaryDirectory() as tmp:
            json_path = Path(tmp) / "tasks.json"
            json_path.write_text(json.dumps([{"task_id": "custom_1", "goal": "g1"}]), encoding="utf-8")
            loaded_json = load_tasks("aw_extend", tasks_file=json_path)
            self.assertEqual(loaded_json[0].task_id, "custom_1")
            self.assertEqual(loaded_json[0].suite, "aw_extend")

            jsonl_path = Path(tmp) / "tasks.jsonl"
            jsonl_path.write_text('{"name": "custom_2", "suite": "phoneharness"}\n', encoding="utf-8")
            loaded_jsonl = load_tasks("phoneharness", tasks_file=jsonl_path)
            self.assertEqual(loaded_jsonl[0].task_id, "custom_2")
            self.assertEqual(normalize_task(loaded_jsonl[0]).task_id, "custom_2")

    def test_runner_cli_end_to_end_mock_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path = Path(tmp) / "out.jsonl"
            summary_path = Path(tmp) / "summary.json"
            stdout_buf = io.StringIO()

            with contextlib.redirect_stdout(stdout_buf):
                rc = bench_runner.main([
                    "--suite",
                    "phoneharness",
                    "--repeat",
                    "2",
                    "--serial",
                    "mock-dev:5555",
                    "--mock",
                    "--max-tasks",
                    "2",
                    "--cold-app-cards",
                    "--output",
                    str(jsonl_path),
                    "--summary-output",
                    str(summary_path),
                    "--json",
                ])

            self.assertEqual(rc, 0)
            records = read_jsonl(jsonl_path)
            self.assertEqual(len(records), 4)
            self.assertTrue(all(r.suite == "phoneharness" for r in records))
            self.assertTrue(all(r.serial == "mock-dev:5555" for r in records))

            stdout_summary = json.loads(stdout_buf.getvalue())
            file_summary = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertEqual(stdout_summary, file_summary)
            self.assertEqual(file_summary["total_tasks"], 4)
            self.assertEqual(file_summary["passed_tasks"], 4)
            self.assertEqual(file_summary["success_rate"], 1.0)
            self.assertIsNotNone(file_summary["second_run_tokens_median"])
            # Ensure BenchmarkSummary can be constructed from summary JSON
            bs = BenchmarkSummary(**file_summary)
            self.assertEqual(bs.total_tasks, 4)

    def test_iter2_concurrent_codemode_no_dict_leak_or_double_count(self) -> None:
        # Case 1: clean instance (no pre-existing __dict__ overrides on engine/adb)
        server = McpServer(serial="mock:5555", codemode=True)
        self.assertNotIn("execute_action", server.engine.__dict__)
        for attr in ("launch_app", "open_url", "install_apk", "set_clipboard"):
            self.assertNotIn(attr, server.adb.__dict__)

        t1_entered = threading.Event()
        t2_entered = threading.Event()
        t1_exited = threading.Event()
        errors: list[Exception] = []

        def _fake_codemode(
            adb: Any,
            engine: Any,
            code: str = "",
            **_: Any,
        ) -> dict[str, Any]:
            if code == "t1":
                t1_entered.set()
                if not t2_entered.wait(timeout=3.0):
                    raise TimeoutError("T2 did not enter in time")
                # T1 makes 0 device_actions and exits first while T2 is still inside
                return {"ok": True, "mode": "codemode", "device": adb.serial}
            t2_entered.set()
            if not t1_exited.wait(timeout=3.0):
                raise TimeoutError("T1 did not exit in time")
            # T2 executes 1 active action AFTER T1's finally has already run
            engine.execute_action({"type": "click", "selector": "#ok"})
            return {"ok": True, "mode": "codemode", "device": adb.serial}

        def _run_t1() -> None:
            try:
                server.handle_request({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "mobile_codemode", "arguments": {"code": "t1"}},
                })
            except Exception as exc:
                errors.append(exc)
            finally:
                t1_exited.set()

        def _run_t2() -> None:
            try:
                if not t1_entered.wait(timeout=3.0):
                    raise TimeoutError("T1 did not enter in time")
                server.handle_request({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "mobile_codemode", "arguments": {"code": "t2"}},
                })
            except Exception as exc:
                errors.append(exc)

        with (
            patch.object(AndroidEngine, "execute_action", return_value={"success": True}),
            patch("agentdroid.mcp.execute_codemode", side_effect=_fake_codemode),
        ):
            th1 = threading.Thread(target=_run_t1)
            th2 = threading.Thread(target=_run_t2)
            th1.start()
            th2.start()
            th1.join(timeout=5.0)
            th2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertNotIn("execute_action", server.engine.__dict__)
        for attr in ("launch_app", "open_url", "install_apk", "set_clipboard"):
            self.assertNotIn(attr, server.adb.__dict__)

        metrics = server.get_metrics()
        self.assertEqual(metrics["tool_calls"], 2)
        self.assertEqual(metrics["device_actions"], 1)
        by_count = sorted(c["device_actions"] for c in metrics["calls"])
        self.assertEqual(by_count, [0, 1])

        # Case 2: pre-existing MagicMock in __dict__ is preserved after overlapping calls
        server2 = McpServer(serial="mock:5555", codemode=True)
        orig_exec = MagicMock(return_value={"success": True})
        orig_launch = MagicMock(return_value={"launched": True})
        engine2_any: Any = server2.engine
        adb2_any: Any = server2.adb
        engine2_any.execute_action = orig_exec
        adb2_any.launch_app = orig_launch

        t1_entered.clear()
        t2_entered.clear()
        t1_exited.clear()

        def _fake_codemode_2(adb: Any, engine: Any, code: str = "", **_: Any) -> dict[str, Any]:
            if code == "t1":
                t1_entered.set()
                t2_entered.wait(timeout=3.0)
                return {"ok": True}
            t2_entered.set()
            t1_exited.wait(timeout=3.0)
            adb.launch_app("com.example.app")
            return {"ok": True}

        def _run_s2_t1() -> None:
            server2.handle_request({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "mobile_codemode", "arguments": {"code": "t1"}},
            })
            t1_exited.set()

        def _run_s2_t2() -> None:
            t1_entered.wait(timeout=3.0)
            server2.handle_request({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "mobile_codemode", "arguments": {"code": "t2"}},
            })

        with patch("agentdroid.mcp.execute_codemode", side_effect=_fake_codemode_2):
            th1 = threading.Thread(target=_run_s2_t1)
            th2 = threading.Thread(target=_run_s2_t2)
            th1.start()
            th2.start()
            th1.join(timeout=5.0)
            th2.join(timeout=5.0)

        self.assertIs(server2.engine.execute_action, orig_exec)
        self.assertIs(server2.adb.launch_app, orig_launch)
        m2 = server2.get_metrics()
        self.assertEqual(m2["device_actions"], 1)
        self.assertEqual(sorted(c["device_actions"] for c in m2["calls"]), [0, 1])

    def test_iter2_metrics_logger_thread_safety_barrier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "concurrent.jsonl"
            logger = MetricsLogger(log_path, append=False)
            num_threads = 4
            per_thread = 25
            barrier = threading.Barrier(num_threads)
            errors: list[Exception] = []

            def _worker(tid: int) -> None:
                try:
                    barrier.wait(timeout=3.0)
                    for i in range(per_thread):
                        logger.log(
                            TaskMetrics(
                                task_id=f"t_{tid}_{i}",
                                suite="androidworld",
                                run_index=1,
                                serial=f"emu-{tid}",
                                success=(i % 2 == 0),
                                tokens_in=100 + i,
                                tokens_out=20,
                                llm_calls=1,
                                wall_time_sec=0.1,
                                device_actions=1,
                            )
                        )
                    logger.flush()
                    _ = logger.records
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(t,)) for t in range(num_threads)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            logger.close()

            self.assertEqual(errors, [])
            loaded = read_jsonl(log_path, strict=True)
            self.assertEqual(len(loaded), num_threads * per_thread)
            self.assertEqual(len(logger.records), num_threads * per_thread)
            self.assertEqual(logger.summarize().total_tasks, num_threads * per_thread)

    def test_iter2_record_llm_usage_rejects_non_finite_wall_time(self) -> None:
        server = McpServer(serial="mock:5555", codemode=True)
        for bad_wt in (math.inf, -math.inf, math.nan):
            snap = server.record_llm_usage(tokens_in=10, tokens_out=5, llm_calls=1, wall_time_sec=bad_wt)
            self.assertEqual(snap["wall_time_sec"], 0.0)
            self.assertTrue(math.isfinite(snap["wall_time_sec"]))

        snap_ok = server.record_llm_usage(tokens_in=0, tokens_out=0, llm_calls=0, wall_time_sec=1.25)
        self.assertAlmostEqual(snap_ok["wall_time_sec"], 1.25, places=5)
        tm = TaskMetrics(
            task_id="finite_check",
            suite="androidworld",
            run_index=1,
            serial="mock:5555",
            success=True,
            wall_time_sec=snap_ok["wall_time_sec"],
        )
        self.assertAlmostEqual(tm.wall_time_sec, 1.25, places=5)

    def test_iter2_read_jsonl_out_of_range_timestamp_skipped_when_lenient(self) -> None:
        valid = TaskMetrics("ok_task", "androidworld", 1, "mock:1", True)
        bad_record = {
            "task_id": "bad_ts",
            "suite": "androidworld",
            "run_index": 1,
            "serial": "mock:1",
            "success": True,
            "timestamp": 1e30,
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ts_overflow.jsonl"
            p.write_text(
                valid.to_json() + "\n" + json.dumps(bad_record) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                read_jsonl(p, strict=True)
            lenient = read_jsonl(p, strict=False)
            self.assertEqual(len(lenient), 1)
            self.assertEqual(lenient[0].task_id, "ok_task")

    def test_iter2_normalize_task_handles_complexity_none(self) -> None:
        bt_dict = normalize_task({"task_id": "dict_none_comp", "complexity": None})
        self.assertEqual(bt_dict.complexity, 1.0)

        class ObjNoneComplexity:
            name = "ObjNoneComp"
            goal = "Check None complexity"
            app_names = ("com.android.settings",)
            complexity = None

            def initialize_task(self, env: object) -> None:
                pass

            def is_successful(self, env: object) -> float:
                return 1.0

            def tear_down(self, env: object) -> None:
                pass

        bt_obj = normalize_task(ObjNoneComplexity())
        self.assertEqual(bt_obj.task_id, "ObjNoneComp")
        self.assertEqual(bt_obj.complexity, 1.0)

    def test_iter2_mobile_action_burst_capture_and_extract_all_are_passive(self) -> None:
        server = McpServer(serial="mock:5555", codemode=False)
        engine_any: Any = server.engine
        steps = [
            "capture:a=([0-9]+)",
            "capture-all:b=([0-9]+)",
            "capture_all:c=([0-9]+)",
            "extract-all:d=([0-9]+)",
            "extract_all:e=([0-9]+)",
        ]
        engine_any.execute_action_burst = MagicMock(
            return_value=[{"step": s, "result": {"success": True}} for s in steps]
        )
        server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mobile_action_burst", "arguments": {"actions": steps}},
        })
        self.assertEqual(server.get_metrics()["device_actions"], 0)

        mixed_steps = ["capture-all:b=([0-9]+)", "extract-all:d=([0-9]+)", "click:#save"]
        engine_any.execute_action_burst = MagicMock(
            return_value=[{"step": s, "result": {"success": True}} for s in mixed_steps]
        )
        server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "mobile_action_burst", "arguments": {"actions": mixed_steps}},
        })
        self.assertEqual(server.get_metrics()["device_actions"], 1)


if __name__ == "__main__":
    unittest.main()
