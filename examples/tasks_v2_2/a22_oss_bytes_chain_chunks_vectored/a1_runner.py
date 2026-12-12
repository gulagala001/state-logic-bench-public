"""Observe the pinned crate's public Buf behavior without a Cargo build."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path


PROBE = r"""
use bytes::Buf;
use std::io::IoSlice;

struct Window<'a>(&'a [u8], usize);

impl Buf for Window<'_> {
    fn remaining(&self) -> usize {
        self.0.len()
    }

    fn chunk(&self) -> &[u8] {
        &self.0[..self.0.len().min(self.1)]
    }

    fn advance(&mut self, count: usize) {
        self.0 = &self.0[count..];
    }
}

fn view<const N: usize>(buf: &impl Buf) -> Vec<String> {
    let before = buf.remaining();
    let chunk = buf.chunk().to_vec();
    let mut slots = [IoSlice::new(b"sentinel"); N];
    let n = buf.chunks_vectored(&mut slots);
    let (reported, untouched) = slots.split_at(n);
    assert!(untouched.iter().all(|s| &**s == b"sentinel"));
    assert_eq!(buf.remaining(), before);
    assert_eq!(buf.chunk(), chunk);
    reported
        .iter()
        .map(|s| std::str::from_utf8(s).unwrap().to_owned())
        .collect()
}

fn report(id: &str, token: &str) {
    println!("{id} {token}");
}

fn main() {
    let buf = Window(b"abcd", 2).chain(&b"EF"[..]);
    assert_eq!(buf.remaining(), 6);
    report("partial_first_snapshot", match view::<3>(&buf).join("|").as_str() {
        "ab|EF" => "AB_THEN_EF",
        "ab" => "AB_ONLY",
        other => panic!("unexpected partial view: {other}"),
    });

    let buf = (&b"ab"[..]).chain((&b"c"[..]).chain(Window(b"def", 2)))
        .chain(&b"GH"[..]).chain(&b"IJ"[..]);
    assert_eq!(buf.remaining(), 10);
    report("nested_partial_snapshot", match view::<6>(&buf).join("|").as_str() {
        "ab|c|de|GH|IJ" => "AB_C_DE_GH_IJ",
        "ab|c|de" => "AB_C_DE",
        other => panic!("unexpected nested view: {other}"),
    });

    let mut buf = Window(b"abcd", 2).chain(&b"XYZ"[..]);
    let mut output = String::new();
    while buf.has_remaining() {
        let before = buf.remaining();
        let bytes = view::<3>(&buf).concat();
        assert!(!bytes.is_empty() && bytes.len() <= before);
        buf.advance(bytes.len());
        assert_eq!(buf.remaining(), before - bytes.len());
        output.push_str(&bytes);
    }
    report("drain_after_writes", match output.as_str() {
        "abXYZYZ" => "TRANSCRIPT_ABXYZYZ",
        "abcdXYZ" => "TRANSCRIPT_ABCDXYZ",
        other => panic!("unexpected drain transcript: {other}"),
    });

    let mut buf = Window(b"abcd", 2).chain(&b"EF"[..]);
    assert_eq!(buf.remaining(), 6);
    let first = view::<1>(&buf);
    assert_eq!(first, ["ab"]);
    buf.advance(first[0].len());
    assert_eq!(buf.remaining(), 4);
    assert_eq!(view::<1>(&buf), ["cd"]);
    report("one_slot_partial_first", "ONE_SLOT_AB_THEN_CD");

    let buf = (&b"abc"[..]).chain(&b"de"[..]);
    assert_eq!(buf.remaining(), 5);
    assert_eq!(buf.chunk(), b"abc");
    assert!(view::<0>(&buf).is_empty());
    report("zero_slots", "ZERO_SLOTS_NO_MOVEMENT");

    let mut buf = Window(b"", 2).chain(&b"XYZ"[..]);
    assert_eq!(buf.remaining(), 3);
    assert_eq!(view::<3>(&buf), ["XYZ"]);
    buf.advance(1);
    assert_eq!(buf.remaining(), 2);
    assert_eq!(view::<3>(&buf), ["YZ"]);
    report("empty_first", "EMPTY_FIRST_XYZ_THEN_YZ");

    let mut buf = (&b"abc"[..]).chain(&b"de"[..]);
    assert_eq!(buf.remaining(), 5);
    assert_eq!(view::<3>(&buf), ["abc", "de"]);
    buf.advance(1);
    assert_eq!(buf.remaining(), 4);
    assert_eq!(view::<3>(&buf), ["bc", "de"]);
    buf.advance(2);
    assert_eq!(buf.remaining(), 2);
    assert_eq!(buf.chunk(), b"de");
    assert_eq!(view::<3>(&buf), ["de"]);
    buf.advance(2);
    assert_eq!(buf.remaining(), 0);
    assert!(buf.chunk().is_empty());
    assert!(view::<3>(&buf).is_empty());
    report("contiguous_to_exact_boundary", "CONTIGUOUS_VIEWS_THEN_EMPTY");

    let mut buf = Window(b"abcd", 2).chain(&b"XYZ"[..]);
    buf.advance(5);
    assert_eq!(buf.remaining(), 2);
    assert_eq!(buf.chunk(), b"YZ");
    assert_eq!(view::<3>(&buf), ["YZ"]);
    report("advance_across_boundary", "SKIP_FIVE_LEAVES_YZ");
}
"""


def main() -> None:
    # The certifier sets cwd to the base or patched workspace. Keep all build
    # products elsewhere, and compile the same crate and feature in both runs.
    with tempfile.TemporaryDirectory(prefix="slb_bytes_a1_") as directory:
        scratch = Path(directory)
        rlib = scratch / "libbytes.rlib"
        probe = scratch / "probe.rs"
        binary = scratch / "probe"
        probe.write_text(PROBE, encoding="utf-8")
        rustc = ["rustc", "--edition=2021"]
        subprocess.run(
            [*rustc, "--crate-name", "bytes", "--crate-type", "lib", "--cfg", 'feature="std"',
             "src/lib.rs", "-o", str(rlib)], check=True, timeout=10,
        )
        subprocess.run(
            [*rustc, str(probe), "--extern", f"bytes={rlib}", "-o", str(binary)],
            check=True, timeout=10,
        )
        stdout = subprocess.check_output([str(binary)], text=True, encoding="utf-8", timeout=3)

    outcomes = {}
    for line in stdout.splitlines():
        scenario, outcome = line.split()
        if scenario in outcomes:
            raise ValueError(f"Repeated probe scenario: {scenario}")
        outcomes[scenario] = outcome
    print(json.dumps(outcomes))


if __name__ == "__main__":
    main()
