"""Editor-visible review history, HTTP linearization and real working-tree recovery."""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException

from slb.program_services import register_program_service
from slb.program_services._v3_helpers import barrier_wave, http_json, pick_free_port, wait_http_ready
from slb.v2.track_c_program import CandidateProgramError, CandidateStartupError, ProgramServiceContext

APP = "src/editor.py"
TEST = "tests/editor.py"
GUIDE = "docs/用法.md"
SOURCE = {
    APP: "# 🪴\r\nold + old + fresh\r\n",
    TEST: "assert old == old\n",
    GUIDE: "示例: old\n",
    "empty.txt": "",
}


def edit(files, path, old, new, *, group="code", last=False):
    text = files[path]
    offset = text.rindex(old) if last else text.index(old)
    return dict(path=path, start=offset, end=offset + len(old), text=new, group=group)


def project(files, edits):
    """Compose a preview in source order, without adjusting any input offsets."""
    result = {}
    for path in {e["path"] for e in edits}:
        cursor = 0
        body = ""
        for e in sorted((e for e in edits if e["path"] == path), key=lambda e: e["start"]):
            body += files[path][cursor:e["start"]] + e["text"]
            cursor = e["end"]
        result[path] = body + files[path][cursor:]
    return result


def decision(status):
    if 200 <= status < 300:
        return True
    if 400 <= status < 500:
        return False
    raise CandidateProgramError(f"editor returned unexpected HTTP {status}")


class Editor:
    def __init__(self, ctx: ProgramServiceContext, source, name="editor"):
        self.ctx = ctx
        self.root = ctx.workdir / name
        self.state = ctx.workdir / (name + "-state")
        self.state.mkdir()
        for path, text in source.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode())
        self.start()

    def start(self):
        port = pick_free_port()
        self.url = f"http://127.0.0.1:{port}"
        self.proc = self.ctx.spawn([
            sys.executable, "main.py", "--port", str(port), "--workspace", str(self.root),
            "--state", str(self.state),
        ], cwd=self.ctx.candidate_dir)
        try:
            wait_http_ready(self.ctx, self.url, self.proc)
        except HTTPException as exc:
            raise CandidateStartupError(f"invalid health response: {exc}") from exc

    def request(self, path, **body):
        try:
            return http_json(self.url, "POST" if body else "GET", "/" + path,
                             body=body or None, timeout=self.ctx.remaining())
        except (OSError, HTTPException) as exc:
            raise CandidateProgramError(f"{path}: {exc}") from exc

    def preview(self, name, files, edits):
        status, data = self.request("preview", id=name, edits=edits)
        assert decision(status), f"legal preview {name} refused ({status})"
        assert isinstance(data, dict) and data.get("files") == project(files, edits), (
            f"incorrect preview text or file set for {name}"
        )

    def action(self, name, groups=None, *, accept=True):
        path = "undo" if groups is None else "apply"
        args = {} if groups is None else {"groups": groups}
        status, _ = self.request(path, id=name, **args)
        assert decision(status) == accept, f"{path} {name}: expected success={accept}, got {status}"

    def snapshot(self):
        status, data = self.request("snapshot")
        assert decision(status) and isinstance(data, dict), "workspace snapshot unavailable"
        return data.get("files"), data.get("reviews")

    def disk(self):
        try:
            return {str(p.relative_to(self.root)): p.read_bytes().decode()
                    for p in self.root.rglob("*") if p.is_file()}
        except (UnicodeError, OSError) as exc:
            raise CandidateProgramError(f"unreadable workspace: {exc}") from exc

    def expect(self, files, reviews, label):
        assert self.disk() == files, f"{label}: working tree differs from expected text or file set"
        actual, states = self.snapshot()
        assert actual == files, f"{label}: editor view differs from workspace"
        assert states == reviews, f"{label}: expected review history {reviews}, got {states!r}"

    def kill(self, scenario, boundary):
        if not self.ctx.sigkill(self.proc):
            raise CandidateProgramError(f"{scenario}: editor exited before SIGKILL")
        record = self.ctx.details.setdefault("interruptions", {}).setdefault(scenario, [])
        record.append({"signal": "SIGKILL", "boundary": boundary})


def rename(files):
    return [edit(files, APP, "old", "fresh"), edit(files, TEST, "old", "fresh", last=True),
            edit(files, APP, "old", "fresh", last=True), edit(files, GUIDE, "old", "fresh", group="doc")]


class WorkspaceReview:
    name = "v31_py_workspace_change_review"
    profile_revisions = {"functional": 2}
    max_in_flight = 8
    crash_scenarios = ("selective_history", "interrupted_apply", "interrupted_undo")

    def functional(self, ctx):
        editor = Editor(ctx, SOURCE)
        plan = rename(SOURCE)
        editor.preview("rename", SOURCE, plan)
        status, _ = editor.request("preview", id="overlap", edits=[
            plan[0], edit(SOURCE, APP, "old +", "sum", group="other"),
        ])
        assert not decision(status), "accepted two ranges sharing text"
        editor.action("rename", [], accept=False)
        editor.action("rename", ["code", "missing"], accept=False)
        editor.expect(SOURCE, {"rename": "pending"}, "preview or invalid selection leaked changes")
        ctx.checkpoint("original_unicode_ranges")

        # One acknowledgement covers both groups, even in a shared file.
        selected = [edit(SOURCE, APP, "old", "load_data"),
                    edit(SOURCE, APP, "old", "save", last=True, group="api"),
                    edit(SOURCE, TEST, "old", "save", group="api")]
        skipped = edit(SOURCE, APP, "fresh", "new", group="style")
        editor.preview("bundle", SOURCE, [skipped, *selected])
        editor.action("bundle", ["code", "api"])
        applied = SOURCE | project(SOURCE, selected)
        states = {"rename": "pending", "bundle": "applied"}
        editor.expect(applied, states, "incomplete multi-group apply")
        editor.action("bundle", ["api", "code"])
        editor.expect(applied, states, "multi-group retry changed the review")
        editor.action("bundle")
        states["bundle"] = "undone"
        editor.expect(SOURCE, states, "incomplete multi-group undo")
        ctx.checkpoint("multi_group_review")

        docs = [edit(SOURCE, GUIDE, "old", "v2")]
        editor.preview("docs", SOURCE, docs)
        editor.action("docs", ["code"])
        current = SOURCE | project(SOURCE, docs)
        # The stale group wasn't selected. A workspace-wide version veto is too broad.
        editor.action("rename", ["code"])
        editor.action("rename", ["code"])
        editor.action("rename", ["doc"], accept=False)
        changed = current | project(current, plan[:-1])
        states.update(docs="applied", rename="applied")
        editor.expect(changed, states, "accept selected group across files")
        ctx.checkpoint("independent_selection")

        # Edits on either side move duplicate spellings in opposite directions.
        surround = [edit(changed, APP, "🪴", "note: 🪴"), edit(changed, APP, "fresh", "f", last=True)]
        editor.preview("trim", changed, surround)
        editor.action("trim", ["code"])
        states["trim"] = "applied"
        editor.action("rename")
        states["rename"] = "undone"
        restored = current | {APP: "# note: 🪴\r\nold + old + f\r\n"}
        editor.expect(restored, states, "out-of-order undo changed independent text")
        editor.action("rename", ["code"], accept=False)
        editor.action("trim")
        states["trim"] = "undone"
        editor.expect(current, states, "later review lost its inverse after earlier undo")
        ctx.checkpoint("shifted_selective_undo")

        # Touch part of a replacement, then restore its spelling with a different
        # live edit. Text equality cannot tell whether undo is now safe.
        editor.preview("next", current, plan[:-1])
        editor.action("next", ["code"])
        edits = [edit(changed, APP, "esh + f", "ee + af")]
        editor.preview("inside", changed, edits)
        editor.action("inside", ["code"])
        nested = changed | project(changed, edits)
        editor.preview("mask", nested, [edit(nested, APP, "ee + af", "esh + f")])
        editor.action("mask", ["code"])
        states.update(next="applied", inside="applied", mask="applied")
        editor.action("next", accept=False)
        editor.expect(changed, states, "dependent edit hidden by matching text")
        editor.action("mask")
        editor.action("next", accept=False)
        editor.action("inside")
        editor.action("next")
        states.update(next="undone", inside="undone", mask="undone")
        editor.expect(current, states, "undo chain failed to release its dependencies")
        ctx.checkpoint("overlap_and_unblock")

        editor.preview("pending", current, plan[:-1])
        editor.preview("single", current, [edit(current, TEST, "assert", "ensure")])
        editor.action("single", ["code"])
        editor.action("pending", ["code"], accept=False)
        states.update(pending="pending", single="applied")
        editor.expect(current | {TEST: "ensure old == old\n"}, states, "stale peer file leaked a partial apply")
        ctx.checkpoint("review_snapshot_conflict")

    def concurrent(self, ctx):
        paths = [f"packages/p{i}/version" for i in range(self.max_in_flight)]
        base = SOURCE | {p: "v1" for p in paths}
        editor = Editor(ctx, base)
        plans = {}
        for i, path in enumerate(paths):
            edits = [edit(base, path, "v1", f"v{i+2}")]
            if i < 4:
                edits.append(edit(base, APP, "old", f"update{i}"))
            plans[f"pick{i}"] = edits
            editor.preview(f"pick{i}", base, edits)
        results = barrier_wave(ctx, [
            lambda name=name: decision(editor.request("apply", id=name, groups=["code"])[0])
            for name in plans
        ])
        assert sum(results[:4]) == 1, "competing edits did not have exactly one winner"
        assert all(results[4:]), "independent reviews dropped under contention"
        changed, states = base.copy(), {}
        for (name, edits), won in zip(plans.items(), results, strict=True):
            states[name] = "applied" if won else "pending"
            if won:
                changed.update(project(base, edits))
        editor.expect(changed, states, "concurrent commits lost changes or leaked a losing group")
        ctx.checkpoint("atomic_conflicting_reviews")

        selections = [edit(changed, TEST, "old", "new"), edit(changed, GUIDE, "old", "new", group="doc")]
        editor.preview("choice", changed, selections)
        groups = ["code", "doc"] * 4
        replies = barrier_wave(ctx, [
            lambda group=group: decision(editor.request("apply", id="choice", groups=[group])[0])
            for group in groups
        ])
        assert replies in ([True, False] * 4, [False, True] * 4), "one review received inconsistent decisions"
        choice = selections[0 if replies[0] else 1]
        changed.update(project(changed, [choice]))
        states["choice"] = "applied"
        editor.expect(changed, states, "both selections took effect")
        ctx.checkpoint("one_group_decision")

        # Every reader crossing a multi-file apply must see text and history
        # linearize on the same side of the decision.
        bulk = [edit(changed, p, changed[p], "release") for p in paths]
        editor.preview("all", changed, bulk)
        before = (changed, states | {"all": "pending"})
        after = (changed | project(changed, bulk), states | {"all": "applied"})
        for run, expected, action in (
            ("accept", after, lambda: editor.action("all", ["code"])),
            ("undo", (changed, states | {"all": "undone"}), lambda: editor.action("all")),
        ):
            _, *snapshots = barrier_wave(ctx, [action] + [editor.snapshot] * (self.max_in_flight - 1))
            assert all(view in (before, expected) for view in snapshots), f"reader saw torn {run}"
            editor.expect(*expected, run)
            before = expected
        ctx.checkpoint("reader_atomicity")

        # Two independent undo requests that both change coordinates in one file.
        start = [edit(changed, APP, "🪴", "prefix")]
        editor.preview("prefix", changed, start)
        editor.action("prefix", ["code"])
        with_start = changed | project(changed, start)
        editor.preview("end", with_start, [edit(with_start, APP, "fresh", "z")])
        editor.action("end", ["code"])
        barrier_wave(ctx, [lambda: editor.action("prefix"), lambda: editor.action("end")])
        editor.expect(changed, before[1] | {"prefix": "undone", "end": "undone"}, "concurrent undos")
        ctx.checkpoint("independent_undo_race")

    def crash_recovery(self, ctx):
        history, apply, undo = self.crash_scenarios
        editor = Editor(ctx, SOURCE)
        plan = rename(SOURCE)[:-1]
        editor.preview("rename", SOURCE, plan)
        editor.action("rename", ["code"])
        first = SOURCE | project(SOURCE, plan)
        newer = [edit(first, APP, "🪴", "an independent note")]
        editor.preview("note", first, newer)
        editor.action("note", ["code"])
        current = first | project(first, newer)
        editor.preview("later", current, [edit(current, GUIDE, "old", "edited")])
        editor.kill(history, "applied two reviews and acknowledged another preview")
        editor.start()
        states = {"rename": "applied", "note": "applied", "later": "pending"}
        editor.expect(current, states, "restart lost acknowledged edits or preview")
        editor.action("rename")
        editor.action("later", ["code"])
        editor.kill(history, "older review undone, pending selection accepted")
        editor.start()
        restored = SOURCE | {APP: SOURCE[APP].replace("🪴", "an independent note"), GUIDE: "示例: edited\n"}
        states.update(rename="undone", later="applied")
        editor.expect(restored, states, "undo or earlier preview lost on second restart")
        editor.action("rename", ["code"], accept=False)
        editor.action("note")
        editor.action("later")
        editor.expect(SOURCE, dict.fromkeys(states, "undone"), "undo history no longer usable")
        ctx.checkpoint(history)

        initial = {f"modules/unit{i}/lib.py": f"def old(): return {i}\n" for i in range(96)}
        files = {p: body.replace("old", "new_name") for p, body in initial.items()}
        bulk = Editor(ctx, initial, "bulk")
        bulk.preview("batch", initial, [edit(initial, p, "old", "new_name") for p in initial])
        for scenario, path, before, after, payload in (
            (apply, "apply", (initial, "pending"), (files, "applied"), {"groups": ["code"]}),
            (undo, "undo", (files, "applied"), (initial, "undone"), {}),
        ):
            interrupted = _interrupt_publication(bulk, scenario, path, before[0], payload)
            bulk.start()
            disk = bulk.disk()
            actual, states = bulk.snapshot()
            assert actual == disk, f"{path}: recovered tree and editor diverged"
            if interrupted and states == {"batch": before[1]}:
                assert disk == before[0], f"{path}: rollback left some files changed"
                bulk.action("batch", payload.get("groups"))
            bulk.expect(after[0], {"batch": after[1]}, f"{path} lost or torn after interruption")
            ctx.checkpoint(scenario)


def _interrupt_publication(editor, scenario, path, before, payload):
    """Kill on a public file change. An atomic swap or fast writer need not expose a prefix."""
    probes = [(editor.root / p, text.encode()) for p, text in before.items()]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(editor.request, path, id="batch", **payload)
        observed = False
        while not future.done():
            editor.ctx.remaining()
            try:
                observed = any(p.read_bytes() != original for p, original in probes)
            except FileNotFoundError:
                observed = True
            if observed:
                break
        editor.kill(scenario, "workspace publication observed" if observed else "request completed")
        try:
            status, _ = future.result()
        except CandidateProgramError as exc:
            if observed and isinstance(exc.__cause__, (ConnectionError, HTTPException)):
                return True
            raise
        assert decision(status), f"valid batch {path} refused"
        return False


register_program_service(WorkspaceReview())
