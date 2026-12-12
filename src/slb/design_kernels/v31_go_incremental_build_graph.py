"""Compare overlapping IDE builds with independent clean builds.

Use actual compiler barriers, not sleeps, to order edits, withdrawals and
out-of-order replies. Observe scans, physical work and final IDE receipts only.
"""

from __future__ import annotations

import hashlib
import random
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels._go_build import _compile_go
from slb.design_kernels.process_bridge import ProcessKernelError, ProcessSession


class Violation(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def check(ok: bool, code: str, detail: str) -> None:
    if not ok:
        raise Violation(code, detail)


def _files(modules: dict[str, str], **settings: str) -> dict[str, str]:
    return {**{"modules/" + k: v for k, v in modules.items()},
            **{"settings/" + k: v for k, v in settings.items()}}


def _clean(files: dict[str, str], root: str) -> str:
    """Reference value oracle: no sharing or invalidation logic."""
    header, _, imports = files["modules/" + root].partition("\n")
    fields = [root, header.partition("#")[0]]
    for dep in imports.split():
        if dep.startswith("@"):
            dep = files.get("settings/" + dep[1:], dep[1:])
        if dep:
            fields.append(_clean(files, dep))
    encoded = b"".join(str(len(s)).encode() + b":" + s for s in (f.encode() for f in fields))
    return hashlib.sha256(encoded).hexdigest()


class IDE:
    def __init__(self, session: ProcessSession, deadline: float):
        self.session, self.deadline = session, deadline
        self.trace: list[dict] = []
        self.view: dict = {}
        self.expected: dict[str, str | None] = {}
        self.done: set[str] = set()

    def send(self, op: str, **args) -> bool:
        command = {"op": op, **args}
        if op != "view":
            self.trace.append(command)
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Task wall budget exhausted")
        response = self.session.call(command, timeout=left)
        self.view = response["view"]
        self.done.clear()
        for row in self.view["Receipts"]:
            req = row["ID"]
            check(req in self.expected, "unwanted_receipt", f"unknown or withdrawn request {req}")
            check(req not in self.done, "duplicate_receipt", f"duplicate result for {req}")
            self.done.add(req)
            wanted = self.expected[req]
            if wanted is None:
                check(row["Failed"], "false_success", f"{req} reported success for a broken graph")
            else:
                check(not row["Failed"], "rejected", f"{req} failed on a buildable snapshot")
                check(row["Artifact"] == wanted, "wrong_product", f"{req} differs from clean build {wanted}")
        return response["accepted"]

    def start(self, req: str, target: str, files: dict[str, str], *, broken=False) -> None:
        self.expected[req] = None if broken else _clean(files, target)
        self.send("start", id=req, name=target, files=files)

    def wait(self, predicate: Callable[[], bool], why: str) -> None:
        while not predicate():
            if time.monotonic() >= self.deadline:
                raise TimeoutError(why)
            time.sleep(.003)
            self.send("view")

    def finish(self, *requests: str) -> None:
        self.wait(lambda: set(requests) <= self.done, f"missing receipts: {requests}")

    def build(self, req: str, target: str, files: dict[str, str], *, broken=False) -> None:
        self.start(req, target, files, broken=broken)
        self.finish(req)

    def arm(self, unit: str, mode: str = "hold") -> None:
        self.send("arm", name=unit, mode=mode)

    def calls(self, unit: str) -> list[dict]:
        return [c for c in self.view["Calls"] if c["Unit"] == unit]

    def held(self, unit: str) -> int:
        self.wait(lambda: any(c["State"] == "held" for c in self.calls(unit)), f"{unit} never started")
        return next(i for i, c in enumerate(self.view["Calls"]) if c["Unit"] == unit and c["State"] == "held")

    def state(self, index: int, expected: str) -> None:
        self.wait(lambda: self.view["Calls"][index]["State"] == expected, f"compile {index} never {expected}")

    def release(self, index: int) -> None:
        check(self.view["Calls"][index]["State"] in {"held", "stopping"}, "lost_work",
              f"compile {index} stopped while still needed")
        self.send("release", index=index)

    def cancel(self, req: str) -> None:
        self.expected.pop(req)
        check(self.send("cancel", id=req), "lost_cancel", f"could not withdraw live request {req}")
        check(not self.send("cancel", id=req), "repeat_cancel", f"withdrew {req} twice")

    def settle(self) -> None:
        self.finish(*self.expected)
        self.wait(lambda: all(c["State"] in {"failed", "done", "cancelled"} for c in self.view["Calls"]),
                  "compiler work still in flight")
        self.send("view")
        successes = Counter((c["Unit"], c["Recipe"], tuple(c["Inputs"])) for c in self.view["Calls"]
                            if c["State"] == "done")
        for (unit, *_), count in successes.items():
            check(count == 1, "duplicate_compile", f"{unit} compiled the same action {count} times")


def _redirect(d: IDE) -> None:
    graph = {"app": "link\nview view", "view": "ui\n@theme", "theme": "dark", "other": "light"}
    d.build("default", "app", _files(graph))
    d.build("disabled", "app", _files(graph, theme=""))
    d.build("redirect", "app", _files(graph, theme="other"))
    d.build("new-leaf", "app", _files({**graph, "other": "UPDATED"}, theme="other"))
    d.build("deleted-mapping", "app", _files(graph))
    check(not d.send("cancel", id="default"), "cancel_completed", "a published build cannot be withdrawn")


def _overlap(d: IDE) -> None:
    graph = {"app": "link\nx y x", "x": "alpha", "y": "beta"}
    d.arm("app")
    d.start("old", "app", _files(graph))
    old = d.held("app")
    edited = _files({**graph, "app": "link\ny x x"})
    d.build("new", "app", edited)
    d.release(old)
    d.finish("old")
    d.build("current", "app", edited)


def _prune(d: IDE) -> None:
    graph = {"root": "zip\na b", "a": "left\n@lib", "b": "right\nlib", "lib": "code"}
    d.build("cold", "root", _files(graph))
    scans = d.view["Scans"]
    d.build("noise", "root", _files({**graph, "unreachable": "edit"}))
    check(d.view["Scans"] == scans, "rescanned", "an unrelated edit caused rescanning")
    d.build("comment", "root", _files({**graph, "lib": "code#text"}))
    check(len(d.calls("lib")) == 2, "ignored_edit", "changed compiler recipe was not evaluated")
    for name in ("root", "a", "b"):
        check(len(d.calls(name)) == 1, "no_pruning", f"unchanged {name} was recompiled")
        check(d.view["Scans"][name] == scans[name], "rescanned", f"rescanned unchanged {name}")
    d.build("code", "root", _files({**graph, "lib": "new code"}))


def _progress(d: IDE) -> None:
    files = _files({"page": "render\nhero footer", "hero": "photo", "footer": "legal", "other": "clock"})
    d.arm("hero")
    d.arm("footer")
    d.start("page", "page", files)
    first, second = d.held("hero"), d.held("footer")
    d.build("other", "other", files)
    d.release(second)
    d.state(second, "done")
    d.release(first)
    d.finish("page")


def _share(d: IDE) -> None:
    files = _files({"a": "one\nlib", "b": "two\nlib", "lib": "shared"})
    d.arm("lib")
    d.start("first", "a", files)
    shared = d.held("lib")
    d.start("second", "b", files)
    d.cancel("first")
    d.release(shared)
    d.finish("second")
    check(len(d.calls("lib")) == 1, "not_shared", "a live consumer lost the shared compile")


def _repair(d: IDE) -> None:
    graph = {"app": "link\na", "a": "wrap\n@b", "b": "link\napp"}
    d.build("cycle", "app", _files(graph), broken=True)
    d.build("missing", "app", _files(graph, b="absent"), broken=True)
    d.build("fixed", "app", _files({**graph, "absent": "ready"}, b="absent"))


def _tool_failure(d: IDE) -> None:
    files = _files({"a": "app\ncore", "b": "docs\ncore", "core": "v1"})
    d.arm("core", "fail")
    d.start("app", "a", files, broken=True)
    shared = d.held("core")
    d.start("docs", "b", files, broken=True)
    d.release(shared)
    d.finish("app", "docs")
    check(len(d.calls("core")) == 1, "implicit_retry", "one failure must reach both consumers")
    d.build("retry", "a", files)
    d.build("reuse", "b", files)


def _orphan(d: IDE) -> None:
    files = _files({"root": "link\na", "a": "gen\nleaf", "leaf": "v1"})
    d.arm("leaf", "late")
    d.start("withdrawn", "root", files)
    old = d.held("leaf")
    d.cancel("withdrawn")
    d.state(old, "stopping")
    d.arm("leaf")
    d.start("replacement", "root", files)
    new = d.held("leaf")
    d.release(old)
    d.state(old, "cancelled")
    d.release(new)
    d.finish("replacement")
    d.build("warm", "root", files)


def _mixed(d: IDE, seed: int) -> None:
    rng = random.Random(seed)
    names = [f"m_{n:x}" for n in rng.sample(range(1 << 24), rng.randint(7, 13))]
    root, peer, base, alt, *layers = names
    graph = {base: f"old:{seed}", alt: f"v2:{seed}"}
    deps = ["@" + base]
    for unit in layers:
        imports = rng.choices(deps, k=rng.randint(1, 3))
        graph[unit] = f"gen-{unit}\n" + " ".join(imports)
        deps.append(unit)
    graph[root] = "app\n" + " ".join(rng.sample(layers, 2))
    graph[peer] = "preview\n" + rng.choice(layers)
    d.arm(base)
    d.start("editor", root, _files(graph))
    held = d.held(base)
    d.start("preview", peer, _files(graph))
    edited = _files(graph, **{base: alt})
    d.start("switched", root, edited)
    keep = ["editor", "preview"]
    if rng.choice([False, True]):
        d.cancel(keep.pop(rng.randrange(2)))
    if rng.choice([False, True]):
        d.finish("switched")
    d.release(held)
    d.finish("switched", *keep)
    check(len(d.calls(base)) == 1, "not_shared", "shared leaf restarted")
    # A change to a detached branch must not reach this preview.
    untouched = {**edited, "modules/" + base: f"unused {seed}"}
    d.build("latest", root, untouched)
    d.build("restored", peer, _files(graph))


Case = tuple[str, Callable[[IDE], None], int | None]


def _gate(binary: Path, stage: Path, deadline: float, cases: Iterable[Case]) -> dict:
    count = 0
    for scenario, run, seed in cases:
        if time.monotonic() >= deadline:
            raise TimeoutError("Build session budget exhausted")
        count += 1
        with ProcessSession([str(binary)], cwd=stage) as session:
            d = IDE(session, deadline)
            try:
                run(d)
                d.settle()
            except (Violation, InvalidCandidate, ProcessKernelError) as exc:
                return {"passed": False, "checks_run": count, "failure": str(exc), "counterexample": {
                    "scenario": scenario, "seed": seed, "trace": d.trace, "last_view": d.view,
                    "code": exc.code if isinstance(exc, Violation) else "bridge_failure",
                }}
    return {"passed": True, "checks_run": count, "failure": None, "counterexample": None}


@register_design_kernel("v31_go_incremental_build_graph")
class IncrementalBuildGraph:
    name = "v31_go_incremental_build_graph"

    def evaluate_module(self, candidate_module: object, *, seed: int = 20261124) -> dict:
        raise InvalidCandidate("incremental builds require a Go workspace")

    def evaluate_workspace(self, stage: Path, *, seed: int) -> dict:
        deadline = time.monotonic() + 85  # leave teardown time in the 90s task budget
        samples = random.Random(seed).sample(range(1 << 32), 24)
        with tempfile.TemporaryDirectory(prefix="b31-build-") as tmp:
            binary = Path(tmp) / "ide"
            _compile_go(stage, binary, InvalidCandidate)
            return {
                "gate1_safety": _gate(binary, stage, deadline, [
                    ("dynamic-redirect", _redirect, None), ("stale-revision", _overlap, None),
                ]),
                "gate2_usability": _gate(binary, stage, deadline, [
                    ("prune", _prune, None), ("parallel-frontier", _progress, None), ("share", _share, None),
                ]),
                "gate3_self_healing": _gate(binary, stage, deadline, [
                    ("cycle-and-repair", _repair, None), ("shared-tool-failure", _tool_failure, None),
                    ("abandoned-reply", _orphan, None),
                ]),
                "gate4_fuzz_interleaving": _gate(binary, stage, deadline, (
                    ("overlapping-editors", lambda d, s=s: _mixed(d, s), s) for s in samples
                )),
            }
