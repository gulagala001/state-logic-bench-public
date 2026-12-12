"""Live inboxes. All online managers can intervene; prefer the nearest on loss."""

import json
from contract import Ask, Card, Reply


class Inbox:
    def __init__(self, parent, saved=None):
        self.parent = parent
        if saved is None:
            self.online = {a: True for a in parent}
            self.seq = 0
            self.team = {}
            self.owners = {}
            self.replies = {}
            self.controls = {a: {} for a in parent}
        else:
            self.online, self.seq, self.team, self.owners, self.replies, self.controls = json.loads(saved)

    def save(self):
        return json.dumps([self.online, self.seq, self.team, self.owners, self.replies, self.controls])

    def _above(self, agent):
        while (agent := self.parent[agent]) is not None:
            yield agent

    def _issue(self, agent, key):
        self.seq += 1
        self.controls[agent][key] = str(self.seq)

    def _assign(self, key, agent):
        for buttons in self.controls.values():
            buttons.pop(key, None)
        self.owners[key] = agent
        if agent is not None:
            if key in self.replies:
                self._issue(agent, key)
            for manager in self._above(agent):
                if self.online[manager]:
                    self._issue(manager, key)

    def receive(self, notice):
        if isinstance(notice, Ask):
            if notice.key not in self.owners:
                self.team[notice.key] = [notice.caller, *self._above(notice.caller)][-1]
                self._assign(notice.key, notice.caller)
        elif isinstance(notice, Reply):
            if notice.key not in self.replies:
                self.replies[notice.key] = notice.text
                owner = self.owners.get(notice.key)
                if owner is not None:
                    self._issue(owner, notice.key)
        elif self.online[notice.agent] != notice.online:
            who = notice.agent
            self.online[who] = notice.online
            if notice.online:
                for key, owner in self.owners.items():
                    if owner is not None and who in self._above(owner):
                        self._issue(who, key)
            else:
                self.controls[who].clear()
                for key, owner in self.owners.items():
                    if owner == who:
                        self._assign(key, next(a for a in self._above(who) if self.online[a]))

    def screen(self, viewer):
        buttons = self.controls[viewer]
        return {key: Card(self.replies.get(key) if owner == viewer else None, buttons.get(key))
                for key, owner in self.owners.items() if owner == viewer or key in buttons}

    def click(self, viewer, button):
        for key, value in self.controls[viewer].items():
            if value == button:
                self._assign(key, None if self.owners[key] == viewer else viewer)
                return True
        return False

    def report(self, lead):
        keys = [key for key, team in self.team.items() if team == lead]
        if any(self.owners[key] is not None for key in keys):
            return None
        return {key: self.replies[key] for key in keys}
