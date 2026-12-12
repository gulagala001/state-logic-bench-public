"""Black-box build-workspace cases; no physical compiler or machine time required."""

from __future__ import annotations

import hashlib
import inspect
import json
import random
from collections.abc import Mapping
from types import SimpleNamespace

from . import InvalidCandidate, register_design_kernel


def _artifact_digest(target, sources, generated):
    data = json.dumps((target, sorted(sources.items()), sorted(generated.items())))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class World:
    """A scanner and compiler backed by current inputs and an artifact cache."""

    def __init__(self):
        self.rules = {
            "bundle": (("release.manifest", "build.flags"), ("parser", "ui")),
            "parser": (("parser.src",), ("old",)),
            "old": (("old.schema",), ("grammar",)),
            "new": (("new.schema",), ("grammar",)),
            "grammar": (("grammar.rules",), ()),
            "ui": (("ui.src",), ()),
            "audit": (("audit.src",), ()),
        }
        self.sources = {
            path: f"initial bytes: {path}" for sources, _ in self.rules.values() for path in sources
        }
        self.artifacts = {}
        self.compile_calls = []

    def scan(self, target):
        from contract import BuildInputs

        rule = self.rules.get(target)
        return BuildInputs(*rule) if rule is not None else None

    def source_digest(self, path):
        content = self.sources.get(path)
        return None if content is None else hashlib.sha256(content.encode()).hexdigest()

    def artifact_digest(self, target):
        return self.artifacts.get(target)

    def compile(self, target):
        self.compile_calls.append(target)
        rule = self.rules.get(target)
        if rule is None:
            return None
        paths, dependencies = rule
        sources = {path: self.source_digest(path) for path in paths}
        generated = {name: self.artifact_digest(name) for name in dependencies}
        if None in sources.values() or None in generated.values():
            return None
        digest = _artifact_digest(target, sources, generated)
        self.artifacts[target] = digest
        return digest

    def ports(self):
        return SimpleNamespace(
            scan=self.scan,
            source_digest=self.source_digest,
            artifact_digest=self.artifact_digest,
            compile=self.compile,
        )

    def selected_parser_input(self, dependency):
        self.rules["parser"] = ("parser.src",), (dependency,)


def _clean_outputs(world, targets):
    """Recompute expected outputs from current rules alone (never from cache)."""
    result = {}
    active = set()

    def clean(target):
        if target in active or target not in world.rules:
            return None
        if target not in result:
            active.add(target)
            paths, names = world.rules[target]
            sources = {path: world.source_digest(path) for path in paths}
            generated = {name: clean(name) for name in names}
            if None in sources.values() or None in generated.values():
                result[target] = None
            else:
                result[target] = _artifact_digest(target, sources, generated)
            active.remove(target)
        return result[target]

    return {name: clean(name) for name in targets}


class Violation(ValueError):
    pass


class Case:
    def __init__(self, controller_type):
        self.world = World()
        self.trace = []
        try:
            self.controller = controller_type(self.world.ports())
        except Exception as exc:
            self.trace.append({"step": "initialize build controller"})
            self.controller = None
            self.init_error = type(exc).__name__

    def check(self, label, targets, *, work=None):
        if self.controller is None:
            raise Violation(f"initialize build controller: raised {self.init_error}")
        before = len(self.world.compile_calls)
        expected = _clean_outputs(self.world, targets)
        entry = {"step": label, "targets": list(targets)}
        self.trace.append(entry)
        try:
            actual = self.controller.build(tuple(targets))
        except Exception as exc:
            raise Violation(f"{label}: build raised {type(exc).__name__}") from exc
        calls = self.world.compile_calls[before:]
        entry["compiled"] = [str(item)[:100] for item in calls[:100]]
        if not isinstance(actual, Mapping) or actual != expected:
            raise Violation(f"{label}: result does not match a clean build of current inputs")
        if any(
            digest is not None and self.world.artifact_digest(name) != digest
            for name, digest in expected.items()
        ):
            raise Violation(f"{label}: claimed fresh output is missing or mismatched on disk")
        if work is not None and set(calls) != set(work):
            raise Violation(f"{label}: expected physical compile targets {sorted(work)}")
        if len(calls) != len(set(calls)):
            raise Violation(f"{label}: repeated physical compile of a target with stable inputs")


def _cold(case):
    case.check(
        "cold build follows discovered producers",
        ("bundle", "audit"),
        work={"bundle", "parser", "old", "grammar", "ui", "audit"},
    )
    case.check("reversed no-op request", ("audit", "bundle"), work=set())
    paths, generated = case.world.rules["bundle"]
    case.world.rules["bundle"] = tuple(reversed(paths)), tuple(reversed(generated))
    case.check("reordered scan inputs are not an input edit", ("bundle", "audit"), work=set())
    case.world.sources["build.flags"] = "update one of two direct source inputs"
    case.check("edit to the other direct source invalidates only its target",
               ("audit", "bundle"), work={"bundle"})
    case.world.sources["grammar.rules"] = "update one transitive input"
    case.check("transitive edit with two requested outputs", ("audit", "bundle", "parser"),
               work={"grammar", "old", "parser", "bundle"})


def _cold_reversed(case):
    # A fresh workspace, not a previously built workspace in reverse order.
    case.check("cold reversed request also follows discovered producers", ("parser", "audit", "bundle"),
               work={"bundle", "parser", "old", "grammar", "ui", "audit"})


def _replace(case):
    case.check("original dynamic input", ("bundle",))
    case.world.selected_parser_input("new")
    case.check("discover another producer without source file edits", ("bundle",),
               work={"new", "parser", "bundle"})
    case.world.sources["old.schema"] = "formerly required file changed"
    case.check("edit to dropped dependency must not trigger any compile", ("bundle",), work=set())
    case.check("old producer remains independently invokable", ("old", "bundle"), work={"old"})
    case.world.sources["ui.src"] = "view layer change"
    case.check("active independent branch still invalidates its consumer", ("bundle", "audit"),
               work={"ui", "bundle", "audit"})


def _repair(case):
    case.check("start with reusable outputs", ("audit", "bundle"))
    case.world.artifacts.pop("old")
    case.check("restore missing physical producer", ("bundle", "audit"))
    if case.world.artifact_digest("old") != _clean_outputs(case.world, ("old",))["old"]:
        raise Violation("restore missing physical producer: consumed artifact was not restored")
    case.world.selected_parser_input("bundle")
    case.world.sources["audit.src"] = "audit changed while parser is unbuildable"
    case.check("cycle cannot be served stale and must not block other branch", ("bundle", "audit"),
               work={"audit"})
    case.world.selected_parser_input("new")
    case.world.sources.pop("new.schema")
    case.check("missing selected source cannot be served stale", ("audit", "bundle", "unknown"))
    case.world.sources["new.schema"] = "source restored with new bytes"
    case.check("repair existing workspace without cleaning unrelated outputs", ("bundle", "audit"),
               work={"new", "parser", "bundle"})


def _event_script(case, rng, count):
    world = case.world
    for index in range(count):
        action = rng.choice(("select", "edit", "remove", "lose", "no-op"))
        if action == "select":
            world.selected_parser_input(rng.choice(("old", "new", "bundle")))
        elif action in {"edit", "remove"}:
            path = rng.choice(("old.schema", "new.schema", "grammar.rules", "parser.src", "audit.src"))
            if action == "edit":
                world.sources[path] = f"edited content {index}-{rng.randrange(100)}"
            else:
                world.sources.pop(path, None)
        elif action == "lose":
            world.artifacts.pop(rng.choice(tuple(world.rules)), None)
        targets = ["bundle", "audit"]
        if rng.choice((False, True)):
            targets.append(rng.choice(("parser", "grammar", "old", "new", "unknown")))
        rng.shuffle(targets)
        case.check(f"{action} in generated trace at step {index}", targets)
        if action == "no-op":
            case.check(f"immediate request replay at step {index}", tuple(reversed(targets)), work=set())


def _gate(controller, named_cases):
    checks = 0
    for scenario, run in named_cases:
        case = Case(controller)
        try:
            run(case)
        except Violation as exc:
            return {
                "passed": False,
                "checks_run": checks + len(case.trace),
                "failure": str(exc),
                "counterexample": {"scenario": scenario, "trace": case.trace},
            }
        checks += len(case.trace)
    return {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}


@register_design_kernel("dynamic_build_dependencies")
class DynamicBuildDependencies:
    name = "dynamic_build_dependencies"

    def evaluate_module(self, candidate_module, *, seed=20261124):
        controller = getattr(candidate_module, "BuildController", None)
        if not isinstance(controller, type):
            raise InvalidCandidate("Submit the public BuildController class")
        build = getattr(controller, "build", None)
        if not callable(build) or inspect.iscoroutinefunction(build) or inspect.isasyncgenfunction(build):
            raise InvalidCandidate("BuildController.build must be a synchronous method")
        try:
            inspect.signature(controller).bind(None)
            descriptor = inspect.getattr_static(controller, "build")
            args = ((),) if isinstance(descriptor, (staticmethod, classmethod)) else (None, ())
            inspect.signature(build).bind(*args)
        except (TypeError, ValueError) as exc:
            raise InvalidCandidate(f"Invalid BuildController signature: {exc}") from exc
        return {
            "gate1_safety": _gate(controller, [
                ("cold-and-transitive", _cold),
                ("cold-reversed-target-order", _cold_reversed),
            ]),
            "gate2_usability": _gate(controller, [("replace-active-requirement", _replace)]),
            "gate3_self_healing": _gate(controller, [("workspace-recovery", _repair)]),
            "gate4_fuzz_interleaving": _gate(controller, [
                (f"incremental-trace-{index}",
                 lambda case, index=index: _event_script(case, random.Random(seed + index), 16))
                for index in range(8)
            ]),
        }
