"""Zero-dependency offline `rustc --test` runner for pure-Rust Track A crates.

Builds the crate library (`src/lib.rs`) and requested integration test file(s)
directly with `rustc`, bypassing unused `[dev-dependencies]` in `Cargo.toml`
so authentic upstream Rust commits run 100% offline with zero manifest edits.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline rustc integration test runner")
    parser.add_argument("--crate-name", required=True, help="Crate name for src/lib.rs")
    parser.add_argument("--edition", default="2021", help="Rust edition (default: 2021)")
    parser.add_argument("--lib", default="src/lib.rs", help="Crate library entrypoint")
    parser.add_argument("--cfg", action="append", default=[], help="Extra rustc --cfg flags (repeatable)")
    parser.add_argument("selectors", nargs="+", help="Selectors of the form path/to/test.rs::test_name")
    args = parser.parse_args(argv)

    by_file: dict[str, list[str]] = {}
    for sel in args.selectors:
        if "::" in sel:
            fpath, tname = sel.split("::", 1)
            by_file.setdefault(fpath, []).append(tname)
        else:
            by_file.setdefault(sel, [])

    with tempfile.TemporaryDirectory(prefix="slb_rustc_test_") as tmp:
        tmp_p = Path(tmp)
        rlib = tmp_p / f"lib{args.crate_name}.rlib"
        lib_cmd = [
            "rustc",
            f"--edition={args.edition}",
            "--crate-name",
            args.crate_name,
            "--crate-type",
            "lib",
        ]
        for cfg in args.cfg:
            lib_cmd.extend(["--cfg", cfg])
        lib_cmd.extend([args.lib, "-o", str(rlib)])
        res_lib = subprocess.run(lib_cmd, capture_output=True, text=True)
        if res_lib.returncode != 0:
            sys.stderr.write(res_lib.stderr)
            return res_lib.returncode

        overall_rc = 0
        for idx, (fpath, names) in enumerate(by_file.items()):
            tbin = tmp_p / f"test_bin_{idx}"
            test_cmd = [
                "rustc",
                f"--edition={args.edition}",
                "--test",
                fpath,
                "--extern",
                f"{args.crate_name}={rlib}",
            ]
            for cfg in args.cfg:
                test_cmd.extend(["--cfg", cfg])
            test_cmd.extend(["-o", str(tbin)])
            res_build = subprocess.run(test_cmd, capture_output=True, text=True)
            if res_build.returncode != 0:
                sys.stderr.write(res_build.stderr)
                return res_build.returncode

            run_cmd = [str(tbin)]
            if names:
                run_cmd.extend(names)
                run_cmd.append("--exact")
            res_run = subprocess.run(run_cmd, capture_output=True, text=True)
            sys.stdout.write(res_run.stdout)
            sys.stderr.write(res_run.stderr)
            if res_run.returncode != 0:
                overall_rc = res_run.returncode
        return overall_rc


if __name__ == "__main__":
    raise SystemExit(main())
