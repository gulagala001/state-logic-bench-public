"""A: replaceable JSON image; text retains the identity of the edit that wrote it."""
import copy
import json
import threading


def render(atoms):
    return "".join(char for char, _ in atoms)


class Workspace:
    def __init__(self, root, state):
        self.lock = threading.Lock()
        self.root = root
        self.image = state / "workspace.json"
        state.mkdir(parents=True, exist_ok=True)
        if self.image.exists():
            self.data = json.loads(self.image.read_bytes())
            self.write(self.data["docs"])
        else:
            docs = {str(p.relative_to(root)): [[c, None] for c in p.read_bytes().decode()]
                    for p in root.rglob("*") if p.is_file()}
            self.data = {"docs": docs, "reviews": {}}

    def write(self, paths):
        for path in paths:
            (self.root / path).write_bytes(render(self.data["docs"][path]).encode())

    def save(self, data, paths=()):
        tmp = self.image.with_suffix(".next")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(self.image)
        self.data = data
        self.write(paths)

    def snapshot(self):
        with self.lock:
            return {
                "files": {p: render(doc) for p, doc in self.data["docs"].items()},
                "reviews": {k: r["state"] for k, r in self.data["reviews"].items()},
            }

    def preview(self, id, edits):
        with self.lock:
            if not edits or id in self.data["reviews"]:
                raise ValueError("empty or duplicate review")
            order = sorted(edits, key=lambda e: e["start"], reverse=True)
            before = {e["path"]: render(self.data["docs"][e["path"]]) for e in edits}
            after = before.copy()
            boundary = {p: len(t) for p, t in before.items()}
            for e in order:
                path, a, b = e["path"], e["start"], e["end"]
                if not 0 <= a < b <= boundary[path] or not e["text"]:
                    raise ValueError("invalid or overlapping range")
                after[path] = after[path][:a] + e["text"] + after[path][b:]
                boundary[path] = a
            plan = {"edits": order, "base": before, "state": "pending"}
            self.save({**self.data, "reviews": {**self.data["reviews"], id: plan}})
            return {"files": after}

    def apply(self, id, groups):
        with self.lock:
            data = copy.deepcopy(self.data)
            review = data["reviews"][id]
            chosen = set(groups)
            if review["state"] == "applied" and chosen == set(review["groups"]):
                return {}
            if review["state"] != "pending" or not chosen or not chosen <= {e["group"] for e in review["edits"]}:
                raise ValueError("invalid selection")
            changes = [e for e in review["edits"] if e["group"] in chosen]
            paths = {e["path"] for e in changes}
            if any(render(data["docs"][p]) != review["base"][p] for p in paths):
                raise ValueError("outdated proposal")
            inverse = []
            for i, e in enumerate(changes):
                path, a, b = e["path"], e["start"], e["end"]
                doc = data["docs"][path]
                inverse.append([path, doc[a:b], len(e["text"])])
                doc[a:b] = [[c, [id, i]] for c in e["text"]]
            review.update(state="applied", groups=groups, inverse=inverse)
            self.save(data, paths)
            return {}

    def undo(self, id):
        with self.lock:
            data = copy.deepcopy(self.data)
            review = data["reviews"][id]
            if review["state"] != "applied":
                raise ValueError("review is not applied")
            for i, (path, fragment, size) in enumerate(review["inverse"]):
                doc = data["docs"][path]
                locations = [j for j, (_, origin) in enumerate(doc) if origin == [id, i]]
                if len(locations) != size:
                    raise ValueError("a later edit depends on this review")
                doc[locations[0]:locations[-1] + 1] = fragment
            review["state"] = "undone"
            self.save(data, {path for path, *_ in review["inverse"]})
            return {}
