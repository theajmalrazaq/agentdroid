"""Same-device head-to-head: AgentDroid mobile_codemode vs mobile-mcp vs raw adb.

Measures per-operation wall time and returned payload bytes (the text an LLM
would consume; tokens are estimated as chars/4) for an identical workload on
one Android device:

    1. launch an app   2. observe the screen   3. tap a point   4. press BACK

AgentDroid is measured twice per op: one codemode call per action, and the
whole sequence batched into a single codemode script (its native mode).

Usage:
    .venv/bin/python -m bench.compare --serial localhost:5555 --reps 10 \
        --out artifacts/compare.jsonl [--drivers agentdroid,mobile_mcp,adb]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SETTINGS_PKG = "com.android.settings"
MOBILE_MCP_CMD = ["node", "/tmp/mcp-probe/package/lib/index.js"]


@dataclass
class OpResult:
    driver: str
    op: str
    ms: float
    payload_chars: int
    ok: bool
    detail: str = ""


class MobileMcpDriver:
    """JSON-RPC stdio client for @mobilenext/mobile-mcp."""

    def __init__(self, device: str, cmd: list[str] | None = None) -> None:
        import subprocess as sp

        self._sp = sp
        self.device = device
        # mobile-mcp's helper binary writes a daemon dir under $HOME, which is
        # read-only in this workspace; point it at a writable temp home.
        env = dict(os.environ)
        env["HOME"] = os.environ.get("MOBILE_MCP_HOME", "/tmp/mcp-home")
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        self.proc = sp.Popen(
            cmd or MOBILE_MCP_CMD,
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            stderr=sp.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
        )
        self._next_id = 0
        self._rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                 "clientInfo": {"name": "bench", "version": "1"}}, notify=False)
        self._rpc("notifications/initialized", {}, notify=True)
        tools = self._rpc("tools/list", {}, notify=False)
        self.schemas = {t["name"]: t.get("inputSchema", {}) for t in tools["result"]["tools"]}

    def _rpc(self, method: str, params: dict[str, Any], *, notify: bool = False) -> dict[str, Any] | None:
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            msg["id"] = self._next_id
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        if notify:
            return None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("id") == self._next_id:
                if "error" in obj:
                    raise RuntimeError(f"mobile-mcp {method}: {obj['error']}")
                return obj
        raise TimeoutError(f"mobile-mcp {method} timed out")

    def _accepts_device(self, tool: str) -> bool:
        props = self.schemas.get(tool, {}).get("properties", {})
        return "device" in props

    def call(self, tool: str, args: dict[str, Any]) -> str:
        if self._accepts_device(tool):
            args = {**args, "device": self.device}
        t0 = time.monotonic()
        resp = self._rpc("tools/call", {"name": tool, "arguments": args}, notify=False)
        ms = (time.monotonic() - t0) * 1000.0
        content = resp["result"].get("content", [])
        text = "".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
        # Screenshot results carry a base64 image block: count it, since that is
        # exactly what a vision model (and its token bill) has to consume.
        images = sum(len(str(c.get("data", ""))) for c in content if isinstance(c, dict) and c.get("type") == "image")
        return f"{ms}|{text}{images * 'x' if images else ''}"

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


class AgentDroidDriver:
    """One codemode call per device action (tool-by-tool granularity)."""

    def __init__(self, device: str) -> None:
        from agentdroid.adb import AdbDevice
        from agentdroid.codemode import execute_codemode
        from agentdroid.engine import AndroidEngine

        self._execute = execute_codemode
        self.adb = AdbDevice(device)
        self.engine = AndroidEngine(self.adb)

    def run(self, code: str, *, batch: bool = False) -> str:
        t0 = time.monotonic()
        out = self._execute(self.adb, self.engine, code, clean_after=False, stall_guard=True)
        ms = (time.monotonic() - t0) * 1000.0
        payload = json.dumps(out.get("result"), default=str)
        return f"{ms}|{payload}"


class RawAdbDriver:
    """Plain adb subprocess baseline: uiautomator dump + input events."""

    def __init__(self, device: str) -> None:
        self.base = ["adb", "-s", device]

    def _sh(self, cmd: list[str]) -> str:
        return subprocess.run(self.base + cmd, capture_output=True, text=True, timeout=60).stdout

    def launch(self) -> str:
        return self._time(f"am start -W -n {SETTINGS_PKG}/.Settings")

    def observe(self) -> str:
        t0 = time.monotonic()
        self._sh(["shell", "uiautomator", "dump", "/sdcard/bench_ui.xml"])
        xml = self._sh(["shell", "cat", "/sdcard/bench_ui.xml"])
        self._sh(["shell", "rm", "/sdcard/bench_ui.xml"])
        return f"{(time.monotonic() - t0) * 1000.0}|{xml}"

    def tap(self, x: int, y: int) -> str:
        return self._time(f"input tap {x} {y}")

    def back(self) -> str:
        return self._time("input keyevent BACK")

    def _time(self, shell_cmd: str) -> str:
        t0 = time.monotonic()
        self._sh(["shell", shell_cmd])
        return f"{(time.monotonic() - t0) * 1000.0}|"


def _split(measured: str) -> tuple[float, str]:
    ms, _, payload = measured.partition("|")
    return float(ms), payload


def _count_elements(payload: str) -> int:
    try:
        data = json.loads(payload)
    except ValueError:
        return payload.count("<node")
    if isinstance(data, dict):
        els = data.get("elements")
        if isinstance(els, list):
            return len(els)
        for key in ("text", "content"):
            if isinstance(data.get(key), str):
                return _count_elements(data[key])
    return 0


def run_workload(driver_name: str, driver: Any, reps: int, warmup: int) -> list[OpResult]:
    results: list[OpResult] = []

    def measure(op: str, fn: Any, detail_fn: Any = None) -> None:
        measured = fn()
        ms, payload = _split(measured)
        detail = detail_fn(payload) if detail_fn else ""
        results.append(OpResult(driver_name, op, ms, len(payload), True, detail))

    for _ in range(max(1, warmup)):
        run_sequence(driver, ignore_errors=True)

    for _ in range(reps):
        if driver_name == "agentdroid-batch":
            if not isinstance(driver.d, AgentDroidDriver):
                raise TypeError("agentdroid-batch requires AgentDroidDriver")
            code = (
                f"phone.launch('{SETTINGS_PKG}')\n"
                "ui = phone.dump()\n"
                "els = ui.get('elements') or []\n"
                "row = next((e for e in els if (e.get('resource_id') or '').endswith('recycler_view')), els[0] if els else None)\n"
                "if row: phone.tap(row['center'][0], row['center'][1])\n"
                "phone.key('BACK')\n"
                "return {'elements': ui.get('element_count', 0)}\n"
            )
            out = driver.d.run(code)
            ms, payload = _split(out)
            results.append(OpResult(driver_name, "batch(4 actions)", ms, len(payload), True, ""))
        else:
            measure("launch", driver.launch)
            measure("observe", driver.observe, lambda p: f"elements={_count_elements(p)}")
            x, y = _first_tap_point(driver)
            measure("tap", lambda: driver.tap(x, y))
            measure("back", driver.back)
    return results


def run_sequence(driver: Any, *, ignore_errors: bool = False) -> None:
    try:
        driver.launch(); driver.observe(); driver.tap(540, 800); driver.back()
    except Exception:
        if not ignore_errors:
            raise


def _first_tap_point(driver: Any) -> tuple[int, int]:
    return 540, 800


def second_run_numbers(
    device: str,
    task_pkg: str = "com.android.settings",
    target_label: str = "Network & internet",
    reps: int = 5,
) -> dict[str, Any]:
    """Cold (observe + search + click) vs warm (play_skill) on the same route.

    Both runs start from the launcher and end on the same target screen. The cold
    script is what a model has to write when it has to look at the screen; the
    warm script is the one-line replay. Their sizes are the per-run prompt cost.
    """

    from agentdroid.adb import AdbDevice
    from agentdroid.codemode import execute_codemode
    from agentdroid.engine import AndroidEngine

    adb = AdbDevice(device)
    engine = AndroidEngine(adb)

    cold_script = (
        f"phone.launch('{task_pkg}')\n"
        "ui = phone.dump()\n"
        "els = ui.get('elements') or []\n"
        f"needle = {target_label.lower()!r}\n"
        "target = next((e for e in els if needle in str(e.get('label') or '').lower()), None)\n"
        "if target is None:\n"
        "    return {'status': 'no-route', 'elements': ui.get('element_count', 0)}\n"
        "phone.click(target['id'])\n"
        "return {'status': 'ok', 'screen': (phone.dump().get('foreground') or {}).get('package')}\n"
    )
    save_script = cold_script.replace(
        "return {'status': 'ok', 'screen': (phone.dump().get('foreground') or {}).get('package')}",
        "return phone.save_skill('bench_settings_route')",
    )
    warm_script = f"phone.launch('{task_pkg}')\nreturn phone.play_skill('bench_settings_route')"

    adb.shell("input keyevent KEYCODE_HOME")
    saved = execute_codemode(adb, engine, save_script, clean_after=False, stall_guard=True).get("result")
    if not (isinstance(saved, dict) and saved.get("status") != "no-route"):
        return {"note": "no replayable route; second-run comparison skipped", "save_result": saved}

    def _run(script: str) -> tuple[float, Any]:
        adb.shell("input keyevent KEYCODE_HOME")
        time.sleep(0.4)
        t0 = time.monotonic()
        out = execute_codemode(adb, engine, script, clean_after=False, stall_guard=True)
        return (time.monotonic() - t0) * 1000.0, out.get("result")

    cold_ms: list[float] = []
    warm_ms: list[float] = []
    warm_status: list[Any] = []
    for _ in range(reps):
        ms, res = _run(cold_script)
        cold_ms.append(ms)
        _ = res
        ms, res = _run(warm_script)
        warm_ms.append(ms)
        warm_status.append(res.get("status") if isinstance(res, dict) else str(res))

    med_cold = statistics.median(cold_ms)
    med_warm = statistics.median(warm_ms)
    return {
        "reps": reps,
        "target": target_label,
        "cold_ms_p50": round(med_cold, 1),
        "warm_ms_p50": round(med_warm, 1),
        "speedup": round(med_cold / med_warm, 2) if med_warm else None,
        "cold_ms_all": [round(x, 1) for x in cold_ms],
        "warm_ms_all": [round(x, 1) for x in warm_ms],
        "warm_status": warm_status,
        "script_chars_cold": len(cold_script),
        "script_chars_warm": len(warm_script),
        "script_chars_saved_pct": round(100 * (1 - len(warm_script) / len(cold_script)), 1),
        "skill": saved,
    }


def summarize(results: list[OpResult]) -> dict[str, dict[str, float]]:
    by_key: dict[tuple[str, str], list[OpResult]] = {}
    for r in results:
        by_key.setdefault((r.driver, r.op), []).append(r)
    summary: dict[str, dict[str, float]] = {}
    for (drv, op), rows in sorted(by_key.items()):
        ms = [r.ms for r in rows]
        chars = [r.payload_chars for r in rows]
        summary[f"{drv}:{op}"] = {
            "n": len(rows),
            "ms_p50": round(statistics.median(ms), 1),
            "ms_p90": round(sorted(ms)[int(0.9 * (len(ms) - 1))], 1),
            "ms_mean": round(statistics.fmean(ms), 1),
            "payload_chars_p50": round(statistics.median(chars)),
            "est_tokens_p50": round(statistics.median(chars) / 4),
        }
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m bench.compare")
    ap.add_argument("--serial", default=os.environ.get("AGENTDROID_SERIAL", "localhost:5555"))
    ap.add_argument("--reps", type=int, default=10)
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--drivers", default="agentdroid,agentdroid-batch,adb,mobile_mcp")
    ap.add_argument("--second-run", action="store_true")
    ap.add_argument("--out", default=None, help="Write per-op rows as JSONL here")
    args = ap.parse_args()

    drivers: dict[str, Any] = {}
    for name in [d.strip() for d in args.drivers.split(",") if d.strip()]:
        if name.startswith("agentdroid"):
            drivers[name] = AgentDroidDriver(args.serial)
        elif name == "adb":
            drivers[name] = RawAdbDriver(args.serial)
        elif name == "mobile_mcp":
            drivers[name] = MobileMcpDriver(args.serial)

    all_results: list[OpResult] = []
    for name, driver in drivers.items():
        wrapped = _DriverShim(name, driver)
        all_results.extend(run_workload(name, wrapped, args.reps, args.warmup))
        if name == "mobile_mcp":
            driver.close()

    out: dict[str, Any] = {"serial": args.serial, "reps": args.reps, "summary": summarize(all_results)}

    if args.second_run:
        out["second_run"] = second_run_numbers(args.serial)

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            for r in all_results:
                fh.write(json.dumps(asdict(r)) + "\n")
        out["rows_file"] = args.out

    print(json.dumps(out, indent=2))
    return 0


class _DriverShim:
    """Adapts a concrete driver to the common launch/observe/tap/back surface."""

    def __init__(self, name: str, driver: Any) -> None:
        self.name = name
        self.d = driver

    def launch(self) -> str:
        if isinstance(self.d, MobileMcpDriver):
            return self.d.call("mobile_launch_app", {"packageName": SETTINGS_PKG})
        if isinstance(self.d, RawAdbDriver):
            return self.d.launch()
        if isinstance(self.d, AgentDroidDriver):
            return self.d.run(f"phone.launch('{SETTINGS_PKG}')\nreturn 1")
        raise TypeError(self.name)

    def observe(self) -> str:
        if isinstance(self.d, MobileMcpDriver):
            # mobile-mcp's uiautomator-backed element list fails on these Redroid
            # images (stock `uiautomator dump` is killed there); its working
            # observation path is the screenshot a vision model would consume.
            return self.d.call("mobile_take_screenshot", {})
        if isinstance(self.d, RawAdbDriver):
            return self.d.observe()
        if isinstance(self.d, AgentDroidDriver):
            return self.d.run("ui = phone.dump()\nreturn ui")
        raise TypeError(self.name)

    def tap(self, x: int, y: int) -> str:
        if isinstance(self.d, MobileMcpDriver):
            return self.d.call("mobile_click_on_screen_at_coordinates", {"x": x, "y": y})
        if isinstance(self.d, RawAdbDriver):
            return self.d.tap(x, y)
        if isinstance(self.d, AgentDroidDriver):
            return self.d.run(f"phone.tap({x}, {y})\nreturn 1")
        raise TypeError(self.name)

    def back(self) -> str:
        if isinstance(self.d, MobileMcpDriver):
            return self.d.call("mobile_press_button", {"button": "BACK"})
        if isinstance(self.d, RawAdbDriver):
            return self.d.back()
        if isinstance(self.d, AgentDroidDriver):
            return self.d.run("phone.key('BACK')\nreturn 1")
        raise TypeError(self.name)


if __name__ == "__main__":
    sys.exit(main())
