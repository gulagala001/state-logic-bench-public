"""The host routes calls but the implementation cannot inspect or directly edit the two replicas."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from contextlib import ExitStack
from pathlib import Path

from ..client import wire_hash
from ..transport import Bridge, Unobserved


class Channel(Bridge):
    def __init__(self, role, *args):
        super().__init__(*args)
        self.role = role

    def __enter__(self):
        here = Path(__file__).resolve()
        bridge, client = here.with_name("rpc.py"), here.parents[1] / "client.py"
        user = f"{os.getuid()}:{os.getgid()}" if os.getuid() else "65534:65534"
        command = [
            "docker", "run", "--rm", "--pull", "never", "-i", "--name", self.name,
            "--user", user, "--read-only", "--network", "none", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "40", "--memory", "384m",
            "--cpus", "1", "--tmpfs", "/tmp:rw,nosuid,nodev,size=32m", "-w", "/tmp",
            "-v", f"{self.source}:/app:ro", "-v", f"{self.state}:/state:rw",
            "-v", f"{bridge}:/tools/rpc.py:ro", "-v", f"{client}:/tools/client.py:ro",
            self.image, "python3", "-IBu", "/tools/rpc.py", self.role,
        ]
        with self.log.open("xb") as err:
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        try:
            self.version = self._receive(40)
            if (self.version.get("bridge") != hashlib.sha256(bridge.read_bytes()).hexdigest()
                    or self.version.get("files") != wire_hash(self.state)
                    or self.version.get("source") != wire_hash(self.source)
                    or not self.version.get("runtime", "").startswith("3.12.")):
                raise Unobserved("worker received wrong source, data or interpreter")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def send(self, request):
        self.proc.stdin.write(json.dumps(request).encode() + b"\n")
        self.proc.stdin.flush()
        return self._receive(15)


class World:
    def __init__(self, base, source, state, output, image):
        self.stack = ExitStack()
        self.events = []
        self.state = state
        for name in ("books", "memory"):
            path = state / name
            if not path.exists():
                path.mkdir(parents=True)
                path.chmod(0o777)
        self.peer = Channel("peer", base, state / "books", output / "peer.log", image)
        self.engine = Channel("engine", source, state / "memory", output / "engine.log", image)

    def __enter__(self):
        try:
            self.stack.enter_context(self.peer)
            self.stack.enter_context(self.engine)
        except BaseException:
            self.stack.close()
            raise
        return self

    def __exit__(self, *args):
        return self.stack.__exit__(*args)

    def remote(self, book, side, method, *args, actor="customer"):
        request = [book, side, method, list(args)]
        reply = self.peer.send(request)
        self.events.append({"actor": actor, "request": request, "response": reply})
        if actor == "customer":
            if "value" not in reply:
                raise Unobserved("client fixture could not be installed")
            return reply["value"]
        return reply

    def sync(self, book, mode, callback=False, *, interrupt=False, interleave=None):
        request = {"book": book, "mode": mode, "callback": callback}
        self.events.append({"actor": "caller", "sync": request})
        response = self.engine.send(request)
        injected = False
        for _ in range(500):
            if "end" in response:
                if any(row["kind"] == "environment" for row in [response["end"], *response["callback"]]):
                    raise Unobserved("sync runtime or storage failure; inspect the isolated trace")
                self.events.append({"actor": "caller", "result": response})
                return response
            side, method, args = response["ask"]
            if side not in ("a", "b") or method not in ("list", "get", "upload", "update", "delete"):
                raise Unobserved("invalid storage exchange")
            if method == "update" and interleave and not injected:
                interleave(side)
                injected = True
            answer = self.remote(book, side, method, *args, actor="engine")
            if interrupt and method == "update" and "value" in answer:
                # The remote write has completed; its reply never reaches the engine.
                answer = {"interrupt": True}
                interrupt = False
            response = self.engine.send(answer)
        raise Unobserved("storage conversation exceeded controller bound")
