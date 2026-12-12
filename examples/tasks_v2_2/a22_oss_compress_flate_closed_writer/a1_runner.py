"""Observe the pinned writer through the public Go API in the current workspace."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path


PROBE = r"""
package main

import (
    "bytes"
    stdflate "compress/flate"
    "encoding/json"
    "errors"
    "io"
    "os"

    "github.com/klauspost/compress/flate"
)

var errSink = errors.New("sink unavailable")

type sink struct {
    buf bytes.Buffer
    fail bool
    calls int
}

func (s *sink) Write(p []byte) (int, error) {
    s.calls++
    if s.fail {
        return 0, errSink
    }
    return s.buf.Write(p)
}

func require(ok bool, message string) {
    if !ok {
        panic(message)
    }
}

func newWriter(dst io.Writer, level int) *flate.Writer {
    w, err := flate.NewWriter(dst, level)
    require(err == nil, "construct writer")
    return w
}

func write(w *flate.Writer, text string) {
    n, err := w.Write([]byte(text))
    require(err == nil && n == len(text), "write input")
}

func decode(buf *bytes.Buffer, text string, wantErr error) {
    r := stdflate.NewReader(bytes.NewReader(buf.Bytes()))
    defer r.Close()
    got, err := io.ReadAll(r)
    require(err == wantErr && string(got) == text, "decode stream")
}

func caught(op func()) (panicked bool) {
    defer func() { panicked = recover() != nil }()
    op()
    return
}

func closed(dst *bytes.Buffer) *flate.Writer {
    w := newWriter(dst, flate.NoCompression)
    write(w, "old")
    require(w.Close() == nil, "close healthy stream")
    return w
}

func main() {
    outcomes := map[string]string{}
    {
        s := &sink{fail: true}
        w := newWriter(s, flate.NoCompression)
        require(w.Close() == errSink && w.Close() == errSink, "two closes return original error")
        n, err := w.Write([]byte("x"))
        switch {
        case n == 1 && err == nil:
            outcomes["terminal_error_then_write"] = "CLOSES_RETURN_SINK_ERROR_WRITE_ACCEPTS"
        case n == 0 && err == errSink:
            outcomes["terminal_error_then_write"] = "CLOSES_AND_WRITE_RETURN_SINK_ERROR"
        default:
            panic("unexpected write after failed close")
        }
        require(s.calls == 1, "unexpected retries to failed sink")
    }
    {
        dst := new(bytes.Buffer)
        w := closed(dst)
        decode(dst, "old", nil)
        original := bytes.Clone(dst.Bytes())
        var err error
        if caught(func() { err = w.Close() }) {
            outcomes["repeat_clean_close"] = "REPEAT_CLOSE_PANICS"
        } else {
            require(err == nil && bytes.Equal(dst.Bytes(), original), "repeat close changed stream")
            outcomes["repeat_clean_close"] = "REPEAT_CLOSE_SUCCEEDS"
        }
    }
    {
        w := closed(new(bytes.Buffer))
        n, err := w.Write([]byte("x"))
        switch {
        case n == 1 && err == nil:
            outcomes["write_after_clean_close"] = "CLOSED_WRITE_ACCEPTS"
        case n == 0 && err != nil:
            outcomes["write_after_clean_close"] = "CLOSED_WRITE_REJECTS"
        default:
            panic("unexpected write after clean close")
        }
    }
    {
        w := closed(new(bytes.Buffer))
        var err error
        if caught(func() { err = w.Flush() }) {
            outcomes["flush_after_clean_close"] = "CLOSED_FLUSH_PANICS"
        } else {
            require(err != nil, "flush after clean close must reject")
            outcomes["flush_after_clean_close"] = "CLOSED_FLUSH_REJECTS"
        }
    }
    {
        dst := new(bytes.Buffer)
        w := newWriter(dst, flate.DefaultCompression)
        write(w, "first")
        require(w.Flush() == nil, "flush healthy stream")
        decode(dst, "first", io.ErrUnexpectedEOF)
        write(w, "second")
        require(w.Close() == nil, "finish after flush")
        decode(dst, "firstsecond", nil)
        outcomes["flush_then_finish"] = "FLUSH_PREFIX_AND_COMPLETE_STREAM"
    }
    {
        s := new(sink)
        w := newWriter(s, flate.NoCompression)
        write(w, "buffered")
        require(s.calls == 0, "input must be buffered before failure")
        s.fail = true
        require(w.Close() == errSink, "close while draining buffered input")
        calls := s.calls
        n, err := w.Write([]byte("x"))
        require(n == 0 && err == errSink && w.Flush() == errSink && w.Close() == errSink,
            "drain failure must stay sticky")
        require(calls > 0 && s.calls == calls, "drain failure must not retry")
        outcomes["drain_error_stays_sticky"] = "DRAIN_ERROR_STAYS_STICKY"
    }
    {
        old, dst := new(bytes.Buffer), new(bytes.Buffer)
        w := closed(old)
        w.Reset(dst)
        write(w, "new")
        require(w.Flush() == nil && w.Close() == nil, "finish reset stream")
        decode(old, "old", nil)
        decode(dst, "new", nil)
        outcomes["reset_after_clean_close"] = "RESET_AFTER_CLOSE_STARTS_FRESH_STREAM"
    }
    {
        s, dst := &sink{fail: true}, new(bytes.Buffer)
        w := newWriter(s, flate.NoCompression)
        require(w.Close() == errSink, "close empty stream on failed sink")
        calls := s.calls
        w.Reset(dst)
        write(w, "new")
        require(w.Flush() == nil && w.Close() == nil, "finish after reset from failed close")
        decode(dst, "new", nil)
        require(calls > 0 && s.calls == calls, "old sink used after reset")
        outcomes["reset_after_terminal_error"] = "RESET_AFTER_ERROR_STARTS_FRESH_STREAM"
    }
    if err := json.NewEncoder(os.Stdout).Encode(outcomes); err != nil {
        panic(err)
    }
}
"""


def main() -> None:
    env = {
        **os.environ, "GOENV": "off", "GOFLAGS": "", "GOWORK": "off",
        "GOPROXY": "off", "GOSUMDB": "off", "GOTOOLCHAIN": "local",
    }
    with tempfile.TemporaryDirectory(prefix="slb_flate_a1_") as directory:
        path = Path(directory) / "probe.go"
        path.write_text(PROBE, encoding="utf-8")
        stdout = subprocess.check_output(["go", "run", str(path)], env=env, text=True, timeout=55)
    print(json.dumps(json.loads(stdout)))


if __name__ == "__main__":
    main()
