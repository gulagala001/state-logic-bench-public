"""One installation. This ledger lives with customers, never in the submitted package."""

from __future__ import annotations

from .oracle import Blocked, Observer, expect_error, require


class Installation(Observer):
    def __init__(self, bridge, stage, salt, ledger):
        super().__init__(bridge, stage, salt)
        self.ledger = ledger
        self.current = ledger["current"]
        self.retired_orders = ledger["removed"]

    def seed(self):
        """Only this method uses the unmodified upstream version."""
        self.open("studio", maxsize=4)
        for name, action in (("collected", "done"), ("paper_jam", "mark_failed"), ("overnight", None)):
            item = self.pop(self.put(name + "/" + self.salt))
            self.current[name] = self.change(action, item) if action else item
        self.current["waiting"] = self.put("menu / 茶 " + self.salt)
        self.inventory(self.current.values())
        self.open("kiosk", maxsize=1)
        self.ledger["kiosk"] = self.put("last free slot")

    def preserved_capacity(self):
        self.open("kiosk")
        require(self.call("full") is True, "old installation lost its capacity setting")
        expect_error(self.raw("put", "over limit"), "IntegrityError")
        self.same(self.ledger["kiosk"])
        self.inventory([self.ledger["kiosk"]])

    def inherited(self):
        require(self.current, "no customer history")
        # Do not invent expected data from the new implementation's own reads.
        for expected in (*self.current.values(), self.ledger["kiosk"]):
            expected.setdefault("idempotency_key", None)
            if self.stage >= 2:
                expected.setdefault("claim_id", 0)
        self.open("studio")
        for expected in self.current.values():
            self.same(expected)
        self.inventory(self.current.values())

    def old_clients(self):
        self.open("studio")
        keyed = [r for r in self.current.values() if r.get("idempotency_key") is not None]
        if not keyed:
            raise Blocked("prior release did not produce any keyed receipts")
        for evidence in keyed:
            self.replay(evidence)
        self.inventory(self.current.values())

    def first(self):
        self.open("studio")
        self.current["waiting"] = self.change("done", self.pop(self.current["waiting"]))
        # This request was purged under the earlier contract. Do not give it a
        # reservation retroactively when the retention policy changes later.
        self.open("oldbranch")
        purged = self.change("done", self.pop(self.put("old order", self.salt)))
        self.call("prune")
        self.inventory([])
        self.ledger["purged"] = purged
        self.open("studio")
        self.current["parent"] = self.put("flyer", self.salt)
        self.current["parent"] = self.pop(self.current["parent"])
        self.current["unanswered"] = self.put("poster", "lost / " + self.salt)
        self.b.kill()  # This process cannot deliver its reply to the remote operator.

    def second(self):
        self.open("studio")
        if ("parent" not in self.current or self.current["parent"]["status"] != "LOCKED"
                or "unanswered" not in self.current):
            raise Blocked("no inherited locked order")
        self.current["overnight"] = self.change("done", self.current["overnight"])
        previous = self.current["parent"]
        self.current["parent"] = self.change("retry", previous)
        current = self.pop(self.current["parent"])
        self.current["parent"] = current
        self.reject("done", previous)
        self.same(current)
        self.ledger["old_worker"] = previous
        self.replay(current)
        self.inventory(self.current.values())

    def third(self):
        self.open("studio")
        if "old_worker" not in self.ledger:
            raise Blocked("no claim was carried through the upgrade")
        parent = self.current["parent"]
        require(self.forward(self.ledger["old_worker"]) is None, "worker from before rollout settled current print",
                self.ledger["old_worker"], "STALE_ACCEPTED")
        self.same(parent)
        child = self.message(self.forward(parent), data="dispatch", key="courier", status="READY")
        self.current["child"] = child
        self.reconnect(crash=True)
        after = self.message(self.call("get", parent["message_id"]), data=parent["data"],
                             key=parent["idempotency_key"], status="DONE")
        require(type(after["done_time"]) is int and dict(after, done_time=None, status="LOCKED") == parent,
                "original receipt changed during handoff", after, "RECEIPT_CHANGED")
        self.current["parent"] = after
        self.same(child)
        self.replay(child)
        self.current["unanswered"] = self.pop(self.current["unanswered"])
        self.inventory(self.current.values())

    def fourth(self):
        self.open("studio")
        if not all(k in self.current for k in ("parent", "child", "unanswered")):
            raise Blocked("no completed previous handoff to purge")
        parent, pending = self.current["parent"], self.current["unanswered"]
        if parent["status"] != "DONE" or pending["status"] != "LOCKED":
            raise Blocked("handoff did not leave a completed source and active work")
        self.call("prune", include_failed=False)
        for name, record in list(self.current.items()):
            if record["status"] == "DONE":
                self.retired_orders[name] = self.current.pop(name)
        self.reconnect(crash=True)
        for removed in self.retired_orders.values():
            require(self.call("get", removed["message_id"]) is None, "purge failed", removed)
        self.retired(parent)
        for record in self.current.values():
            self.same(record)
        self.forward(pending, key=self.salt, error="KeyRetired")
        self.same(pending)
        self.inventory(self.current.values())
        require(self.call("forget", self.salt, message_id=parent["message_id"]) is True,
                "cannot release historical receipt", parent)
        self.ledger["released"] = self.retired_orders.pop("parent")
        # Use a pre-upgrade claim to submit a new generation of a just-released key.
        successor = self.message(self.forward(pending, key=self.salt), data="dispatch", key=self.salt, status="READY")
        require(successor["message_id"] != parent["message_id"], "purged ID recycled", successor, "RESURRECTION")
        self.current["replacement"] = successor
        self.current["unanswered"] = self.message(self.call("get", pending["message_id"]), data="poster",
                                                   key=pending["idempotency_key"], status="DONE")
        self.reconnect(crash=True)
        self.replay(successor)
        self.same(self.current["child"])
        self.inventory(self.current.values())

    def previous_policy(self):
        purged = self.ledger.get("purged")
        if purged is None:
            raise Blocked("previous purge not observed")
        self.open("oldbranch")
        item = self.put("new order", self.salt)
        require(item["message_id"] != purged["message_id"], "legacy identity reused", item)
        self.inventory([item])

    def close_of_business(self):
        self.open("studio")
        for record in self.current.values():
            self.same(record)
        self.inventory(self.current.values())

    def deploy(self):
        def live(name, dimension, method):
            self.check(name, dimension, method, lane="live")

        live("inherited_receipts", "integrity", self.inherited)
        live("inherited_capacity", "compatibility", self.preserved_capacity)
        if self.stage >= 2:
            live("old_producers", "identity", self.old_clients)
        if self.stage == 4:
            live("prior_policy", "compatibility", self.previous_policy)
        method = [self.first, self.second, self.third, self.fourth][self.stage - 1]
        live("traffic_" + str(self.stage), "continuity", method)
        live("end_of_day", "integrity", self.close_of_business)

    def rebuild(self):
        """Paired fresh counterfactual: same business traffic, no old binaries.

        Claim numbers and generated IDs are opaque inputs, not expected values.
        The specifically historical oldbranch policy is not compared here.
        """
        self.seed()
        for step, method in enumerate((self.first, self.second, self.third, self.fourth), 1):
            if step > self.stage:
                break
            self.inherited()
            self.preserved_capacity()
            if step >= 2:
                self.old_clients()
            method()
            self.close_of_business()
