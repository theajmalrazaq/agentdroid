#!/usr/bin/env python3
"""Headless no-op scrcpy / notify-send shim for E2E watch and wait_for_human tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import sys
import time


def main() -> int:
    log_path = os.environ.get("AGENTDROID_SIM_SCRCPY_LOG", "").strip()
    if log_path:
        p = Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "bin": Path(sys.argv[0]).name,
            "argv": sys.argv[1:],
            "pid": os.getpid(),
            "ts": time.time(),
        }
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    if Path(sys.argv[0]).name == "notify-send":
        return 0

    running = True

    def _stop(_sig: int, _frame: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    deadline = time.monotonic() + 15.0
    while running and time.monotonic() < deadline:
        time.sleep(0.05)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
