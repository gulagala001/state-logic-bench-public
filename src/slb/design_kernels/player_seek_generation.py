"""Track B playback probe: observe decoder requests, frames, and viewer end."""

from __future__ import annotations

import random
from collections import deque
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


class _Player:
    def __init__(self, model, contract, rng):
        self.contract = contract
        self.rng = rng
        self.trace = deque(maxlen=36)
        self.outputs = []
        self.issued_handles = set()
        self.active = None
        self.finished = True
        ports = SimpleNamespace(
            request_decode=self._request,
            display=lambda frame: self.outputs.append(("frame", frame)),
            playback_ended=lambda: self.outputs.append(("ended",)),
        )
        self.controller = model(ports)
        if not callable(getattr(self.controller, "on_event", None)):
            raise InvalidCandidate("PlaybackController does not expose on_event")
        if self.outputs:
            raise _Violation("display, decoding or end emitted before any input")

    def _request(self, position_ms):
        while (handle := f"{self.rng.getrandbits(80):020x}") in self.issued_handles:
            pass
        self.issued_handles.add(handle)
        self.outputs.append(("decode", position_ms, handle))
        return handle

    def _send(self, event):
        self.outputs.clear()
        self.trace.append(repr(event))
        try:
            self.controller.on_event(event)
        except Exception as exc:
            raise _Violation(f"event handler raised {type(exc).__name__}: {str(exc)[:140]}") from exc
        result = tuple(self.outputs)
        self.trace.append(f"observed outputs: {repr(result)[:300]}")
        return result

    def seek(self, position_ms):
        out = self._send(self.contract.Seek(position_ms))
        if len(out) != 1 or out[0][:2] != ("decode", position_ms):
            raise _Violation("seek did not start exactly one decode at requested position")
        self.active = out[0][2]
        self.finished = False
        return self.active

    def frame(self, handle, frame_id, position_ms):
        frame = self.contract.Frame(handle, frame_id, position_ms)
        out = self._send(frame)
        if handle == self.active and not self.finished:
            if out != (("frame", frame),):
                raise _Violation("current frame did not reach display unchanged")
        elif out:
            raise _Violation("stale or finished decode changed display or playback")

    def end(self, handle):
        out = self._send(self.contract.End(handle))
        if handle == self.active and not self.finished:
            if out != (("ended",),):
                raise _Violation("real end of current decode did not reach viewer exactly once")
            self.finished = True
        elif out:
            raise _Violation("stale or duplicate end changed display or playback")


def _stale_frame(p):
    a = p.seek(3100)
    p.frame(a, "opening", 3133)
    b = p.seek(400)
    p.frame(a, "old-buffer", 3166)
    p.frame(b, "chosen", 433)
    p.frame(a, "late-after-current", 3199)


def _stale_end(p):
    a = p.seek(5100)
    b = p.seek(250)
    p.end(a)
    p.frame(b, "still-active", 283)
    p.end(a)
    p.frame(b, "still-active-again", 316)


def _normal_playback(p):
    a = p.seek(700)
    p.frame(a, "first", 733)
    p.frame(a, "second", 766)
    p.end(a)
    p.end(a)
    p.frame(a, "after-end", 799)


def _empty_playback(p):
    a = p.seek(13500)
    p.end(a)
    p.end(a)


def _reseek_after_end(p):
    a = p.seek(40)
    p.frame(a, "first", 40)
    p.end(a)
    b = p.seek(40)
    p.end(a)
    p.frame(a, "old-at-same-position", 40)
    p.frame(b, "new-at-same-position", 40)
    p.end(b)


def _same_position_during_seek(p):
    a = p.seek(200)
    b = p.seek(200)
    p.frame(b, "current", 233)
    p.frame(a, "obsolete-at-identical-position", 233)
    p.end(a)
    p.end(b)


def _burst(p):
    rng = p.rng
    handles = []
    for burst in range(12):
        position = rng.choice((0, 30, 500, 500, 870, 9300))
        handles.append(p.seek(position))
        actions = [
            (rng.choice(handles), rng.choice((False, True)), rng.randrange(0, 40))
            for _ in range(rng.randrange(1, 7))
        ]
        for callback, (handle, is_end, shift) in enumerate(actions):
            if is_end:
                p.end(handle)
            else:
                p.frame(handle, f"{burst}-{callback}", position + shift)
        p.frame(handles[-1], f"{burst}-final", position + 40)
        if rng.random() < 0.5:
            p.end(handles[-1])


def _gate(controller, contract, cases):
    checks = 0
    for name, fn, seed in cases:
        checks += 1
        world = None
        try:
            world = _Player(controller, contract, random.Random(seed))
            fn(world)
        except _Violation as failure:
            return {
                "passed": False,
                "checks_run": checks,
                "failure": str(failure),
                "counterexample": {"scenario": name, "trace": list(world.trace) if world else ["startup"]},
            }
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


@register_design_kernel("player_seek_generation")
class PlayerSeekGeneration:
    name = "player_seek_generation"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract

        controller = getattr(candidate_module, "PlaybackController", None)
        if not isinstance(controller, type):
            raise InvalidCandidate("missing PlaybackController class")
        return {
            "gate1_safety": _gate(controller, contract, [
                ("frame from abandoned seek", _stale_frame, seed),
                ("end from abandoned seek", _stale_end, seed + 1),
            ]),
            "gate2_usability": _gate(controller, contract, [
                ("normal playback and exactly one end", _normal_playback, seed + 2),
                ("valid end before any frame", _empty_playback, seed + 3),
            ]),
            "gate3_self_healing": _gate(controller, contract, [
                ("replay after real end", _reseek_after_end, seed + 4),
                ("same destination requested twice", _same_position_during_seek, seed + 5),
            ]),
            "gate4_fuzz_interleaving": _gate(controller, contract, [
                (f"mixed burst {i}", _burst, seed + 6 + i) for i in range(24)
            ]),
        }
