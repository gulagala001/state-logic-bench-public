"""Black-box verification for local form drafts shared by editing tabs.

Real-world anchor: WordPress Gutenberg #77876 reports a stale editor window
submitting its outdated snapshot and overwriting a newer save from the same
account. This exercise models the local broker, not the editor's merge policy.
"""

from __future__ import annotations

import base64
import json
import os
import random
import signal
import stat
import time
from pathlib import Path

from slb.v2.track_c_program import CandidateProgramError, ProgramServiceContext

from . import register_program_service
from ._common import _command_wave


def _receipt(version: int, status: str = "draft") -> dict:
    return {"version": version, "status": status}


def _view(version: int, body: str, status: str = "draft") -> dict:
    return {**_receipt(version, status), "body": body}


def _history(version: int, status: str = "draft") -> list[dict]:
    return [_receipt(i, status if i == version else "draft") for i in range(1, version + 1)]


def _json(text: str, label: str):
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise CandidateProgramError(f"{label}: expected a single JSON response: {text[:200]!r}") from exc


def _matches(value, expected: dict) -> bool:
    # In particular, booleans do not count as version numbers.
    return isinstance(value, dict) and all(type(value.get(k)) is type(v) and value[k] == v for k, v in expected.items())


def _expect(value, expected: dict, label: str) -> None:
    assert _matches(value, expected), (
        f"{label}: wrong version, status or contents (expected {expected['status']} at version {expected['version']})"
    )


def _one_of(value, expected: list[dict], label: str) -> None:
    assert any(_matches(value, view) for view in expected), f"{label}: not a complete linearizable snapshot"


def _ok(result):
    cmd = result.args[4]
    if result.returncode != 0:
        raise CandidateProgramError(f"{cmd} failed (exit {result.returncode}): {result.stderr[-600:]}")
    return _json(result.stdout, cmd)


def _conflict(result, code: str, label: str, version: int | None = None, *, terminal: bool = False) -> None:
    expectation = f"{label}: expected {code}"
    assert result.returncode > 0, f"{expectation} with a nonzero exit"
    error = _json(result.stderr, expectation)
    assert isinstance(error, dict), f"{expectation} as an error object"
    if terminal and error.get("error") == "submitted":
        return
    assert error.get("error") == code, f"{expectation}, got {str(error.get('error'))[:120]}"
    if version is not None:
        assert type(error.get("version")) is int and error["version"] == version, (
            f"{expectation} with latest version {version}"
        )


def _open(doc: str, tab: str) -> tuple:
    return "open", "--doc", doc, "--tab", tab


def _read(doc: str) -> tuple:
    return "read", "--doc", doc


def _save(doc: str, tab: str, base: int, sid: str, body: str | Path) -> tuple:
    return ("autosave", "--doc", doc, "--tab", tab, "--base-version", base, "--save-id", sid,
            "--file" if isinstance(body, Path) else "--body", body)


def _submit(doc: str, tab: str, base: int, sid: str) -> tuple:
    return "submit", "--doc", doc, "--tab", tab, "--base-version", base, "--submit-id", sid


class _Store:
    def __init__(self, ctx: ProgramServiceContext, name: str):
        self.ctx = ctx
        self.root = ctx.workdir / name
        self.call("init")

    def argv(self, *args) -> list[str]:
        return ["node", "cli.ts", "--store", str(self.root), *map(str, args)]

    def raw(self, *args):
        return self.ctx.run_raw(self.argv(*args), cwd=self.ctx.candidate_dir)

    def call(self, *args):
        return _ok(self.raw(*args))

    def open(self, doc: str, tab: str, view: dict) -> str:
        result = self.call(*_open(doc, tab))
        _expect(result, view, "open")
        token = result.get("token")
        assert isinstance(token, str) and token.strip(), "open did not return a session token"
        return token

    def expect(self, doc: str, view: dict) -> None:
        _expect(self.call(*_read(doc)), view, "read")
        self.expect_history(doc, view)

    def expect_history(self, doc: str, view: dict) -> None:
        actual = self.call("history", "--doc", doc)
        wanted = _history(view["version"], view["status"])
        assert isinstance(actual, list) and len(actual) == len(wanted), (
            f"history for {doc!r} must have exactly {len(wanted)} accepted changes"
        )
        for a, w in zip(actual, wanted, strict=True):
            _expect(a, w, "history")


def _write_payload(path: Path, rng: random.Random, size: int) -> str:
    # Incompressible printable content with exact whitespace and Unicode.
    text = "Form attachments · résumé\r\n" + base64.b64encode(rng.randbytes(size)).decode("ascii") + "  \n"
    path.write_bytes(text.encode("utf-8"))
    return text


def _stamps(root: Path):
    """Observe ordinary files, without knowing the candidate's layout."""
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    yield from _stamps(Path(entry.path))
                elif stat.S_ISREG(st.st_mode):
                    yield entry.path, (st.st_ino, st.st_size, st.st_mtime_ns)
    except (FileNotFoundError, NotADirectoryError):
        return  # Paths can be moved or removed during publication.


def _write_event(root: Path, before: dict, *, metadata: bool) -> str | None:
    # Payload writes can be spotted even when writing new (unpublished) files.
    # A submit may instead replace small metadata without rewriting a body.
    changed_existing = False
    growth = 0
    for path, stamp in _stamps(root):
        old = before.get(path)
        if old == stamp:
            continue
        _, size, _ = stamp
        growth += max(0, size - (old[1] if old else 0))
        if old and old[0] == stamp[0] and size < old[1]:
            return "existing file truncated"
        changed_existing |= old is not None and size > 0
    if growth >= 64 * 1024:
        return "payload writes observed"
    if metadata and changed_existing:
        return "existing data file changed"
    return None


class _FormDraftAutosaveBroker:
    name = "form_draft_autosave_broker"
    max_in_flight = 6
    crash_scenarios = ("first_autosave", "overwrite_autosave", "submit_first_revision", "submit_after_edits")

    def functional(self, ctx: ProgramServiceContext) -> None:
        store = _Store(ctx, "form store")
        doc, other = "Travel/Été application", "Travel/Été application follow-up"
        left, right = "first tab", "restored tab"
        start = _view(0, "")
        token = store.open(doc, left, start)
        assert store.open(doc, right, start) != token, "two tabs share a session token"
        store.expect(doc, start)
        first = "I can travel in July.\r\n  Notes: Café 🍃  \n"
        first_save = _save(doc, left, 0, "draft-1", first)
        _expect(store.call(*first_save), _receipt(1), "first autosave")
        store.call("init")
        store.expect(doc, _view(1, first))
        assert store.open(doc, left, _view(1, first)) == token, "reopening a tab lost its session"
        ctx.checkpoint("sequential_draft")

        _conflict(store.raw(*_save(doc, right, 0, "behind", "obsolete text")),
                  "version_conflict", "stale autosave", 1)
        store.expect(doc, _view(1, first))
        _conflict(store.raw(*_submit(doc, right, 0, "premature")), "version_conflict", "stale submit", 1)
        store.expect(doc, _view(1, first))
        ctx.checkpoint("stale_version_preserves_latest")

        second = "Updated dates: 旅程\n\n  leave the last spaces  "
        path = ctx.workdir / "text from form.txt"
        path.write_bytes(second.encode("utf-8"))
        second_save = _save(doc, right, 1, "draft-2", path)
        _expect(store.call(*second_save), _receipt(2), "file autosave")
        _expect(store.call(*_save(doc, right, 1, "draft-2", second)), _receipt(2), "equivalent inline replay")
        _expect(store.call(*first_save), _receipt(1), "replay after a newer version")
        _conflict(store.raw(*_save(doc, left, 2, "draft-1", first + "x")),
                  "save_id_conflict", "save ID reused with different contents")
        store.expect(doc, _view(2, second))
        ctx.checkpoint("save_receipts")

        final = _submit(doc, right, 2, "send-form")
        _expect(store.call(*final), _receipt(3, "submitted"), "send form")
        _expect(store.call(*final), _receipt(3, "submitted"), "submit replay")
        _conflict(store.raw(*_save(doc, left, 3, "after", "should not write")), "submitted", "late autosave")
        _conflict(store.raw(*_save(doc, left, 1, "delayed", "obsolete draft")),
                  "version_conflict", "queued autosave after submit", 3, terminal=True)
        _expect(store.call(*second_save), _receipt(2), "save replay after submission")
        store.expect(doc, _view(3, second, "submitted"))
        ctx.checkpoint("terminal_submission")

        store.open(other, left, start)
        _expect(store.call(*_save(other, left, 0, "draft-1", "")), _receipt(1), "empty draft in another form")
        _expect(store.call(*_submit(other, left, 1, "send-form")), _receipt(2, "submitted"), "independent submission")
        store.expect(other, _view(2, "", "submitted"))
        store.expect(doc, _view(3, second, "submitted"))
        ctx.checkpoint("document_isolation")

    def _wave(self, store: _Store, *actions):
        assert len(actions) == self.max_in_flight
        return _command_wave(
            store, actions, workers=self.max_in_flight, width=self.max_in_flight, cancel_pending_on_error=True,
        )

    def concurrent(self, ctx: ProgramServiceContext) -> None:
        store = _Store(ctx, "working forms")
        main, second, third = "application", "appeal", "cover letter"
        tabs = [f"tab-{i}" for i in range(4)]
        start = _view(0, "")
        for tab in tabs:
            store.open(main, tab, start)
        rng = random.Random(27611)
        previous = start
        for base in range(3):
            saves, texts = [], []
            for i, tab in enumerate(tabs):
                sid = f"work-{base}-{i}"
                path = ctx.workdir / sid
                texts.append(_write_payload(path, rng, 300 * 1024))
                saves.append(_save(main, tab, base, sid, path))
            *writes, reader1, reader2 = self._wave(store, *saves, _read(main), _read(main))
            winners = [i for i, r in enumerate(writes) if r.returncode == 0]
            assert len(winners) == 1, f"expected one autosave winner at base {base}, got {len(winners)}"
            winner, = winners
            _expect(_ok(writes[winner]), _receipt(base + 1), "winning autosave")
            for i, result in enumerate(writes):
                if i != winner:
                    _conflict(result, "version_conflict", "competing autosave", base + 1)
            current = _view(base + 1, texts[winner])
            for reader in (reader1, reader2):
                _one_of(_ok(reader), [previous, current], "read during competing saves")
            store.expect(main, current)
            previous = current
        ctx.checkpoint("competing_saves")

        store.open(second, tabs[0], start)
        store.open(third, tabs[0], start)
        second_body, third_body = "Reason for appeal\n", "My covering note 🍃\n"
        a = _save(second, tabs[0], 0, "shared", second_body)
        b = _save(third, tabs[0], 0, "shared", third_body)
        a1, b1, a2, b2, ar, br = self._wave(store, a, b, a, b, _read(second), _read(third))
        for outcome in (a1, a2, b1, b2):
            _expect(_ok(outcome), _receipt(1), "parallel replay")
        for doc, body, result in ((second, second_body, ar), (third, third_body, br)):
            current = _view(1, body)
            _one_of(_ok(result), [start, current], "parallel independent read")
            store.expect(doc, current)
        store.expect(main, previous)
        ctx.checkpoint("parallel_replays_and_documents")

        # Each race has exactly one legal next transition. Submit either
        # preserves the old draft, or loses and must be based on the new one.
        for i in range(3):
            doc = f"handoff-{i}"
            for tab in tabs:
                store.open(doc, tab, start)
            baseline = f"reviewed application {i}\n"
            _expect(store.call(*_save(doc, tabs[0], 0, "reviewed", baseline)), _receipt(1), "reviewed draft")
            edits = [f"changed while submitting {i}-{j}\r\n" for j in range(2)]
            actions = [*(_save(doc, tabs[j], 1, f"edit-{j}", text) for j, text in enumerate(edits)),
                       *(_submit(doc, tabs[j], 1, f"send-{j}") for j in (2, 3))]
            *writes, during, neighbor = self._wave(store, *actions, _read(doc), _read(second))
            winners = [j for j, result in enumerate(writes) if result.returncode == 0]
            assert len(winners) == 1, "expected exactly one transition from the reviewed draft"
            winner, = winners
            submitted = winner >= len(edits)
            body = baseline if submitted else edits[winner]
            status = "submitted" if submitted else "draft"
            view = _view(2, body, status)
            _expect(_ok(writes[winner]), _receipt(2, status), "winning transition")
            for j, result in enumerate(writes):
                if j != winner:
                    _conflict(result, "version_conflict", "losing transition", 2, terminal=submitted)
            _one_of(_ok(during), [_view(1, baseline), view], "read during submission race")
            _expect(_ok(neighbor), _view(1, second_body), "read of a neighboring document")
            store.expect(doc, view)
            _expect(store.call(*actions[winner]), _receipt(2, status), "replayed race winner")
            if not submitted:
                _expect(store.call(*_submit(doc, tabs[2], 2, "fresh-review")),
                        _receipt(3, "submitted"), "submit the newer draft")
            version = 2 if submitted else 3
            _conflict(store.raw(*_save(doc, tabs[0], version, "too-late", "must never be published")),
                      "submitted", "late autosave after race")
            store.expect(doc, _view(version, body, "submitted"))
        store.expect(main, previous)
        store.expect(second, _view(1, second_body))
        store.expect(third, _view(1, third_body))
        ctx.checkpoint("submit_save_races")

    @staticmethod
    def _interrupt(store: _Store, scenario: str, *action) -> bool:
        ctx = store.ctx
        baseline = dict(_stamps(store.root))
        proc = ctx.spawn(store.argv(*action), cwd=ctx.candidate_dir)
        # Drain the pipes while observing the disk; a candidate returning
        # extra fields must not stay alive merely because stdout filled up.
        os.set_blocking(proc.stdout.fileno(), False)
        os.set_blocking(proc.stderr.fileno(), False)
        stderr_tail = b""
        try:
            while proc.poll() is None:
                ctx.remaining()
                event = _write_event(store.root, baseline, metadata=action[0] == "submit")
                if event and ctx.sigkill(proc) and proc.returncode == -signal.SIGKILL:
                    ctx.details.setdefault("interruptions", {})[scenario] = {
                        "signal": "SIGKILL", "event": event, "target": store.root.name,
                    }
                    return True
                if proc.poll() is not None:
                    break
                for stream in (proc.stdout, proc.stderr):
                    try:
                        chunk = os.read(stream.fileno(), 64 * 1024)
                    except BlockingIOError:
                        continue
                    if stream is proc.stderr:
                        stderr_tail = (stderr_tail + chunk)[-600:]
                time.sleep(0.00025)
            _, stderr = proc.communicate(timeout=ctx.remaining())
            if proc.returncode != 0:
                raise CandidateProgramError(
                    f"{scenario}: {action[0]} exited before SIGKILL: "
                    f"{(stderr_tail.decode('utf-8', errors='replace') + stderr)[-600:]}"
                )
            return False
        finally:
            # Remove it from the context even if it already exited.
            ctx.sigkill(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()

    def crash_recovery(self, ctx: ProgramServiceContext) -> None:
        source = ctx.workdir / "draft with pasted attachments.txt"
        large = _write_payload(source, random.Random(51732), 16 * 1024 * 1024)
        stable = "Another form's acknowledged text · 留存\r\n"
        prior = "Complete acknowledged draft before the next edit\n  Keep these spaces  "
        doc, neighbor = "restored form", "neighboring form"
        author, parked = "editing tab", "parked tab"
        for scenario in self.crash_scenarios:
            submitting = scenario.startswith("submit_")
            for attempt in range(3):
                name = scenario if attempt == 0 else f"{scenario}-{attempt + 1}"
                store = _Store(ctx, name)
                empty = _view(0, "")
                token = store.open(doc, author, empty)
                store.open(doc, parked, empty)
                store.open(neighbor, author, empty)
                _expect(store.call(*_save(neighbor, author, 0, "stable", stable)), _receipt(1), "unrelated commit")
                confirmed = []
                if scenario in {"overwrite_autosave", "submit_after_edits"}:
                    confirmed.append(_save(doc, author, 0, "acknowledged", prior))
                if submitting:
                    confirmed.append(_save(doc, author, len(confirmed), "ready-for-review", source))
                for i, command in enumerate(confirmed, start=1):
                    _expect(store.call(*command), _receipt(i), "acknowledged autosave")
                base = len(confirmed)
                before = _view(base, large if submitting else prior if confirmed else "")
                after = _view(base + 1, large, "submitted" if submitting else "draft")
                interrupted = (_submit(doc, author, base, "send-after-review") if submitting else
                               _save(doc, author, base, "interrupted-save", source))
                if self._interrupt(store, scenario, *interrupted):
                    break
            else:
                # A missed observation is not evidence of either successful
                # recovery or corruption. The grader reports INFRA_ERROR.
                raise RuntimeError(f"{scenario}: could not interrupt {interrupted[0]} during observed disk activity")

            recovered = store.call(*_read(doc))
            _one_of(recovered, [before, after], f"{scenario}: read after SIGKILL")
            visible = after if _matches(recovered, after) else before
            store.expect_history(doc, visible)
            store.expect(neighbor, _view(1, stable))
            assert store.open(doc, author, visible) == token, "acknowledged session token lost in crash"
            for i, command in enumerate(confirmed, start=1):
                _expect(store.call(*command), _receipt(i), "acknowledged receipt after SIGKILL")
            latest_receipt = _receipt(base + 1, after["status"])
            _expect(store.call(*interrupted), latest_receipt, "retry interrupted request")
            _expect(store.call(*interrupted), latest_receipt, "replay recovered request")
            _conflict(store.raw(*_save(doc, parked, 0, "queued-while-away", "stale queued contents")),
                      "version_conflict", "queued autosave after recovery", base + 1, terminal=submitting)
            store.expect(doc, after)
            store.expect(neighbor, _view(1, stable))
            ctx.checkpoint(scenario)


register_program_service(_FormDraftAutosaveBroker())
