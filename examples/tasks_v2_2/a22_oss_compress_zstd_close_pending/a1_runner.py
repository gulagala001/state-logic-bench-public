"""Observe public zstd behavior on the materialized workspace."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path


def main() -> None:
    source = Path(__file__).with_name("a1_probe_test.go")
    probe = Path("zstd/slb_a1_close_pending_test.go")
    with probe.open("xb") as dest:
        dest.write(source.read_bytes())
    try:
        result = subprocess.run(
            ["go", "test", "-v", "-count=1", "-timeout=45s", "-run", "^TestSLBObserveClosePending$", "./zstd"],
            capture_output=True, text=True, encoding="utf-8", timeout=55,
        )
    finally:
        probe.unlink()
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    outcomes = {}
    for line in result.stdout.splitlines():
        if line.startswith("SLB_OBSERVED "):
            _, scenario, token = line.split()
            if scenario in outcomes:
                raise ValueError(f"duplicate observation for {scenario}")
            outcomes[scenario] = token
    print(json.dumps(outcomes))


if __name__ == "__main__":
    main()
