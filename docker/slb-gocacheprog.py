#!/usr/bin/env python3
"""Minimal read-only-base + writable-overlay GOCACHEPROG for hardened read-only Docker containers.

Implements Go 1.24+ cmd/go GOCACHEPROG JSON protocol:
- Reads check writable overlay (SLB_GOCACHE_RW, default /tmp/go-cache-rw) first,
  then fall back to pre-warmed read-only stdlib cache (SLB_GOCACHE_RO, default /opt/go-cache).
- Writes always land in SLB_GOCACHE_RW (never touching the read-only rootfs).
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path


def _safe_hex(b64_val: str) -> str:
    return base64.b64decode(b64_val).hex()


def _lookup(root: Path, action_hex: str):
    meta_path = root / "actions" / action_hex[:2] / f"{action_hex}.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        out_hex = meta["output_hex"]
        obj_path = root / "objects" / out_hex[:2] / out_hex
        if not obj_path.is_file():
            return None
        return meta["output_id"], obj_path.stat().st_size, str(obj_path)
    except Exception:
        return None


def _store(root: Path, action_hex: str, output_id_b64: str, body: bytes) -> str:
    out_hex = _safe_hex(output_id_b64)
    obj_dir = root / "objects" / out_hex[:2]
    act_dir = root / "actions" / action_hex[:2]
    obj_dir.mkdir(parents=True, exist_ok=True)
    act_dir.mkdir(parents=True, exist_ok=True)
    obj_path = obj_dir / out_hex
    if not obj_path.exists():
        tmp_obj = obj_dir / f".{out_hex}.{os.getpid()}.tmp"
        tmp_obj.write_bytes(body)
        os.replace(tmp_obj, obj_path)
    meta_path = act_dir / f"{action_hex}.json"
    tmp_meta = act_dir / f".{action_hex}.{os.getpid()}.tmp"
    tmp_meta.write_text(
        json.dumps({"output_id": output_id_b64, "output_hex": out_hex}),
        encoding="utf-8",
    )
    os.replace(tmp_meta, meta_path)
    return str(obj_path)


def main() -> int:
    rw_root = Path(os.environ.get("SLB_GOCACHE_RW", "/tmp/go-cache-rw"))
    ro_root = Path(os.environ.get("SLB_GOCACHE_RO", "/opt/go-cache"))

    dec = json.JSONDecoder()
    buf = ""

    def emit(obj: dict) -> None:
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    def next_json():
        nonlocal buf
        while True:
            s = buf.lstrip()
            if s:
                try:
                    val, idx = dec.raw_decode(s)
                    buf = s[idx:]
                    return val
                except json.JSONDecodeError:
                    pass
            chunk = sys.stdin.readline()
            if not chunk:
                return None
            buf += chunk

    emit({"KnownCommands": ["get", "put", "close"]})

    while True:
        req = next_json()
        if req is None:
            break
        cmd = req.get("Command")
        req_id = req.get("ID")
        if cmd == "close":
            emit({"ID": req_id})
            break
        if cmd == "get":
            action_hex = _safe_hex(req["ActionID"])
            hit = _lookup(rw_root, action_hex) or _lookup(ro_root, action_hex)
            if hit is None:
                emit({"ID": req_id, "Miss": True})
            else:
                out_id, size, disk_path = hit
                emit({"ID": req_id, "OutputID": out_id, "Size": size, "DiskPath": disk_path})
        elif cmd == "put":
            action_hex = _safe_hex(req["ActionID"])
            output_id = req["OutputID"]
            body_size = int(req.get("BodySize") or 0)
            body = b""
            if req.get("Body") or body_size > 0:
                raw_b64 = next_json()
                if isinstance(raw_b64, str) and raw_b64:
                    body = base64.b64decode(raw_b64)
            disk_path = _store(rw_root, action_hex, output_id, body)
            emit({"ID": req_id, "DiskPath": disk_path})
        else:
            emit({"ID": req_id, "Err": f"unsupported command: {cmd}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
