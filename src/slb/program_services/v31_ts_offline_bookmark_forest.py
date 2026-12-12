"""Black-box checks for independent, partially connected bookmark replicas."""

from __future__ import annotations

import http.client
import json
from uuid import uuid4

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import (
    barrier_wave,
    http_json,
    pick_free_port,
    wait_http_ready,
    with_sigstop_pause,
)
from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext


CRASH = ("unresolved_history_survives_restart", "partitioned_trash_and_interrupted_import")


def _check(ok: bool, reason: str) -> None:
    if not ok:
        raise CandidateProgramError(reason)


def _edit(key, kind, item, *after, **fields):
    return dict(id=key, kind=kind, item=item, after=list(after), **fields)


def _add(key, item, title, parent="root", *after, **fields):
    return _edit(key, "add", item, *after, parent=parent, title=title, **fields)


def _row(title, parent="root", trashed=False, url=None):
    return title, parent, trashed, url


class _Peer:
    def __init__(self, ctx, name):
        self.ctx = ctx
        self.name = name
        self.data = ctx.workdir / name
        self.data.mkdir()
        self.start()

    def start(self):
        self.port = pick_free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc = self.ctx.spawn(
            ["node", "src/cli.ts", "--port", str(self.port), "--data-dir", str(self.data)],
            cwd=self.ctx.candidate_dir,
        )
        wait_http_ready(self.ctx, self.url, self.proc)

    def signal(self, scenario, name):
        self.ctx.details.setdefault("interruptions", {}).setdefault(scenario, []).append({"signal": name})

    def restart(self, scenario):
        _check(self.ctx.sigkill(self.proc), f"{self.name} exited before hard kill")
        self.signal(scenario, "SIGKILL")
        self.start()

    def request(self, method, path, body=None):
        try:
            return http_json(self.url, method, path, body=body, timeout=min(8, self.ctx.remaining()))
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"{self.name} {method} {path}: {exc}") from exc

    def post(self, *edits):
        return self.request("POST", "/sync", {"edits": edits})[0]

    def accept(self, *edits):
        status = self.post(*edits)
        _check(200 <= status < 300, f"{self.name} refused valid transfer: HTTP {status}")

    def reject(self, *edits):
        status = self.post(*edits)
        _check(400 <= status < 500, f"{self.name} did not reject conflicting edit ID: HTTP {status}")

    def rows(self, path, field):
        status, body = self.request("GET", path)
        _check(200 <= status < 300 and isinstance(body, dict) and isinstance(body.get(field), list)
               and all(isinstance(row, dict) for row in body[field]), f"{self.name} malformed {path}")
        return body[field]

    def relay(self, edits):
        rows = self.rows("/sync", "edits")
        expected = {e["id"]: e for e in edits}
        _check(len(rows) == len(expected) and all(isinstance(e.get("id"), str) for e in rows)
               and {e["id"]: e for e in rows} == expected,
               f"{self.name} relay lost, duplicated or changed accepted edits")
        return rows

    def view(self):
        result = {}
        for row in self.rows("/library", "items"):
            item = row.get("item")
            _check(isinstance(item, str) and item != "root" and item not in result
                   and isinstance(row.get("title"), str) and isinstance(row.get("parent"), str)
                   and isinstance(row.get("trashed"), bool)
                   and (row.get("url") is None or isinstance(row.get("url"), str)),
                   f"{self.name} duplicate or malformed bookmark")
            result[item] = _row(row["title"], row["parent"], row["trashed"], row.get("url"))
        for start in result:
            seen = set()
            at = start
            while at != "root":
                _check(at not in seen and at in result, f"{self.name} cycle or orphan")
                seen.add(at)
                at = result[at][1]
        return result

    def expect(self, expected, why):
        actual = self.view()
        diff = {key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key)}
        _check(not diff, f"{self.name} {why}: wrong items {sorted(diff)[:5]}")


class BookmarkForest:
    name = "v31_ts_offline_bookmark_forest"
    max_in_flight = 8
    crash_scenarios = CRASH

    def functional(self, ctx: ProgramServiceContext) -> None:
        phone = _Peer(ctx, "phone")
        folder, sub, page, saved = [uuid4().hex for _ in range(4)]
        url = f"https://example.org/{page}"
        base = _add("desktop:1", folder, "旅行")
        nested = _add("desktop:2", sub, "Plan", folder, base["id"])
        leaf = _add("desktop:3", page, "Lake", sub, nested["id"], url=url)
        copy = _add("phone:1", saved, "Lake", url=url)
        rename = _edit("a:1", "rename", page, leaf["id"], copy["id"], title="Lac 🚲")
        phone.accept(leaf, rename, base)
        phone.expect({folder: _row("旅行")}, "edit visible through a dependency gap")
        phone.accept(nested)
        phone.expect({folder: _row("旅行"), sub: _row("Plan", folder), page: _row("Lake", sub, url=url)},
                     "partial join must not expose rename")
        phone.accept(copy, leaf, dict(reversed(list(base.items()))))
        expected = {folder: _row("旅行"), sub: _row("Plan", folder),
                    page: _row("Lac 🚲", sub, url=url), saved: _row("Lake", url=url)}
        phone.expect(expected, "causal closure, order or identity")
        history = [base, nested, leaf, copy, rename]
        phone.relay(history)
        ctx.checkpoint("causal_join_and_same_url_distinct_items")

        extra = _add("draft", uuid4().hex, "uncommitted")
        phone.reject(extra, dict(rename, title="conflict"))
        phone.reject(extra, dict(extra, title="conflict"))
        phone.expect(expected, "rejected packet changed the tree")
        phone.relay(history)
        ctx.checkpoint("atomic_rejection_within_and_across_packets")

        trash = _edit("t1", "trash", sub, nested["id"])
        trash2 = _edit("t2", "trash", folder, "t1")
        phone.accept(trash, trash2)
        expected.update({folder: _row("旅行", trashed=True), sub: _row("Plan", trashed=True),
                         page: _row("Lac 🚲", url=url)})
        phone.expect(expected, "nested trash hid live children")
        moved = _edit("m1", "move", saved, "t2", copy["id"], parent=sub)
        escaped = _edit("m2", "move", page, "t2", rename["id"], parent="root")
        renamed = _edit("r1", "rename", sub, "t2", title="Tour")
        phone.accept(moved, escaped, renamed)
        expected[sub] = _row("Tour", trashed=True)
        phone.expect(expected, "trash was undone by rename or move")
        phone.accept(_edit("u1", "restore", folder, "t2"))
        expected.update({folder: _row("旅行"), sub: _row("Tour", folder, True),
                         saved: _row("Lake", folder, url=url)})
        phone.expect(expected, "nearest live ancestor was not restored")
        phone.accept(_edit("u2", "restore", sub, "u1", "m1", "m2", "r1"), trash2, trash)
        expected.update({sub: _row("Tour", folder), saved: _row("Lake", sub, url=url)})
        phone.expect(expected, "restoration ignored hidden placements or revived an old move")
        ctx.checkpoint("restore_respects_hidden_parent_and_explicit_moves")

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        left, right = _Peer(ctx, "laptop"), _Peer(ctx, "phone")
        a, b, x, y = [uuid4().hex for _ in range(4)]
        base = [_add("l1", a, "Field"), _add("l2", b, "Field"),
                _add("l3", x, "X", a, "l1", url="https://example.org/x"),
                _add("l4", y, "Y", b, "l2", url="https://example.org/y")]
        left.accept(*base)
        right.accept(*reversed(left.relay(base)))
        l = [_edit("l5", "move", a, "l1", "l2", parent=b),
             _edit("l6", "rename", x, "l3", title="one"),
             _edit("l7", "move", y, "l4", "l1", parent=a)]
        r = [_edit("p1", "move", b, "l1", "l2", parent=a),
             _edit("p2", "rename", x, "l3", title="two"),
             _edit("p3", "rename", y, "l4", title="Y revised")]
        left.accept(*l)
        right.accept(*r)
        _check(left.view().get(a) == _row("Field", b) and right.view().get(b) == _row("Field", a),
               "legal offline move suppressed")
        laptop, phone = left.relay(base + l), right.relay(base + r)
        barrier_wave(ctx, [lambda: left.accept(*phone), lambda: right.accept(*reversed(laptop))])
        merged = left.view()
        right.expect(merged, "peers diverged on conflicting moves or names")
        _check(set(merged) == {a, b, x, y} and merged[a][1] in ("root", b)
               and merged[b][1] in ("root", a) and (merged[a][1] == b) != (merged[b][1] == a),
               "opposite moves must preserve exactly one placement")
        _check(merged[a] == _row("Field", merged[a][1]) and merged[b] == _row("Field", merged[b][1])
               and merged[x][0] in ("one", "two") and merged[x] == _row(merged[x][0], a, url="https://example.org/x")
               and merged[y] == _row("Y revised", a, url="https://example.org/y"),
               "lost compatible move, rename, or child during conflict resolution")
        ctx.checkpoint("two_offline_peers_choose_a_compatible_forest")

        # Two clients accidentally reused an edit ID. The unsuccessful upload
        # includes a private companion edit that must never leak into the relay.
        race = [[_add("collision", uuid4().hex, title), _add(title, uuid4().hex, title)]
                for title in ("red", "blue")]
        results = barrier_wave(ctx, [lambda packet=p: left.post(*packet) for p in race])
        _check(sorted(status // 100 for status in results) == [2, 4], "conflicting race needs exactly one winner")
        winner = race[0 if results[0] // 100 == 2 else 1]
        merged.update({e["item"]: _row(e["title"]) for e in winner})
        left.expect(merged, "collision committed partial changes")
        history = base + l + r + winner
        left.relay(history)
        ctx.checkpoint("atomic_packet_under_conflicting_clients")

        # One stalled upload must not lock out other clients or expose partial JSON.
        pending = _add("slow", uuid4().hex, "not yet uploaded")
        body = json.dumps({"edits": [pending]}).encode()
        conn = http.client.HTTPConnection("127.0.0.1", left.port, timeout=min(8, ctx.remaining()))
        try:
            conn.putrequest("POST", "/sync")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body[:-2])
            chain = []
            for i in range(8):
                after = ["l6", "p2"] if not i else [chain[-1]["id"]]
                chain.append(_edit(f"device:{8-i}", "rename", x, *after, title=f"revision {i}"))
            barrier_wave(ctx, [lambda e=e: left.accept(e, base[0]) for e in reversed(chain)])
            merged[x] = _row("revision 7", a, url="https://example.org/x")
            left.expect(merged, "causal suffix lost or incomplete upload exposed")
            packet = left.relay(history + chain)
            right.accept(*reversed(packet))
            right.expect(merged, "convergence after concurrent inbox and late dependency")
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"transfer stalled: {exc}") from exc
        finally:
            conn.close()
        ctx.checkpoint("concurrent_causal_chain_during_stalled_upload")

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        phone, laptop = _Peer(ctx, "phone"), _Peer(ctx, "laptop")
        folder, child, late = [uuid4().hex for _ in range(3)]
        root = _add("desk:1", folder, "Art")
        add = _add("desk:2", child, "Green", folder, "desk:1", url="https://example.org/green")
        hide = _edit("desk:3", "trash", folder, "desk:1")
        rename = _edit("phone:1", "rename", child, "desk:2", title="Turquoise")
        phone.accept(rename, root, hide)
        phone.restart(CRASH[0])
        phone.expect({folder: _row("Art", trashed=True)}, "restart revived deleted folder")
        laptop.accept(*phone.relay([rename, root, hide]))
        phone.reject(dict(rename, title="wrong"))
        laptop.accept(add)
        expected = {folder: _row("Art", trashed=True), child: _row("Turquoise", url=add["url"])}
        laptop.expect(expected, "pending edits lost or deleted new child")
        ctx.checkpoint(CRASH[0])

        further = _add("desk:4", late, "Blue", folder, "desk:1", url="https://example.org/blue")

        def offline():
            phone.signal(CRASH[1], "SIGSTOP")
            laptop.accept(further)
            expected[late] = _row("Blue", url=further["url"])
            laptop.expect(expected, "offline work blocked or orphaned")

        with_sigstop_pause(phone.proc, offline)
        phone.signal(CRASH[1], "SIGCONT")
        restore = _edit("phone:2", "restore", folder, "desk:3")
        history = [root, hide, rename, add, further]
        phone.accept(restore)
        phone.accept(*reversed(laptop.relay(history)))
        history.append(restore)
        expected = {folder: _row("Art"), child: _row("Turquoise", folder, url=add["url"]),
                    late: _row("Blue", folder, url=further["url"])}
        phone.expect(expected, "offline merge lost hidden ancestry")

        # Cut the connection after the last request byte, without reading a
        # response. A complete commit or none is legal; a torn packet is not.
        batch = [_add(f"import:{i}", uuid4().hex, f"Photo {i}", folder, "desk:1") for i in range(128)]
        conn = http.client.HTTPConnection("127.0.0.1", phone.port, timeout=min(8, ctx.remaining()))
        try:
            conn.request("POST", "/sync", json.dumps({"edits": batch}), {"Content-Type": "application/json"})
            phone.restart(CRASH[1])
        except (OSError, http.client.HTTPException) as exc:
            raise CandidateProgramError(f"interrupted import: {exc}") from exc
        finally:
            conn.close()
        complete = {**expected, **{e["item"]: _row(e["title"], folder) for e in batch}}
        actual = phone.view()
        _check(actual == expected or actual == complete, "partial packet or lost acknowledged history after kill")
        phone.relay(history + batch if actual == complete else history)
        phone.accept(*reversed(batch))
        phone.expect(complete, "retry after lost response did not settle")
        laptop.accept(*phone.relay(history + batch))
        laptop.expect(complete, "last relay failed to converge after recovery")
        ctx.checkpoint(CRASH[1])


register_program_service(BookmarkForest())
