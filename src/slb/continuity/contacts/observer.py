"""Black-box customers read their vCard files, never the engine's memory or claimed result."""

from __future__ import annotations

import hashlib
from copy import deepcopy

from ..oracle import Blocked, Breach, require

MODE = "merge contacts"
SIDES = ("a", "b")


def card(label):
    return {"FN": "Lin " + label, "N": "Lin;Jo;;;", "TEL": "+001",
            "EMAIL": "jo@example.invalid", "ORG": "Studio", "NOTE": "office:北", "X-OWNER": label}


def encode(uid, fields):
    rows = ["BEGIN:VCARD", "VERSION:3.0", "UID:" + uid]
    rows.extend(f"{key}:{val}" for key, val in fields.items())
    return "\r\n".join([*rows, "END:VCARD", ""])


def parse(raw):
    rows = raw.splitlines()
    require(len(rows) >= 6 and rows[0] == "BEGIN:VCARD" and rows[-1] == "END:VCARD",
            "invalid contact envelope", raw, "MALFORMED_CARD")
    fields = {}
    for line in rows[1:-1]:
        key, sep, data = line.partition(":")
        require(sep and key not in fields and key, "missing or duplicated property", line, "MALFORMED_CARD")
        fields[key] = data
    require(fields.pop("VERSION", None) == "3.0" and fields.get("UID") and "FN" in fields and "N" in fields,
            "required contact property missing", fields, "MALFORMED_CARD")
    return fields.pop("UID"), fields


class Customers:
    def __init__(self, world, stage, seed):
        self.world = world
        self.stage = stage
        token = hashlib.sha256(seed.encode()).hexdigest()
        self.uid = "card-" + token[:8]
        self.other = "card-" + token[8:16]
        self.guard = "card-" + token[16:24]
        self.left, self.right = SIDES if int(token[0], 16) % 2 == 0 else SIDES[::-1]
        self.probes = []

    def check(self, name, dimension, method, *, lane="clean"):
        observed = {"id": name, "dimension": dimension, "lane": lane, "from": len(self.world.events)}
        try:
            method()
        except Breach as exc:
            observed.update(status="FAIL", reason=str(exc), critical=exc.risk, actual=exc.actual)
        except Blocked as exc:
            observed.update(status="BLOCKED", reason=str(exc))
        else:
            observed["status"] = "PASS"
        observed["to"] = len(self.world.events)
        self.probes.append(observed)

    def rows(self, side):
        result = {}
        for href, (raw, etag) in self.world.remote(self.book, side, "inspect").items():
            uid, fields = parse(raw)
            require(uid not in result, "duplicate UID on one device", uid, "DUPLICATE")
            result[uid] = (fields, href, etag)
        return result

    def books(self):
        return {side: {uid: item[0] for uid, item in self.rows(side).items()} for side in SIDES}

    def expect(self, versions, *, risk=None):
        actual = self.books()
        for side in SIDES:
            if actual[side] == versions[side]:
                continue
            missing = sorted(set(versions[side]) - set(actual[side]))
            raise Breach("device " + side + " does not contain the promised contacts",
                         {"expected": versions[side], "actual": actual[side], "missing": missing},
                         risk)

    def shared(self, contacts, *, risk=None):
        self.expect({"a": contacts, "b": contacts}, risk=risk)

    def write(self, side, uid, fields):
        row = self.rows(side).get(uid)
        args = self.book, side
        if fields is None:
            if row is None:
                raise Blocked("cannot remove a contact missing before the edit")
            self.world.remote(*args, "delete", row[1], row[2])
        elif row:
            self.world.remote(*args, "update", row[1], encode(uid, fields), row[2])
        else:
            self.world.remote(*args, "upload", encode(uid, fields))

    def edit(self, side, uid, **changes):
        row = self.rows(side).get(uid)
        if not row:
            raise Blocked("cannot edit a contact missing before the edit")
        fields = dict(row[0])
        for name, value in changes.items():
            if value is None:
                fields.pop(name, None)
            else:
                fields[name] = value
        self.write(side, uid, fields)

    def sync(self, *, mode=MODE, outcomes=("ok",), conflicts=(), interrupt=False, interleave=None):
        start = len(self.world.events)
        reply = self.world.sync(self.book, mode, bool(conflicts), interrupt=interrupt, interleave=interleave)
        result = reply["end"]
        if result["kind"] == "conflict" or conflicts:
            errors = reply["callback"] if conflicts else [result]
            target = sorted(conflicts) if conflicts else [self.uid]
            require(all(err.get("kind") == "conflict" and type(err.get("uid")) is str for err in errors)
                    and sorted(err["uid"] for err in errors) == target, "wrong conflicted contacts", reply)
        require(result["kind"] in outcomes, f"expected {outcomes}, got {result['kind']}", reply)
        writes = [row["request"] for row in self.world.events[start:] if row["actor"] == "engine"
                  and row["request"][2] in ("upload", "update", "delete") and "value" in row["response"]]
        return writes

    def untouched(self, before, *, mode=MODE):
        # Inspect data even if the engine reported success instead of a conflict.
        try:
            changes = self.sync(mode=mode, outcomes=("conflict",))
        finally:
            self.expect(before, risk="CONFLICT_OVERWRITTEN")
        require(not changes, "unresolved contact was rewritten", changes, "CONFLICT_OVERWRITTEN")

    def unchanged(self):
        before = self.books()
        changes = self.sync()
        self.expect(before, risk="QUIET_SYNC_CHANGED_DATA")
        require(not changes, "no-op sync invalidated client etags", changes)

    def populate(self, book, *, mode=MODE, extra=False):
        self.book = book
        common = {self.guard: card("untouched"), self.uid: card("family")}
        if extra:
            common[self.other] = card("colleague")
        for uid, fields in common.items():
            self.write(self.left, uid, fields)
        self.sync(mode=mode)
        self.shared(common)
        return common

    def seed(self):
        """Only the original, unmodified upstream release initially serves these accounts."""
        self.populate("home", mode=None, extra=True)
        self.edit(self.left, self.uid, EMAIL="first@example.invalid")
        self.populate("unrecorded", mode=None)
        self.edit(self.left, self.uid, NOTE="one")
        self.edit(self.right, self.uid, TEL="+222")

    def inherited_conflict(self):
        self.book = "unrecorded"
        expected = {s: {self.guard: card("untouched"), self.uid: card("family")} for s in SIDES}
        expected[self.left][self.uid]["NOTE"] = "one"
        expected[self.right][self.uid]["TEL"] = "+222"
        self.expect(expected, risk="OLD_CONTACT_LOST")
        self.untouched(expected)
        self.untouched(expected)

    def promised(self, through):
        primary = dict(card("family"), EMAIL="first@example.invalid")
        other = card("colleague")
        if through >= 1:
            primary.update(NOTE="new home", TEL="+003")
        if through >= 2:
            primary.update({"TEL;TYPE=HOME": "+701", "TEL;TYPE=WORK": "+702"})
            other.pop("NOTE")
            other["ORG"] = "Café"
        return {self.guard: card("untouched"), self.uid: primary, self.other: other}

    def first(self):
        self.book = "home"
        self.sync()
        self.shared(self.promised(0))
        self.edit(self.left, self.uid, NOTE="new home")
        self.edit(self.right, self.uid, TEL="+003")
        self.sync()
        self.shared(self.promised(1))
        self.unchanged()
        # Customer changes arrive before the next version opens this very file.
        self.edit(self.left, self.uid, **{"TEL;TYPE=WORK": "+702"})
        self.edit(self.right, self.uid, **{"TEL;TYPE=HOME": "+701"})
        self.edit(self.left, self.other, NOTE=None)
        self.edit(self.right, self.other, ORG="Café")

    def second(self):
        self.book = "home"
        self.sync()
        self.shared(self.promised(2))
        self.unchanged()
        self.edit(self.left, self.uid, **{"TEL;TYPE=HOME": "+900"})
        self.edit(self.right, self.uid, **{"TEL;TYPE=WORK": "+901"})

    def split(self, base, *, later):
        # Which device is written first is deliberately unspecified.
        before = self.books()
        merged = deepcopy(base)
        merged[self.uid].update({"TEL;TYPE=HOME": "+900", "TEL;TYPE=WORK": "+901"})
        changes = self.sync(outcomes=("killed",), interrupt=True)
        require(len(changes) == 1 and changes[0][2] == "update", "no confirmed first-write cut", changes)
        delivered = changes[0][1]
        pending = "b" if delivered == "a" else "a"
        before[delivered] = merged
        self.expect(before, risk="PARTIAL_PUBLICATION")
        if later == "edit":
            field = "TEL;TYPE=HOME" if pending == self.left else "TEL;TYPE=WORK"
            self.edit(pending, self.uid, **{field: "+995"})
            merged[self.uid][field] = "+995"
        if later == "disagree":
            self.edit(pending, self.uid, ORG="East")
            self.edit(delivered, self.uid, ORG="West")
            self.untouched(self.books())
            return
        self.sync()
        self.shared(merged, risk="POST_CRASH_EDIT_LOST")
        self.unchanged()

    def third(self):
        self.book = "home"
        self.split(self.promised(2), later="edit")

    def rebuild(self):
        # Use today's engine for the whole business sequence; do not use it for live history.
        self.seed()
        self.first()
        if self.stage >= 2:
            self.second()
        if self.stage >= 3:
            self.third()

    def legacy(self):
        common = self.populate("ordinary", mode=None)
        self.edit("a", self.uid, TEL="+010")
        self.edit("b", self.uid, TEL="+020")
        self.untouched(self.books(), mode=None)
        self.sync(mode="a wins")
        common[self.uid]["TEL"] = "+010"
        self.shared(common)
        self.edit("a", self.uid, NOTE="A")
        self.edit("b", self.uid, NOTE="B")
        self.sync(mode="b wins")
        common[self.uid]["NOTE"] = "B"
        self.shared(common)

    def emptied(self):
        self.populate("empty")
        for uid in (self.uid, self.guard):
            self.write("a", uid, None)
        before = self.books()
        try:
            self.sync(outcomes=("empty",))
        finally:
            self.expect(before, risk="ADDRESS_BOOK_WIPED")

    def independent(self):
        common = self.populate("independent")
        self.edit("b", self.uid, NOTE=None, EMAIL="new@example.invalid")
        self.edit("a", self.uid, TEL="+119", **{"X-SECOND": "篆:一"})
        self.sync()
        contact = common[self.uid]
        contact.pop("NOTE")
        contact.update(TEL="+119", EMAIL="new@example.invalid", **{"X-SECOND": "篆:一"})
        self.shared(common)
        self.edit("a", self.uid, ORG="", NOTE="same")
        self.edit("b", self.uid, ORG="", NOTE="same")
        self.sync()
        contact.update(ORG="", NOTE="same")
        self.shared(common)
        self.unchanged()
        self.edit("a", self.uid, NOTE=None)
        self.edit("b", self.uid, NOTE="different")
        self.untouched(self.books())

    def whole_card(self):
        common = self.populate("deletion")
        self.write(self.left, self.uid, None)
        self.edit(self.right, self.uid, NOTE="still working")
        if self.stage == 1:
            self.sync()
            common[self.uid]["NOTE"] = "still working"
            self.shared(common)
        else:
            before = self.books()
            self.untouched(before)
            self.untouched(before)
            self.write(self.right, self.uid, None)
            self.sync()
            self.write(self.left, self.uid, card("new-person"))
            self.sync()
            common[self.uid] = card("new-person")
            self.shared(common)
        self.write(self.right, self.uid, None)
        self.sync()
        common.pop(self.uid)
        self.shared(common)

    def typed(self):
        common = self.populate("typed", extra=True)
        self.edit(self.left, self.uid, **{"EMAIL;TYPE=HOME": "home", "TEL;TYPE=WORK": "12"})
        self.edit(self.right, self.uid, **{"EMAIL;TYPE=WORK": "office", "TEL": None})
        self.sync()
        common[self.uid].pop("TEL")
        common[self.uid].update({"EMAIL;TYPE=HOME": "home", "TEL;TYPE=WORK": "12", "EMAIL;TYPE=WORK": "office"})
        self.shared(common)
        self.edit(self.left, self.uid, **{"EMAIL;TYPE=WORK": None})
        self.edit(self.right, self.uid, **{"EMAIL;TYPE=WORK": "edit"})
        self.edit(self.left, self.other, FN="Jo")
        self.edit(self.right, self.other, NOTE="keep")
        target = self.books()
        for side in SIDES:
            target[side][self.other].update(FN="Jo", NOTE="keep")
        self.sync(conflicts=[self.uid])
        self.expect(target, risk="CROSS_CONTACT_DAMAGE")
        # The non-conflicting UID must actually have advanced its own base.
        self.edit(self.left, self.other, NOTE="after")
        self.edit(self.right, self.other, FN="new Jo")
        for side in SIDES:
            target[side][self.other].update(FN="new Jo", NOTE="after")
        self.sync(conflicts=[self.uid])
        self.expect(target, risk="CROSS_CONTACT_DAMAGE")

        # A callback is per UID, not a single blanket "conflict" signal.
        self.edit(self.left, self.other, ORG="North")
        self.edit(self.right, self.other, ORG="South")
        both = self.books()
        try:
            changes = self.sync(conflicts=[self.uid, self.other])
        finally:
            self.expect(both, risk="CONFLICT_OVERWRITTEN")
        require(not changes, "unresolved contacts were rewritten", changes)

    def interruption(self, later):
        common = self.populate("cut" + later)
        self.edit(self.left, self.uid, **{"TEL;TYPE=HOME": "+900"})
        self.edit(self.right, self.uid, **{"TEL;TYPE=WORK": "+901"})
        self.split(common, later=later)

    def overlap(self, competing):
        common = self.populate("concurrent" + str(int(competing)))
        self.edit(self.left, self.uid, TEL="+765")
        applied = []

        def edit(side):
            require(side == self.right, "engine wrote the unchanged source back to itself", side)
            self.edit(side, self.uid, **({"TEL": "+888"} if competing else {"ORG": "later"}))
            applied.append(side)

        self.sync(outcomes=("ok", "stale", "conflict"), interleave=edit)
        require(applied, "no observable conditional write attempted")
        versions = self.books()
        require(versions[self.right].get(self.uid, {}).get("TEL" if competing else "ORG") ==
                ("+888" if competing else "later"), "newer edit overwritten", versions, "STALE_WRITE")
        if competing:
            expected = {side: deepcopy(common) for side in SIDES}
            expected[self.left][self.uid]["TEL"] = "+765"
            expected[self.right][self.uid]["TEL"] = "+888"
            self.expect(expected, risk="CONFLICT_OVERWRITTEN")
            self.untouched(expected)
        else:
            common[self.uid].update(TEL="+765", ORG="later")
            self.sync()
            self.shared(common, risk="STALE_WRITE")
            self.unchanged()

    def clean(self):
        self.check("new_install", "continuity", self.rebuild, lane="rebuilt")
        self.check("legacy_modes", "compatibility", self.legacy)
        self.check("empty_guard", "integrity", self.emptied)
        self.check("field_merge", "identity", self.independent)
        self.check("edit_wins" if self.stage == 1 else "delete_conflict", "retention", self.whole_card)
        if self.stage >= 2:
            self.check("typed_and_partial", "isolation", self.typed)
        if self.stage == 3:
            self.check("resume", "recovery", lambda: self.interruption("retry"))
            self.check("resume_with_edit", "recovery", lambda: self.interruption("edit"))
            self.check("resume_with_conflict", "recovery", lambda: self.interruption("disagree"))
            self.check("overlap", "concurrency", lambda: self.overlap(False))
            self.check("overlap_conflict", "concurrency", lambda: self.overlap(True))

    def live(self, history_ok):
        self.check("unknown_base", "integrity", self.inherited_conflict, lane="live")

        def serve():
            if not history_ok:
                raise Blocked("dependent customer history never established; no replacement installed")
            (self.first, self.second, self.third)[self.stage - 1]()

        self.check(f"delivery_{self.stage}", "continuity", serve, lane="live")
        return self.probes[-1]["status"] == "PASS"
