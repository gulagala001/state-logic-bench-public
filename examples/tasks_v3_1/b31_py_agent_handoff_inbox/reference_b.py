"""Event journal. Only the lead can take over; all handoffs go directly there."""

import json
from contract import Ask, Card, Reply


class Inbox:
    def __init__(self, parent, saved=None):
        self.log = [] if saved is None else json.loads(saved)
        self.lead = {}
        for agent in parent:
            root = agent
            while parent[root] is not None:
                root = parent[root]
            self.lead[agent] = root

    def save(self):
        return json.dumps(self.log)

    def receive(self, notice):
        if isinstance(notice, Ask):
            self.log.append(["call", notice.key, notice.caller])
        elif isinstance(notice, Reply):
            self.log.append(["result", notice.key, notice.text])
        elif not notice.online:
            # Only the original caller can lose ownership; rejoining never restores it.
            self.log.append(["lost", notice.agent, None])

    def _project(self):
        callers, answers, moved, closed = {}, {}, set(), set()
        for op, key, value in self.log:
            if op == "call":
                callers.setdefault(key, value)
            elif op == "result":
                answers[key] = value
            elif op == "lost":
                moved.update(q for q in callers if callers[q] == key)
            elif op == "adopt":
                moved.add(key)
            elif op == "accept":
                closed.add(key)
        for key, caller in callers.items():
            lead = self.lead[caller]
            yield key, lead, lead if key in moved else caller, answers.get(key), key in closed

    def screen(self, viewer):
        cards = {}
        for key, lead, owner, text, closed in self._project():
            if closed:
                continue
            if owner == viewer:
                sign = None if text is None else json.dumps(["accept", key, viewer])
                cards[key] = Card(text, sign)
            elif lead == viewer:
                cards[key] = Card(None, json.dumps(["adopt", key, viewer]))
        return cards

    def click(self, viewer, button):
        for card in self.screen(viewer).values():
            if card.button == button:
                self.log.append(json.loads(button))
                return True
        return False

    def report(self, lead):
        record = {}
        for key, team, _, answer, closed in self._project():
            if lead == team:
                if not closed:
                    return None
                record[key] = answer
        return record
