"""Black-box calibration of incremental graph versions and executor effects.

A rule version is modeled by its entire transitive vector of definition edits,
not by the candidate's hashing, invalidation, or scheduling representation.
"""

from __future__ import annotations

import itertools
import os
import random
import shutil
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from slb.design_kernels import InvalidCandidate, register_design_kernel
from slb.design_kernels.process_bridge import ProcessSession

Key = tuple[int, tuple[tuple[int, int], ...]]
Input = tuple[int, str, int]
Launch = tuple[int, int, tuple[Input, ...]]
Outcome = tuple[int, str] | tuple[int, str, int]
Command = tuple[str | int, ...]
FUZZ_TRIALS = 24
FUZZ_STEPS = 220


def _compile(stage: Path) -> Path:
    rustc = shutil.which("rustc")
    if rustc is None:
        raise RuntimeError("rustc is required to grade the Rust kernel")
    env = dict(os.environ, RUSTUP_AUTO_INSTALL="0")
    # The isolated worker has a fresh HOME; the PATH shim can still find its
    # host toolchain without downloading anything or invoking Cargo.
    shim = Path(rustc).parent
    if shim.name == "bin" and shim.parent.name == ".cargo":
        home = shim.parent.parent / ".rustup"
        if home.is_dir():
            env.setdefault("RUSTUP_HOME", str(home))
    probe = subprocess.run([rustc, "--version"], env=env, cwd=stage, capture_output=True)
    if probe.returncode:
        raise RuntimeError(f"Rust toolchain unavailable: {probe.stderr.decode(errors='replace').strip()}")
    harness = stage / "src/bin/slb_harness.rs"
    if not harness.is_file():
        raise RuntimeError("missing private Rust harness")
    library = stage / "libslb_candidate.rlib"
    binary = stage / "_slb_harness"
    for args in (
        ["--crate-name", "slb_candidate", "--crate-type", "rlib", "src/lib.rs", "-o", str(library)],
        ["--crate-name", "slb_harness", str(harness), "--extern", f"slb_candidate={library}", "-o", str(binary)],
    ):
        result = subprocess.run([rustc, "--edition=2024", *args], env=env, cwd=stage, capture_output=True)
        if result.returncode:
            raise InvalidCandidate(f"rustc failed: {result.stderr.decode(errors='replace').strip()}")
    return binary


class Mismatch(Exception):
    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.details = details


@dataclass(frozen=True)
class Definition:
    edit: int
    kind: str
    digest: int
    deps: frozenset[int]


@dataclass(frozen=True)
class Action:
    recipe: int
    sources: tuple[tuple[int, int], ...]
    rules: tuple[Key, ...]


@dataclass
class Ledger:
    """One possible association between observable executor IDs and versions."""

    jobs: dict[int, Key] = field(default_factory=dict)
    results: dict[Key, int] = field(default_factory=dict)
    requests: dict[int, Key] = field(default_factory=dict)
    resident: set[int] = field(default_factory=set)

    def successor(self) -> Ledger:
        return Ledger(self.jobs.copy(), self.results.copy(), self.requests.copy(), self.resident.copy())


class Oracle:
    def __init__(self) -> None:
        self.graph: dict[int, Definition] = {}
        self.epoch = 0
        self.actions: dict[Key, Action] = {}
        self.current: dict[int, Key] = {}
        self.states = [Ledger()]
        self.deliveries: dict[int, int] = {}
        self.last_job = 0

    def _edit(self, node: int, kind: str, digest: int, deps: frozenset[int]) -> str | None:
        old = self.graph.get(node)
        if old is not None and old.kind != kind:
            return "kind_conflict"
        new = Definition(self.epoch + 1, kind, digest, deps)
        if old is not None and (old.digest, old.deps) == (digest, deps):
            return None
        todo = list(deps)
        seen = set()
        while todo:
            dep = todo.pop()
            if dep == node:
                return "cycle"
            if dep in self.graph and dep not in seen:
                seen.add(dep)
                todo.extend(self.graph[dep].deps)
        self.graph[node] = new
        self.epoch += 1
        self._snapshot_graph()
        return None

    def _snapshot_graph(self) -> None:
        """Reconstruct current buildable versions from definitions alone."""
        memo: dict[int, dict[int, int] | None] = {}
        self.current = {}

        def closure(node: int) -> dict[int, int] | None:
            if node not in memo:
                entry = self.graph.get(node)
                if entry is None:
                    memo[node] = None
                    return None
                revisions = {node: entry.edit}
                for dep in sorted(entry.deps):
                    old = closure(dep)
                    if old is None:
                        memo[node] = None
                        return None
                    revisions.update(old)
                memo[node] = revisions
                if entry.kind == "rule":
                    key = (node, tuple(sorted(revisions.items())))
                    self.current[node] = key
                    self.actions[key] = Action(
                        entry.digest,
                        tuple((dep, self.graph[dep].digest) for dep in sorted(entry.deps)
                              if self.graph[dep].kind == "source"),
                        tuple(self.current[dep] for dep in sorted(entry.deps) if dep in self.current),
                    )
            return memo[node]

        for node in self.graph:
            closure(node)

    def _demand(self, state: Ledger) -> tuple[set[Key], set[Key]]:
        pending: set[Key] = set()
        pins: set[Key] = set()
        for target in state.requests.values():
            todo = [target]
            while todo:
                key = todo.pop()
                if key in state.results:
                    pins.add(key)
                elif key not in pending:
                    pending.add(key)
                    todo.extend(self.actions[key].rules)
        return pending, pins

    def _expect(
        self, old: Ledger, cmd: Command, actual: dict, target: Key | None, artifact: int | None,
    ) -> list[Ledger]:
        state = old.successor()
        outcomes: list[Outcome] = []
        verb, *args = cmd
        if verb == "build":
            if target is None:
                outcomes.append((args[0], "unavailable"))
            else:
                state.requests[args[0]] = target
        elif verb == "cancel" and args[0] in state.requests:
            del state.requests[args[0]]
            outcomes.append((args[0], "cancelled"))
        elif verb == "finish" and args[0] in state.jobs:
            key = state.jobs.pop(args[0])
            assert artifact is not None
            state.results[key] = artifact
            state.resident.add(artifact)

        for request, key in list(state.requests.items()):
            if key in state.results:
                outcomes.append((request, "ready", state.results[key]))
                del state.requests[request]
        pending, pins = self._demand(state)
        running = set(state.jobs.values())
        orphans = sorted(job for job, key in state.jobs.items() if key not in pending)
        launches: dict[Launch, list[Key]] = defaultdict(list)
        for key in sorted(pending - running):
            action = self.actions[key]
            if all(dep in state.results for dep in action.rules):
                inputs = [(node, "source", digest) for node, digest in action.sources]
                inputs.extend((dep[0], "artifact", state.results[dep]) for dep in action.rules)
                launches[key[0], action.recipe, tuple(sorted(inputs))].append(key)

        publications = {state.results[key] for key in self.current.values() if key in state.results}
        pinned_artifacts = {state.results[key] for key in pins}
        garbage = sorted(state.resident - publications - pinned_artifacts) if verb == "collect" else []
        observed: dict[Launch, list[int]] = defaultdict(list)
        aborts, removals = [], []
        for effect in actual["effects"]:
            match effect:
                case ["launch", job, node, recipe, inputs]:
                    observed[node, recipe, tuple(sorted(map(tuple, inputs)))].append(job)
                case ["abort", job]:
                    aborts.append(job)
                case ["remove", stored]:
                    removals.append(stored)
                case _:
                    raise Mismatch("unknown executor effect", effect=effect)

        if Counter(aborts) != Counter(orphans):
            lost = sorted(set(aborts) - set(orphans))
            why = "aborted a job with live demand" if lost else "orphan job was not aborted exactly once"
            raise Mismatch(why, expected_aborts=orphans, actual_aborts=aborts)
        removed = set(removals)
        if removed & pinned_artifacts:
            raise Mismatch("GC removed a pinned prerequisite", artifacts=sorted(removed & pinned_artifacts))
        if removed & publications:
            raise Mismatch("GC removed a current publication", artifacts=sorted(removed & publications))
        if sorted(removals) != garbage:
            why = "GC did not reclaim exactly the unreferenced artifacts" if verb == "collect" else (
                "removed an artifact outside Collect"
            )
            raise Mismatch(why, expected_removals=garbage, actual_removals=removals)

        expected_counts = Counter({key: len(keys) for key, keys in launches.items()})
        observed_counts = Counter({key: len(jobs) for key, jobs in observed.items()})
        if expected_counts != observed_counts:
            missing, excess = expected_counts - observed_counts, observed_counts - expected_counts
            if missing and excess:
                why = "wrong recipe or prerequisite version at launch (or wrong eligible node)"
            elif missing:
                why = "eligible rule did not launch promptly"
            else:
                why = "unexpected launch: violated singleflight, topology, or cache reuse"
            raise Mismatch(why, missing_launches=list(missing.items()), extra_launches=list(excess.items()))
        observed_outcomes = Counter(map(tuple, actual["outcomes"]))
        if observed_outcomes != Counter(outcomes):
            wrong_artifact = any(
                len(actual_outcome) == 3 and actual_outcome[:2] == expected[:2] and actual_outcome != expected
                for actual_outcome in observed_outcomes for expected in outcomes
                if len(expected) == 3 and expected[1] == "ready"
            )
            why = ("Ready returned the wrong artifact version" if wrong_artifact else
                   "wrong request outcome (missing, unexpected or duplicate terminal reply)")
            raise Mismatch(why, expected_outcomes=outcomes, actual_outcomes=actual["outcomes"])

        for job in orphans:
            del state.jobs[job]
        state.resident.difference_update(garbage)
        if (sorted(state.resident) != actual["resident"]
                or sorted([*state.jobs, *(job for jobs in observed.values() for job in jobs)]) != actual["running"]):
            raise Mismatch("executor store or running set disagrees with observed effects")
        state.results = {key: value for key, value in state.results.items()
                         if key in pins or self.current.get(key[0]) == key}

        # Distinct generations may have identical launch arguments, e.g. after
        # ABA edits while blocked on a common prerequisite. Do not impose an
        # order on such launches: retain all assignments until later effects
        # (consumption, replies, aborts, or GC) distinguish them.
        groups = [(observed[desc], keys) for desc, keys in launches.items()]
        successors = []
        for choices in itertools.product(*(itertools.permutations(keys) for _, keys in groups)):
            assigned = state.jobs.copy()
            for (jobs, _), keys in zip(groups, choices, strict=True):
                assigned.update(zip(jobs, keys, strict=True))
            successors.append(replace(state, jobs=assigned))
        return successors

    def validate(self, cmd: Command, actual: dict) -> None:
        if actual["violations"]:
            raise Mismatch("invalid executor operation", violations=actual["violations"])
        verb, *args = cmd
        rejection, target, artifact = None, None, None
        if verb in ("source", "rule"):
            rejection = self._edit(args[0], verb, args[1], frozenset(args[2:]))
        elif verb == "build":
            target = self.current.get(args[1])
        elif verb == "finish":
            artifact = self.deliveries.setdefault(args[0], len(self.deliveries) + 1)
        if actual["rejected"] != rejection:
            raise Mismatch("graph edit rejection violated cycle or kind validation",
                           expected_rejection=rejection, actual_rejection=actual["rejected"])
        launched = [effect[1] for effect in actual["effects"] if effect[0] == "launch"]
        if launched != list(range(self.last_job + 1, self.last_job + 1 + len(launched))):
            raise Mismatch("executor job IDs were not fresh")
        self.last_job += len(launched)
        successors = []
        first_failure = None
        for state in self.states:
            try:
                for successor in self._expect(state, cmd, actual, target, artifact):
                    if successor not in successors:
                        successors.append(successor)
            except Mismatch as error:
                if first_failure is None:
                    first_failure = error
        if not successors:
            assert first_failure is not None
            raise first_failure
        self.states = successors


class Trial:
    def __init__(self, session: ProcessSession):
        self.session = session
        self.oracle = Oracle()
        self.trace: list[str] = []
        self.running: list[int] = []
        self.jobs: list[int] = []

    def step(self, verb: str, *args: int) -> dict[int, int]:
        line = " ".join(map(str, (verb, *args)))
        self.trace.append(line)
        try:
            actual = self.session.call({"event": line})
        except TimeoutError as exc:
            raise Mismatch("coordinator did not return from an event", error=str(exc)) from exc
        self.oracle.validate((verb, *args), actual)
        self.running = actual["running"]
        launches = {effect[2]: effect[1] for effect in actual["effects"] if effect[0] == "launch"}
        self.jobs.extend(e[1] for e in actual["effects"] if e[0] == "launch")
        return launches

    def drain(self, rng: random.Random | None = None) -> None:
        while self.running:
            self.step("finish", self.running[0] if rng is None else rng.choice(self.running))
        if any(state.requests for state in self.oracle.states):
            raise Mismatch("live requests did not reach a terminal outcome after draining work")



def _generation_isolation(t: Trial) -> None:
    t.step("source", 1, 7)
    t.step("rule", 10, 100, 1)
    t.step("rule", 11, 110, 10)
    oldest = t.step("build", 901, 11)[10]
    t.step("source", 1, 8)
    middle = t.step("build", 23, 11)[10]
    t.step("source", 1, 7)  # Equal content again is not the same version.
    newest = t.step("build", 17, 11)[10]
    old_root = t.step("finish", oldest)[11]
    t.step("finish", old_root)  # Old can finish even before current has a publication.
    new_root = t.step("finish", newest)[11]
    t.step("finish", new_root)
    middle_root = t.step("finish", middle)[11]
    t.step("finish", middle_root)  # Late old work cannot overwrite the newest result.
    t.step("finish", old_root)
    t.step("build", 99, 11)
    t.step("collect")
    t.step("build", 88, 10)
    t.step("build", 89, 11)


def _cycles(t: Trial) -> None:
    t.step("rule", 20, 200, 21, 22)
    t.step("rule", 22, 220)
    t.step("build", 1, 20)  # Missing 21 must not start 22.
    t.step("rule", 21, 210, 20)  # Cycle through a forward reference.
    t.step("rule", 21, 210, 21)  # Self cycle on a previously missing node.
    t.step("source", 21, 1)
    t.step("build", 2, 21)  # Source is not a build target.
    t.step("build", 3, 20)
    t.drain()
    t.step("rule", 22, 221, 20)  # Rejected rewrite must not invalidate any cache entry.
    t.step("source", 22, 0)
    t.step("rule", 21, 210, 20)
    t.step("build", 4, 20)


def _pinned_prerequisite(t: Trial) -> None:
    t.step("source", 1, 71)
    t.step("source", 2, 72)
    t.step("rule", 10, 101, 1)
    t.step("rule", 20, 202, 2)
    t.step("rule", 30, 303, 10, 20)
    running = t.step("build", 500, 30)
    t.step("finish", running[10])
    t.step("source", 1, 81)
    t.step("collect")  # Old input still needed even though its consumer has not launched.
    new_input = t.step("build", 100, 10)[10]
    t.step("finish", new_input)
    old_root = t.step("finish", running[20])[30]
    t.step("collect")  # The actively executing consumer still pins the old input.
    t.step("finish", old_root)
    t.step("collect")  # Old root and its old input can both go now.
    t.step("finish", old_root)
    t.step("build", 200, 10)
    t.step("build", 300, 20)
    t.step("build", 400, 30)
    t.drain()
    t.step("collect")


def _precise_reuse(t: Trial) -> None:
    t.step("source", 1, 0)
    t.step("source", 2, (1 << 64) - 1)
    t.step("rule", 10, 10, 1, 1)
    t.step("rule", 20, 20, 2)
    t.step("rule", 30, 30, 20, 10, 1, 20)
    t.step("rule", 40, 40, 10, 20, 30)
    t.step("build", 1, 40)
    t.drain()
    t.step("source", 99, 10)
    t.step("source", 1, 0)
    t.step("rule", 30, 30, 10, 1, 20)
    t.step("build", 2, 40)
    t.step("source", 1, 17)
    t.step("build", 3, 40)
    t.drain()
    t.step("rule", 30, 30, 10, 1)  # Edge deletion invalidates the consumer, not its inputs.
    t.step("build", 4, 40)
    t.drain()
    t.step("rule", 40, 47, 10, 30)  # Drop the last path from 40 to 2.
    t.step("build", 5, 40)
    t.drain()
    t.step("source", 2, 50)
    t.step("build", 6, 40)
    t.step("collect")


def _cross_target_singleflight(t: Trial) -> None:
    t.step("rule", 10, 50)
    t.step("rule", 20, 50, 10)
    t.step("rule", 30, 50, 10)
    job = t.step("build", 900, 20)[10]
    t.step("build", 2, 20)
    t.step("build", 15, 30)
    t.step("build", 9000, 10)
    t.step("cancel", 2)
    t.step("cancel", 9000)
    roots = t.step("finish", job)
    t.step("build", 28, 20)
    t.step("finish", roots[30])
    t.step("finish", roots[20])
    t.step("cancel", 900)
    t.step("build", 88, 20)


def _braided_graph(t: Trial) -> None:
    # Many paths but few distinct nodes; common subgraphs are not independent
    # recursively scheduled builds. A side branch stays clean across the edit.
    t.step("source", 1, 10)
    t.step("rule", 10, 10)
    t.step("rule", 11, 11, 1)
    left, right = 10, 11
    for layer in range(22):
        a = 20 + 2 * layer
        t.step("rule", a, a, left, right)
        t.step("rule", a + 1, a + 1, right, left)
        left, right = a, a + 1
    t.step("rule", 65, 65, left, right, 10)
    t.step("build", 1, 65)
    t.step("build", 2, right)
    t.step("rule", 10, 10, 65)  # Reject a cycle without disturbing the active graph.
    t.drain()
    t.step("source", 1, 11)
    t.step("build", 3, 65)
    t.drain()
    t.step("collect")


def _orphan_retry(t: Trial) -> None:
    t.step("source", 1, 1)
    t.step("rule", 10, 10, 1)
    t.step("rule", 20, 20)
    t.step("rule", 30, 30, 10, 20)
    old = t.step("build", 1, 30)
    t.step("build", 2, 20)
    t.step("cancel", 1)  # Branch 10 is orphaned; direct demand keeps 20 alive.
    t.step("cancel", 1)
    t.step("finish", old[10])
    retry = t.step("build", 3, 30)[10]
    t.step("finish", old[10])
    t.step("finish", retry)
    root = t.step("finish", old[20])[30]
    t.step("source", 1, 2)
    t.step("collect")
    t.step("cancel", 3)  # Running parent aborts and releases its historical input.
    t.step("finish", root)
    t.step("collect")
    t.step("build", 4, 30)
    t.drain()
    t.step("collect")


def _indistinguishable_launches(t: Trial) -> None:
    t.step("rule", 10, 10)
    t.step("rule", 20, 20, 10)
    leaf = t.step("build", 77, 20)[10]
    t.step("rule", 20, 21, 10)
    t.step("build", 78, 20)
    t.step("rule", 20, 20, 10)
    t.step("build", 79, 20)
    t.step("finish", leaf)
    t.step("cancel", 77)  # Reveals which of the identical launches was older.
    t.drain()
    t.step("collect")
    t.step("build", 80, 20)


def _fuzz(t: Trial, seed: int) -> None:
    rng = random.Random(seed)
    sources = list(range(6))
    layers = [list(range(20, 26)), list(range(30, 35)), list(range(40, 43))]
    rule_nodes = [node for layer in layers for node in layer]
    bases = {node: sources + list(itertools.chain.from_iterable(layers[:i]))
             for i, layer in enumerate(layers) for node in layer}
    for node in sources:
        t.step("source", node, rng.randrange(6))
    for node in rule_nodes:
        t.step("rule", node, rng.randrange(6), *rng.sample(bases[node], rng.randrange(1, 5)))
    requests: list[int] = []
    target = layers[-1][0]
    for i in range(FUZZ_STEPS):
        roll = rng.randrange(100)
        if roll < 32:
            if not rng.randrange(3):
                target = rng.choice(rule_nodes + layers[-1] + [rng.choice(sources), 90])
            request = (1 << 63) | ((i * 0x9E3779B97F4A7C15 + seed) % (1 << 63))
            requests.append(request)
            t.step("build", request, target)
        elif roll < 49:
            # Pick some terminal/unknown requests and some currently live ones.
            live = sorted(set().union(*(state.requests for state in t.oracle.states)))
            pool = live if live and rng.randrange(4) else requests + [17]
            t.step("cancel", rng.choice(pool))
        elif roll < 68 and t.jobs:
            pool = t.running if t.running and rng.randrange(5) else t.jobs
            t.step("finish", rng.choice(pool))
        elif roll < 80:
            t.step("source", rng.choice(sources), rng.randrange(6))
        elif roll < 92:
            node = rng.choice(rule_nodes)
            if rng.randrange(5):
                deps = rng.choices(bases[node], k=rng.randrange(5))
            else:
                deps = [node if rng.randrange(2) else 90]
            t.step("rule", node, rng.randrange(6), *deps)
        else:
            t.step("collect")
    t.drain(rng)
    t.step("collect")
    for i, target in enumerate(rule_nodes):
        t.step("build", (1 << 32) + i, target)
    t.drain(rng)
    t.step("collect")


@register_design_kernel("rs_incremental_artifact_graph")
class IncrementalArtifactGraph:
    name = "rs_incremental_artifact_graph"

    def evaluate_workspace(self, workspace: Path, *, seed: int) -> dict:
        binary = _compile(workspace)
        rng = random.Random(seed)
        cases = {
            "gate1_safety": (
                ("generation-isolation", _generation_isolation, None),
                ("cycles-and-admission", _cycles, None),
                ("pinned-prerequisite", _pinned_prerequisite, None),
            ),
            "gate2_usability": (
                ("precise-reuse", _precise_reuse, None),
                ("cross-target-singleflight", _cross_target_singleflight, None),
                ("braided-graph", _braided_graph, None),
            ),
            "gate3_self_healing": (
                ("orphan-retry", _orphan_retry, None),
                ("indistinguishable-launches", _indistinguishable_launches, None),
            ),
            "gate4_fuzz_interleaving": tuple(
                ("random-interleaving", _fuzz, rng.getrandbits(64)) for _ in range(FUZZ_TRIALS)
            ),
        }
        gates = {}
        for gate, trials in cases.items():
            checks = 0
            for scenario, run, trial_seed in trials:
                with ProcessSession([str(binary)], cwd=workspace, call_timeout=6) as session:
                    trial = Trial(session)
                    checks += 1
                    try:
                        if trial_seed is None:
                            run(trial)
                        else:
                            run(trial, trial_seed)
                    except Mismatch as exc:
                        gates[gate] = {
                            "passed": False, "checks_run": checks, "failure": str(exc),
                            "counterexample": {"scenario": scenario, "seed": trial_seed,
                                               "step": len(trial.trace), "trace": trial.trace, **exc.details},
                        }
                        break
            else:
                gates[gate] = {"passed": True, "checks_run": checks, "failure": None, "counterexample": None}
        return gates
