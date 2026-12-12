"""Compile and observe Tokio in an isolated, offline scratch workspace."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


MAIN = r"""
include!("slb_waker_clone_vtable.rs");

fn main() {
    println!("initial_clone {}", if initial_clone_matches() {
        "SAME_WAITER"
    } else {
        "DIFFERENT_WAITER"
    });
    println!("waiter_refresh {}", match block_on_refresh() {
        (true, 2, 0) => "RETAINED_ON_SECOND_POLL",
        (false, 5, 4) => "FOUR_REPLACEMENTS_BEFORE_CAP",
        other => panic!("unexpected registration trace: {other:?}"),
    });
    println!("join_context {}", match join_context() {
        (true, true, 3) => "SAME_WAITER_WITH_SINGLE_NOTIFICATION",
        (false, false, 3) => "DIFFERENT_WAITER_WITH_SINGLE_NOTIFICATION",
        other => panic!("unexpected entry trace: {other:?}"),
    });
    assert_eq!(external_wake(), 2);
    println!("external_wake TWO_POLLS_THEN_READY");
    abort_join();
    println!("join_abort CANCELLED_AFTER_DROP");
    complete_concurrently();
    println!("join_many EACH_RESULT_ONCE");
}
"""


def main() -> None:
    workspace = Path.cwd()
    patch = Path(__file__).with_name("test.patch")
    with tempfile.TemporaryDirectory(prefix="slb_tokio_a1_") as directory:
        scratch = Path(directory)
        for relative in ("tokio/src", "slb-offline", "vendor"):
            shutil.copytree(workspace / relative, scratch / relative)
        subprocess.run(["git", "apply", str(patch)], cwd=scratch, check=True, timeout=5)
        (scratch / "tokio/tests/slb_observe.rs").write_text(MAIN, encoding="utf-8")
        manifest = scratch / "slb-offline/Cargo.toml"
        with manifest.open("a", encoding="utf-8") as handle:
            handle.write('\n[[bin]]\nname = "slb-observe"\npath = "../tokio/tests/slb_observe.rs"\n')
        stdout = subprocess.check_output(
            ["cargo", "run", "--quiet", "--release", "--locked", "--offline",
             "--no-default-features", "--features", "rt", "--manifest-path",
             str(manifest), "--bin", "slb-observe"],
            cwd=scratch,
            env={**os.environ, "CARGO_HOME": str(scratch / "empty-cargo"),
                 "CARGO_TARGET_DIR": str(scratch / "target")},
            encoding="utf-8",
            timeout=45,
        )
    outcomes = {}
    for line in stdout.splitlines():
        scenario, outcome = line.split()
        if scenario in outcomes:
            raise ValueError(f"Repeated probe scenario: {scenario}")
        outcomes[scenario] = outcome
    print(json.dumps(outcomes))


if __name__ == "__main__":
    main()
