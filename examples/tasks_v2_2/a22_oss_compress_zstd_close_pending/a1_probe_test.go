package zstd_test

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"strings"
	"sync/atomic"
	"testing"
	"testing/iotest"
	"testing/synctest"
	"time"

	"github.com/klauspost/compress/zstd"
)

var (
	probeSourceErr = errors.New("input failed")
	probeSinkErr   = errors.New("output failed")
)

// The header goes through synchronously. Block writes take fake-clock time.
// A later write, or one still running when the API returns, is observable
// without inspecting encoder internals.
type probeSink struct {
	calls    atomic.Int32
	returned atomic.Bool
	late     atomic.Bool
	active   atomic.Int32
	reject   bool
}

func (w *probeSink) Write(b []byte) (int, error) {
	if w.calls.Add(1) > 1 {
		w.active.Add(1)
		defer w.active.Add(-1)
		time.Sleep(time.Millisecond)
		if w.returned.Load() {
			w.late.Store(true)
		}
		if w.reject {
			return 0, probeSinkErr
		}
	}
	return len(b), nil
}

func newProbeEncoder(t *testing.T, w io.Writer) *zstd.Encoder {
	t.Helper()
	enc, err := zstd.NewWriter(w, zstd.WithEncoderConcurrency(2), zstd.WithConcurrentBlocks(false), zstd.WithWindowSize(1<<15))
	if err != nil {
		t.Fatal(err)
	}
	return enc
}

func probeWrite(t *testing.T, enc *zstd.Encoder, input []byte) {
	t.Helper()
	if n, err := enc.Write(input); n != len(input) || err != nil {
		t.Fatalf("Write = (%d, %v), want (%d, nil)", n, err, len(input))
	}
}

func probeReport(id, outcome string) { fmt.Println("SLB_OBSERVED", id, outcome) }

func probeDrain(t *testing.T, id, failure string, flush bool) {
	t.Helper()
	synctest.Test(t, func(t *testing.T) {
		w := &probeSink{reject: failure == "SINK"}
		enc := newProbeEncoder(t, w)
		// Cleanup any remaining writes while the bubble's clock can advance.
		defer enc.Reset(nil)
		input := bytes.Repeat([]byte("data"), (1<<15)/4+17)
		switch failure {
		case "SIZE":
			enc.ResetContentSize(w, int64(len(input)+1))
			probeWrite(t, enc, input)
		case "READ":
			n, err := enc.ReadFrom(io.MultiReader(bytes.NewReader(input), iotest.ErrReader(probeSourceErr)))
			if n != int64(len(input)) || !errors.Is(err, probeSourceErr) {
				t.Fatalf("ReadFrom = (%d, %v), want (%d, %v)", n, err, len(input), probeSourceErr)
			}
		case "SINK":
			probeWrite(t, enc, input)
		default:
			t.Fatalf("unknown failure %q", failure)
		}
		synctest.Wait()
		if w.calls.Load() != 2 || w.active.Load() != 1 {
			t.Fatal("expected one blocked output block")
		}
		call := enc.Close
		if flush {
			call = enc.Flush
		}
		err := call()
		w.returned.Store(true)
		// Wait for any late writes before classifying the observation.
		enc.Reset(nil)
		switch failure {
		case "SIZE":
			if err == nil || !strings.Contains(err.Error(), "content size") {
				t.Fatalf("expected a content-size failure, got %v", err)
			}
		case "READ":
			if !errors.Is(err, probeSourceErr) {
				t.Fatalf("expected source failure, got %v", err)
			}
		case "SINK":
			if !errors.Is(err, probeSinkErr) {
				t.Fatalf("expected destination failure, got %v", err)
			}
		}
		suffix := "_ERROR_AFTER_DRAIN"
		if w.late.Load() {
			suffix = "_ERROR_WITH_PENDING_OUTPUT"
		}
		probeReport(id, failure+suffix)
	})
}

func probeDecode(t *testing.T, frame, want []byte) {
	t.Helper()
	dec, err := zstd.NewReader(nil, zstd.WithDecoderConcurrency(1))
	if err != nil {
		t.Fatal(err)
	}
	defer dec.Close()
	if got, err := dec.DecodeAll(frame, nil); err != nil || !bytes.Equal(got, want) {
		t.Fatalf("decode got %d bytes with err=%v, want %d matching bytes", len(got), err, len(want))
	}
}

type probeBrokenSink struct{}

func (probeBrokenSink) Write([]byte) (int, error) { return 0, probeSinkErr }

func TestSLBObserveClosePending(t *testing.T) {
	probeDrain(t, "close_pledge_mismatch", "SIZE", false)
	probeDrain(t, "close_after_read_error", "READ", false)
	probeDrain(t, "flush_after_read_error", "READ", true)
	probeDrain(t, "flush_sink_failure", "SINK", true)
	probeDrain(t, "close_sink_failure", "SINK", false)

	var out bytes.Buffer
	enc := newProbeEncoder(t, &out)
	prefix := bytes.Repeat([]byte("prefix"), 14013)
	probeWrite(t, enc, prefix)
	if err := enc.Flush(); err != nil {
		t.Fatal(err)
	}
	dec, err := zstd.NewReader(bytes.NewReader(out.Bytes()), zstd.WithDecoderConcurrency(1))
	if err != nil {
		t.Fatal(err)
	}
	got := make([]byte, len(prefix))
	_, err = io.ReadFull(dec, got)
	dec.Close()
	if err != nil || !bytes.Equal(got, prefix) {
		t.Fatalf("flushed prefix not visible: %v", err)
	}
	tail := []byte("still open")
	probeWrite(t, enc, tail)
	if err := enc.Close(); err != nil {
		t.Fatal(err)
	}
	probeDecode(t, out.Bytes(), append(prefix, tail...))
	probeReport("flush_and_continue", "PREFIX_VISIBLE_STREAM_CONTINUES")

	enc.Reset(probeBrokenSink{})
	probeWrite(t, enc, []byte("discarded stream"))
	if err := enc.Close(); !errors.Is(err, probeSinkErr) {
		t.Fatalf("expected destination failure, got %v", err)
	}
	out.Reset()
	enc.Reset(&out)
	next := []byte("independent stream")
	probeWrite(t, enc, next)
	if err := enc.Close(); err != nil {
		t.Fatal(err)
	}
	probeDecode(t, out.Bytes(), next)
	probeReport("reset_after_error", "RESET_STARTS_INDEPENDENT_FRAME")
}
