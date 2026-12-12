"""Run a disposable Go probe on the materialized base or reference-patched tree."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


GO_PROBE = r'''package quic

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"

	"github.com/quic-go/quic-go/internal/monotime"
	"github.com/quic-go/quic-go/internal/protocol"
	"github.com/quic-go/quic-go/internal/wire"
)

// Route the real SendStream's notifications to the framer without a socket,
// send loop, or handshake. The probe never sets flow-control or stream state directly.
type slbA1StreamSender struct {
	streamSender
	framer *framer
}

func (s slbA1StreamSender) onHasStreamData(id protocol.StreamID, str *SendStream) {
	s.framer.AddActiveStream(id, str)
}

func slbA1Framer(limit protocol.ByteCount) *framer {
	f := newFramer(newConnectionFlowController(0, 0, nil, nil, nil))
	f.UpdateSendWindow(limit)
	return f
}

func slbA1Stream(f *framer, limit protocol.ByteCount) *SendStream {
	const id = protocol.StreamID(2) // client-initiated unidirectional stream
	fc := newStreamFlowController(id, f.connFlowController, 0, 0, limit, nil, nil)
	return newSendStream(context.Background(), id, slbA1StreamSender{framer: f}, fc, false)
}

func slbA1Write(t *testing.T, s *SendStream, data string) {
	t.Helper()
	// A small Write copies into the ordinary unreserved stream buffer. In
	// contrast to TryWriteAll it can enqueue even at zero connection credit.
	n, err := s.Write([]byte(data))
	if err != nil || n != len(data) {
		t.Fatalf("Write(%q) = (%d, %v)", data, n, err)
	}
}

// Observe one assembly pass, preserving the identity and count of all frames.
// Drain the control queue immediately afterwards to also see any blocked
// notice that was queued rather than included inline in this pass.
func slbA1Pack(t *testing.T, f *framer, budget protocol.ByteCount) string {
	t.Helper()
	const v = protocol.Version1
	control, payload, _ := f.AppendStreamFrames(nil, nil, budget, v)
	queued, _ := f.AppendControlFrames(nil, 1200, monotime.Now(), v)
	var seen, connBlocked []string
	for _, q := range append(control, queued...) {
		switch fr := q.Frame.(type) {
		case *wire.DataBlockedFrame:
			connBlocked = append(connBlocked, fmt.Sprintf("CONN%d", fr.MaximumData))
		case *wire.StreamDataBlockedFrame:
			seen = append(seen, fmt.Sprintf("STREAM%d", fr.MaximumStreamData))
		case *wire.PingFrame:
			seen = append(seen, "PING")
		default:
			t.Fatalf("unexpected control frame %T", fr)
		}
	}
	for _, sf := range payload {
		if sf.Frame.DataLen() > 0 {
			seen = append(seen, fmt.Sprintf("DATA%d", sf.Frame.DataLen()))
		}
		if sf.Frame.Fin {
			seen = append(seen, "FIN")
		}
		sf.Frame.PutBack()
	}
	if f.HasData() {
		seen = append(seen, "READY")
	}
	if len(seen)+len(connBlocked) == 0 {
		return "NONE"
	}
	slices.Sort(seen)
	slices.Sort(connBlocked)
	return strings.Join(append(seen, connBlocked...), "_AND_")
}

func TestSLBA1ZeroLimitObservations(t *testing.T) {
	const ample = protocol.ByteCount(1200)
	const streamCredit = protocol.ByteCount(32)
	out := make(map[string][]string)
	pack := func(f *framer) string { return slbA1Pack(t, f, ample) }

	{
		f := slbA1Framer(0)
		f.QueueControlFrame(&wire.PingFrame{})
		out["zero_idle_control"] = []string{pack(f)}
	}
	{
		f := slbA1Framer(0)
		if err := slbA1Stream(f, streamCredit).Close(); err != nil {
			t.Fatal(err)
		}
		out["zero_fin_only"] = []string{pack(f)}
	}
	{
		f := slbA1Framer(0)
		slbA1Write(t, slbA1Stream(f, streamCredit), "abc")
		out["zero_no_stream_room"] = []string{slbA1Pack(t, f, protocol.MinStreamFrameSize-1)}
	}
	{
		f := slbA1Framer(0)
		if err := slbA1Stream(f, streamCredit).TryWriteAll([]byte("abc")); !errors.Is(err, ErrWouldBlock) {
			t.Fatalf("TryWriteAll at zero credit = %v; expected ErrWouldBlock", err)
		}
		out["zero_unbuffered_try_write"] = []string{pack(f)}
	}
	{
		f := slbA1Framer(0)
		slbA1Write(t, slbA1Stream(f, streamCredit), "abc")
		out["zero_pending_repeated_pass"] = []string{pack(f), pack(f)}
	}
	{
		f := slbA1Framer(0)
		s := slbA1Stream(f, 0)
		slbA1Write(t, s, "abc")
		first := pack(f)
		f.UpdateSendWindow(4) // MAX_DATA: does not lift the stream's own cap
		second := pack(f)
		s.updateSendWindow(4) // MAX_STREAM_DATA: reactivates the stream
		out["both_limits_zero"] = []string{first, second, pack(f)}
	}
	{
		f := slbA1Framer(0)
		slbA1Write(t, slbA1Stream(f, streamCredit), "abcde")
		first := pack(f)
		f.UpdateSendWindow(0) // MAX_DATA: unchanged
		second := pack(f)
		f.UpdateSendWindow(2)
		third := pack(f)
		f.UpdateSendWindow(2) // duplicate MAX_DATA
		f.UpdateSendWindow(1) // reordered, smaller MAX_DATA
		fourth := pack(f)
		f.UpdateSendWindow(6)
		out["max_data_recovery"] = []string{first, second, third, fourth, pack(f)}
	}
	{
		f := slbA1Framer(2)
		slbA1Write(t, slbA1Stream(f, streamCredit), "abc")
		first := pack(f)
		second := pack(f)
		f.UpdateSendWindow(4)
		out["positive_limit_baseline"] = []string{first, second, pack(f)}
	}
	{
		f := slbA1Framer(1)
		slbA1Write(t, slbA1Stream(f, streamCredit), "ab")
		first := pack(f)
		// The two send-side reset calls made on 0-RTT rejection, in order.
		f.Handle0RTTRejection()
		f.connFlowController.Reset()
		second := pack(f)
		slbA1Write(t, slbA1Stream(f, streamCredit), "a")
		out["zero_after_rejection"] = []string{first, second, pack(f)}
	}

	encoded, err := json.Marshal(out)
	if err != nil {
		t.Fatal(err)
	}
	fmt.Printf("SLB_A1_OBSERVATIONS %s\n", encoded)
}
'''

def main() -> None:
    env = {
        **os.environ,
        "GOENV": "off",
        "GOFLAGS": "",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOTELEMETRY": "off",
        "GOTOOLCHAIN": "local",
        "GOWORK": "off",
    }
    # Exclusive creation, even when the workspace already contains A2 tests.
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="slba1_probe_", suffix="_test.go", dir=Path.cwd(),
        encoding="utf-8", delete=False,
    ) as probe:
        probe_path = Path(probe.name)
        try:
            probe.write(GO_PROBE)
            probe.flush()
            result = subprocess.run(
                ["go", "test", "-mod=vendor", "-count=1", "-timeout=30s",
                 "-run", "^TestSLBA1ZeroLimitObservations$", "-v", "."],
                env=env, capture_output=True, encoding="utf-8", timeout=120,
            )
        finally:
            probe_path.unlink()

    if result.returncode != 0:
        sys.exit(result.stdout + result.stderr)
    prefix = "SLB_A1_OBSERVATIONS "
    lines = [line[len(prefix):] for line in result.stdout.splitlines() if line.startswith(prefix)]
    if len(lines) != 1:
        sys.exit("Expected exactly one Go observation record:\n" + result.stdout)
    observations = json.loads(lines[0])
    print(json.dumps({
        sid: "_THEN_".join(passes)
        for sid, passes in observations.items()
    }, sort_keys=True))


if __name__ == "__main__":
    main()
