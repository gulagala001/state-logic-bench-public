"""Measure A1 tokens from client traffic on the current base or fixed tree."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path


def main() -> None:
    assets = Path(__file__).resolve().parent
    scenarios = json.loads((assets / "a1_scenarios.json").read_text(encoding="utf-8"))
    expected = {row["id"] for row in scenarios["scenarios"]}
    env = {
        **os.environ,
        "GOENV": "off",
        "GOFLAGS": "",
        "GOTOOLCHAIN": "local",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOWORK": "off",
    }
    # Apply the private probe in a scratch directory, never in the tree being
    # diagnosed. Go compiles this external test against the current module.
    with tempfile.TemporaryDirectory(prefix="slb_nats_a1_") as tmp:
        subprocess.run(["git", "apply", str(assets / "test.patch")], cwd=tmp, check=True, timeout=4)
        probe = Path(tmp) / "server/slbprobe/slb_deferred_pull_statuses_test.go"
        result = subprocess.run(
            ["go", "test", "-mod=vendor", "-v", "-count=1", "-timeout=36s", str(probe),
             "-args", "-slb-observe-only"],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=49,
        )
    if result.returncode:
        raise SystemExit(result.stdout + result.stderr)
    pairs = re.findall(r"SLB_OBSERVATION ([a-z_]+) ([A-Z0-9_]+)$", result.stdout, re.MULTILINE)
    outputs = dict(pairs)
    if len(pairs) != len(expected) or set(outputs) != expected:
        raise SystemExit(f"Missing, duplicate, or unknown observations: {pairs!r}\n{result.stdout}")
    print(json.dumps(outputs, sort_keys=True))


if __name__ == "__main__":
    main()
