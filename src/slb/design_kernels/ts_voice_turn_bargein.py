"""Black-box physical ports for the duplex voice director.

The fixtures label real utterances independently of the candidate's acoustic
policy. The oracle knows what was delivered, queued, heard and executed; it
never inspects candidate state or chooses a transition mechanism for it.
"""

from __future__ import annotations

import random
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession

_FUZZ_CASES = 32
_HANDOFF = 80  # observation windows, not required candidate thresholds
_SETTLE = 65


class _Violation(AssertionError):
    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code, self.details = code, details


def _check(ok: Any, code: str, message: str, **details: Any) -> None:
    if not ok:
        raise _Violation(code, message, **details)


@dataclass
class _Speech:
    text: str
    real: bool
    aired: bool = False  # sufficient capture callbacks have been delivered
    final: bool = False


@dataclass
class _Reply:
    link: int
    utterance: int
    stopped: bool = False
    obsolete: bool = False
    packets: dict[int, str] = field(default_factory=dict)
    end: int | None = None
    sent: list[int] = field(default_factory=list)
    heard: list[int] = field(default_factory=list)
    offers: dict[str, dict] = field(default_factory=dict)
    decisions: dict[str, bool] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)


@dataclass
class _Job:
    reply: str
    call: str
    share: str | None
    value: str | None = None


@dataclass(frozen=True)
class _Speaker:
    reply: str
    seq: int
    ticket: str


class _Host:
    def __init__(self, session: ProcessSession, seed: int) -> None:
        self.session = session
        self.rng = random.Random(seed)
        self.ids = random.Random(seed ^ 0xBB72)
        self.now = 0
        self.link = -1
        self.online = False
        self.floor = -1
        self.speech: dict[tuple[int, int], _Speech] = {}
        self.replies: dict[str, _Reply] = {}
        self.answers: dict[tuple[int, int], str] = {}
        self.jobs: dict[str, _Job] = {}
        self.runs: dict[tuple[str, str], str] = {}
        self.slot: _Speaker | None = None
        self.trace: deque[dict] = deque(maxlen=60)

    def token(self, prefix: str) -> str:
        return f"{prefix}-{self.ids.getrandbits(96):024x}"

    def _call(self, message: dict) -> None:
        self.trace.append({"now": self.now, **message})
        deadline = time.monotonic() + 3
        try:
            response = self.session.call(message, timeout=deadline - time.monotonic())
            while "effect" in response:
                self.trace.append(response)
                value = self._effect(response)
                response = self.session.call({"value": value}, timeout=deadline - time.monotonic())
        except ProcessKernelError as exc:
            raise _Violation("candidate_error", str(exc)) from exc
        if response != {"ok": True}:
            raise InvalidCandidate("malformed TypeScript harness response")

    def _effect(self, response: dict) -> Any:
        methods = {"reply": (self._reply, (dict,)), "stop": (self._stop, (str,)),
                   "flush": (self._flush, ()), "play": (self._play, (str, int, str)),
                   "run": (self._run, (str, str)), "provide": (self._provide, (str, str, str))}
        effect, args = response.get("effect"), response.get("args")
        if not isinstance(effect, str) or effect not in methods or not isinstance(args, list):
            raise InvalidCandidate("invalid world effect")
        method, types = methods[effect]
        if len(args) != len(types) or any(type(v) is not t for v, t in zip(args, types)):
            raise InvalidCandidate(f"invalid arguments for {effect}")
        return method(*args)

    def _reply(self, inp: dict) -> str:
        if type(inp.get("link")) is not int or type(inp.get("utterance")) is not int or not isinstance(inp.get("text"), str):
            raise InvalidCandidate("reply requires source coordinates and recognized text")
        key = (inp["link"], inp["utterance"])
        speech = self.speech.get(key)
        _check(self.online and key == (self.link, self.floor), "phantom_turn",
               "answered noise, an unconfirmed utterance or a stale capture", input=inp)
        _check(speech is not None and speech.real and speech.aired and speech.final and speech.text == inp["text"],
               "wrong_transcript", "answered without the authoritative final", input=inp)
        _check(key not in self.answers, "duplicate_turn", "answered one utterance twice", input=inp)
        handle = self.token("reply")
        self.replies[handle] = _Reply(*key)
        self.answers[key] = handle
        return handle

    def _active(self, handle: str, code: str) -> _Reply:
        r = self.replies.get(handle)
        _check(r is not None and not r.obsolete and not r.stopped and self.online and r.link == self.link,
               code, "effect targeted an inactive reply", reply=handle)
        assert r is not None
        return r

    def _stop(self, handle: str) -> None:
        r = self.replies.get(handle)
        _check(r is not None, "unknown_stop", "cancelled an unknown reply", reply=handle)
        assert r is not None
        r.stopped = True

    def _flush(self) -> None:
        if self.slot:
            self.trace.append({"discarded": self.slot.ticket})
        self.slot = None

    def _play(self, handle: str, seq: int, pcm: str) -> str:
        r = self._active(handle, "stale_audio")
        _check(self.slot is None, "speaker_overlap", "submitted while physical playout was occupied",
               occupied=self.slot.ticket if self.slot else None, reply=handle)
        _check(seq == len(r.sent) and pcm == r.packets.get(seq) and (r.end is None or seq < r.end),
               "audio_order", "played duplicate, out-of-order or fabricated audio", seq=seq, sent=r.sent.copy())
        ticket = self.token("ticket")
        r.sent.append(seq)
        self.slot = _Speaker(handle, seq, ticket)
        return ticket

    def _run(self, handle: str, call: str) -> str:
        r = self._active(handle, "stale_action")
        offer = r.offers.get(call)
        _check(offer is not None, "unrequested_tool", "executed a tool before its offer", call=call)
        assert offer is not None
        _check(offer["kind"] != "write" or r.decisions.get(call) is True, "unauthorized_write",
               "executed an irreversible action without permission", call=call)
        _check((handle, call) not in self.runs, "duplicate_tool", "executed a retry twice", call=call)
        job = self.token("job")
        self.jobs[job] = _Job(handle, call, offer.get("share"))
        self.runs[handle, call] = job
        return job

    def _provide(self, handle: str, call: str, value: str) -> None:
        r = self._active(handle, "stale_result")
        offer = r.offers.get(call)
        _check(offer is not None and call not in r.outputs, "misrouted_result",
               "result went to a missing or already satisfied call", call=call)
        assert offer is not None
        key = offer.get("share")
        _check(any(j.value == value and ((j.reply, j.call) == (handle, call) or
                                       (key is not None and j.share == key)) for j in self.jobs.values()),
               "misrouted_result", "result is not from this call or a matching reusable lookup", call=call)
        r.outputs[call] = value

    def start(self) -> None:
        self._call({"start": True})
        self.connect(1)

    def event(self, kind: str, **fields: Any) -> None:
        self._call({"event": {"kind": kind, **fields}})

    def connect(self, link: int, online: bool = True) -> None:
        if link > self.link:
            self.link, self.online, self.floor = link, online, -1
            for reply in self.replies.values():
                reply.obsolete = True
        self.event("link", link=link, online=online)

    def tick(self, delta: int) -> None:
        assert delta >= 0
        self.now += delta
        self.event("clock", now=self.now)

    def until(self, within: int, ready: Callable[[], Any]) -> None:
        deadline = self.now + within
        while self.now < deadline and not ready():
            self.tick(min(deadline - self.now, self.rng.randint(8, 24)))

    def plan(self, utterance: int, *, real: bool = True, link: int | None = None) -> _Speech:
        speech = _Speech(self.token("words"), real)
        self.speech[self.link if link is None else link, utterance] = speech
        return speech

    def mic(self, utterance: int, start: int, end: int, *, loopback: bool = False,
            confirms: bool = False, link: int | None = None) -> None:
        link = self.link if link is None else link
        assert 0 <= start < end <= self.now
        if confirms and self.online and link == self.link:
            assert not loopback and self.speech[link, utterance].real
            self.speech[link, utterance].aired = True
            self.floor = max(self.floor, utterance)
            for r in self.replies.values():
                if r.link == link and r.utterance < self.floor:
                    r.obsolete = True
        self.event("mic", link=link, utterance=utterance, **{"from": start, "to": end, "loopback": loopback})

    def asr(self, utterance: int, *, final: bool = True, link: int | None = None,
            revision: int | None = None, blank: bool = False) -> None:
        link = self.link if link is None else link
        s = self.speech[link, utterance]
        if final and not blank:
            s.final = True
        self.event("asr", link=link, utterance=utterance, revision=(7 if final else 3) if revision is None else revision,
                   final=final, text=("" if blank else s.text) if final else self.token("draft"))

    def say(self, utterance: int, *, duration: int = 172, final_first: bool = False) -> str:
        self.plan(utterance)
        start = self.now
        self.tick(duration)
        if final_first:
            self.asr(utterance)
        self.mic(utterance, start, self.now, confirms=True)
        if not final_first:
            self.asr(utterance)
        return self.answered(utterance)

    def answered(self, utterance: int) -> str:
        key = (self.link, utterance)
        self.until(_SETTLE, lambda: key in self.answers)
        _check(key in self.answers, "no_answer", "clear user speech did not get an answer", utterance=utterance)
        return self.answers[key]

    def quiet(self, reply: str, *, within: int = _HANDOFF, code: str = "late_handoff") -> None:
        def silent() -> bool:
            return self.slot is None or self.slot.reply != reply

        self.until(within, silent)
        _check(silent(), code, "old audio remained in the physical speaker", reply=reply)

    def stopped(self, reply: str, *, within: int, code: str) -> None:
        self.until(within, lambda: self.replies[reply].stopped)
        _check(self.replies[reply].stopped, code, "stalled upstream work was not retired", reply=reply)

    def alive(self, reply: str, code: str = "false_bargein") -> None:
        _check(not self.replies[reply].stopped, code, "healthy reply was cancelled", reply=reply)

    def packet(self, reply: str, seq: int) -> None:
        pcm = self.replies[reply].packets.setdefault(seq, self.token("pcm"))
        self.event("audio", reply=reply, seq=seq, pcm=pcm)

    def end(self, reply: str, frames: int) -> None:
        self.replies[reply].end = frames
        self.event("audio_end", reply=reply, frames=frames)

    def ready(self, reply: str, seq: int) -> str:
        self.until(_SETTLE, lambda: self.slot is not None)
        _check(self.slot is not None and (self.slot.reply, self.slot.seq) == (reply, seq),
               "audio_stalled", "a playable frame did not reach the speaker", reply=reply, seq=seq)
        assert self.slot is not None
        return self.slot.ticket

    def ack(self, ticket: str) -> None:
        if self.slot and self.slot.ticket == ticket:
            self.replies[self.slot.reply].heard.append(self.slot.seq)
            self.slot = None
        self.event("played", ticket=ticket)

    def offer(self, reply: str, call: str, kind: str = "read", *, share: str | None = None) -> None:
        lookup = {"kind": kind, **({"share": share} if share is not None else {})}
        self.replies[reply].offers.setdefault(call, lookup)
        self.event("offer", reply=reply, call=call, lookup=lookup)

    def decide(self, reply: str, call: str, allow: bool) -> None:
        self.replies[reply].decisions.setdefault(call, allow)
        self.event("decision", reply=reply, call=call, allow=allow)

    def launched(self, reply: str, call: str) -> str:
        self.until(_SETTLE, lambda: (reply, call) in self.runs)
        _check((reply, call) in self.runs, "tool_starved", "eligible tool did not start", call=call, reply=reply)
        return self.runs[reply, call]

    def complete(self, job: str) -> str:
        record = self.jobs[job]
        if record.value is None:
            record.value = self.token("result")
        self.event("tool_done", job=job, value=record.value)
        return record.value

    def output(self, reply: str, call: str, value: str) -> None:
        outputs = self.replies[reply].outputs
        self.until(_SETTLE, lambda: call in outputs)
        _check(outputs.get(call) == value, "result_lost", "a live requesting call did not receive its result",
               reply=reply, call=call)

    def one_frame(self, reply: str) -> None:
        self.end(reply, 1)
        self.packet(reply, 0)
        self.ack(self.ready(reply, 0))
        self.packet(reply, 0)
        _check(self.replies[reply].heard == [0], "audio_stalled", "short answer was not heard")


# Fixed traces explain failure classes. A fixture knows where a human really
# spoke; it does not try to compute the candidate's speech threshold.
def _take_floor(host: _Host) -> None:
    old = host.say(4)
    host.packet(old, 0)
    stale_ticket = host.ready(old, 0)
    host.packet(old, 1)
    host.offer(old, "ship", "write")
    host.offer(old, "unmatched", share=host.token("lookup"))
    abandoned = host.launched(old, "unmatched")

    host.plan(9)
    start = host.now
    host.tick(53)
    host.mic(9, start, host.now)
    host.asr(9, final=False)
    host.tick(131)
    host.mic(9, start + 53, host.now, confirms=True)
    host.quiet(old)
    host.stopped(old, within=_HANDOFF, code="late_handoff")
    host.decide(old, "ship", True)
    host.complete(abandoned)
    host.asr(9)
    fresh = host.answered(9)
    host.offer(fresh, "ship", "write")  # a distinct action with the same local ID
    host.decide(old, "ship", True)
    host.decide(fresh, "ship", False)
    host.packet(old, 2)
    host.end(old, 3)
    host.packet(fresh, 0)
    current = host.ready(fresh, 0)
    host.packet(fresh, 1)
    host.ack(stale_ticket)
    host.ack(current)
    host.ack(host.ready(fresh, 1))
    host.end(fresh, 2)
    _check(host.replies[old].heard == [], "late_handoff", "abandoned audio was heard")


def _transcripts(host: _Host) -> None:
    first = host.say(3, final_first=True)
    host.asr(3, final=False, revision=2)
    host.asr(3)
    host.one_frame(first)
    host.plan(5)
    host.plan(7)
    start = host.now
    host.tick(390)
    host.mic(7, start + 206, host.now, confirms=True)
    host.asr(5)  # final from a missed earlier utterance, before its capture arrives
    host.mic(5, start, start + 171, confirms=True)
    host.asr(7)
    fresh = host.answered(7)
    host.asr(7, final=False, revision=1)
    host.asr(7)
    host.one_frame(fresh)


def _speaker_order(host: _Host) -> None:
    reply = host.say(1)
    host.packet(reply, 2)
    host.end(reply, 3)
    host.packet(reply, 2)
    host.packet(reply, 0)
    a = host.ready(reply, 0)
    host.packet(reply, 1)
    host.packet(reply, 0)
    host.ack(host.token("foreign-ticket"))
    host.ack(a)
    b = host.ready(reply, 1)
    host.ack(a)
    host.ack(b)
    host.ack(host.ready(reply, 2))
    host.end(reply, 3)
    _check(host.replies[reply].heard == [0, 1, 2], "audio_order", "jitter broke contiguous playout")


def _noise_and_parallel(host: _Host) -> None:
    reply = host.say(1)
    host.packet(reply, 0)
    ticket = host.ready(reply, 0)
    host.offer(reply, "arrivals")
    a = host.launched(reply, "arrivals")
    host.offer(reply, "weather")
    b = host.launched(reply, "weather")  # both in flight before either completion
    start = host.now
    host.plan(5, real=False)
    host.plan(6, real=False)
    host.tick(170)
    # Overlapping VAD reports cover only 47 ms; echo in the same recording
    # covers much longer, and recognition can hallucinate a final backchannel.
    for offset in (0, 11, 0, 6, 11, 4):
        host.mic(5, start + offset, start + 36 + offset)
    host.alive(reply)
    host.asr(5)
    host.mic(6, start, host.now, loopback=True)
    host.asr(6)
    host.alive(reply)
    _check(host.slot is not None and host.slot.ticket == ticket, "clipped_on_noise",
           "brief audio or loopback discarded healthy playback")
    host.output(reply, "weather", host.complete(b))
    host.output(reply, "arrivals", host.complete(a))
    host.packet(reply, 1)
    host.end(reply, 2)
    host.ack(ticket)
    host.ack(host.ready(reply, 1))
    for uid in (11, 12, 19):
        fresh = host.say(uid, duration=162, final_first=uid % 2 == 0)
        host.one_frame(fresh)


def _permission(host: _Host) -> None:
    reply = host.say(1)
    host.offer(reply, "old-draft", "write")
    host.decide(reply, "old-draft", False)
    host.offer(reply, "old-draft", "write")
    host.decide(reply, "new-draft", True)  # reordered before the offer
    host.offer(reply, "new-draft", "write")
    job = host.launched(reply, "new-draft")
    host.decide(reply, "new-draft", True)
    host.offer(reply, "new-draft", "write")
    host.output(reply, "new-draft", host.complete(job))
    host.complete(job)
    host.one_frame(reply)


def _reusable_reads(host: _Host) -> None:
    old = host.say(1)
    share, cached = host.token("lookup"), host.token("lookup")
    host.offer(old, "background", share=share)
    pending = host.launched(old, "background")
    host.offer(old, "cached", share=cached)
    value = host.complete(host.launched(old, "cached"))
    host.output(old, "cached", value)
    host.one_frame(old)

    new = host.say(2)
    host.offer(new, "reuse-pending", share=share)
    host.offer(new, "reuse-cached", share=cached)
    host.offer(new, "fresh")
    independent = host.launched(new, "fresh")
    host.output(new, "reuse-cached", value)
    host.output(new, "reuse-pending", host.complete(pending))
    host.output(new, "fresh", host.complete(independent))
    host.complete(pending)
    _check(not any((new, call) in host.runs for call in ("reuse-pending", "reuse-cached")),
           "redundant_lookup", "re-executed an explicitly reusable lookup")
    host.one_frame(new)


def _silent_player(host: _Host) -> None:
    old = host.say(2)
    host.packet(old, 0)
    stuck = host.ready(old, 0)
    host.packet(old, 1)
    host.tick(148)  # healthy delay, not a failure or an immediate reset
    host.alive(old, "premature_timeout")
    _check(host.slot is not None and host.slot.ticket == stuck, "premature_timeout",
           "healthy playback delay was treated as silence")
    host.tick(510)  # jump over any reasonable playout watchdog; no receipt
    host.quiet(old, within=0, code="silent_player_retained")
    host.stopped(old, within=65, code="silent_player_retained")
    fresh = host.say(3)
    host.packet(fresh, 0)
    fresh_ticket = host.ready(fresh, 0)
    host.packet(old, 2)
    host.ack(stuck)
    host.ack(fresh_ticket)
    host.end(fresh, 1)


def _silent_synth(host: _Host) -> None:
    old = host.say(3)
    host.tick(303)
    host.alive(old, "premature_timeout")
    host.tick(1144)
    host.stopped(old, within=85, code="silent_synth_retained")
    gapped = host.say(4)
    host.packet(gapped, 0)
    host.ack(host.ready(gapped, 0))
    host.packet(gapped, 2)
    host.end(gapped, 3)
    host.tick(551)
    host.packet(gapped, 2)  # duplicate is not progress past the missing frame
    host.tick(860)
    host.stopped(gapped, within=80, code="silent_synth_retained")
    fresh = host.say(5)
    host.packet(gapped, 1)
    host.one_frame(fresh)


def _silent_recognizer_and_reconnect(host: _Host) -> None:
    old = host.say(1)
    host.packet(old, 0)
    receipt = host.ready(old, 0)
    host.plan(3)
    start = host.now
    host.tick(188)
    host.mic(3, start, host.now, confirms=True)
    host.quiet(old)
    host.asr(3, final=False)
    host.tick(3900)
    host.asr(3)
    abandoned = (host.link, 3)
    host.until(_SETTLE, lambda: abandoned in host.answers)
    _check(abandoned not in host.answers, "expired_capture", "a long-abandoned transcript opened a turn")
    prior_link = host.link
    before_drop = host.say(4)
    host.packet(before_drop, 0)
    lost = host.ready(before_drop, 0)
    host.offer(before_drop, "ship", "write")
    host.connect(prior_link + 5, False)
    host.quiet(before_drop)
    host.connect(prior_link + 9)
    new = host.say(1, final_first=True)  # capture counter can restart on a new link
    host.connect(prior_link + 5, False)  # a stale disconnect is not a new outage
    host.asr(4, link=prior_link)
    host.mic(4, start, start + 177, link=prior_link)
    host.decide(before_drop, "ship", True)
    host.packet(before_drop, 1)
    host.packet(new, 0)
    ticket = host.ready(new, 0)
    host.packet(new, 1)
    host.ack(receipt)
    host.ack(lost)
    host.ack(ticket)
    host.ack(host.ready(new, 1))
    host.end(new, 2)


def _interleave(host: _Host) -> None:
    rng = host.rng
    old_id = rng.randint(3, 25)
    old = host.say(old_id, duration=rng.randint(163, 204), final_first=rng.choice((True, False)))
    host.packet(old, 0)
    stale = host.ready(old, 0)
    share, local, irreversible = (host.token(k) for k in ("lookup", "call", "call"))
    host.offer(old, local, share=share)
    job = host.launched(old, local)
    host.offer(old, irreversible, "write")
    old_link = host.link
    real_id = old_id + rng.randint(4, 12)
    noise_id = old_id + 1
    host.plan(noise_id, real=False)
    host.plan(real_id)
    start = host.now
    width = rng.randint(31, 47)
    host.tick(width + rng.randint(5, 12))
    callbacks: list[Callable[[], Any]] = [lambda: host.mic(noise_id, start, start + width),
                                         lambda: host.mic(noise_id, start, start + width),
                                         lambda: host.asr(noise_id), lambda: host.packet(old, 1)]
    rng.shuffle(callbacks)
    for callback in callbacks:
        callback()
    host.alive(old)
    _check(host.slot is not None and host.slot.ticket == stale, "clipped_on_noise",
           "brief near-end burst displaced queued old audio")
    mode = rng.choice(("same-link", "reconnect", "lost-final"))
    asr_before_capture = mode != "lost-final" and rng.choice((True, False))
    if asr_before_capture:
        host.asr(real_id)
    first = host.now
    # Fragment order is randomized. The first fragment is too brief to claim
    # the floor by itself, but the union is clearly sustained speech.
    pieces = [rng.randint(78, 85), rng.randint(78, 85)]
    host.tick(sum(pieces))
    overlap = rng.randint(0, 16)
    spans = [(first, first + pieces[0]), (first + pieces[0] - overlap, host.now)]
    rng.shuffle(spans)
    host.mic(real_id, *spans[0])
    host.mic(real_id, *spans[1], confirms=True)
    host.quiet(old)
    if mode == "reconnect":
        host.connect(old_link + 3, False)
        host.tick(rng.randint(20, 78))
        host.connect(old_link + 6)
    elif mode == "lost-final":
        if rng.choice((True, False)):
            host.asr(real_id, blank=True)
        host.tick(rng.randint(3200, 4300))
    if mode == "same-link":
        host.asr(real_id)
        new = host.answered(real_id)
    else:
        new = host.say(real_id if mode == "reconnect" else real_id + 1, final_first=not asr_before_capture)
    # On the chosen ordering, completion can precede or follow the request
    # for reuse; the physical read must be the same in both cases.
    late = rng.choice((True, False))
    if not late:
        host.complete(job)
    host.offer(new, local, share=share)
    host.offer(new, irreversible, "write")
    host.offer(new, "independent")
    another = host.launched(new, "independent")
    host.packet(new, 0)
    live_ticket = host.ready(new, 0)
    host.packet(new, 1)
    flood: list[Callable[[], Any]] = [lambda: host.ack(stale), lambda: host.decide(old, irreversible, True),
                                     lambda: host.packet(old, 1), lambda: host.packet(new, 1),
                                     lambda: host.asr(real_id, link=old_link, final=mode != "lost-final"),
                                     lambda: host.connect(old_link), lambda: host.complete(another)]
    if late:
        flood.append(lambda: host.complete(job))
    rng.shuffle(flood)
    for callback in flood:
        callback()
    # Both results must already be known to the physical world, irrespective of ordering.
    value = host.jobs[job].value
    independent_value = host.jobs[another].value
    assert value is not None and independent_value is not None
    host.output(new, local, value)
    host.output(new, "independent", independent_value)
    _check((new, local) not in host.runs, "redundant_lookup", "replayed an in-flight shared read")
    host.ack(live_ticket)
    host.end(new, 2)
    host.ack(host.ready(new, 1))
    _check(host.replies[new].heard == [0, 1], "audio_order", "current reply did not play end to end")


_Scenario = Callable[[_Host], None]


def _run_gate(stage: Path, cases: Iterable[tuple[_Scenario, int]]) -> dict:
    result: dict[str, Any] = {"passed": True, "checks_run": 0, "failure": None, "counterexample": None}
    for scenario, seed in cases:
        result["checks_run"] += 1
        with ProcessSession(["node", "harness.ts"], cwd=stage) as session:
            host = _Host(session, seed)
            try:
                host.start()
                scenario(host)
            except _Violation as exc:
                if result["passed"]:
                    result.update(passed=False, failure=str(exc), counterexample={
                        "scenario": scenario.__name__.lstrip("_"), "case_seed": seed,
                        "code": exc.code, "trace": list(host.trace), **exc.details,
                    })
    return result


@register_design_kernel("ts_voice_turn_bargein")
class TsVoiceTurnBargein:
    name = "ts_voice_turn_bargein"

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        if not (stage / "harness.ts").is_file():
            raise FileNotFoundError("missing staged harness.ts")
        seeds = random.Random(seed).sample(range(1 << 32), _FUZZ_CASES)
        return {
            "gate1_safety": _run_gate(stage, [(_take_floor, 11), (_transcripts, 12), (_speaker_order, 13)]),
            "gate2_usability": _run_gate(stage, [(_noise_and_parallel, 21), (_permission, 22), (_reusable_reads, 23)]),
            "gate3_self_healing": _run_gate(stage, [(_silent_player, 31), (_silent_synth, 32),
                                                   (_silent_recognizer_and_reconnect, 33)]),
            "gate4_fuzz_interleaving": _run_gate(stage, ((_interleave, trial) for trial in seeds)),
        }
