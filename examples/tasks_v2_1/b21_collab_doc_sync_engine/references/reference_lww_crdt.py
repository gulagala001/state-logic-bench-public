"""Peer replicas exchange immutable edits and per-edit visibility changes by set union.

The highest *visible* logical timestamp wins each section. Withdrawing a write
reveals the next contender rather than issuing a replacement that might clobber
someone else. Only the writer can change the visibility of its writes.
"""

from contract import UserEdit, UserRedo, UserUndo


class CollabSyncSystem:
    def __init__(self, world, client_id, client_ids):
        self.world = world
        self.me = client_id
        self.peers = tuple(i for i in client_ids if i != client_id)
        self.online = True
        self.clock = 0
        self.log = {}
        self.done = []
        self.undone = []
        self.last_send = float("-inf")

    def _publish(self):
        visible = {}
        for stamp, kind, target, value in self.log.values():
            if kind in ("undo", "redo") and (target not in visible or visible[target][0] < stamp):
                visible[target] = stamp, kind == "redo"
        winners = {}
        for op, (stamp, kind, section, text) in self.log.items():
            if kind == "edit" and visible.get(op, (None, True))[1]:
                if section not in winners or winners[section][0] < stamp:
                    winners[section] = stamp, text
        self.world.publish_client_view(self.me, {k: v for k, (_, v) in winners.items()},
                                       synced=self.online)

    def _gossip(self):
        if self.online and self.log:
            self.last_send = self.world.now()
            for peer in self.peers:
                self.world.send_packet(peer, {"records": self.log.copy()})

    def on_user_action(self, action):
        op = action.op_id
        if op in self.log:
            return
        self.clock += 1
        stamp = (self.clock, self.me)
        target = text = None
        if isinstance(action, UserEdit):
            kind, target, text = "edit", action.section, action.text
            self.done.append(op)
            self.undone.clear()
        elif isinstance(action, UserUndo) and self.done:
            kind, target = "undo", self.done.pop()
            self.undone.append(target)
        elif isinstance(action, UserRedo) and self.undone:
            kind, target = "redo", self.undone.pop()
            self.done.append(target)
        else:
            # Even an empty-history gesture must stay a no-op on redelivery.
            kind = "noop"
        self.log[op] = stamp, kind, target, text
        self._publish()
        self._gossip()

    def on_network_packet(self, packet):
        records = packet.payload["records"]
        if records.keys() - self.log.keys():
            self.log.update(records)
            self.clock = max(self.clock, max(row[0][0] for row in records.values()))
            self._publish()

    def on_connectivity_change(self, event):
        self.online = event.online
        if event.online:
            self._gossip()

    def on_clock_tick(self, now_s):
        if self.me != "hub" and now_s - self.last_send >= 2.0:
            self._gossip()
