"""Stdlib-only NDJSON process bridge for multi-language Track B design kernels.

Allows Python 4-gate black-box verifiers to drive TypeScript (Node), Go, or Rust
candidate implementations strictly across external world events and observable
outputs, with deterministic timeouts and process-group cleanup.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from slb.design_kernels import InvalidCandidate

_MAX_LINE_BYTES = 2 * 1024 * 1024


class ProcessKernelError(RuntimeError):
    """Raised when a multi-language candidate process crashes or violates the bridge protocol."""


class ProcessSession:
    """Line-delimited JSON RPC session to a staged language harness process."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        call_timeout: float = 10.0,
    ) -> None:
        self._argv = list(argv)
        self._cwd = Path(cwd)
        self._env = dict(os.environ) if env is None else dict(env)
        self._call_timeout = float(call_timeout)
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdout_buffer = bytearray()
        self._stderr_tail = bytearray()

    def __enter__(self) -> ProcessSession:
        try:
            self._proc = subprocess.Popen(
                self._argv,
                cwd=str(self._cwd),
                env=self._env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                bufsize=0,
            )
        except OSError as exc:
            raise ProcessKernelError(f"Failed to launch candidate runtime {self._argv[0]!r}: {exc}") from exc
        return self

    def _drain_stderr(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        chunk = os.read(proc.stderr.fileno(), 4096)
        if not chunk:
            proc.stderr.close()
        else:
            self._stderr_tail.extend(chunk)
            del self._stderr_tail[:-2000]

    def _read_stderr_tail(self) -> str:
        proc = self._proc
        if proc is not None and proc.stderr is not None and not proc.stderr.closed:
            if select.select([proc.stderr], [], [], 0)[0]:
                self._drain_stderr()
        return self._stderr_tail.decode("utf-8", errors="replace").strip()

    def _readline_bounded(self, deadline: float) -> bytes:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        while True:
            if (end := self._stdout_buffer.find(b"\n")) >= 0:
                if end > _MAX_LINE_BYTES:
                    raise ProcessKernelError("Candidate bridge response exceeded size limit")
                raw = bytes(self._stdout_buffer[:end])
                del self._stdout_buffer[:end + 1]
                return raw
            if len(self._stdout_buffer) > _MAX_LINE_BYTES:
                raise ProcessKernelError("Candidate bridge response exceeded size limit")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Candidate bridge response deadline exceeded")
            readers = [proc.stdout]
            if proc.stderr is not None and not proc.stderr.closed:
                readers.append(proc.stderr)
            ready, _, _ = select.select(readers, [], [], rem)
            if proc.stderr in ready:
                self._drain_stderr()
            if proc.stdout not in ready:
                continue
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            self._stdout_buffer.extend(chunk)
        raise InvalidCandidate(f"Candidate process exited unexpectedly (rc={proc.poll()}): {self._read_stderr_tail()}")

    def exchange(self, payload: Mapping[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        """One bounded raw request/response (also used for Python world callbacks)."""
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise ProcessKernelError("ProcessSession is not active")
        limit = self._call_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        line = (json.dumps(payload, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line) > _MAX_LINE_BYTES:
            raise ProcessKernelError("Candidate bridge request exceeded size limit")
        fd = proc.stdin.fileno()
        os.set_blocking(fd, False)
        pending = memoryview(line)
        try:
            while pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Candidate did not read the bridge request")
                readers = [] if proc.stderr is None or proc.stderr.closed else [proc.stderr]
                ready, writeable, _ = select.select(readers, [fd], [], rem)
                if ready:
                    self._drain_stderr()
                if writeable:
                    try:
                        pending = pending[os.write(fd, pending):]
                    except BlockingIOError:
                        pass
        except BrokenPipeError as exc:
            raise InvalidCandidate(f"Candidate process closed stdin unexpectedly: {self._read_stderr_tail()}") from exc
        raw = self._readline_bounded(deadline)
        try:
            resp = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            err_tail = self._read_stderr_tail()
            raise InvalidCandidate(
                f"Candidate process emitted invalid JSON ({raw[:200]!r}): {err_tail}"
            ) from exc
        if not isinstance(resp, dict):
            raise InvalidCandidate("Candidate bridge response must be a JSON object")
        return resp

    def call(self, payload: Mapping[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        resp = self.exchange(payload, timeout=timeout)
        if resp.get("ok") is False:
            kind = str(resp.get("error_kind") or "CANDIDATE_ERROR")
            msg = str(resp.get("error") or "candidate reported error")
            if kind in ("SYNTAX_ERROR", "IMPORT_ERROR", "INTERFACE_ERROR", "INVALID_CANDIDATE"):
                raise InvalidCandidate(f"{kind}: {msg}")
            raise ProcessKernelError(f"{kind}: {msg}")
        return resp

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def __exit__(self, *_exc: object) -> None:
        self.close()
