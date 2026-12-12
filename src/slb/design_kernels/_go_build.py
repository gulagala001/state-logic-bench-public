"""Build the staged, offline Go workspace shared by the Go kernel harnesses."""

import os
import shutil
import subprocess
from pathlib import Path


def _compile_go(stage: Path, binary: Path, invalid_candidate: type[Exception]) -> None:
    go = shutil.which("go")
    if go is None:
        raise RuntimeError("Go 1.22+ must be installed on PATH")
    for required in ("go.mod", "contract.go", "harness_main.go"):
        if not (stage / required).is_file():
            raise RuntimeError(f"missing staged Go harness file: {required}")
    env = {**os.environ, "CGO_ENABLED": "0", "GOENV": "off", "GOFLAGS": "", "GOPROXY": "off",
           "GOSUMDB": "off", "GOTOOLCHAIN": "local", "GOWORK": "off"}
    result = subprocess.run(
        [go, "build", "-o", str(binary), "contract.go", "solution.go", "harness_main.go"],
        cwd=stage, env=env, capture_output=True, timeout=65,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise invalid_candidate(f"go build failed ({result.returncode}): {detail[:1500]}")
