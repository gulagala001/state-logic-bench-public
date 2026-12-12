"""Candidate-only NDJSON adapter for the synchronous Python Track B contracts.

The host runs the actual oracle and owns the simulated world. The container
runs only the public contract, submission, and the candidate half of this
adapter. Neither side deserializes Python objects with pickle or eval.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import inspect
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

# This script also runs as a standalone file in the candidate container, where
# no grader packages exist. Keep all imports above stdlib-only.

_ENTRIES = {
    "agent_subagent_orchestration": "SubagentOrchestrator",
    "ci_pipeline_concurrency_engine": "PipelineController",
    "collab_doc_sync_engine": "CollabSyncSystem",
    "db_connection_pool_lifecycle": "ConnectionPool",
    "dynamic_build_dependencies": "BuildController",
    "edge_cache_revalidation_engine": "EdgeCache",
    "event_time_watermark_windows": "WindowController",
    "incident_escalation_router": "IncidentRouter",
    "meeting_room_booking_arbiter": "MeetingRoomBookingArbiter",
    "multiplayer_room_authority": "MultiplayerRoomController",
    "player_seek_generation": "PlaybackController",
    "resumable_download_manager": "DownloadManager",
}
_SAFE_EXCEPTIONS = {cls.__name__: cls for cls in (TypeError, ValueError, KeyError, RuntimeError,
                                                AttributeError, LookupError, NotImplementedError)}


def _decode_signature(description):
    if description is None:
        return None
    return inspect.Signature([
        inspect.Parameter(name, kind, default=None if default else inspect.Parameter.empty)
        for name, kind, default in description
    ])


def _describe_signature(function):
    try:
        return [[p.name, int(p.kind), p.default is not p.empty] for p in inspect.signature(function).parameters.values()]
    except (TypeError, ValueError):
        return None


class _Codec:
    def __init__(self, contract, *, callback=None):
        self.records = {name: value for name, value in vars(contract).items()
                        if isinstance(value, type) and value.__module__ == "contract" and dataclasses.is_dataclass(value)}
        self.callbacks = []
        self.ports = []
        self.last_scalars = []
        self.callback = callback

    def encode(self, value):
        kind = type(value)
        if value is None or kind in (str, int, float, bool):
            return value
        if kind in (tuple, list, set, frozenset):
            return {"seq": kind.__name__, "items": [self.encode(v) for v in value]}
        if kind is dict:
            return {"map": [[self.encode(k), self.encode(v)] for k, v in value.items()]}
        if self.records.get(kind.__name__) is kind:
            return {"record": kind.__name__, "fields": {f.name: self.encode(getattr(value, f.name))
                                                       for f in dataclasses.fields(value)}}
        if self.callback is None and kind is SimpleNamespace:
            index = len(self.ports)
            self.ports.append(value)
            self.last_scalars.append(self.scalars(value))
            return {"ports": {k: self.encode(v) for k, v in vars(value).items()}, "port_id": index}
        if self.callback is None and callable(value):
            self.callbacks.append(value)
            return {"callback": len(self.callbacks) - 1}
        raise TypeError(f"value of type {kind.__name__!r} cannot cross the Python kernel bridge")

    @staticmethod
    def scalars(ports):
        return {k: v for k, v in vars(ports).items() if v is None or type(v) in (str, int, float, bool)}

    def changed_ports(self):
        changes = []
        for i, ports in enumerate(self.ports):
            current = self.scalars(ports)
            old = self.last_scalars[i]
            updated = {k: v for k, v in current.items() if k not in old or v != old[k]}
            if updated:
                self.last_scalars[i] = current
                changes.append((i, updated))
        return changes

    def decode(self, value):
        kind = type(value)
        if value is None or kind in (str, int, float, bool):
            return value
        if kind is not dict:
            raise TypeError("expected a tagged Python bridge value")
        if "seq" in value:
            cls = {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}[value["seq"]]
            return cls(self.decode(x) for x in value["items"])
        if "map" in value:
            return {self.decode(k): self.decode(v) for k, v in value["map"]}
        if "record" in value:
            cls = self.records[value["record"]]
            return cls(**{k: self.decode(v) for k, v in value["fields"].items()})
        if self.callback is not None and "ports" in value:
            index = value["port_id"]
            ports = SimpleNamespace(**{k: self.decode(v) for k, v in value["ports"].items()})
            self.ports.append(ports)
            if index != len(self.ports) - 1:
                raise ValueError("out-of-order Python world ports")
            return ports
        if self.callback is not None and "callback" in value:
            index = value["callback"]
            return lambda *args, **kwargs: self.callback(index, args, kwargs)
        raise TypeError("unexpected Python kernel bridge tag")


def _error(exc):
    return {"kind": type(exc).__name__, "message": str(exc)[:600]}


def _raise_remote(body):
    kind, message = body["kind"], body["message"]
    cls = _SAFE_EXCEPTIONS.get(kind, RuntimeError)
    raise cls(f"{kind}: {message}")


def _candidate_main():
    # The trusted host explicitly maps only the named staged contract to this
    # entry point. Candidate logs go to stderr, away from the NDJSON transport.
    stage = Path(__file__).resolve().parent
    entry = sys.argv[1]
    allowed = set(_ENTRIES.values())
    if entry not in allowed:
        raise ValueError("unknown Python bridge entry point")
    reader, writer = sys.stdin, sys.stdout
    sys.stdout = sys.stderr
    sys.path.insert(0, str(stage))

    def send(value):
        writer.write(json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n")
        writer.flush()

    def call_host(index, args, kwargs):
        send({"callback": index, "args": codec.encode(args), "kwargs": codec.encode(kwargs)})
        reply = json.loads(reader.readline())
        if "error" in reply:
            _raise_remote(reply["error"])
        return codec.decode(reply["result"])

    try:
        import contract
        codec = _Codec(contract, callback=call_host)
        module_spec = importlib.util.spec_from_file_location("solution", stage / "solution.py")
        assert module_spec and module_spec.loader
        module = importlib.util.module_from_spec(module_spec)
        sys.modules["solution"] = module
        module_spec.loader.exec_module(module)
        cls = getattr(module, entry, None)
        if not isinstance(cls, type):
            raise TypeError(f"solution.py must export a {entry} class")
        methods = {}
        for name in dir(cls):
            if name.startswith("_"):
                continue
            descriptor = inspect.getattr_static(cls, name)
            method = getattr(cls, name)
            if callable(method):
                methods[name] = {
                    "binding": "static" if isinstance(descriptor, (staticmethod, classmethod)) else "instance",
                    "sig": _describe_signature(method),
                    "async": inspect.iscoroutinefunction(method),
                    "gen": inspect.isgeneratorfunction(method),
                    "asyncgen": inspect.isasyncgenfunction(method),
                }
    except BaseException as exc:
        # Wait for the host description request before closing the interface.
        reader.readline()
        send({"load_error": _error(exc)})
        return

    instances = {}
    for line in reader:
        try:
            req = json.loads(line)
            action = req["op"]
            if action == "describe":
                response = {"signature": _describe_signature(cls), "methods": methods}
            elif action == "init":
                instances[req["id"]] = cls(*codec.decode(req["args"]), **codec.decode(req["kwargs"]))
                response = {"result": None}
            elif action == "method":
                for index, updated in req.get("port_updates", ()):
                    vars(codec.ports[index]).update(updated)
                method = getattr(instances[req["id"]], req["method"])
                response = {"result": codec.encode(method(*codec.decode(req["args"]), **codec.decode(req["kwargs"])))}
            else:
                raise ValueError("unknown Python bridge request")
        except BaseException as exc:
            response = {"error": _error(exc)}
        send(response)


def evaluate_python(spec: Any, contract: Any, stage: Path, seed: int) -> dict:
    from slb.design_kernels import InvalidCandidate
    from slb.design_kernels.process_bridge import ProcessSession

    if spec.name not in _ENTRIES:
        raise NotImplementedError(f"No candidate-only Python Docker bridge for kernel {spec.name!r}")
    name = _ENTRIES[spec.name]
    codec = _Codec(contract)
    next_id = 0
    with ProcessSession(["python3", "-I", "-B", "_slb_python.py", name], cwd=stage) as bridge:
        def rpc(request, allowed_callbacks=range(0)):
            deadline = time.monotonic() + 10.0
            # A candidate can invoke only the endpoints of the current virtual
            # world, never a Python attribute lookup on the verifier object.
            callbacks = 0
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0 or callbacks >= 10000:
                    raise TimeoutError("Python kernel bridge callback budget exceeded")
                reply = bridge.exchange(request, timeout=rem)
                if "callback" not in reply:
                    if "error" in reply:
                        _raise_remote(reply["error"])
                    return reply
                callbacks += 1
                try:
                    index = reply["callback"]
                    if type(index) is not int or index not in allowed_callbacks:
                        raise ValueError("unknown Python world callback")
                    function = codec.callbacks[index]
                    args, kwargs = codec.decode(reply["args"]), codec.decode(reply["kwargs"])
                    request = {"result": codec.encode(function(*args, **kwargs))}
                except Exception as exc:
                    request = {"error": _error(exc)}

        description = rpc({"op": "describe"})
        if "load_error" in description:
            err = description["load_error"]
            raise InvalidCandidate(f"{err['kind']}: {err['message']}")

        def init(instance, *args, **kwargs):
            nonlocal next_id
            next_id += 1
            instance._id = next_id
            first_callback = len(codec.callbacks)
            request = {"op": "init", "id": instance._id, "args": codec.encode(args), "kwargs": codec.encode(kwargs)}
            instance._callbacks = range(first_callback, len(codec.callbacks))
            rpc(request, instance._callbacks)

        def make_method(method, meta):
            def sync(instance, *args, **kwargs):
                return codec.decode(rpc({"op": "method", "id": instance._id, "method": method,
                                         "args": codec.encode(args), "kwargs": codec.encode(kwargs),
                                         "port_updates": codec.changed_ports()}, instance._callbacks)["result"])

            # Match the verifier's asyncio/descriptor/signature checks without
            # running candidate descriptors or arbitrary annotations on the host.
            async def coroutine(*args, **kwargs):
                raise TypeError("asynchronous methods are not supported by this synchronous kernel")

            async def asyncgen(*args, **kwargs):
                if False:
                    yield None

            def generator(*args, **kwargs):
                if False:
                    yield None

            proxy = coroutine if meta["async"] else asyncgen if meta["asyncgen"] else generator if meta["gen"] else sync
            proxy.__name__ = method
            signature = _decode_signature(meta["sig"])
            if signature is not None:
                proxy.__signature__ = signature
            if meta["binding"] == "static":
                # inspect.getattr_static() must see a staticmethod while instance
                # calls still need the constructor's isolated object ID.
                class RemoteStatic(staticmethod):
                    def __get__(self, obj, owner=None):
                        if obj is None:
                            return proxy
                        return lambda *args, **kwargs: proxy(obj, *args, **kwargs)
                return RemoteStatic(proxy)
            return proxy

        attrs = {"__init__": init}
        if (signature := _decode_signature(description["signature"])) is not None:
            attrs["__signature__"] = signature
        for method, meta in description["methods"].items():
            if isinstance(method, str) and method.isidentifier() and not method.startswith("_"):
                attrs[method] = make_method(method, meta)
        proxy = type(name, (), attrs)
        return spec.evaluate_module(SimpleNamespace(**{name: proxy}), seed=seed)


if __name__ == "__main__":
    _candidate_main()
