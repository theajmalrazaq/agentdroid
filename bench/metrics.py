"""Benchmark metrics schema, summary statistics, and streaming JSONL logger."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import math
from pathlib import Path
import threading
from typing import IO, Any

logger = logging.getLogger(__name__)

VALID_SUITES: frozenset[str] = frozenset({"androidworld", "phoneharness", "aw_extend"})


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 string with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _validate_nonneg_int(name: str, val: Any) -> int:
    if not _is_strict_int(val) or val < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {val!r}")
    return int(val)


def _normalize_timestamp(ts: Any) -> str:
    if ts is None or (isinstance(ts, str) and not ts.strip()):
        return utc_now_iso()
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        try:
            fval = float(ts)
            if not math.isfinite(fval):
                raise ValueError(f"timestamp must be finite, got {ts!r}")
            return datetime.fromtimestamp(fval, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"timestamp out of range or invalid: {ts!r}") from exc
    if isinstance(ts, str):
        s = ts.strip()
        iso_norm = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
        try:
            datetime.fromisoformat(iso_norm)
        except ValueError as exc:
            raise ValueError(f"Invalid ISO timestamp {ts!r}") from exc
        return s
    raise ValueError(f"timestamp must be an ISO UTC string or numeric epoch, got {ts!r}")


@dataclass
class TaskMetrics:
    """Per-task benchmark execution telemetry record."""

    task_id: str
    suite: str
    run_index: int
    serial: str
    success: bool
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_total: int = 0
    llm_calls: int = 0
    wall_time_sec: float = 0.0
    device_actions: int = 0
    error: str | None = None
    timestamp: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError(f"task_id must be a non-empty string, got {self.task_id!r}")
        self.task_id = self.task_id.strip()

        if not isinstance(self.suite, str) or self.suite not in VALID_SUITES:
            raise ValueError(f"Invalid suite {self.suite!r}; expected one of {sorted(VALID_SUITES)}")

        if not _is_strict_int(self.run_index) or self.run_index < 1:
            raise ValueError(f"run_index must be an integer >= 1, got {self.run_index!r}")

        if not isinstance(self.serial, str) or not self.serial.strip():
            raise ValueError(f"serial must be a non-empty string, got {self.serial!r}")
        self.serial = self.serial.strip()

        if not isinstance(self.success, bool):
            raise ValueError(f"success must be a bool, got {self.success!r}")

        self.tokens_in = _validate_nonneg_int("tokens_in", self.tokens_in)
        self.tokens_out = _validate_nonneg_int("tokens_out", self.tokens_out)
        self.tokens_total = _validate_nonneg_int("tokens_total", self.tokens_total)
        if self.tokens_total == 0 and (self.tokens_in > 0 or self.tokens_out > 0):
            self.tokens_total = self.tokens_in + self.tokens_out

        self.llm_calls = _validate_nonneg_int("llm_calls", self.llm_calls)
        self.device_actions = _validate_nonneg_int("device_actions", self.device_actions)

        if isinstance(self.wall_time_sec, bool) or not isinstance(self.wall_time_sec, (int, float)):
            raise ValueError(f"wall_time_sec must be a non-negative finite number, got {self.wall_time_sec!r}")
        wt = float(self.wall_time_sec)
        if not math.isfinite(wt) or wt < 0.0:
            raise ValueError(f"wall_time_sec must be a non-negative finite number, got {self.wall_time_sec!r}")
        self.wall_time_sec = wt

        if self.error is not None and not isinstance(self.error, str):
            raise ValueError(f"error must be a str or None, got {type(self.error).__name__}")

        self.timestamp = _normalize_timestamp(self.timestamp)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskMetrics:
        if not isinstance(data, dict):
            raise ValueError(f"TaskMetrics record must be a dict, got {type(data).__name__}")
        required = ("task_id", "suite", "run_index", "serial", "success")
        for key in required:
            if key not in data:
                raise ValueError(f"Missing required TaskMetrics field {key!r}")

        tokens_in = data.get("tokens_in", 0)
        tokens_out = data.get("tokens_out", 0)
        tokens_total = data.get("tokens_total")
        if tokens_total is None:
            tokens_total = 0

        return cls(
            task_id=data["task_id"],
            suite=data["suite"],
            run_index=data["run_index"],
            serial=data["serial"],
            success=data["success"],
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_total=tokens_total,
            llm_calls=data.get("llm_calls", 0),
            wall_time_sec=data.get("wall_time_sec", 0.0),
            device_actions=data.get("device_actions", 0),
            error=data.get("error"),
            timestamp=_normalize_timestamp(data.get("timestamp")),
        )


@dataclass
class BenchmarkSummary:
    """Aggregate summary statistics across a sequence of ``TaskMetrics``."""

    success_rate: float
    total_tasks: int
    passed_tasks: int
    median_tokens: float
    p90_tokens: float
    median_llm_calls: float
    p90_llm_calls: float
    median_wall_time_sec: float
    p90_wall_time_sec: float
    median_device_actions: float
    second_run_tokens_median: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)


def percentile(values: Sequence[float | int], pct: float) -> float:
    """Compute linear-interpolation percentile for ``pct`` in [0, 100]."""
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        raise ValueError(f"pct must be a number in [0, 100], got {pct!r}")
    p = float(pct)
    if not math.isfinite(p) or p < 0.0 or p > 100.0:
        raise ValueError(f"pct must be in [0, 100], got {pct!r}")

    if not values:
        return 0.0

    xs: list[float] = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"percentile values must be numeric, got {v!r}")
        fv = float(v)
        if not math.isfinite(fv):
            raise ValueError(f"percentile values must be finite, got {v!r}")
        xs.append(fv)
    xs.sort()

    if len(xs) == 1:
        return xs[0]

    rank = (p / 100.0) * (len(xs) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return xs[lo]
    return xs[lo] + (xs[hi] - xs[lo]) * (rank - lo)


def median(values: Sequence[float | int]) -> float:
    """Compute 50th percentile median of numeric sequence."""
    return percentile(values, 50.0)


def summarize_metrics(records: Sequence[TaskMetrics]) -> BenchmarkSummary:
    """Compute aggregate ``BenchmarkSummary`` from ``TaskMetrics`` records."""
    total = len(records)
    if total == 0:
        return BenchmarkSummary(
            success_rate=0.0,
            total_tasks=0,
            passed_tasks=0,
            median_tokens=0.0,
            p90_tokens=0.0,
            median_llm_calls=0.0,
            p90_llm_calls=0.0,
            median_wall_time_sec=0.0,
            p90_wall_time_sec=0.0,
            median_device_actions=0.0,
            second_run_tokens_median=None,
        )

    passed = sum(1 for r in records if r.success)
    tokens = [r.tokens_total for r in records]
    llm_calls = [r.llm_calls for r in records]
    wall_times = [r.wall_time_sec for r in records]
    device_actions = [r.device_actions for r in records]
    second_run_tokens = [r.tokens_total for r in records if r.run_index == 2]

    return BenchmarkSummary(
        success_rate=round(passed / total, 6),
        total_tasks=total,
        passed_tasks=passed,
        median_tokens=round(median(tokens), 4),
        p90_tokens=round(percentile(tokens, 90.0), 4),
        median_llm_calls=round(median(llm_calls), 4),
        p90_llm_calls=round(percentile(llm_calls, 90.0), 4),
        median_wall_time_sec=round(median(wall_times), 6),
        p90_wall_time_sec=round(percentile(wall_times, 90.0), 6),
        median_device_actions=round(median(device_actions), 4),
        second_run_tokens_median=round(median(second_run_tokens), 4) if second_run_tokens else None,
    )


def write_jsonl(path: str | Path, records: Sequence[TaskMetrics], *, append: bool = False) -> Path:
    """Write ``TaskMetrics`` records to a JSONL file."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with out_path.open(mode, encoding="utf-8") as fh:
        for rec in records:
            fh.write(rec.to_json() + "\n")
    return out_path


def append_jsonl(path: str | Path, record: TaskMetrics) -> Path:
    """Append a single ``TaskMetrics`` record to a JSONL file with immediate flush."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as fh:
        fh.write(record.to_json() + "\n")
        fh.flush()
    return out_path


def read_jsonl(path: str | Path, *, strict: bool = True, missing_ok: bool = False) -> list[TaskMetrics]:
    """Read ``TaskMetrics`` records from a JSONL file."""
    in_path = Path(path)
    if not in_path.exists():
        if missing_ok:
            return []
        raise FileNotFoundError(f"JSONL metrics file not found: {in_path}")

    records: list[TaskMetrics] = []
    with in_path.open("r", encoding="utf-8") as fh:
        for lineno, raw_line in enumerate(fh, 1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                records.append(TaskMetrics.from_dict(data))
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                if strict:
                    raise ValueError(f"{in_path}:{lineno}: {exc}") from exc
                logger.warning("Skipping malformed metrics line %s:%d: %s", in_path, lineno, exc)
    return records


class MetricsLogger:
    """Streaming JSONL metrics logger with immediate per-record flush."""

    def __init__(self, path: str | Path, *, append: bool = False) -> None:
        self.path = Path(path)
        self.append = bool(append)
        self._fh: IO[str] | None = None
        self._records: list[TaskMetrics] = []
        self._mode_used = "a" if self.append else "w"
        self._lock = threading.Lock()

    def _ensure_open_locked(self) -> IO[str]:
        if self._fh is None or self._fh.closed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            mode = "a" if self._records or self.append else "w"
            self._fh = self.path.open(mode, encoding="utf-8", buffering=1)
        return self._fh

    def _ensure_open(self) -> IO[str]:
        with self._lock:
            return self._ensure_open_locked()

    def __enter__(self) -> MetricsLogger:
        with self._lock:
            self._ensure_open_locked()
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    @property
    def records(self) -> list[TaskMetrics]:
        with self._lock:
            return list(self._records)

    def log(self, record: TaskMetrics) -> TaskMetrics:
        if not isinstance(record, TaskMetrics):
            raise TypeError(f"Expected TaskMetrics, got {type(record).__name__}")
        line = record.to_json() + "\n"
        with self._lock:
            fh = self._ensure_open_locked()
            fh.write(line)
            fh.flush()
            self._records.append(record)
        return record

    def flush(self) -> None:
        with self._lock:
            if self._fh is not None and not self._fh.closed:
                self._fh.flush()

    def summarize(self) -> BenchmarkSummary:
        with self._lock:
            recs = list(self._records)
        return summarize_metrics(recs)

    def close(self) -> None:
        with self._lock:
            if self._fh is not None and not self._fh.closed:
                try:
                    self._fh.flush()
                finally:
                    self._fh.close()
            self._fh = None
