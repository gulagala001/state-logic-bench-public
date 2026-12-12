"""The hub commits ordered user commands. Editors speculate over the last receipt.

Receipts include enough history to keep editing (including Undo) on the train.
No two clients merge histories; only the hub decides the durable command order.
"""

from copy import deepcopy

from contract import UserEdit, UserUndo


def notebook():
    return {"revision": 0, "sections": {}, "done": {}, "undone": {}, "through": {}}


def apply(book, author, command):
    number, kind, section, text = command
    book["through"][author] = number
    book["revision"] += 1
    pages = book["sections"]  # section -> {commit position: replacement text}
    done = book["done"].setdefault(author, [])
    undone = book["undone"].setdefault(author, [])
    if kind == "write":
        position = book["revision"]
        pages.setdefault(section, {})[position] = text
        done.append((section, position))
        undone.clear()
    elif kind == "back" and done:
        section, position = done.pop()
        undone.append((section, position, pages[section].pop(position)))
    elif kind == "forward" and undone:
        section, position, text = undone.pop()
        pages[section][position] = text
        done.append((section, position))


class CollabSyncSystem:
    def __init__(self, world, client_id, client_ids):
        self.world = world
        self.me = client_id
        self.book = notebook()
        self.online = True
        self.seen = set()
        self.pending = []
        self.last_poll = float("-inf")

    def _display(self):
        tentative = deepcopy(self.book)
        for command in self.pending:
            apply(tentative, self.me, command)
        sections = {s: entries[max(entries)] for s, entries in tentative["sections"].items() if entries}
        self.world.publish_client_view(self.me, sections, revision=self.book["revision"],
                                       synced=self.online and not self.pending)

    def _poll(self):
        if self.online:
            self.world.send_packet("hub", {"from": self.me, "commands": list(self.pending),
                                           "since": self.book["revision"]})
            self.last_poll = self.world.now()

    def on_user_action(self, action):
        if action.op_id in self.seen:
            return
        self.seen.add(action.op_id)
        if isinstance(action, UserEdit):
            data = "write", action.section, action.text
        else:
            data = ("back" if isinstance(action, UserUndo) else "forward"), None, None
        self.pending.append((len(self.seen), *data))
        self._display()
        self._poll()

    def on_network_packet(self, packet):
        message = packet.payload
        if self.me == "hub":
            author = message["from"]
            for command in message["commands"]:
                # Each client resends its entire unacknowledged suffix in order.
                if command[0] == self.book["through"].get(author, 0) + 1:
                    apply(self.book, author, command)
            if message["since"] < self.book["revision"]:
                self.world.send_packet(author, {"receipt": self.book})
        else:
            snapshot = message["receipt"]
            if snapshot["revision"] > self.book["revision"]:
                self.book = snapshot
                through = snapshot["through"].get(self.me, 0)
                self.pending = [c for c in self.pending if c[0] > through]
                self._display()

    def on_connectivity_change(self, event):
        self.online = event.online
        if event.online:
            self._poll()

    def on_clock_tick(self, now_s):
        if self.me != "hub" and now_s - self.last_poll >= 3.0:
            self._poll()
