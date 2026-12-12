"""Independent reference: form a request plan and reconcile ready targets."""

from collections import deque

from contract import BuildWorld


class BuildController:
    def __init__(self, world: BuildWorld) -> None:
        self.world = world
        self.verified: dict[str, tuple[frozenset, str]] = {}

    def build(self, targets: tuple[str, ...]) -> dict[str, str | None]:
        pending = list(targets)
        rules = {}
        while pending:
            target = pending.pop()
            if target not in rules:
                rule = self.world.scan(target)
                rules[target] = rule
                if rule is not None:
                    pending.extend(rule.generated_targets)

        waiting = {}
        users = {name: set() for name in rules}
        for name, rule in rules.items():
            waits = set(rule.generated_targets) if rule is not None else set()
            waiting[name] = waits
            for dependency in waits:
                users[dependency].add(name)

        ready = deque(sorted(name for name, waits in waiting.items() if not waits))
        results: dict[str, str | None] = {}
        while ready:
            name = ready.popleft()
            rule = rules[name]
            fingerprint = None
            if rule is not None:
                details = {
                    ("source", path, self.world.source_digest(path))
                    for path in rule.source_paths
                } | {
                    ("generated", dependency, results[dependency])
                    for dependency in rule.generated_targets
                }
                if all(fingerprint is not None for _, _, fingerprint in details):
                    key = frozenset(details)
                    on_disk = self.world.artifact_digest(name)
                    if on_disk is not None and self.verified.get(name) == (key, on_disk):
                        fingerprint = on_disk
                    else:
                        fingerprint = self.world.compile(name)
                        if fingerprint is not None:
                            self.verified[name] = (key, fingerprint)
            results[name] = fingerprint
            for user in sorted(users[name]):
                waiting[user].remove(name)
                if not waiting[user]:
                    ready.append(user)
        return {target: results.get(target) for target in targets}
