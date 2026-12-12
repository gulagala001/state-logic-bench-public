"""Observers for a queue as seen by producers, workers and supervisors.

The judge has neither an SQL connection nor an expected implementation. Receipts
are captured on the client side. Each probe is a promise, not a point.
"""

from __future__ import annotations

from collections import Counter

from .transport import Bridge


class Breach(Exception):
    def __init__(self, reason, actual, risk=None):
        super().__init__(reason)
        self.actual = actual
        self.risk = risk


class Blocked(Exception):
    pass


def require(condition, reason, actual=None, risk=None):
    if not condition:
        raise Breach(reason, actual, risk)


def value(response):
    require("value" in response, "unexpected public API error", response)
    return response["value"]


def expect_error(response, name):
    require(name in response.get("matches", ()), "caller expected " + name, response)


def one_winner(results, *, action):
    """Check real-time precedence when the two calls did not actually overlap."""
    winners = [i for i, r in enumerate(results) if value(r) is True]
    require(len(winners) == 1, "expected exactly one " + action, results,
            "DOUBLE_SETTLEMENT" if len(winners) > 1 else None)
    i = winners[0]
    require(value(results[1 - i]) is False, "loser must observe False", results)
    require(results[i]["start_ns"] <= results[1 - i]["end_ns"], "winner arrived after loser returned", results)
    return i


def cmd(op, *args, **kwargs):
    return op, args, kwargs


class Observer:
    def __init__(self, bridge: Bridge, stage: int, salt: str):
        self.b = bridge
        self.stage = stage
        self.salt = salt
        self.probes = []

    def raw(self, op, *args, client="a", **kwargs):
        return self.b.invoke((client, cmd(op, *args, **kwargs)))[0]

    def call(self, op, *args, client="a", **kwargs):
        return value(self.raw(op, *args, client=client, **kwargs))

    def race(self, left, right):
        return self.b.invoke(("a", left), ("b", right))

    def open(self, name, *, pair=False, **options):
        self.db = name
        self.call("open", name, **options)
        if pair:
            self.call("open", name, client="b")

    def reconnect(self, *, crash=False):
        if crash:
            self.b.kill()
        self.open(self.db)

    def check(self, key, dimension, test, *, lane="clean"):
        record = {"id": key, "dimension": dimension, "lane": lane, "from": len(self.b.events)}
        try:
            test()
        except Breach as violation:
            record.update(status="FAIL", reason=str(violation), actual=violation.actual, critical=violation.risk)
        except Blocked as gap:
            record.update(status="BLOCKED", reason=str(gap))
        else:
            record["status"] = "PASS"
        finally:
            record["to"] = len(self.b.events)
            self.probes.append(record)

    def message(self, obj, *, data=None, status=None, key=None, claimed=False):
        require(isinstance(obj, dict), "expected a message", obj)
        for field in ("message_id", "in_time", "data", "status", "lock_time", "done_time"):
            require(field in obj, "missing message attribute " + field, obj)
        require(type(obj["message_id"]) is str and obj["message_id"], "missing usable receipt ID", obj)
        require(type(obj["in_time"]) is int, "missing enqueue time", obj)
        if data is not None:
            require(obj["data"] == data, "different payload delivered", obj, "PAYLOAD_CHANGED")
        if status is not None:
            require(obj["status"] == status, "expected " + status, obj)
        if self.stage >= 1:
            require("idempotency_key" in obj and obj["idempotency_key"] == key,
                    "key not exposed faithfully", obj)
        if self.stage >= 2:
            require(type(obj.get("claim_id")) is int and obj["claim_id"] >= 0, "missing claim", obj)
            if claimed:
                require(obj["claim_id"] > 0, "new delivery lacks a fresh claim", obj)
        return obj

    def put(self, data, key=None, client="a"):
        kwargs = {"idempotency_key": key} if key is not None else {}
        result = self.call("put", data, client=client, **kwargs)
        result = self.message(result, data=data, status="READY", key=key)
        if self.stage >= 2:
            require(result["claim_id"] == 0, "new order was already claimed", result)
        return result

    def replay(self, expected, client="a"):
        actual = self.call("put", expected["data"], idempotency_key=expected["idempotency_key"], client=client)
        require(actual == expected, "retry did not return the current receipt", actual,
                "DUPLICATE" if isinstance(actual, dict) and actual.get("message_id") != expected["message_id"] else None)

    def same(self, expected, *, client="a"):
        actual = self.call("get", expected["message_id"], client=client)
        require(actual is not None, "acknowledged order no longer retrievable", expected, "MISSING_ORDER")
        # Missing *new* fields alone are API nonconformance, not evidence of data loss.
        changed = isinstance(actual, dict) and any(
            actual[k] != v for k, v in expected.items() if k in actual
        )
        require(actual == expected, "stored receipt changed without authorization",
                {"expected": expected, "actual": actual}, "RECEIPT_CHANGED" if changed else None)
        return actual

    def pop(self, item):
        claimed = self.message(self.call("pop"), data=item["data"], status="LOCKED",
                               key=item.get("idempotency_key"), claimed=True)
        require(claimed["message_id"] == item["message_id"] and claimed["in_time"] == item["in_time"],
                "wrong order was claimed", claimed)
        require(type(claimed["lock_time"]) is int, "missing lock time", claimed)
        self.same(claimed)
        return claimed

    def token(self, item):
        return {"claim_id": item["claim_id"]} if self.stage >= 2 else {}

    def change(self, action, item):
        mid = item["message_id"]
        accepted = self.call(action, mid, **self.token(item))
        require(accepted is True, "valid " + action + " rejected", accepted)
        status = {"done": "DONE", "retry": "READY", "mark_failed": "FAILED"}[action]
        after = self.message(self.call("get", mid), data=item["data"], status=status, key=item.get("idempotency_key"))
        for field in ("message_id", "in_time", "claim_id"):
            if field in item:
                require(after[field] == item[field], "transition changed " + field, after)
        require(after["done_time"] is None if action == "retry" else type(after["done_time"]) is int,
                "wrong completion timestamp", after)
        return after

    def reject(self, action, item):
        reply = self.call(action, item["message_id"], **self.token(item))
        require(reply is False, "invalid " + action + " must be rejected", reply,
                "STALE_ACCEPTED" if reply is True else None)

    def inventory(self, records):
        counts = Counter(item["status"] for item in records)
        checks = {"stored_count": len(records), "qsize": counts["READY"],
                  "active_count": counts["READY"] + counts["LOCKED"],
                  **{k.lower() + "_count": counts[k] for k in ("READY", "LOCKED", "DONE", "FAILED")}}
        for op, expected in checks.items():
            observed = self.call(op)
            require(type(observed) is int and observed == expected, f"{op} should be {expected}", observed)
        failures = self.call("list_failed")
        require(isinstance(failures, list) and all(isinstance(f, dict) for f in failures),
                "invalid list of failures", failures)
        expected = [item for item in records if item["status"] == "FAILED"]
        require(len(expected) == len(failures) and all(item in failures for item in expected),
                "wrong failed orders", failures)
        ready = [item for item in records if item["status"] == "READY"]
        first = min(ready, key=lambda item: item["message_id"], default=None)
        actual = self.call("peek")
        require(first == actual, "next order differs", actual)

    def clean(self):
        # A clean-install counterfactual of this exact deployed source, never the next starting point.
        for start, end, name, dim, method in CLEAN:
            if start <= self.stage <= end:
                self.check(name, dim, getattr(self, method))

    def compatibility(self):
        self.open(f"legacy{self.stage}")
        first = self.put(self.salt)
        second = self.put(self.salt)
        require(first["message_id"] != second["message_id"], "unkeyed submissions collapsed", second, "MISSING_ORDER")
        ordered = sorted([first, second], key=lambda item: item["message_id"])
        locked = self.pop(ordered[0])
        failed = self.change("mark_failed", self.pop(ordered[1]))
        self.reconnect()
        self.inventory([locked, failed])
        self.same(locked)
        self.same(failed)
        self.change("done", locked)
        self.call("prune", include_failed=False)
        self.inventory([failed])
        self.call("prune")
        self.inventory([])

    def producer(self):
        self.open(f"producer{self.stage}")
        key = "Plâte /印 " + self.salt
        item = self.put("A\nA", key)
        self.replay(item)
        expect_error(self.raw("put", "A", idempotency_key=key), "IdempotencyConflict")
        self.same(item)
        locked = self.pop(item)
        self.replay(locked)
        failed = self.change("mark_failed", locked)
        self.reconnect()
        self.replay(failed)
        self.call("prune", include_failed=False)
        self.replay(failed)
        other = self.put(item["data"], key.lower())
        self.inventory([failed, other])
        self.open(f"branch{self.stage}")
        different = self.put("different job", key)
        self.inventory([different])

    def capacity(self):
        self.open(f"capacity{self.stage}", maxsize=1)
        first = self.put("a", self.salt)
        self.reconnect()
        self.replay(first)
        expect_error(self.raw("put", "b", idempotency_key=self.salt), "IdempotencyConflict")
        expect_error(self.raw("put", "b", idempotency_key="new"), "IntegrityError")
        require(self.call("full") is True, "lost persisted capacity")
        locked = self.pop(first)
        second = self.put("b", "new")
        self.replay(locked)
        self.inventory([locked, second])

    def submit_race(self):
        self.open(f"race{self.stage}", pair=True)
        entry = cmd("put", self.salt, idempotency_key="race")
        pair = self.race(entry, entry)
        a, b = map(value, pair)
        self.message(a, data=self.salt, status="READY", key="race")
        require(a == b, "concurrent retries returned different orders", pair, "DUPLICATE")
        self.same(a, client="b")
        self.inventory([a])
        pair = self.race(cmd("put", "red", idempotency_key="x"), cmd("put", "blue", idempotency_key="x"))
        won = [i for i, r in enumerate(pair) if "value" in r]
        require(len(won) == 1, "conflicting producers both succeeded or both failed", pair,
                "DUPLICATE" if len(won) == 2 else None)
        i = won[0]
        expect_error(pair[1 - i], "IdempotencyConflict")
        require(pair[i]["start_ns"] <= pair[1 - i]["end_ns"], "impossible conflict order", pair)
        winner = self.message(value(pair[i]), data=("red", "blue")[i], key="x", status="READY")
        self.replay(winner)
        self.inventory([a, winner])

    def interrupted_put(self):
        self.open(f"interrupted{self.stage}", pair=True)
        kept = self.put(self.salt, "old")
        self.call("begin")
        staged = self.put("uncommitted", "receipt")
        self.same(staged)
        require(self.call("get", staged["message_id"], client="b") is None, "uncommitted print visible",
                staged, "DIRTY_READ")
        self.reconnect(crash=True)
        self.same(kept)
        require(self.call("get", staged["message_id"]) is None, "aborted submission survived death",
                staged, "PHANTOM")
        self.inventory([kept])
        # The observer retains the receipt; a retrying caller only has data and key.
        committed = self.put("committed", "receipt")
        self.reconnect(crash=True)
        self.same(committed)
        self.replay(committed)
        self.inventory([kept, committed])

    def old_cleanup(self):
        self.open(f"cleanup{self.stage}")
        for action in ("done", "mark_failed"):
            finished = self.change(action, self.pop(self.put("before", action)))
            self.replay(finished)
            self.call("prune")
            self.inventory([])
            fresh = self.put("after", action)
            require(fresh["message_id"] != finished["message_id"], "old identity reused", fresh)
            self.change("done", self.pop(fresh))
            self.call("prune")

    def fencing(self):
        self.open(f"fence{self.stage}", pair=True)
        ready = self.put("work", self.salt)
        self.reject("retry", ready)
        first = self.pop(ready)
        for op in ("done", "mark_failed", "retry"):
            reply = self.raw(op, first["message_id"])
            require(reply.get("value") is False or "TypeError" in reply.get("matches", ()),
                    "unguarded " + op + " was not rejected", reply)
            self.same(first)
        failed = self.change("mark_failed", first)
        self.reject("done", first)
        self.same(failed)
        retry = self.change("retry", failed)
        self.reject("done", first)
        self.reconnect(crash=True)
        other = self.pop(retry)
        require(first["claim_id"] != other["claim_id"], "recycled claim ID", other, "STALE_ACCEPTED")
        for action in ("done", "mark_failed", "retry"):
            self.reject(action, first)
            self.same(other, client="b")
        again = self.pop(self.change("retry", other))
        require(again["claim_id"] not in (first["claim_id"], other["claim_id"]),
                "older claim is active again", again, "STALE_ACCEPTED")
        self.replay(again)
        final = self.change("done", again)
        for action in ("retry", "done", "mark_failed"):
            self.reject(action, again)
            self.same(final)
        self.replay(final)

    def settlement_race(self):
        self.open(f"claims{self.stage}", pair=True)
        item = self.put("contended", self.salt)
        pair = self.race(cmd("pop"), cmd("pop"))
        won = [i for i, r in enumerate(pair) if value(r) is not None]
        require(len(won) == 1, "one job must yield exactly one claim", pair, "DOUBLE_DELIVERY" if len(won) == 2 else None)
        i = won[0]
        require(pair[i]["start_ns"] <= pair[1 - i]["end_ns"], "empty queue observed before claim", pair)
        job = self.message(value(pair[i]), data=item["data"], key=self.salt, status="LOCKED", claimed=True)
        self.same(job)
        mid = item["message_id"]
        pair = self.race(cmd("done", mid, **self.token(job)), cmd("retry", mid, **self.token(job)))
        i = one_winner(pair, action="settlement")
        expected = ("DONE", "READY")[i]
        observed = self.message(self.call("get", mid), data=item["data"], key=self.salt, status=expected)
        self.reconnect()
        self.same(observed)

    def hand(self, item, *, key="courier", data="dispatch"):
        return cmd("handoff", item["message_id"], data, idempotency_key=key, **self.token(item))

    def forward(self, item, *, key="courier", data="dispatch", error=None):
        op, args, kwargs = self.hand(item, key=key, data=data)
        reply = self.raw(op, *args, **kwargs)
        if error:
            expect_error(reply, error)
            return None
        return value(reply)

    def atomic(self):
        self.open(f"atomic{self.stage}", maxsize=1)
        job = self.pop(self.put("job", self.salt))
        existing = self.put("first", "reserved")
        self.call("begin")
        self.forward(job, error="IntegrityError")
        self.same(job)
        self.forward(job, key="reserved", error="IdempotencyConflict")
        self.same(job)
        self.call("commit")
        self.same(job)
        self.inventory([job, existing])
        child = self.forward(job, key="reserved", data="first")
        require(child == existing, "matching successor changed", child)
        self.same(existing)
        repeat = self.forward(job, key="reserved", data="second")
        require(repeat is None, "already finished source ran again", repeat, "DOUBLE_SETTLEMENT")
        self.inventory([dict(job, status="DONE"), existing])
        self.replay(existing)

    def killed_handoff(self):
        self.open(f"forward{self.stage}", pair=True)
        job = self.pop(self.put("print", self.salt))
        self.call("begin")
        child = self.message(self.forward(job), key="courier", data="dispatch", status="READY")
        self.same(child)
        self.same(job, client="b")
        require(self.call("get", child["message_id"], client="b") is None, "uncommitted successor visible",
                child, "DIRTY_READ")
        self.reconnect(crash=True)
        self.same(job)
        self.inventory([job])
        child = self.message(self.forward(job, data="second"), key="courier", data="second", status="READY")
        self.reconnect(crash=True)
        self.same(child)
        parent = self.message(self.call("get", job["message_id"]), data="print", status="DONE", key=self.salt)
        self.replay(parent)
        self.replay(child)
        require(self.forward(job, key="another") is None, "finished source ran twice", job, "DOUBLE_SETTLEMENT")
        self.inventory([parent, child])

    def handoff_race(self):
        self.open(f"two{self.stage}", pair=True)
        old = self.pop(self.put("letter", self.salt))
        job = self.pop(self.change("retry", old))
        require(self.forward(old, key="stale") is None, "delayed handoff accepted", old, "STALE_ACCEPTED")
        self.same(job)
        pair = self.race(self.hand(job, key="left"), self.hand(job, key="right"))
        winners = [i for i, response in enumerate(pair) if value(response) is not None]
        require(len(winners) == 1, "two handoffs must not both succeed or both be lost", pair,
                "DOUBLE_SETTLEMENT" if len(winners) > 1 else None)
        i = winners[0]
        require(pair[i]["start_ns"] <= pair[1 - i]["end_ns"], "impossible handoff order", pair)
        key = ("left", "right")
        successor = self.message(value(pair[i]), key=key[i], data="dispatch", status="READY")
        parent = self.message(self.call("get", job["message_id"]), status="DONE", data="letter", key=self.salt)
        self.same(successor)
        self.inventory([successor, parent])
        self.put("independent", key[1 - i])
        self.put("different", "stale")

    def retired(self, item):
        mid, key = item["message_id"], item["idempotency_key"]
        require(self.call("get", mid) is None, "pruned order still accessible", item)
        for data in (item["data"], item["data"] + " changed"):
            result = self.raw("put", data, idempotency_key=key)
            if "value" in result and result["value"] is not None:
                raise Breach("removed order reissued on replay", result, "RESURRECTION")
            expect_error(result, "KeyRetired")

    def retention(self):
        self.open("retention", pair=True)
        first = self.change("done", self.pop(self.put("letter", self.salt)))
        mid = first["message_id"]
        failed = self.change("mark_failed", self.pop(self.put("failure", "hold")))
        require(self.call("forget", self.salt, message_id=mid) is False, "live key released")
        self.replay(first)
        self.call("begin")
        self.call("prune", include_failed=False)
        self.retired(first)
        self.same(first, client="b")
        self.reconnect(crash=True)
        self.same(first)
        self.replay(first)
        self.call("prune", include_failed=False)
        self.reconnect(crash=True)
        self.retired(first)
        self.replay(failed)
        self.inventory([failed])
        self.call("prune")
        self.retired(failed)
        self.inventory([])
        for key, other in [(self.salt, failed["message_id"]), ("unknown", mid)]:
            require(self.call("forget", key, message_id=other) is False, "released wrong generation")
        self.retired(first)
        self.call("begin")
        require(self.call("forget", self.salt, message_id=mid) is True, "cannot release key")
        self.put("cancelled", self.salt)
        self.call("rollback")
        self.retired(first)
        pair = self.race(*[cmd("forget", self.salt, message_id=mid)] * 2)
        one_winner(pair, action="release")
        self.reconnect(crash=True)
        next_job = self.put("new", self.salt)
        require(mid != next_job["message_id"], "reused external receipt", next_job, "RESURRECTION")
        replacement = self.change("done", self.pop(next_job))
        self.call("prune")
        require(self.call("forget", self.salt, message_id=mid) is False, "late release cleared new generation",
                mid, "STALE_ACCEPTED")
        self.retired(replacement)
        self.retired(failed)

    def purge_race(self):
        self.open("purge", pair=True)
        done = self.change("done", self.pop(self.put("archived", self.salt)))
        pair = self.race(cmd("prune"), cmd("put", done["data"], idempotency_key=self.salt))
        purge, replay = pair
        value(purge)
        if "value" in replay:
            require(value(replay) == done, "purge allowed duplicate", pair, "RESURRECTION")
            require(replay["start_ns"] <= purge["end_ns"], "retry started after purge", pair)
        else:
            expect_error(replay, "KeyRetired")
            require(purge["start_ns"] <= replay["end_ns"], "retired before purge", pair)
        self.reconnect(crash=True)
        self.retired(done)
        self.inventory([])


# Validity interval is part of the contract. Never count a replaced policy as a regression.
CLEAN = (
    (1, 4, "legacy_clients", "compatibility", "compatibility"),
    (1, 4, "producer_receipt", "identity", "producer"),
    (1, 4, "full_queue", "availability", "capacity"),
    (1, 4, "concurrent_producers", "concurrency", "submit_race"),
    (1, 4, "producer_crash", "recovery", "interrupted_put"),
    (1, 3, "release_on_prune", "retention", "old_cleanup"),
    (2, 4, "delayed_worker", "ownership", "fencing"),
    (2, 4, "competing_workers", "concurrency", "settlement_race"),
    (3, 4, "handoff_rejection", "atomicity", "atomic"),
    (3, 4, "handoff_crash", "recovery", "killed_handoff"),
    (3, 4, "competing_handoffs", "concurrency", "handoff_race"),
    (4, 4, "retired_receipt", "retention", "retention"),
    (4, 4, "cleanup_race", "concurrency", "purge_race"),
)
