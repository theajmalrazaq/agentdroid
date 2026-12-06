"""AndroidWorld-compatible benchmark adapter driving AgentDroid McpServer."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import importlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Protocol, runtime_checkable

from agentdroid.app_cards import load_app_cards
from agentdroid.mcp import McpServer
from bench.metrics import VALID_SUITES, BenchmarkSummary, MetricsLogger, TaskMetrics, summarize_metrics


@runtime_checkable
class TaskEvalLike(Protocol):
    """Duck-typed protocol matching Google AndroidWorld ``TaskEval`` interface."""

    @property
    def goal(self) -> str: ...

    @property
    def app_names(self) -> Sequence[str]: ...

    @property
    def complexity(self) -> float | int | None: ...

    def initialize_task(self, env: Any) -> None: ...

    def is_successful(self, env: Any) -> float | bool: ...

    def tear_down(self, env: Any) -> None: ...


@dataclass
class BenchmarkTask:
    """Normalized benchmark task definition across AndroidWorld, PhoneHarness, and AW-Extend."""

    task_id: str
    suite: str = "androidworld"
    goal: str = ""
    app_names: tuple[str, ...] = ()
    complexity: float = 1.0
    code: str | None = None
    second_run_code: str | None = None
    expected_texts: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    task_eval: TaskEvalLike | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError(f"task_id must be a non-empty string, got {self.task_id!r}")
        self.task_id = self.task_id.strip()
        if self.suite not in VALID_SUITES:
            raise ValueError(f"Invalid suite {self.suite!r}; expected one of {sorted(VALID_SUITES)}")
        self.app_names = tuple(str(a) for a in self.app_names)
        self.expected_texts = tuple(str(t) for t in self.expected_texts)
        self.complexity = float(self.complexity)


@dataclass
class AgentTurnResult:
    """Result returned by an agent policy for one codemode execution turn."""

    code: str
    tokens_in: int = 0
    tokens_out: int = 0
    llm_calls: int = 1


AgentFn = Callable[[BenchmarkTask, dict[str, Any]], "AgentTurnResult | str | dict[str, Any] | None"]
EvaluatorFn = Callable[[BenchmarkTask, dict[str, Any], McpServer], bool]


_BUILTIN_MOCK_TASKS: dict[str, list[dict[str, Any]]] = {
    "androidworld": [
        {
            "task_id": "contacts_add_contact",
            "suite": "androidworld",
            "goal": "Create a new contact named Ada Lovelace in Contacts.",
            "app_names": ["com.android.contacts"],
            "complexity": 1.0,
            "code": (
                "phone.launch('com.android.contacts')\n"
                "ui = phone.dump()\n"
                "phone.click('#create_contact')\n"
                "phone.fill('#first_name', 'Ada Lovelace')\n"
                "phone.click('#save')\n"
                "return {'status': 'saved', 'elements': ui.get('element_count', 0)}"
            ),
            "second_run_code": (
                "phone.launch('com.android.contacts')\n"
                "phone.click('#create_contact')\n"
                "phone.fill('#first_name', 'Ada Lovelace')\n"
                "phone.click('#save')\n"
                "return {'status': 'saved', 'cached': True}"
            ),
            "expected_texts": ["saved"],
            "metadata": {
                "mock_tokens_in_1": 920,
                "mock_tokens_out_1": 210,
                "mock_tokens_in_2": 340,
                "mock_tokens_out_2": 95,
                "mock_llm_calls_1": 2,
                "mock_llm_calls_2": 1,
            },
        },
        {
            "task_id": "clock_set_alarm",
            "suite": "androidworld",
            "goal": "Set an alarm for 07:30 in Clock.",
            "app_names": ["com.android.deskclock"],
            "complexity": 1.0,
            "code": (
                "phone.launch('com.android.deskclock')\n"
                "ui = phone.dump()\n"
                "phone.click('#fab_alarm')\n"
                "phone.click('#alarm_confirm')\n"
                "return {'alarm': '07:30', 'elements': ui.get('element_count', 0)}"
            ),
            "second_run_code": (
                "phone.launch('com.android.deskclock')\n"
                "phone.click('#fab_alarm')\n"
                "phone.click('#alarm_confirm')\n"
                "return {'alarm': '07:30', 'cached': True}"
            ),
            "expected_texts": ["07:30"],
            "metadata": {
                "mock_tokens_in_1": 810,
                "mock_tokens_out_1": 180,
                "mock_tokens_in_2": 290,
                "mock_tokens_out_2": 80,
                "mock_llm_calls_1": 2,
                "mock_llm_calls_2": 1,
            },
        },
        {
            "task_id": "settings_wifi_check",
            "suite": "androidworld",
            "goal": "Open Network & internet in Settings and inspect Wi-Fi state.",
            "app_names": ["com.android.settings"],
            "complexity": 1.0,
            "code": (
                "phone.launch('com.android.settings')\n"
                "ui = phone.dump()\n"
                "phone.click('#network_settings')\n"
                "return {'wifi': 'enabled', 'elements': ui.get('element_count', 0)}"
            ),
            "second_run_code": (
                "phone.launch('com.android.settings')\n"
                "phone.click('#network_settings')\n"
                "return {'wifi': 'enabled', 'cached': True}"
            ),
            "expected_texts": ["enabled"],
            "metadata": {
                "mock_tokens_in_1": 740,
                "mock_tokens_out_1": 150,
                "mock_tokens_in_2": 260,
                "mock_tokens_out_2": 70,
                "mock_llm_calls_1": 2,
                "mock_llm_calls_2": 1,
            },
        },
    ],
    "phoneharness": [
        {
            "task_id": "markor_create_note",
            "suite": "phoneharness",
            "goal": "Create and save a note in Markor.",
            "app_names": ["net.gsantner.markor"],
            "complexity": 1.5,
            "code": (
                "phone.launch('net.gsantner.markor')\n"
                "phone.dump()\n"
                "phone.click('#fab_add_new_item')\n"
                "phone.fill('#new_file_dialog__name', 'bench.md')\n"
                "phone.click('#action_save')\n"
                "return {'note': 'bench.md'}"
            ),
            "second_run_code": (
                "phone.launch('net.gsantner.markor')\n"
                "phone.click('#fab_add_new_item')\n"
                "phone.fill('#new_file_dialog__name', 'bench.md')\n"
                "phone.click('#action_save')\n"
                "return {'note': 'bench.md', 'cached': True}"
            ),
            "expected_texts": ["bench.md"],
            "metadata": {
                "mock_tokens_in_1": 960,
                "mock_tokens_out_1": 230,
                "mock_tokens_in_2": 320,
                "mock_tokens_out_2": 90,
                "mock_llm_calls_1": 2,
                "mock_llm_calls_2": 1,
            },
        },
        {
            "task_id": "calculator_multiply",
            "suite": "phoneharness",
            "goal": "Multiply 19 by 373 in Fossify Calculator.",
            "app_names": ["org.fossify.math"],
            "complexity": 1.0,
            "code": (
                "phone.launch('org.fossify.math')\n"
                "phone.dump()\n"
                "phone.click('#btn_equals')\n"
                "return {'result': '7087'}"
            ),
            "second_run_code": (
                "phone.launch('org.fossify.math')\n"
                "phone.click('#btn_equals')\n"
                "return {'result': '7087', 'cached': True}"
            ),
            "expected_texts": ["7087"],
            "metadata": {
                "mock_tokens_in_1": 680,
                "mock_tokens_out_1": 140,
                "mock_tokens_in_2": 220,
                "mock_tokens_out_2": 60,
                "mock_llm_calls_1": 1,
                "mock_llm_calls_2": 1,
            },
        },
    ],
    "aw_extend": [
        {
            "task_id": "cross_app_clipboard_transfer",
            "suite": "aw_extend",
            "goal": "Copy a value from Calculator and paste it into Markor.",
            "app_names": ["org.fossify.math", "net.gsantner.markor"],
            "complexity": 2.0,
            "code": (
                "phone.launch('org.fossify.math')\n"
                "phone.dump()\n"
                "phone.clipboard('4242')\n"
                "phone.launch('net.gsantner.markor')\n"
                "phone.click('#action_save')\n"
                "return {'copied': '4242'}"
            ),
            "second_run_code": (
                "phone.launch('org.fossify.math')\n"
                "phone.clipboard('4242')\n"
                "phone.launch('net.gsantner.markor')\n"
                "phone.click('#action_save')\n"
                "return {'copied': '4242', 'cached': True}"
            ),
            "expected_texts": ["4242"],
            "metadata": {
                "mock_tokens_in_1": 1100,
                "mock_tokens_out_1": 280,
                "mock_tokens_in_2": 390,
                "mock_tokens_out_2": 110,
                "mock_llm_calls_1": 2,
                "mock_llm_calls_2": 1,
            },
        },
    ],
}


def normalize_task(
    raw: BenchmarkTask | TaskEvalLike | dict[str, Any],
    *,
    default_suite: str = "androidworld",
) -> BenchmarkTask:
    """Normalize a dict, ``BenchmarkTask``, or duck-typed ``TaskEval`` into ``BenchmarkTask``."""
    if isinstance(raw, BenchmarkTask):
        return raw

    if isinstance(raw, dict):
        task_id = raw.get("task_id") or raw.get("name") or raw.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError(f"Task dict missing non-empty 'task_id'/'name'/'id': {raw!r}")
        suite = str(raw.get("suite") or default_suite)
        raw_comp = raw.get("complexity")
        complexity = 1.0 if raw_comp is None else float(raw_comp)
        return BenchmarkTask(
            task_id=task_id,
            suite=suite,
            goal=str(raw.get("goal") or raw.get("prompt") or ""),
            app_names=tuple(str(x) for x in (raw.get("app_names") or ())),
            complexity=complexity,
            code=raw.get("code"),
            second_run_code=raw.get("second_run_code"),
            expected_texts=tuple(str(x) for x in (raw.get("expected_texts") or ())),
            metadata=dict(raw.get("metadata") or {}),
            task_eval=raw.get("task_eval"),
        )

    if isinstance(raw, TaskEvalLike) or (
        hasattr(raw, "initialize_task") and hasattr(raw, "is_successful") and hasattr(raw, "tear_down")
    ):
        task_id = str(getattr(raw, "name", None) or getattr(raw, "task_id", None) or type(raw).__name__)
        goal = str(getattr(raw, "goal", ""))
        app_names = tuple(str(x) for x in (getattr(raw, "app_names", None) or ()))
        raw_comp = getattr(raw, "complexity", None)
        complexity = 1.0 if raw_comp is None else float(raw_comp)
        return BenchmarkTask(
            task_id=task_id,
            suite=default_suite,
            goal=goal,
            app_names=app_names,
            complexity=complexity,
            task_eval=raw,
        )

    raise TypeError(f"Unsupported task object: {type(raw).__name__}")


def _instantiate_registry_item(name: str, entry: Any) -> Any:
    if isinstance(entry, type):
        try:
            inst = entry()
        except TypeError:
            inst = entry(params={})
        if not getattr(inst, "name", None):
            try:
                inst.name = name
            except Exception:
                pass
        return inst
    if callable(entry) and not (hasattr(entry, "initialize_task") and hasattr(entry, "is_successful")):
        inst = entry()
        if not getattr(inst, "name", None):
            try:
                inst.name = name
            except Exception:
                pass
        return inst
    return entry


def _extract_from_android_world_registry(reg_obj: Any) -> list[BenchmarkTask]:
    raw_entries: list[tuple[str, Any]] = []

    if hasattr(reg_obj, "TaskRegistry"):
        reg_cls = reg_obj.TaskRegistry
        reg_inst = reg_cls() if isinstance(reg_cls, type) else reg_cls
        if hasattr(reg_inst, "get_registry"):
            reg_map = reg_inst.get_registry(getattr(reg_obj, "TaskRegistry", None) and getattr(reg_inst, "ANDROID_WORLD_FAMILY", "android_world"))
            if isinstance(reg_map, dict):
                raw_entries.extend((str(k), v) for k, v in reg_map.items())
        elif hasattr(reg_inst, "ALL_TASKS"):
            all_tasks = reg_inst.ALL_TASKS
            if isinstance(all_tasks, dict):
                raw_entries.extend((str(k), v) for k, v in all_tasks.items())
            elif isinstance(all_tasks, (list, tuple)):
                raw_entries.extend(
                    (str(getattr(v, "name", None) or getattr(v, "__name__", None) or f"task_{i}"), v)
                    for i, v in enumerate(all_tasks)
                )
    elif hasattr(reg_obj, "get_registry"):
        reg_map = reg_obj.get_registry()
        if isinstance(reg_map, dict):
            raw_entries.extend((str(k), v) for k, v in reg_map.items())
        elif isinstance(reg_map, (list, tuple)):
            raw_entries.extend(
                (str(getattr(v, "name", None) or getattr(v, "__name__", None) or f"task_{i}"), v)
                for i, v in enumerate(reg_map)
            )
    elif hasattr(reg_obj, "ALL_TASKS"):
        all_tasks = reg_obj.ALL_TASKS
        if isinstance(all_tasks, dict):
            raw_entries.extend((str(k), v) for k, v in all_tasks.items())
        elif isinstance(all_tasks, (list, tuple)):
            raw_entries.extend(
                (str(getattr(v, "name", None) or getattr(v, "__name__", None) or f"task_{i}"), v)
                for i, v in enumerate(all_tasks)
            )

    tasks: list[BenchmarkTask] = []
    for name, entry in raw_entries:
        inst = _instantiate_registry_item(name, entry)
        bt = normalize_task(inst, default_suite="androidworld")
        if bt.task_id == type(inst).__name__ and name:
            bt.task_id = name
        tasks.append(bt)
    return tasks


def load_tasks(
    suite: str,
    *,
    tasks_file: str | Path | None = None,
    mock: bool = False,
    max_tasks: int | None = None,
    registry: Any = None,
) -> list[BenchmarkTask]:
    """Load tasks from a JSON/JSONL file, built-in offline mock catalog, or ``android_world.registry``."""
    if suite not in VALID_SUITES and suite != "all":
        raise ValueError(f"Invalid suite {suite!r}; expected one of {sorted(VALID_SUITES)} or 'all'")
    if max_tasks is not None and max_tasks < 0:
        raise ValueError(f"max_tasks must be >= 0, got {max_tasks}")

    tasks: list[BenchmarkTask] = []
    if tasks_file is not None:
        p = Path(tasks_file)
        if not p.is_file():
            raise FileNotFoundError(f"Tasks file not found: {p}")
        text = p.read_text(encoding="utf-8").strip()
        default_suite = "androidworld" if suite == "all" else suite
        raw_items: list[Any] = []
        if text:
            if text.startswith("["):
                loaded = json.loads(text)
                if not isinstance(loaded, list):
                    raise ValueError(f"Expected JSON array in {p}")
                raw_items = loaded
            else:
                for lineno, line in enumerate(text.splitlines(), 1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        raw_items.append(json.loads(stripped))
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"{p}:{lineno}: invalid JSON: {exc}") from exc
        normalized = [normalize_task(item, default_suite=default_suite) for item in raw_items]
        tasks = [t for t in normalized if suite == "all" or t.suite == suite]

    elif mock:
        suites_to_load = list(_BUILTIN_MOCK_TASKS.keys()) if suite == "all" else [suite]
        for s in suites_to_load:
            for item in _BUILTIN_MOCK_TASKS.get(s, []):
                tasks.append(normalize_task(item, default_suite=s))

    elif suite == "androidworld":
        reg = registry
        if reg is None:
            try:
                reg = importlib.import_module("android_world.registry")
            except ImportError as exc:
                raise RuntimeError(
                    "External 'android_world' package is not installed. "
                    "Pass --mock for offline smoke runs or --tasks <path> for custom task definitions."
                ) from exc
        tasks = _extract_from_android_world_registry(reg)
        if not tasks:
            raise RuntimeError("android_world registry returned zero tasks.")

    else:
        raise RuntimeError(
            f"Suite {suite!r} requires --tasks <path> or --mock when no external task catalog is configured."
        )

    if max_tasks is not None:
        tasks = tasks[:max_tasks]
    return tasks


class _MockInstalledApp:
    def __init__(self, source: str, package: str = "com.example.mock") -> None:
        self.source = source
        self.package = package

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "package": self.package, "installed": True}


def _wire_mock_server(server: McpServer, task_ref: dict[str, BenchmarkTask | None]) -> None:
    """Attach deterministic in-memory mock handlers to ``server`` so ADB is never invoked."""
    adb_obj: Any = server.adb
    engine_obj: Any = server.engine
    adb_obj.connect = lambda timeout=10.0: True
    adb_obj.provision_silent = lambda force=False, quiet=True: {"provisioned": True}
    adb_obj.launch_app = lambda pkg: {"launched": True, "package": str(pkg)}
    adb_obj.open_url = lambda uri, package=None: {"opened": True, "uri": str(uri)}
    adb_obj.install_apk = lambda src, **kw: _MockInstalledApp(str(src))
    adb_obj.stop_app = lambda pkg: True
    adb_obj.trim_background_apps = lambda keep_packages=None, include_system_bloat=True: []
    adb_obj.set_clipboard = lambda text: True
    adb_obj.get_clipboard = lambda: ""
    adb_obj.get_notifications = lambda: []
    adb_obj.list_launcher_apps = lambda: []
    engine_obj.helper.close = lambda: None

    def _mock_screen_data(
        max_elements: int = 80,
        include_ime: bool = False,
        include_systemui: bool = False,
    ) -> dict[str, Any]:
        bt = task_ref.get("current")
        pkg = bt.app_names[0] if bt and bt.app_names else "com.example.mock"
        expected = list(bt.expected_texts) if bt else ["OK"]
        elements: list[dict[str, Any]] = [
            {
                "id": 1,
                "class": "Button",
                "label": expected[0] if expected else "OK",
                "clickable": True,
                "editable": False,
                "resource_id": f"{pkg}:id/primary_action",
                "center": [540, 960],
            },
            {
                "id": 2,
                "class": "EditText",
                "label": "Input",
                "clickable": True,
                "editable": True,
                "resource_id": f"{pkg}:id/input_field",
                "center": [540, 600],
            },
        ]
        return {
            "foreground": {"package": pkg},
            "display_size": [1080, 1920],
            "element_count": len(elements),
            "elements": elements[:max_elements],
            "formatted_text": f"[#1] | Button: '{elements[0]['label']}' | ID: primary_action",
        }

    def _mock_execute_action(step: dict[str, Any]) -> dict[str, Any]:
        act_type = str(step.get("type") or step.get("cmd") or "click")
        if act_type == "capture":
            return {"success": True, "var": step.get("var", "_cm_tmp"), "value": "mock"}
        return {"success": True, "type": act_type, "selector": step.get("selector")}

    engine_obj.get_screen_data = _mock_screen_data
    engine_obj.execute_action = _mock_execute_action


def _normalize_turn(raw: AgentTurnResult | str | dict[str, Any]) -> AgentTurnResult:
    if isinstance(raw, AgentTurnResult):
        return raw
    if isinstance(raw, str):
        return AgentTurnResult(code=raw, tokens_in=0, tokens_out=0, llm_calls=1)
    if isinstance(raw, dict):
        return AgentTurnResult(
            code=str(raw.get("code") or ""),
            tokens_in=int(raw.get("tokens_in", 0)),
            tokens_out=int(raw.get("tokens_out", 0)),
            llm_calls=int(raw.get("llm_calls", 1)),
        )
    raise TypeError(f"Unsupported agent turn return type: {type(raw).__name__}")


class AndroidWorldAdapter:
    """Drives AgentDroid ``McpServer`` against normalized or AndroidWorld ``TaskEval`` tasks."""

    def __init__(
        self,
        *,
        serial: str | None = None,
        server: McpServer | None = None,
        env: Any = None,
        agent_fn: AgentFn | None = None,
        evaluator: EvaluatorFn | None = None,
        logger: MetricsLogger | None = None,
        safe_mode: bool | None = None,
        clean_after: bool = True,
        mock: bool = False,
        max_turns: int = 1,
    ) -> None:
        self.mock = bool(mock)
        self.env = env
        self.agent_fn = agent_fn
        self.evaluator = evaluator
        self.logger = logger
        self.clean_after = bool(clean_after)
        self.max_turns = max(1, int(max_turns))
        self._mock_task_ref: dict[str, BenchmarkTask | None] = {"current": None}

        if server is not None:
            self.server = server
        else:
            effective_serial = serial or ("mock:5555" if self.mock else None)
            self.server = McpServer(serial=effective_serial, safe_mode=safe_mode, codemode=True)
            if self.mock:
                _wire_mock_server(self.server, self._mock_task_ref)

        self.serial = str(self.server.adb.serial)

    def _default_turn(self, task: BenchmarkTask, context: dict[str, Any]) -> AgentTurnResult:
        run_index = int(context.get("run_index", 1))
        if run_index >= 2 and task.second_run_code:
            code = task.second_run_code
        elif task.code:
            code = task.code
        else:
            app_pkg = task.app_names[0] if task.app_names else "com.android.settings"
            code = (
                f"phone.launch({app_pkg!r})\n"
                "ui = phone.dump()\n"
                "return {'elements': ui.get('element_count', 0)}"
            )

        meta = task.metadata or {}
        if self.mock:
            suffix = "2" if run_index >= 2 else "1"
            t_in = int(meta.get(f"mock_tokens_in_{suffix}", 300 if run_index >= 2 else 800))
            t_out = int(meta.get(f"mock_tokens_out_{suffix}", 80 if run_index >= 2 else 200))
            llm = int(meta.get(f"mock_llm_calls_{suffix}", 1))
            return AgentTurnResult(code=code, tokens_in=t_in, tokens_out=t_out, llm_calls=llm)

        return AgentTurnResult(
            code=code,
            tokens_in=int(meta.get("tokens_in", 0)),
            tokens_out=int(meta.get("tokens_out", 0)),
            llm_calls=int(meta.get("llm_calls", 0)),
        )

    def run_task(
        self,
        task: BenchmarkTask | TaskEvalLike | dict[str, Any],
        *,
        run_index: int = 1,
    ) -> TaskMetrics:
        bt = normalize_task(task)
        if run_index < 1:
            raise ValueError(f"run_index must be >= 1, got {run_index}")

        self._mock_task_ref["current"] = bt
        self.server.reset_metrics()
        started = time.monotonic()

        success = False
        error_msg: str | None = None
        last_payload: dict[str, Any] = {}
        initialized = False

        try:
            if bt.task_eval is not None:
                bt.task_eval.initialize_task(self.env)
                initialized = True

            context: dict[str, Any] = {
                "serial": self.serial,
                "run_index": run_index,
                "warm_cache": run_index >= 2,
                "app_cards": load_app_cards(),
                "last_error": None,
                "last_result": None,
            }

            turns = self.max_turns if self.agent_fn is not None else 1
            is_error = False
            for turn_idx in range(1, turns + 1):
                if self.agent_fn is not None:
                    raw_turn = self.agent_fn(bt, context)
                    if raw_turn is None:
                        break
                    turn = _normalize_turn(raw_turn)
                    if not turn.code.strip():
                        break
                else:
                    turn = self._default_turn(bt, context)

                resp = self.server.handle_request({
                    "jsonrpc": "2.0",
                    "id": turn_idx,
                    "method": "tools/call",
                    "params": {
                        "name": "mobile_codemode",
                        "arguments": {
                            "code": turn.code,
                            "clean_after": self.clean_after,
                        },
                    },
                })
                if turn.tokens_in or turn.tokens_out or turn.llm_calls:
                    self.server.record_llm_usage(
                        tokens_in=turn.tokens_in,
                        tokens_out=turn.tokens_out,
                        llm_calls=turn.llm_calls,
                    )

                rpc_result = (resp or {}).get("result") or {}
                content = rpc_result.get("content") or []
                text_out = str(content[0].get("text") or "") if content else ""
                try:
                    last_payload = json.loads(text_out) if text_out else {}
                except json.JSONDecodeError:
                    last_payload = {"raw_text": text_out}

                call_err = bool(rpc_result.get("isError")) or not bool(last_payload.get("ok", True))
                if call_err:
                    is_error = True
                    err_detail = last_payload.get("error") or text_out or "mobile_codemode failed"
                    error_msg = str(err_detail)
                    context["last_error"] = error_msg
                else:
                    is_error = False
                    error_msg = None
                context["last_result"] = last_payload

            if bt.task_eval is not None:
                score = bt.task_eval.is_successful(self.env)
                if isinstance(score, bool):
                    success = score
                elif isinstance(score, (int, float)):
                    success = float(score) >= 1.0
                else:
                    success = bool(score)
                if not success and error_msg is None:
                    error_msg = "task_eval.is_successful returned failure"
            elif self.evaluator is not None:
                success = bool(self.evaluator(bt, last_payload, self.server))
                if not success and error_msg is None:
                    error_msg = "custom evaluator returned False"
            elif bt.expected_texts:
                blob = json.dumps(last_payload, ensure_ascii=False).lower()
                missing = [t for t in bt.expected_texts if t.lower() not in blob]
                success = (not is_error) and (not missing)
                if missing and error_msg is None:
                    error_msg = f"Missing expected texts in result: {missing!r}"
            else:
                success = not is_error

        except Exception as exc:
            success = False
            error_msg = f"{type(exc).__name__}: {exc}"
        finally:
            if bt.task_eval is not None and (initialized or hasattr(bt.task_eval, "tear_down")):
                try:
                    bt.task_eval.tear_down(self.env)
                except Exception as td_exc:
                    if error_msg is None:
                        error_msg = f"tear_down error: {type(td_exc).__name__}: {td_exc}"
            self._mock_task_ref["current"] = None

        m = self.server.get_metrics()
        wall_time = round(max(time.monotonic() - started, float(m.get("wall_time_sec", 0.0))), 6)
        metrics = TaskMetrics(
            task_id=bt.task_id,
            suite=bt.suite,
            run_index=run_index,
            serial=self.serial,
            success=success,
            tokens_in=int(m.get("tokens_in", 0)),
            tokens_out=int(m.get("tokens_out", 0)),
            tokens_total=int(m.get("tokens_total", int(m.get("tokens_in", 0)) + int(m.get("tokens_out", 0)))),
            llm_calls=int(m.get("llm_calls", 0)),
            wall_time_sec=wall_time,
            device_actions=int(m.get("device_actions", 0)),
            error=error_msg,
        )
        if self.logger is not None:
            self.logger.log(metrics)
        return metrics

    def run_suite(
        self,
        tasks: Sequence[BenchmarkTask | TaskEvalLike | dict[str, Any]],
        *,
        repeat: int = 1,
        cold_app_cards: bool = False,
    ) -> tuple[list[TaskMetrics], BenchmarkSummary]:
        if repeat < 1:
            raise ValueError(f"repeat must be >= 1, got {repeat}")

        records: list[TaskMetrics] = []
        if cold_app_cards:
            prev_cards_dir = os.environ.get("AGENTDROID_APP_CARDS_DIR")
            with tempfile.TemporaryDirectory() as tmp_dir:
                os.environ["AGENTDROID_APP_CARDS_DIR"] = tmp_dir
                try:
                    for task in tasks:
                        for run_idx in range(1, repeat + 1):
                            records.append(self.run_task(task, run_index=run_idx))
                finally:
                    if prev_cards_dir is None:
                        os.environ.pop("AGENTDROID_APP_CARDS_DIR", None)
                    else:
                        os.environ["AGENTDROID_APP_CARDS_DIR"] = prev_cards_dir
        else:
            for task in tasks:
                for run_idx in range(1, repeat + 1):
                    records.append(self.run_task(task, run_index=run_idx))

        return records, summarize_metrics(records)
