"""Prototype for one editor window. IDs, group names and paths are strings.

POST /preview {"id":"rename","edits":[{"group":"code","path":"src/app.py",
                  "start":0,"end":3,"text":"load_data"}]} -> {"files":{"src/app.py":"..."}}
POST /apply   {"id":"rename","groups":["code"]} -> any 2xx on success
POST /undo    {"id":"rename"} -> any 2xx on success
GET /snapshot -> {"files":{"src/app.py":"..."},"reviews":{"rename":"pending"}}
Review states: pending, applied, undone.
"""


class Workspace:
    def __init__(self, root, state):
        self.root = root
        self.plans = {}
        self.reviews = {}

    def snapshot(self):
        files = {str(p.relative_to(self.root)): p.read_bytes().decode()
                 for p in self.root.rglob("*") if p.is_file()}
        return {"files": files, "reviews": self.reviews}

    def preview(self, id, edits):
        files = self.snapshot()["files"]
        before = {e["path"]: files[e["path"]] for e in edits}
        after = before.copy()
        for e in edits:
            text = after[e["path"]]
            after[e["path"]] = text[:e["start"]] + e["text"] + text[e["end"]:]
        self.plans[id] = before, after
        self.reviews[id] = "pending"
        return {"files": after}

    def apply(self, id, groups):
        _, after = self.plans[id]
        for name, text in after.items():
            (self.root / name).write_bytes(text.encode())
        self.reviews[id] = "applied"
        return {}

    def undo(self, id):
        before, _ = self.plans[id]
        for name, text in before.items():
            (self.root / name).write_bytes(text.encode())
        self.reviews[id] = "undone"
        return {}
