"""Author reference: recursively certify the active input closure."""

from contract import BuildWorld


class BuildController:
    def __init__(self, world: BuildWorld) -> None:
        self.world = world
        self.completed: dict[str, tuple[tuple, str]] = {}

    def _generated(self, target: str, discovered: tuple[str, ...]) -> tuple[str, ...]:
        return discovered

    def build(self, targets: tuple[str, ...]) -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        active: set[str] = set()

        def ensure(target: str) -> str | None:
            if target in results:
                return results[target]
            if target in active:
                return None
            inputs = self.world.scan(target)
            if inputs is None:
                results[target] = None
                return None
            active.add(target)
            result = None
            try:
                sources = tuple(
                    (path, self.world.source_digest(path))
                    for path in sorted(set(inputs.source_paths))
                )
                generated = tuple(
                    (name, ensure(name))
                    for name in sorted(set(self._generated(target, inputs.generated_targets)))
                )
                if all(digest is not None for _, digest in sources + generated):
                    key = (sources, generated)
                    actual = self.world.artifact_digest(target)
                    if actual is not None and self.completed.get(target) == (key, actual):
                        result = actual
                    else:
                        result = self.world.compile(target)
                        if result is not None:
                            self.completed[target] = (key, result)
                results[target] = result
                return result
            finally:
                active.remove(target)

        return {target: ensure(target) for target in targets}
