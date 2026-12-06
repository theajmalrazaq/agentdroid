"""CLI runner for AgentDroid benchmark suites."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from bench.androidworld_adapter import AndroidWorldAdapter, load_tasks
from bench.metrics import MetricsLogger


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bench.runner",
        description="Run AndroidWorld / PhoneHarness / AW-Extend benchmark suites against AgentDroid MCP.",
    )
    parser.add_argument(
        "--suite",
        choices=["androidworld", "phoneharness", "aw_extend", "all"],
        default="androidworld",
        help="Benchmark suite to execute (default: androidworld).",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        choices=[1, 2],
        default=1,
        help="Number of runs per task (1 or 2; 2 measures warm App Card replay).",
    )
    parser.add_argument(
        "--serial",
        type=str,
        default=None,
        help="Target Android ADB serial (e.g. emulator-5554 or mock:5555).",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Output JSONL path for per-task TaskMetrics (default: artifacts/bench_<suite>.jsonl).",
    )
    parser.add_argument(
        "--summary-output",
        type=str,
        default=None,
        help="Optional JSON file path to write aggregate BenchmarkSummary.",
    )
    parser.add_argument(
        "--tasks",
        type=str,
        default=None,
        help="Optional path to custom JSON or JSONL task definitions.",
    )
    parser.add_argument(
        "--max-tasks",
        type=int,
        default=None,
        help="Optional cap on number of tasks loaded.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run built-in offline mock tasks and simulated device without ADB or android_world.",
    )
    parser.add_argument(
        "--safe",
        action="store_true",
        help="Enable AgentDroid --safe mode restrictions on McpServer.",
    )
    parser.add_argument(
        "--no-clean-after",
        action="store_true",
        help="Disable clean_after teardown in mobile_codemode.",
    )
    parser.add_argument(
        "--cold-app-cards",
        action="store_true",
        help="Isolate AGENTDROID_APP_CARDS_DIR in a clean temporary directory for the suite run.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print BenchmarkSummary JSON to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    tasks = load_tasks(
        args.suite,
        tasks_file=args.tasks,
        mock=args.mock,
        max_tasks=args.max_tasks,
    )
    output_path = Path(args.output) if args.output else Path(f"artifacts/bench_{args.suite}.jsonl")

    with MetricsLogger(output_path) as logger:
        adapter = AndroidWorldAdapter(
            serial=args.serial,
            logger=logger,
            safe_mode=True if args.safe else None,
            clean_after=not args.no_clean_after,
            mock=args.mock,
        )
        _records, summary = adapter.run_suite(
            tasks,
            repeat=args.repeat,
            cold_app_cards=args.cold_app_cards,
        )

    if args.summary_output:
        summary_path = Path(args.summary_output)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(summary.to_json() + "\n", encoding="utf-8")

    if args.json:
        print(summary.to_json())
    else:
        print(
            f"suite={args.suite} serial={adapter.serial} tasks={summary.total_tasks} "
            f"passed={summary.passed_tasks} success_rate={summary.success_rate:.2%} "
            f"median_tokens={summary.median_tokens} p90_tokens={summary.p90_tokens} "
            f"second_run_tokens_median={summary.second_run_tokens_median} output={output_path}"
        )

    return 0 if summary.total_tasks > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
