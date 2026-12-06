#!/usr/bin/env python3
"""PATH-prepended fake `adb` CLI shim forwarding commands to SimulatedCluster control HTTP."""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.request


def main() -> int:
    ctl_url = os.environ.get("AGENTDROID_SIM_CTL_URL", "").strip()
    if not ctl_url:
        sys.stderr.write("fake_adb: AGENTDROID_SIM_CTL_URL not set\n")
        return 1

    payload = json.dumps({"argv": sys.argv[1:]}).encode("utf-8")
    req = urllib.request.Request(
        f"{ctl_url.rstrip('/')}/adb",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"fake_adb error: {exc}\n")
        return 1

    if data.get("stdout_b64"):
        sys.stdout.buffer.write(base64.b64decode(data["stdout_b64"]))
        sys.stdout.buffer.flush()
    elif data.get("stdout"):
        sys.stdout.write(str(data["stdout"]))
        sys.stdout.flush()

    if data.get("stderr"):
        sys.stderr.write(str(data["stderr"]))
        sys.stderr.flush()

    return int(data.get("returncode", 0))


if __name__ == "__main__":
    raise SystemExit(main())
