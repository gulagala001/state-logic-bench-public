"""Measure peer-visible frame traces on the provided checkout; leave it untouched."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


PROBE = r'''package quic

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/quic-go/quic-go/internal/ackhandler"
	"github.com/quic-go/quic-go/internal/protocol"
)

// Number the packets in send order. For a feedback step in these traces the
// selected packet must actually have carried one advertisement on this tree.
func TestSLBA1CreditTraces(t *testing.T) {
	out := make(map[string]string)
	trace := func(id string, ids []protocol.StreamID, script string) {
		t.Helper()
		h := slbNewPeer(t)
		var release []func()
		for _, id := range ids {
			release = append(release, h.complete(id))
		}
		var packets [][]ackhandler.Frame
		var labels []string
		for _, step := range strings.Fields(script) {
			switch step {
			case "send", "tight":
				room := protocol.ByteCount(1200)
				if step == "tight" {
					room = 1
				}
				fs := h.send(room)
				packets = append(packets, fs)
				labels = append(labels, slbLimits(fs))
			default:
				n := int(step[1] - '1')
				if step[0] == 'R' {
					release[n]()
					continue
				}
				if len(packets[n]) != 1 {
					t.Fatalf("%s %s: expected one limit, saw %s", id, step, labels[n])
				}
				f := packets[n][0]
				switch step[0] {
				case 'L':
					f.Handler.OnLost(f.Frame)
				case 'A':
					f.Handler.OnAcked(f.Frame)
				default:
					t.Fatalf("unknown experiment step: %s", step)
				}
			}
		}
		out[id] = strings.Join(labels, "_THEN_")
	}
	trace("paired_release", []protocol.StreamID{2, 6}, "R1 R2 send send")
	trace("delayed_feedback", []protocol.StreamID{0, 4}, "R1 send R2 send A2 L1 send")
	trace("release_before_retry", []protocol.StreamID{2, 6}, "R1 send L1 R2 send")
	trace("short_payload", []protocol.StreamID{0, 4}, "R1 tight R2 send")
	trace("single_loss", []protocol.StreamID{2}, "R1 send L1 send A2 send")
	trace("cross_direction_feedback", []protocol.StreamID{2, 0}, "R1 send R2 send A2 L1 send")
	trace("two_namespaces", []protocol.StreamID{0, 2}, "R1 R2 send send")
	trace("repeat_release", []protocol.StreamID{0}, "R1 send A1 R1 send")
	b, err := json.Marshal(out)
	if err != nil {
		t.Fatal(err)
	}
	fmt.Printf("SLB_TRACES %s\n", b)
}
'''


def main() -> None:
    # Go may prefer inherited $PWD to getcwd() on systems with /tmp symlinks.
    # Overlay keys and the package directory must use the same spelling.
    env = {**os.environ, "PWD": str(Path.cwd()), "GOENV": "off", "GOFLAGS": "", "GOWORK": "off",
           "GOPROXY": "off", "GOSUMDB": "off", "CGO_ENABLED": "0", "GOTOOLCHAIN": "local"}
    # Share the socket-free peer fixture with A2, but never run its assertions.
    # The overlay adds only private test sources, never production replacements.
    with tempfile.TemporaryDirectory(prefix="slb_credit_probe_") as temp:
        d = Path(temp)
        patch = Path(__file__).resolve().with_name("test.patch")
        subprocess.run(["git", "apply", "--no-index", str(patch)], cwd=d, check=True)
        (d / "slb_credit_trace_test.go").write_text(PROBE, encoding="utf-8")
        overlay = d / "overlay.json"
        overlay.write_text(json.dumps({"Replace": {
            str(Path.cwd() / p.name): str(p) for p in d.glob("*_test.go")
        }}), encoding="utf-8")
        result = subprocess.run(
            ["go", "test", "-mod=vendor", "-count=1", "-timeout=35s", f"-overlay={overlay}",
             "-run", "^TestSLBA1CreditTraces$", "-v", "."],
            env=env, capture_output=True, text=True, timeout=90,
        )
    if result.returncode:
        sys.exit(result.stdout + result.stderr)
    prefix = "SLB_TRACES "
    records = [line[len(prefix):] for line in result.stdout.splitlines() if line.startswith(prefix)]
    if len(records) != 1:
        sys.exit("Missing or ambiguous trace output: " + result.stdout)
    print(json.dumps(json.loads(records[0]), sort_keys=True))


if __name__ == "__main__":
    main()
