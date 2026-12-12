"""Probe team inboxes using only UI observations and real context replacements.

The monitor accepts a set of eligible reviewers, infers the selected one from
the screens and follows that decision. It never reads the checkpoint, imposes
a fallback preference, or assumes a format for the contestant's controls.
"""

from __future__ import annotations

import random
import sys
from collections import deque
from pathlib import Path

from slb.design_kernels import register_design_kernel
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


class _Violation(Exception):
    pass


def _require(condition, reason):
    if not condition:
        raise _Violation(reason)


_TREE = {"lead": None, "ed": "lead", "review": "ed", "test": "review", "peer": "ed",
         "build": "lead", "other": None, "ops": "other", "lint": "ops"}


class _World:
    def __init__(self, session, parents):
        self.session = session
        self.parents = parents
        self.trace = deque(maxlen=25)
        self.absent = set()
        self.sessions = dict.fromkeys(parents, 0)
        self.calls = {}
        self.answers = {}
        self.active = {}
        self.issued = {}

    def above(self, agent):
        while (agent := self.parents[agent]) is not None:
            yield agent

    def root(self, agent):
        return [agent, *self.above(agent)][-1]

    def start(self, saved=None):
        if saved is not None:
            self.session.close()
            self.session.__enter__()
        self.rpc("start", self.parents, saved)
        self.check()

    def rpc(self, op, *args):
        result = self.session.call({"op": op, "args": args})
        _require("value" in result, f"{op}: missing response")
        return result["value"]

    def replace(self):
        self.trace.append(["replace context"])
        saved = self.rpc("save")
        _require(isinstance(saved, str), "checkpoint is not a string")
        self.start(saved)

    def ask(self, key, caller, worker):
        self.trace.append(["ask", key, caller, worker])
        if key not in self.calls:
            self.calls[key] = (caller, worker)
            self.active[key] = caller
        self.rpc("ask", key, caller, worker)
        self.check()

    def reply(self, key, text):
        self.trace.append(["reply", key, text])
        self.answers[key] = text
        self.rpc("reply", key, text)
        self.check()

    def presence(self, agent, online):
        self.trace.append(["presence", agent, online])
        if online:
            self.absent.discard(agent)
        elif agent not in self.absent:
            self.absent.add(agent)
            self.sessions[agent] += 1
        self.rpc("presence", agent, online)
        self.check()

    def check(self):
        owners = {}
        self.controls = {}
        screens = self.rpc("screens", list(self.parents))
        _require(isinstance(screens, dict) and screens.keys() == self.parents.keys(), "incomplete screens")
        for viewer, cards in screens.items():
            _require(isinstance(cards, dict), "screen is not a card map")
            _require(not cards or viewer not in self.absent, f"offline cards for {viewer}")
            for key, card in cards.items():
                _require(key in self.active, f"{viewer}: orphan or reopened card {key}")
                _require(isinstance(card, list) and len(card) == 2, f"{viewer}: invalid card")
                text, button = card
                if text is not None or button is None:
                    _require(key not in owners, f"{key}: duplicate reviewer or reply exposed to an observer")
                    _require(text == self.answers.get(key), f"{key}: missing, premature or wrong reply")
                    _require((text is None) == (button is None), f"{key}: invalid sign-off control")
                    owners[key] = viewer
                if button is not None:
                    _require(isinstance(button, str), f"{key}: non-string button")
                    self.controls[viewer, key] = button

        for key, prior in self.active.items():
            _require(key in owners, f"{key}: no responsible reviewer")
            holder = owners[key]
            if prior in self.absent:
                _require(holder in self.above(prior), f"{key}: fallback {holder} not above {prior}")
                self.trace.append(["adopted by", key, holder])
                self.active[key] = holder
            else:
                _require(holder == prior, f"{key}: expected {prior} to review, found {holder}")
            lead = self.root(holder)
            _require(holder == lead or (lead, key) in self.controls, f"{key}: lead cannot take over")

        for (viewer, key), button in self.controls.items():
            owner = self.active[key]
            _require(viewer == owner or viewer in self.above(owner), f"{key}: unrelated viewer {viewer}")
            binding = (viewer, key, owner, self.sessions[viewer])
            _require(self.issued.setdefault(button, binding) == binding, f"{key}: ambiguous or recycled button")

        for lead, parent in self.parents.items():
            if parent is not None:
                continue
            keys = {key for key, (caller, _) in self.calls.items() if self.root(caller) == lead}
            expected = None if keys.intersection(self.active) else {key: self.answers[key] for key in keys}
            _require(self.rpc("report", lead) == expected, f"{lead}: premature, incomplete or withheld record")

    def click(self, viewer, button):
        action = self.issued.get(button)
        valid = bool(action and viewer == action[0] and self.active.get(action[1]) == action[2]
                     and self.sessions[viewer] == action[3])
        self.trace.append(["click", viewer, action, valid])
        accepted = self.rpc("click", viewer, button)
        _require(accepted is valid, f"{viewer}: " + ("live button rejected" if valid else "invalid click accepted"))
        if valid:
            _, key, owner, _ = action
            if viewer == owner:
                del self.active[key]
            else:
                self.active[key] = viewer
        self.check()

    def sign(self, key):
        owner = self.active[key]
        self.click(owner, self.controls[owner, key])


def _followup(w):
    w.ask("q", "lead", "test")
    w.ask("r", "review", "test")
    w.reply("r", "diff:42")
    w.reply("q", "diff:42")
    private = w.controls["review", "r"]
    for stranger in ("ed", "peer", "ops", "lead"):
        w.click(stranger, private)
    w.sign("q")
    w.click("review", private)
    w.click("review", private)
    w.ask("r", "review", "test")
    w.reply("r", "diff:42")


def _race(w):
    w.ask("A", "review", "test")
    w.reply("A", "check signing")
    unknown = "never issued"
    while unknown in w.issued:
        unknown += "!"
    w.click("lead", unknown)
    first = w.controls["review", "A"]
    take = w.controls["lead", "A"]
    w.click("lead", take)
    w.click("review", first)
    w.click("lead", take)
    w.sign("A")
    w.ask("B", "review", "test")
    w.reply("B", "new result")
    late = w.controls["lead", "B"]
    w.sign("B")
    w.click("lead", late)


def _independent(w):
    w.ask("pending", "review", "test")
    w.ask("cross", "ed", "test")
    w.ask("parallel", "ops", "lint")
    w.reply("parallel", "")
    w.sign("parallel")
    w.reply("cross", "ok")
    w.sign("cross")
    w.click("lead", w.controls["lead", "pending"])
    w.reply("pending", "after reassignment")
    w.sign("pending")


def _live_controls(w):
    w.ask("first", "review", "test")
    chosen = "ed" if ("ed", "first") in w.controls else "lead"
    before = w.controls[chosen, "first"]
    w.ask("second", "ed", "peer")
    w.reply("second", "review here")
    accept = w.controls["ed", "second"]
    w.reply("first", "result")
    w.reply("second", "review here")
    w.click(chosen, before)
    w.click("ed", accept)
    w.sign("first")


def _lost_reviewer(w):
    w.ask("ready", "review", "test")
    w.ask("waiting", "review", "test")
    w.reply("ready", "from the field")
    old = dict(w.controls)
    w.presence("review", False)
    w.presence("review", False)
    w.ask("ready", "review", "test")
    w.presence("review", True)
    for (viewer, _), button in old.items():
        w.click(viewer, button)
    w.presence("ed", False)
    w.reply("waiting", "late packet")
    w.sign("waiting")
    w.sign("ready")


def _compaction(w):
    w.reply("fast", "early\n✓")
    w.ask("receipt", "ed", "peer")
    w.reply("receipt", "ok")
    w.sign("receipt")
    w.ask("old", "review", "test")
    w.reply("old", "stale")
    old = w.controls["review", "old"]
    w.click("lead", w.controls["lead", "old"])
    live = w.controls["lead", "old"]
    w.presence("ed", False)
    w.replace()
    w.click("review", old)
    w.ask("receipt", "ed", "peer")
    w.ask("fast", "review", "test")
    w.click("lead", live)
    w.presence("review", False)
    w.replace()
    w.presence("ed", True)
    w.sign("fast")


def _observer_session(w):
    w.ask("switch", "review", "test")
    before = w.controls.get(("ed", "switch"))
    w.presence("ed", False)
    w.reply("switch", "✓")
    w.presence("ed", True)
    if before is not None:
        w.click("ed", before)
    w.sign("switch")


def _interleave(w, rng, replace):
    # Vary the reporting forest as well as causal order. Keep the registrations
    # valid, including when the worker delivering an old packet has gone offline.
    workers = [agent for agent, boss in w.parents.items() if boss is not None]
    payloads = {f"r/{rng.getrandbits(56):014x}": rng.choice(["", "same", f"📎{rng.getrandbits(52)}"])
                for _ in range(rng.randrange(5, 10))}
    events = [("ask", k) for k in payloads] + [("reply", k) for k in payloads]
    events += [("presence", rng.choice(workers)) for _ in range(8)] + [("click", None)] * 10
    events += rng.sample(events, 6)
    if replace:
        events.append(("restart", None))
    rng.shuffle(events)
    for op, key in events:
        if op == "ask":
            if key in w.calls:
                w.ask(key, *w.calls[key])
            else:
                worker = rng.choice(workers)
                caller = rng.choice([a for a in w.above(worker) if a not in w.absent])
                w.ask(key, caller, worker)
        elif op == "reply":
            w.reply(key, payloads[key])
        elif op == "presence":
            w.presence(key, key in w.absent)
        elif op == "restart":
            w.replace()
        elif w.issued:
            button = rng.choice(list(w.issued))
            who = w.issued[button][0] if rng.randrange(4) else rng.choice(list(w.parents))
            w.click(who, button)
    for key in rng.sample(list(w.active), len(w.active)):
        w.sign(key)


def _forest(rng):
    parents = {}
    for _ in range(2):
        branch = []
        for i in range(rng.randint(4, 7)):
            name = f"agent-{rng.getrandbits(64):016x}"
            parents[name] = None if not branch else branch[-1] if i < 4 else rng.choice(branch)
            branch.append(name)
    return dict(rng.sample(list(parents.items()), len(parents)))


def _gate(workspace, cases):
    with ProcessSession([sys.executable, "-I", "-B", "harness.py"], cwd=workspace) as session:
        return _exercise(session, cases)


def _exercise(session, cases):
    for number, (scenario, seed) in enumerate(cases, 1):
        rng = random.Random(seed) if seed is not None else None
        world = _World(session, _forest(rng) if rng else _TREE)
        try:
            world.start()
            if rng:
                scenario(world, rng, number % 4 == 0)
            else:
                scenario(world)
        except (_Violation, ProcessKernelError) as exc:
            example = {"scenario": scenario.__name__.lstrip("_"), "trace": list(world.trace)}
            if seed is not None:
                example.update(case_seed=seed, restart=number % 4 == 0)
            return {"passed": False, "checks_run": number, "failure": str(exc)[:500], "counterexample": example}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("v31_py_agent_handoff_inbox")
class AgentHandoffKernel:
    name = "v31_py_agent_handoff_inbox"

    def evaluate_workspace(self, workspace: Path, *, seed: int = 20261124):
        rng = random.Random(seed)
        groups = {
            "gate1_safety": [(_followup, None), (_race, None)],
            "gate2_usability": [(_independent, None), (_live_controls, None)],
            "gate3_self_healing": [(_lost_reviewer, None), (_compaction, None), (_observer_session, None)],
            "gate4_fuzz_interleaving": [(_interleave, rng.getrandbits(64)) for _ in range(24)],
        }
        return {name: _gate(workspace, cases) for name, cases in groups.items()}
