"""Private, executable observations of the pinned and repaired workspaces."""

from __future__ import annotations

import gzip
import json
import sys
import zlib
from http.client import HTTPResponse as WireResponse
from io import BytesIO
from pathlib import Path
from types import ModuleType

# The checkout has a src layout and no wheel-generated version module.
# Supply only packaging metadata; all response code comes from the workspace.
sys.path.insert(0, str(Path.cwd() / "src"))
version = ModuleType("urllib3._version")
version.__version__ = "0+slb"
sys.modules[version.__name__] = version

from urllib3.response import HTTPResponse

BODY = b"abc" * 2000
STACKED_BODY = b"abc" * 10


class InMemorySocket:
    def __init__(self, reply: bytes):
        self.reply = reply

    def makefile(self, mode: str) -> BytesIO:
        assert mode == "rb"
        return BytesIO(self.reply)


def raw_deflate(body: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return compressor.compress(body) + compressor.flush()


def raw_response(wire: bytes) -> HTTPResponse:
    headers = {"Content-Length": str(len(wire)), "Content-Encoding": "deflate"}
    reply = b"HTTP/1.1 200 OK\r\n" + b"".join(
        f"{name}: {value}\r\n".encode("ascii") for name, value in headers.items()
    ) + b"\r\n" + wire
    fp = WireResponse(InMemorySocket(reply))
    fp.begin()
    return HTTPResponse(fp, headers=headers, preload_content=False)


def memory_response(wire: bytes, encoding: str | None = None) -> HTTPResponse:
    headers = {"Content-Encoding": encoding} if encoding else None
    return HTTPResponse(BytesIO(wire), headers=headers, preload_content=False)


def stacked_response() -> HTTPResponse:
    wire = gzip.compress(raw_deflate(STACKED_BODY), mtime=0)
    return memory_response(wire, "deflate, gzip")


def compare_body(observed: bytes, expected: bytes) -> str:
    if observed == expected:
        return "complete_body"
    assert expected.startswith(observed), "the result was not a prefix of the body"
    return "short_body"


def raw_deflate_read() -> str:
    resp = raw_response(raw_deflate(BODY))
    return compare_body(b"".join(iter(lambda: resp.read(64), b"")), BODY)


def raw_deflate_stream() -> str:
    resp = raw_response(raw_deflate(BODY))
    return compare_body(b"".join(resp.stream(64)), BODY)


def stacked_read() -> str:
    resp = stacked_response()
    return compare_body(b"".join(iter(lambda: resp.read(1), b"")), STACKED_BODY)


def stacked_stream() -> str:
    resp = stacked_response()
    return compare_body(b"".join(resp.stream(1)), STACKED_BODY)


def cached_full_read() -> str:
    payload = b"cache me"
    resp = memory_response(zlib.compress(payload), "deflate")
    assert resp.read(cache_content=True) == payload
    assert resp.read(cache_content=True) == b""
    return "cache_retained" if resp.data == payload else "cache_lost"


def raw_deflate_full_read() -> str:
    return compare_body(raw_response(raw_deflate(BODY)).read(), BODY)


def empty_deflate_read() -> str:
    assert memory_response(b"", "deflate").read(64) == b""
    return "empty_body"


def zero_then_read() -> str:
    resp = memory_response(gzip.compress(BODY, mtime=0), "gzip")
    assert resp.read(0) == b""
    return compare_body(resp.read(), BODY)


def read_encoded_bytes() -> str:
    wire = raw_deflate(BODY)
    resp = raw_response(wire)
    assert b"".join(iter(lambda: resp.read(64, decode_content=False), b"")) == wire
    return "wire_bytes"


def plain_stream() -> str:
    return compare_body(b"".join(memory_response(BODY).stream(64)), BODY)


SCENARIOS = (
    raw_deflate_read,
    raw_deflate_stream,
    stacked_read,
    stacked_stream,
    cached_full_read,
    raw_deflate_full_read,
    empty_deflate_read,
    zero_then_read,
    read_encoded_bytes,
    plain_stream,
)


if __name__ == "__main__":
    print(json.dumps({scenario.__name__: scenario() for scenario in SCENARIOS}))
