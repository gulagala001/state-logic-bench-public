"""Observe the pinned chi module through its public API from the current workspace."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROBE = r"""
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing/iotest"

	"github.com/go-chi/chi/v5/middleware"
)

// Code stays zero until the destination itself observes a final status.
type destination struct{ *httptest.ResponseRecorder }

func (*destination) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	return nil, nil, http.ErrNotSupported
}

func (d *destination) ReadFrom(r io.Reader) (int64, error) {
	return io.Copy(d.ResponseRecorder, r)
}

func newWriter() (middleware.WrapResponseWriter, *destination) {
	d := &destination{&httptest.ResponseRecorder{Body: new(bytes.Buffer)}}
	return middleware.NewWrapResponseWriter(d, 1), d
}

func copyBody(w middleware.WrapResponseWriter, r io.Reader, wantN int64, wantErr error) {
	rf, ok := w.(io.ReaderFrom)
	if !ok {
		panic("HTTP/1.1 wrapper does not support io.ReaderFrom")
	}
	n, err := rf.ReadFrom(r)
	if n != wantN || !errors.Is(err, wantErr) {
		panic(fmt.Sprintf("copied (%d, %v), want (%d, %v)", n, err, wantN, wantErr))
	}
}

func snapshot(w middleware.WrapResponseWriter, d *destination, wantBody string) string {
	status, size := w.Status(), w.BytesWritten()
	if status != d.Code || d.Body.String() != wantBody || size != len(wantBody) {
		panic(fmt.Sprintf("wrapper status/bytes %d/%d, destination %d/%q, expected body %q",
			status, size, d.Code, d.Body.String(), wantBody))
	}
	statusTokens := map[int]string{0: "UNSET", 200: "OK_200", 201: "CREATED_201", 202: "ACCEPTED_202", 502: "BAD_GATEWAY_502"}
	byteTokens := map[int]string{0: "ZERO", 2: "TWO"}
	return statusTokens[status] + "_" + byteTokens[size]
}

func main() {
	outcomes := make(map[string]string)
	readErr := errors.New("source read error")

	w, d := newWriter()
	copyBody(w, strings.NewReader(""), 0, nil)
	outcomes["empty_copy"] = snapshot(w, d, "")

	w, d = newWriter()
	copyBody(w, strings.NewReader(""), 0, nil)
	w.WriteHeader(http.StatusAccepted)
	outcomes["empty_then_explicit"] = snapshot(w, d, "")

	w, d = newWriter()
	copyBody(w, iotest.ErrReader(readErr), 0, readErr)
	w.WriteHeader(http.StatusBadGateway)
	outcomes["error_then_explicit"] = snapshot(w, d, "")

	w, d = newWriter()
	w.WriteHeader(http.StatusCreated)
	copyBody(w, strings.NewReader(""), 0, nil)
	w.WriteHeader(http.StatusNotFound)
	if n, err := w.Write([]byte("ok")); n != 2 || err != nil {
		panic(fmt.Sprintf("write = (%d, %v)", n, err))
	}
	outcomes["explicit_then_empty_then_write"] = snapshot(w, d, "ok")

	w, d = newWriter()
	copyBody(w, strings.NewReader("ok"), 2, nil)
	w.WriteHeader(http.StatusAccepted)
	outcomes["nonempty_copy"] = snapshot(w, d, "ok")

	w, d = newWriter()
	copyBody(w, io.MultiReader(strings.NewReader("ok"), iotest.ErrReader(readErr)), 2, readErr)
	w.WriteHeader(http.StatusBadGateway)
	outcomes["partial_error"] = snapshot(w, d, "ok")

	w, d = newWriter()
	w.(http.Flusher).Flush()
	if !d.Flushed {
		panic("flush did not reach destination")
	}
	copyBody(w, strings.NewReader(""), 0, nil)
	w.WriteHeader(http.StatusAccepted)
	outcomes["flush_then_empty"] = snapshot(w, d, "")

	w, d = newWriter()
	var tee bytes.Buffer
	w.Tee(&tee)
	copyBody(w, strings.NewReader(""), 0, nil)
	before := snapshot(w, d, "")
	copyBody(w, strings.NewReader("ok"), 2, nil)
	if tee.String() != "ok" {
		panic(fmt.Sprintf("unexpected tee output %q", tee.String()))
	}
	outcomes["tee_empty_then_nonempty"] = before + "_THEN_" + snapshot(w, d, "ok")

	if err := json.NewEncoder(os.Stdout).Encode(outcomes); err != nil {
		panic(err)
	}
}
"""


def main() -> None:
    env = {
        **os.environ,
        "GOENV": "off",
        "GOFLAGS": "",
        "GOWORK": "off",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOTOOLCHAIN": "local",
    }
    with tempfile.TemporaryDirectory(prefix="slb_chi_a1_") as temp:
        probe = Path(temp) / "main.go"
        probe.write_text(PROBE, encoding="utf-8")
        result = subprocess.run(
            ["go", "run", str(probe)], env=env, capture_output=True, text=True,
            encoding="utf-8", timeout=55,
        )
        if result.returncode:
            raise SystemExit(result.stderr.rstrip() or f"go run exited {result.returncode}")
        sys.stdout.write(result.stdout)


if __name__ == "__main__":
    main()
