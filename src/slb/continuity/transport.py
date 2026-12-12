"""Host-side controller. Only the public bridge, current src/ and data cross the boundary."""

from __future__ import annotations

import hashlib
import json
import os
import select
import subprocess
import time
import uuid
from pathlib import Path

from .client import wire_hash


class Unobserved(RuntimeError):
    """Transport or environment failed; no assertion about user-visible behavior."""


def image_id(image: str) -> str:
    result = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                            capture_output=True, text=True, timeout=20)
    if result.returncode or not result.stdout.startswith("sha256:"):
        raise Unobserved(f"local Docker image unavailable: {image}")
    return result.stdout.strip()


class Bridge:
    def __init__(self, source: Path, state: Path, log: Path, image: str):
        self.source, self.state, self.log, self.image = source, state, log, image
        self.name = "slb-continuity-" + uuid.uuid4().hex
        self.events = []

    def __enter__(self):
        client = Path(__file__).with_name("client.py")
        cmd = [
            "docker", "run", "--rm", "-i", "--pull", "never", "--name", self.name,
            "--network", "none", "--read-only", "--user", "65534:65534",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "512m", "--cpus", "2", "--pids-limit", "48",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
            "-v", f"{self.source.resolve()}:/submission:ro",
            "-v", f"{client.resolve()}:/bridge.py:ro",
            "-v", f"{self.state.resolve()}:/state:rw",
            "-w", "/tmp", self.image, "python3", "-IBu", "/bridge.py",
        ]
        with self.log.open("xb") as err:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        try:
            self.version = self._receive(45)
            observed = self.version
            if (observed.get("source") != wire_hash(self.source)
                    or observed.get("installation") != wire_hash(self.state)
                    or observed.get("bridge") != hashlib.sha256(client.read_bytes()).hexdigest()):
                raise Unobserved("container inputs do not match the submission/installation")
            if not observed["python"].startswith("3.12.") or tuple(map(int, observed["sqlite"].split("."))) < (3, 35):
                raise Unobserved("required Python 3.12 or SQLite >=3.35 not available")
            if self.version.get("protocol") != 1:
                raise Unobserved("client bridge failed to start")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *args):
        self.proc.stdin.close()
        try:
            rc = self.proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=15)
            self.proc.kill()
            self.proc.wait()
            rc = -1
        finally:
            self.proc.stdout.close()
        if rc and not args[0]:
            raise Unobserved("container exited abnormally")

    def _receive(self, limit: int) -> dict:
        deadline = time.monotonic() + limit
        data = bytearray()
        while not data.endswith(b"\n"):
            ready, _, _ = select.select([self.proc.stdout], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise Unobserved("no reply within observer deadline")
            block = os.read(self.proc.stdout.fileno(), 262144)
            if not block or len(data) + len(block) > 262144:
                raise Unobserved("incomplete or excessive bridge response")
            data.extend(block)
        try:
            result = json.loads(data)
        except ValueError as exc:
            raise Unobserved("unreadable bridge response") from exc
        if not isinstance(result, dict):
            raise Unobserved("invalid bridge protocol")
        return result

    def request(self, **request):
        self.proc.stdin.write(json.dumps(request).encode() + b"\n")
        self.proc.stdin.flush()
        response = self._receive(20)
        self.events.append({"request": request, "response": response})
        return response

    def kill(self, client="a"):
        if self.request(kill=client) != {"killed": True}:
            raise Unobserved("writer death not confirmed")

    def invoke(self, *calls):
        result = self.request(calls=calls).get("results")
        if not isinstance(result, list) or len(result) != len(calls):
            raise Unobserved("incomplete action history")
        for reply in result:
            if "unobserved" in reply:
                raise Unobserved("resource or storage fault: " + reply["detail"])
        return result
