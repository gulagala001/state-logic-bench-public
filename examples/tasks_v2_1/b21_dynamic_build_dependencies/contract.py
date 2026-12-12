"""The build request, scanner results, physical workspace, and entry point."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class BuildInputs:
    """This scan's source paths and generated target names. Order is not semantic."""

    source_paths: tuple[str, ...]
    generated_targets: tuple[str, ...]


class BuildWorld(Protocol):
    def scan(self, target: str) -> BuildInputs | None:
        """Read current input names; None means no build rule for this target."""
        ...

    def source_digest(self, path: str) -> str | None:
        """Read the current source's content fingerprint, or None when missing."""
        ...

    def artifact_digest(self, target: str) -> str | None:
        """Read the artifact currently in the workspace, or None when missing."""
        ...

    def compile(self, target: str) -> str | None:
        """Use current sources and on-disk inputs; replace the target on success.

        Return the resulting fingerprint, or None if the compiler cannot
        produce an output. No other targets are compiled by this operation.
        """
        ...


class BuildController(Protocol):
    def __init__(self, world: BuildWorld) -> None: ...

    def build(self, targets: tuple[str, ...]) -> Mapping[str, str | None]:
        """Return a current fingerprint or None for each distinct requested target.

        Edits happen between build calls, not within one call.
        """
        ...
