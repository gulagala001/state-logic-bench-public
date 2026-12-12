"""B: transactional range history. Commute a review past later independent splices."""
import json
import sqlite3
import threading


def splice(text, edit):
    a = edit["start"]
    return text[:a] + edit["text"] + text[edit["end"]:]


def reverse(files, target, later):
    # Remove the last splice first. Later ranges are relative to their own input,
    # so removing an earlier length change may move those ranges in turn.
    for path, pos, old, new in reversed(target):
        for edits in later:
            for edit in edits:
                if edit[0] != path:
                    continue
                if edit[1] + len(edit[2]) <= pos:
                    pos += len(edit[3]) - len(edit[2])
                elif edit[1] >= pos + len(new):
                    edit[1] += len(old) - len(new)
                else:
                    raise ValueError("overlap with newer review")
        text = files[path]
        files[path] = text[:pos] + old + text[pos + len(new):]


class Workspace:
    def __init__(self, root, state):
        self.root = root
        self.lock = threading.Lock()
        state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state / "editor.db", check_same_thread=False)
        with self.db as db:
            db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS reviews (id TEXT PRIMARY KEY, plan TEXT, choice TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS live (seq INTEGER PRIMARY KEY, id TEXT UNIQUE, edits TEXT)")
            if not self.files():
                db.executemany("INSERT INTO files VALUES (?, ?)", (
                    (str(p.relative_to(root)), p.read_bytes().decode())
                    for p in root.rglob("*") if p.is_file()
                ))
        self.publish(self.files())

    def files(self):
        return dict(self.db.execute("SELECT path,body FROM files"))

    def publish(self, files):
        for path, text in files.items():
            (self.root / path).write_bytes(text.encode())

    def snapshot(self):
        with self.lock:
            reviews = self.db.execute("""
                SELECT id, CASE WHEN choice IS NULL THEN 'pending'
                                WHEN seq IS NULL THEN 'undone' ELSE 'applied' END
                FROM reviews LEFT JOIN live USING (id)
            """)
            return {"files": self.files(), "reviews": dict(reviews)}

    def preview(self, id, edits):
        with self.lock, self.db as db:
            if not edits or db.execute("SELECT 1 FROM reviews WHERE id=?", (id,)).fetchone():
                raise ValueError("duplicate or empty")
            files = self.files()
            ranges = sorted(edits, key=lambda e: (e["path"], e["start"]))
            end = {}
            for e in ranges:
                path = e["path"]
                if not end.get(path, 0) <= e["start"] < e["end"] <= len(files[path]) or not e["text"]:
                    raise ValueError("bad range")
                end[path] = e["end"]
            base = {p: files[p] for p in end}
            db.execute("INSERT INTO reviews VALUES (?,?,NULL)", (id, json.dumps([base, ranges])))
            for e in reversed(ranges):
                path = e["path"]
                base[path] = splice(base[path], e)
            return {"files": base}

    def apply(self, id, groups):
        with self.lock:
            with self.db as db:
                row = db.execute("SELECT plan,choice FROM reviews WHERE id=?", (id,)).fetchone()
                if not row:
                    raise ValueError("unknown review")
                chosen = set(groups)
                if row[1] is not None:
                    if chosen == set(json.loads(row[1])) and db.execute(
                        "SELECT 1 FROM live WHERE id=?", (id,)
                    ).fetchone():
                        return {}
                    raise ValueError("review already decided")
                base, ranges = json.loads(row[0])
                if not chosen or chosen - {e["group"] for e in ranges}:
                    raise ValueError("invalid selection")
                files = self.files()
                changes = {}
                history = []
                for e in reversed(ranges):
                    if e["group"] not in chosen:
                        continue
                    p = e["path"]
                    if files[p] != base[p]:
                        raise ValueError("preview is stale")
                    text = changes.get(p, files[p])
                    history.append([p, e["start"], text[e["start"]:e["end"]], e["text"]])
                    changes[p] = splice(text, e)
                db.execute("INSERT INTO live(id,edits) VALUES(?,?)", (id, json.dumps(history)))
                db.execute("UPDATE reviews SET choice=? WHERE id=?", (json.dumps(groups), id))
                db.executemany("UPDATE files SET body=? WHERE path=?", ((v, p) for p, v in changes.items()))
            self.publish(changes)
            return {}

    def undo(self, id):
        with self.lock:
            with self.db as db:
                row = db.execute("SELECT seq,edits FROM live WHERE id=?", (id,)).fetchone()
                if not row:
                    raise ValueError("not applied")
                target = json.loads(row[1])
                later = {seq: json.loads(changes) for seq, changes in db.execute(
                    "SELECT seq,edits FROM live WHERE seq>? ORDER BY seq", (row[0],)
                )}
                files = self.files()
                reverse(files, target, later.values())
                changes = {p: files[p] for p, *_ in target}
                db.execute("DELETE FROM live WHERE id=?", (id,))
                db.executemany("UPDATE live SET edits=? WHERE seq=?", ((json.dumps(v), k) for k, v in later.items()))
                db.executemany("UPDATE files SET body=? WHERE path=?", ((v, p) for p, v in changes.items()))
            self.publish(changes)
            return {}
