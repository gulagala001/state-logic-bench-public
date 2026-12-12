"""Collect ordered writes from the pinned crate; no expected outcomes in the probe."""

import json
import os
import subprocess
import tempfile
from pathlib import Path


PROBE = r"""
use std::num::NonZeroU16;
use ratatui_core::{
    buffer::{Buffer, CellDiffOption as Opt},
    layout::Rect,
    style::{Color, Modifier},
};

fn observe(id: &str, old: &Buffer, new: &Buffer) {
    let mut code = String::from("W");
    for (x, y, _) in old.diff_iter(new) {
        code.push_str(&format!("_{}", x + y * old.area.width));
    }
    println!("TRACE {id} {}", if code == "W" { "NONE" } else { &code });
}

#[test]
fn dashboard() {
    let empty = Buffer::empty(Rect::new(0, 0, 6, 1));
    let mut old = empty.clone();
    old.content[2].set_symbol("森");
    let mut new = empty.clone();
    new.content[1].set_symbol("池");
    observe("plain", &old, &new);
    let mut red = new.clone();
    red.content[1].set_bg(Color::Red);
    observe("moving_fill", &old, &red);
    let mut underline = old.clone();
    underline.content[2].modifier = Modifier::UNDERLINED;
    observe("underline", &underline, &new);
    let mut marker = new.clone();
    marker.content[3].set_symbol("*");
    observe("new_marker", &old, &marker);
    let mut covered = old.clone();
    covered.content[3].set_symbol("*");
    observe("stored_marker", &covered, &marker);
    let mut protected = red.clone();
    protected.content[3].set_diff_option(Opt::Skip);
    observe("overlay", &old, &protected);
    let mut forced = empty.clone();
    forced.content[1].set_symbol("O").set_bg(Color::Blue)
        .set_diff_option(Opt::ForcedWidth(NonZeroU16::new(2).unwrap()));
    observe("badge", &old, &forced);

    let mut two = old.clone();
    two.content[0].set_symbol("風").set_bg(Color::Red);
    let mut tail = red.clone();
    tail.content[0].set_symbol("a");
    observe("ticker", &two, &tail);
    let mut hidden = old.clone();
    hidden.content[1].set_symbol("風");
    hidden.content[3].set_symbol("*");
    observe("covered_head", &hidden, &marker);
    observe("unchanged", &two, &two);

    let mut panel = Buffer::empty(Rect::new(0, 0, 6, 2));
    panel.content[5].set_symbol("雨");
    panel.content[6].set_symbol("q");
    let mut replacement = panel.clone();
    replacement.content[5].set_symbol("+");
    observe("next_row", &panel, &replacement);
    replacement.content[6].set_symbol("v");
    observe("changed_row", &panel, &replacement);
}
"""


def run_scenarios(repo_dir: Path, scenario_ids: list[str]) -> dict[str, str]:
    probe = repo_dir / "tests/slb_frame_probe.rs"
    probe.parent.mkdir(exist_ok=True)
    with probe.open("x", encoding="utf-8") as stream:
        stream.write(PROBE)
    try:
        with tempfile.TemporaryDirectory(prefix="slb-frame-target-") as target:
            result = subprocess.run(
                ["cargo", "test", "--offline", "--locked", "--test", probe.stem, "--", "--nocapture"],
                cwd=repo_dir, capture_output=True, text=True, timeout=150,
                env={**os.environ, "CARGO_TARGET_DIR": target, "CARGO_NET_OFFLINE": "true"},
            )
        if result.returncode:
            raise RuntimeError(result.stderr[-2000:] + result.stdout[-2000:])
        traces = {}
        for line in result.stdout.splitlines():
            if line.startswith("TRACE "):
                _, key, value = line.split()
                if key in traces:
                    raise ValueError(f"duplicate observation {key}")
                traces[key] = value
        return {k: traces[k] for k in scenario_ids} if scenario_ids else traces
    finally:
        probe.unlink()


if __name__ == "__main__":
    print(json.dumps(run_scenarios(Path.cwd(), [])))
