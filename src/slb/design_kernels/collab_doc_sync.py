"""Grade published notebooks, not the algorithm, packet format or revision scheme."""

from __future__ import annotations

import inspect
import random
from collections import deque
from copy import deepcopy
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


class _Violation(Exception):
    pass


class _World:
    """Clock, copied packet links, and displays. Each port is bound to one address."""

    def __init__(self, contract, clients, seed):
        self.contract = contract
        self.clients = clients
        self.time = 0.0
        self.rng = random.Random(seed)
        self.nodes = {}
        self.online = dict.fromkeys((*clients, "hub"), True)
        self.views = {c: {} for c in clients}
        self.wire = []
        self.capture = None
        self.double_delivery = False
        self.blackout = False
        self.fault = None
        self.fixed = None
        self.protected = {}
        self.trace = deque(maxlen=64)
        self.serial = 0

    def note(self, text):
        self.trace.append(f"{self.time:g}: {text}")

    def check(self, ok, reason):
        if not ok:
            self.fault = self.fault or reason
            raise _Violation(self.fault)

    def call(self, fn, *args):
        try:
            value = fn(*args)
        except _Violation:
            raise
        except BaseException as exc:
            raise _Violation(f"{fn.__name__}: {type(exc).__name__}: {str(exc)[:300]}") from exc
        if self.fault is not None:  # swallowing a failed port call doesn't erase it
            raise _Violation(self.fault)
        return value

    def start(self, factory):
        for address in self.online:
            self.note(f"start {address}")
            self.nodes[address] = self.call(factory, self.ports(address), address, self.clients)

    def ports(self, address):
        def send_packet(target_client, payload):
            self.check(target_client in self.online and isinstance(payload, dict), "invalid packet")
            if not self.blackout and self.online[address] and self.online[target_client]:
                self.wire.append((address, target_client, deepcopy(payload)))

        def publish_client_view(client_id, sections, *, revision=None, synced=True):
            self.check(address == client_id and client_id in self.views, "published another client's view")
            self.check(isinstance(sections, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                         for k, v in sections.items()), "invalid notebook view")
            self.views[client_id] = dict(sections)
            for section, text in self.protected.items():
                self.check(sections.get(section) == text, f"undo damaged unrelated work at {client_id}: {section}")
            if self.fixed is not None:
                self.check(sections == self.fixed, f"stale replay changed committed view at {client_id}")

        return SimpleNamespace(now=lambda: self.time, send_packet=send_packet,
                               publish_client_view=publish_client_view)

    def link(self, client, online):
        self.note(f"{client} {'connected' if online else 'disconnected'}")
        self.online[client] = online
        if not online:
            self.wire = [m for m in self.wire if client not in m[:2]]
        self.call(self.nodes[client].on_connectivity_change, self.contract.ClientConnectivity(client, online))

    def deliver_action(self, action):
        self.note(repr(action))
        self.call(self.nodes[action.client_id].on_user_action, action)

    def action(self, client, record, *fields):
        self.serial += 1
        action = record(self.time, client, f"gesture:{self.serial}", *fields)
        self.deliver_action(action)
        return action

    def edit(self, client, section, text):
        return self.action(client, self.contract.UserEdit, section, text)

    def undo(self, client):
        return self.action(client, self.contract.UserUndo)

    def redo(self, client):
        return self.action(client, self.contract.UserRedo)

    def packet(self, envelope):
        sender, target, payload = envelope
        if not self.blackout and self.online[sender] and self.online[target]:
            # No receiver ever shares a payload object with the wire or another receiver.
            event = self.contract.NetworkPacket(self.time, target, deepcopy(payload))
            self.call(self.nodes[target].on_network_packet, event)

    def step(self, dt=1.0, *, storm=False):
        self.time += dt
        for node in self.nodes.values():
            self.call(node.on_clock_tick, self.time)
        batch, self.wire = self.wire, []  # replies travel on a later turn
        self.rng.shuffle(batch)
        traffic = []
        for envelope in batch:
            roll = self.rng.randrange(8) if storm else 7
            if storm and len(traffic) < 8:
                effect = "drop" if roll == 0 else "delay" if roll == 1 else "twice" if roll <= 3 else "deliver"
                traffic.append(f"{envelope[0]}>{envelope[1]}:{effect}")
            if roll == 0:  # lost in transit
                continue
            if roll == 1:  # a newer message may pass this one
                self.wire.append(envelope)
                continue
            self.packet(envelope)
            if self.double_delivery or roll <= 3:
                self.packet(envelope)
            if self.capture is not None and len(self.capture) < 64:
                self.capture.append(envelope)
        if traffic:
            self.note(f"storm ({len(batch)} packets): {', '.join(traffic)}")

    def local(self, client, expected, reason):
        actual = self.views[client]
        self.check(actual == expected, f"{reason} at {client}: expected {expected!r}, got {actual!r}")

    def settle(self, expected, reason, *, choices=None):
        """Allow repairs on reliable links, then verify a *stable*, complete projection.

        Only concurrent replace/replace conflicts have alternatives. Compare the
        whole dictionary, not a digest, revision, synced bit, or subset of keys.
        """
        choices = choices or {}
        self.note(f"settle {reason}")
        for dt in [0.25] * 8 + [1.0] * 10 + [5.0] * 8 + [30.0] * 6:
            self.step(dt)
        online = [c for c in self.clients if self.online[c]]
        first = self.views[online[0]]
        document = dict(expected)
        for key, allowed in choices.items():
            self.check(first.get(key) in allowed, f"{reason}: invalid winning text for {key}: {first.get(key)!r}")
            document[key] = first[key]
        for _ in range(3):
            for c in online:
                self.local(c, document, reason)
            self.step()
        for c in online:
            self.local(c, document, reason)
        return document


def _concurrent(r):
    a, b, _ = r.clients
    r.edit(a, "egress", "ramp")
    r.edit(b, "arrival", "south gate")  # no clock or packet delivery between authors
    base = {"egress": "ramp", "arrival": "south gate"}
    r.settle(base, "disjoint edits lost or divergent")


def _conflict(r):
    a, b, _ = r.clients
    r.edit(a, "venue", "park")
    r.edit(b, "venue", "hall")
    r.settle({}, "same-section conflict did not converge", choices={"venue": {"hall", "park"}})
    r.undo(a)
    r.settle({"venue": "hall"}, "same-section undo clobbered another writer")


def _author_undo(r):
    a, b, _ = r.clients
    r.edit(a, "route", "east")
    r.settle({"route": "east"}, "initial edit missing")
    r.edit(a, "route", "west")
    r.settle({"route": "west"}, "replacement edit missing")
    r.edit(b, "fare", "day pass")
    r.settle({"route": "west", "fare": "day pass"}, "lost concurrent edit")
    r.protected = {"fare": "day pass"}  # also check every intermediate publication
    r.undo(a)
    r.settle({"route": "east", "fare": "day pass"}, "undo damaged unrelated work")


def _duplicate_packets(r):
    a, _, _ = r.clients
    r.double_delivery = True
    r.edit(a, "topic", "accessibility")
    r.settle({"topic": "accessibility"}, "packet replay corrupted text")
    r.double_delivery = False
    r.undo(a)
    # A replacement can *look* idempotent while its duplicate sits in undo history.
    r.settle({}, "duplicate packet left a phantom edit in history")


def _replay(r):
    a, b, _ = r.clients
    r.capture = []
    original = r.edit(a, "owner", "draft")
    r.settle({"owner": "draft"}, "initial edit missing")
    stale, r.capture = r.capture, None  # copies of *actually delivered* old traffic
    r.edit(a, "owner", "approved")
    r.deliver_action(original)
    r.edit(b, "meeting", "noon")
    for _ in range(5):
        r.step(storm=True)
    latest = {"owner": "approved", "meeting": "noon"}
    r.settle(latest, "duplicate gesture or packet corrupted replacement")
    r.fixed = latest
    for envelope in reversed(stale):
        r.packet(envelope)
        r.packet(envelope)
    r.settle(latest, "stale replay reverted acknowledged text")
    r.fixed = None
    undo = r.undo(a)
    r.deliver_action(undo)
    r.settle({"owner": "draft", "meeting": "noon"}, "duplicate undo consumed another edit")
    redo = r.redo(a)
    r.undo(a)
    r.deliver_action(redo)  # must not redo the just-undone change again
    r.settle({"owner": "draft", "meeting": "noon"}, "stale redo consumed history twice")


def _offline_history(r):
    a, b, _ = r.clients
    r.link(a, False)
    r.edit(a, "notes", "on the train")
    offline = {"notes": "on the train"}
    r.local(a, offline, "offline edit not immediately visible")
    r.edit(a, "notes", "at station")
    r.undo(a)
    r.local(a, offline, "offline undo not visible")
    r.redo(a)
    offline["notes"] = "at station"
    r.local(a, offline, "offline redo not visible")
    r.edit(b, "agenda", "welcome")
    r.settle({"agenda": "welcome"}, "connected editors blocked or read across partition")
    r.local(a, offline, "offline view changed across a partition")
    r.link(a, True)
    r.settle(dict(offline, agenda="welcome"), "missing offline contribution")


def _branch_history(r):
    a, b, _ = r.clients
    r.edit(a, "food", "soup")
    r.edit(b, "time", "noon")
    shared = {"food": "soup", "time": "noon"}
    r.settle(shared, "concurrent disjoint edits not usable")
    r.edit(a, "food", "salad")
    r.undo(a)
    r.settle(shared, "undo did not restore prior text")
    r.edit(b, "time", "later")  # must not invalidate *A's* redo
    shared["time"] = "later"
    r.redo(a)
    r.settle(dict(shared, food="salad"), "per-author redo did not round-trip")
    r.undo(a)
    r.edit(a, "drink", "tea")
    r.redo(a)
    r.settle(dict(shared, drink="tea"), "fresh edit did not invalidate redo")


def _partition(r):
    a, b, c = r.clients
    r.edit(b, "minutes", "opening")
    r.settle({"minutes": "opening"}, "baseline not acknowledged")
    r.link(a, False)
    r.edit(a, "location", "central")
    r.edit(a, "field notes", "station closed")
    r.edit(b, "location", "uptown")
    r.edit(c, "minutes", "adjourned")
    for _ in range(18):
        r.step(60.0, storm=True)
    healthy = {"minutes": "adjourned", "location": "uptown"}
    r.settle(healthy, "healthy editors froze or lost work during partition")
    r.blackout = True  # lose the reconnect handshake, not just random background packets
    r.wire.clear()
    r.link(a, True)
    for _ in range(5):
        r.step()
    r.blackout = False  # no second connectivity notification
    for _ in range(7):
        r.step(storm=True)
    merged = r.settle({"minutes": "adjourned", "field notes": "station closed"},
                      "reconnect failed to heal after dropped traffic", choices={"location": {"central", "uptown"}})
    # A causal replacement after catch-up must supersede *either* conflict winner.
    r.edit(a, "location", "confirmed")
    r.edit(b, "chair", "Lee")
    r.settle(dict(merged, location="confirmed", chair="Lee"), "future edits frozen after reconnect")


def _interleave(r, seed):
    """A conflict has no prescribed winner. Single-writer paragraphs, in contrast,
    give us a precise history oracle even in the middle of scrambled traffic.
    Keep the user schedule RNG independent of how much traffic the design emits.
    """
    rng = random.Random(seed)
    users = list(r.clients)
    rng.shuffle(users)
    traveller, host, scribe = users
    edits = {u: [] for u in users}
    redo = {u: [] for u in users}
    originals = []
    shared = "Meeting place"
    proposals = [f"{place} {rng.randrange(1000)}" for place in ("Atrium", "Gallery")]

    def write(u):
        section = f"{u}/{rng.choice(('budget', 'agenda', 'notes'))}"
        value = rng.choice(("", "£25", "時間未定", f"revised {rng.getrandbits(32):x}"))
        if dict(edits[u]).get(section) == value:
            value += " (amended)"
        edits[u].append((section, value))
        redo[u].clear()
        originals.append(r.edit(u, section, value))

    def history(u, backwards):
        source, dest = (edits[u], redo[u]) if backwards else (redo[u], edits[u])
        if source:
            dest.append(source.pop())
        # The two proposals predate this local history. Don't reach underneath
        # it and constrain the implementation's conflict-specific undo policy.
        elif backwards and u != scribe:
            write(u)
            return
        gesture = r.undo(u) if backwards else r.redo(u)
        if rng.getrandbits(1):
            r.deliver_action(gesture)

    def private_view(u):
        return dict(edits[u])

    r.link(traveller, False)
    r.edit(traveller, shared, proposals[0])
    r.edit(host, shared, proposals[1])
    for u in users:
        write(u)
    history(traveller, True)
    history(host, True)
    history(traveller, False)
    history(host, False)
    for i in range(36):
        u = rng.choice(users)
        choice = rng.randrange(6)
        if choice < 3:
            write(u)
        elif choice < 5:
            history(u, choice == 3)
        else:
            r.deliver_action(rng.choice(originals))
        if not r.online[traveller]:
            r.local(traveller, {shared: proposals[0], **private_view(traveller)},
                    "offline editor lost its local history")
        if i == 10:
            r.link(traveller, True)
        elif i == 18:
            r.link(scribe, False)
        elif i == 29:
            r.link(scribe, True)
        if rng.randrange(4):
            r.step(rng.choice((0.0, 0.25, 1.0, 3.0)), storm=True)

    expected = {k: v for u in users for k, v in private_view(u).items()}
    merged = r.settle(expected, "interleaving lost history or diverged", choices={shared: set(proposals)})
    # Establish a happens-after edge and exercise all replicas again. A design
    # that simply keeps the first agreed notebook must not pass convergence.
    editor = rng.choice(users)
    r.edit(editor, shared, "Booked")
    r.settle({**merged, shared: "Booked"}, "post-partition causal edit lost")


def _api(module):
    cls = getattr(module, "CollabSyncSystem", None)
    if not isinstance(cls, type):
        raise InvalidCandidate("solution.py must define CollabSyncSystem")
    calls = [(cls, (None, "client", ("client",)))]
    for name in ("on_user_action", "on_connectivity_change", "on_network_packet", "on_clock_tick"):
        fn = getattr(cls, name, None)
        if not callable(fn) or inspect.iscoroutinefunction(fn):
            raise InvalidCandidate(f"missing synchronous callback {name}")
        descriptor = inspect.getattr_static(cls, name)
        args = (None,) if isinstance(descriptor, (staticmethod, classmethod)) else (None, None)
        calls.append((fn, args))
    for fn, args in calls:
        try:
            inspect.signature(fn).bind(*args)
        except (ValueError, TypeError) as exc:
            raise InvalidCandidate(f"invalid signature for {fn.__name__}: {exc}") from exc
    return cls


def _gate(contract, factory, cases):
    for count, (scenario, case, seed) in enumerate(cases, 1):
        rng = random.Random(seed)
        clients = tuple(f"{name}-{rng.randrange(10000)}" for name in ("Kim", "Jo", "Ash"))
        r = _World(contract, clients, seed)
        try:
            r.start(factory)
            if case is _interleave:
                case(r, seed)
            else:
                case(r)
        except _Violation as exc:
            return {"passed": False, "checks_run": count, "failure": str(exc)[:500],
                    "counterexample": {"scenario": scenario, "case_seed": seed, "trace": list(r.trace)}}
    return {"passed": True, "checks_run": len(cases), "failure": None, "counterexample": None}


@register_design_kernel("collab_doc_sync_engine")
class CollabDocSyncKernel:
    name = "collab_doc_sync_engine"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        import contract  # staged public interface, not a plugin discovery dependency

        factory = _api(candidate_module)
        rng = random.Random(seed)
        groups = {
            "gate1_safety": [("disjoint", _concurrent), ("author-undo", _author_undo),
                             ("conflicting", _conflict),
                             ("duplicate-packets", _duplicate_packets), ("replayed-actions-and-traffic", _replay)],
            "gate2_usability": [("local-on-the-train", _offline_history), ("branching-history", _branch_history)],
            "gate3_self_healing": [("lost-reconnect", _partition)],
            "gate4_fuzz_interleaving": [(f"interleaving-{i:02}", _interleave) for i in range(1, 21)],
        }
        return {gate: _gate(contract, factory, [(label, case, rng.getrandbits(64)) for label, case in cases])
                for gate, cases in groups.items()}
