"""Dual-mode CLI runner for AgentDroid P0-P3 opaque-box E2E tests."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import subprocess
import time
import traceback
from typing import Any

from e2e import (
    tier1_features,  # noqa: F401
    tier2_boundaries,  # noqa: F401
    tier3_pairwise,  # noqa: F401
    tier4_scenarios,  # noqa: F401
)
from e2e.registry import (
    PendingImplementationError,
    SkipModeError,
    TestContext,
    check_capabilities,
    get_registered_tests,
)


@dataclass
class TestResultRecord:
    """Structured execution record for a single E2E test."""

    test_id: str
    title: str
    tier: int
    area: str
    features: list[int]
    milestone: str
    status: str  # PASS | FAIL | PENDING_IMPL | SKIP_MODE
    duration_sec: float
    error: str | None = None
    missing_capabilities: list[str] | None = None


def _discover_live_serials(explicit: str | None) -> tuple[list[str], dict[str, str], list[str]]:
    serials: list[str] = []
    if explicit:
        serials = [s.strip() for s in explicit.split(",") if s.strip()]
    else:
        proc = subprocess.run(
            ["adb", "devices"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in (proc.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                serials.append(parts[0])

    boot_ids: dict[str, str] = {}
    warnings: list[str] = []
    seen_boot: dict[str, str] = {}
    for s in serials:
        proc = subprocess.run(
            ["adb", "-s", s, "shell", "cat /proc/sys/kernel/random/boot_id"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        bid = (proc.stdout or "").strip()
        boot_ids[s] = bid
        if bid and bid in seen_boot:
            warnings.append(f"Alias detected: {s} shares boot_id {bid} with {seen_boot[bid]}")
        elif bid:
            seen_boot[bid] = s
    return serials, boot_ids, warnings


def run_suite(
    *,
    tier: int | None = None,
    mode: str = "simulated",
    serials_arg: str | None = None,
    allow_pending: bool = False,
    json_path: str | None = None,
) -> dict[str, Any]:
    """Execute selected E2E tests and return structured report."""
    started = time.monotonic()
    strict = not allow_pending

    live_serials: list[str] = []
    boot_ids: dict[str, str] = {}
    live_warnings: list[str] = []
    if mode == "live":
        live_serials, boot_ids, live_warnings = _discover_live_serials(serials_arg)

    ctx = TestContext(
        mode=mode,
        strict=strict,
        live_serials=tuple(live_serials),
        boot_ids=boot_ids,
        allow_pending=allow_pending,
    )

    specs = get_registered_tests(tier=tier)
    cap_cache: dict[str, bool] = {}

    def _cached_missing(caps: tuple[str, ...]) -> list[str]:
        missing: list[str] = []
        for c in caps:
            if c not in cap_cache:
                cap_cache[c] = len(check_capabilities((c,))) == 0
            if not cap_cache[c]:
                missing.append(c)
        return missing

    records: list[TestResultRecord] = []
    for spec in specs:
        t0 = time.monotonic()
        if mode not in spec.modes:
            records.append(
                TestResultRecord(
                    test_id=spec.test_id,
                    title=spec.title,
                    tier=spec.tier,
                    area=spec.area,
                    features=list(spec.features),
                    milestone=spec.milestone,
                    status="SKIP_MODE",
                    duration_sec=round(time.monotonic() - t0, 4),
                    error=f"Requires mode {list(spec.modes)}",
                )
            )
            continue

        if allow_pending and spec.requires_capabilities:
            missing = _cached_missing(spec.requires_capabilities)
            if missing:
                records.append(
                    TestResultRecord(
                        test_id=spec.test_id,
                        title=spec.title,
                        tier=spec.tier,
                        area=spec.area,
                        features=list(spec.features),
                        milestone=spec.milestone,
                        status="PENDING_IMPL",
                        duration_sec=round(time.monotonic() - t0, 4),
                        missing_capabilities=missing,
                    )
                )
                continue

        try:
            spec.fn(ctx)
            records.append(
                TestResultRecord(
                    test_id=spec.test_id,
                    title=spec.title,
                    tier=spec.tier,
                    area=spec.area,
                    features=list(spec.features),
                    milestone=spec.milestone,
                    status="PASS",
                    duration_sec=round(time.monotonic() - t0, 4),
                )
            )
        except SkipModeError as exc:
            records.append(
                TestResultRecord(
                    test_id=spec.test_id,
                    title=spec.title,
                    tier=spec.tier,
                    area=spec.area,
                    features=list(spec.features),
                    milestone=spec.milestone,
                    status="SKIP_MODE",
                    duration_sec=round(time.monotonic() - t0, 4),
                    error=str(exc),
                )
            )
        except PendingImplementationError as exc:
            status = "PENDING_IMPL" if allow_pending else "FAIL"
            records.append(
                TestResultRecord(
                    test_id=spec.test_id,
                    title=spec.title,
                    tier=spec.tier,
                    area=spec.area,
                    features=list(spec.features),
                    milestone=spec.milestone,
                    status=status,
                    duration_sec=round(time.monotonic() - t0, 4),
                    error=str(exc),
                )
            )
        except Exception as exc:
            tb = traceback.format_exc(limit=4).strip()
            records.append(
                TestResultRecord(
                    test_id=spec.test_id,
                    title=spec.title,
                    tier=spec.tier,
                    area=spec.area,
                    features=list(spec.features),
                    milestone=spec.milestone,
                    status="FAIL",
                    duration_sec=round(time.monotonic() - t0, 4),
                    error=f"{type(exc).__name__}: {exc}\n{tb}",
                )
            )

    counts = {
        "total": len(records),
        "passed": sum(1 for r in records if r.status == "PASS"),
        "failed": sum(1 for r in records if r.status == "FAIL"),
        "pending_impl": sum(1 for r in records if r.status == "PENDING_IMPL"),
        "skip_mode": sum(1 for r in records if r.status == "SKIP_MODE"),
    }

    by_tier: dict[str, dict[str, int]] = {}
    for t in (1, 2, 3, 4):
        sub = [r for r in records if r.tier == t]
        if sub:
            by_tier[f"tier_{t}"] = {
                "total": len(sub),
                "passed": sum(1 for r in sub if r.status == "PASS"),
                "failed": sum(1 for r in sub if r.status == "FAIL"),
                "pending_impl": sum(1 for r in sub if r.status == "PENDING_IMPL"),
                "skip_mode": sum(1 for r in sub if r.status == "SKIP_MODE"),
            }

    by_milestone: dict[str, dict[str, int]] = {}
    for ms in sorted({r.milestone for r in records}):
        sub = [r for r in records if r.milestone == ms]
        by_milestone[ms] = {
            "total": len(sub),
            "passed": sum(1 for r in sub if r.status == "PASS"),
            "failed": sum(1 for r in sub if r.status == "FAIL"),
            "pending_impl": sum(1 for r in sub if r.status == "PENDING_IMPL"),
            "skip_mode": sum(1 for r in sub if r.status == "SKIP_MODE"),
        }

    ok = counts["failed"] == 0 and (allow_pending or counts["pending_impl"] == 0)
    report: dict[str, Any] = {
        "ok": ok,
        "mode": mode,
        "strict": strict,
        "duration_sec": round(time.monotonic() - started, 3),
        "live_serials": live_serials,
        "boot_ids": boot_ids,
        "live_warnings": live_warnings,
        "summary": counts,
        "by_tier": by_tier,
        "by_milestone": by_milestone,
        "results": [asdict(r) for r in records],
    }

    if json_path:
        out_p = Path(json_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    return report


def _print_summary(report: dict[str, Any]) -> None:
    s = report["summary"]
    gate = "STRICT" if report["strict"] else "ALLOW-PENDING"
    print(f"AgentDroid E2E Runner [{report['mode']} | {gate}] ({report['duration_sec']}s)")
    if report["live_warnings"]:
        for w in report["live_warnings"]:
            print(f"  WARN: {w}")
    print("\nBy Tier:")
    for tname, stats in report["by_tier"].items():
        print(
            f"  {tname:8s} total={stats['total']:3d}  pass={stats['passed']:3d}  "
            f"fail={stats['failed']:3d}  pending={stats['pending_impl']:3d}  skip_mode={stats['skip_mode']:2d}"
        )
    print("\nBy Milestone:")
    for ms, stats in report["by_milestone"].items():
        print(
            f"  {ms:10s} total={stats['total']:3d}  pass={stats['passed']:3d}  "
            f"fail={stats['failed']:3d}  pending={stats['pending_impl']:3d}  skip_mode={stats['skip_mode']:2d}"
        )
    failures = [r for r in report["results"] if r["status"] == "FAIL"]
    if failures:
        print(f"\nFailures ({len(failures)}):")
        for f in failures[:15]:
            first_line = str(f.get("error") or "").splitlines()[0] if f.get("error") else ""
            print(f"  - {f['test_id']} ({f['milestone']}): {first_line}")
        if len(failures) > 15:
            print(f"  ... and {len(failures) - 15} more failures")
    print(
        f"\nTotal: {s['total']} | PASS: {s['passed']} | FAIL: {s['failed']} | "
        f"PENDING_IMPL: {s['pending_impl']} | SKIP_MODE: {s['skip_mode']}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentDroid P0-P3 Opaque-Box E2E Runner")
    parser.add_argument("--tier", choices=("all", "1", "2", "3", "4"), default="all")
    parser.add_argument("--mode", choices=("simulated", "live"), default="simulated")
    parser.add_argument("--serials", default=None, help="Comma-separated ADB serials for --mode live")
    gate = parser.add_mutually_exclusive_group()
    gate.add_argument("--strict", action="store_true", help="Require 100%% pass with zero PENDING_IMPL (default)")
    gate.add_argument("--allow-pending", action="store_true", help="Allow unimplemented M1-M5 capabilities as PENDING_IMPL")
    parser.add_argument("--json", dest="json_path", default=None, help="Write structured JSON report to path")
    args = parser.parse_args(argv)

    tier_val = None if args.tier == "all" else int(args.tier)
    report = run_suite(
        tier=tier_val,
        mode=args.mode,
        serials_arg=args.serials,
        allow_pending=bool(args.allow_pending),
        json_path=args.json_path,
    )
    _print_summary(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
