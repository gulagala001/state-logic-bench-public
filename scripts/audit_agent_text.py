"""Inventory repository text without reading ignored workspaces or unpacking fixtures."""
from __future__ import annotations

import argparse
import csv
from pathlib import Path
import subprocess
import sys


def kind(path: Path) -> str | None:
    name = path.name.lower()
    parts = {part.lower() for part in path.parts}
    if "skills" in parts or name == "skill.md":
        return "skill"
    if (name in {"agents.md", "agents.override.md", "claude.md", "gemini.md",
                 ".cursorrules", ".windsurfrules", "copilot-instructions.md"}
            or name.endswith((".mdc", ".rules", ".instructions.md"))
            or parts & {".cursor", ".claude", ".agents", ".codex", ".windsurf"}):
        return "instruction"
    if path.parts[:2] == (".github", "workflows"):
        return "workflow"
    if path.suffix.lower() not in {".md", ".mdx", ".rst", ".txt", ".adoc"} and name != "readme":
        return None
    if "vendor" in parts:
        return "dependency"
    if path.parts[:1] == ("examples",):
        return "task"
    return "document"


def inventory(root: Path):
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root,
    )
    for name in sorted(set(paths.decode().split("\0")) - {""}):
        path = root / name
        category = kind(Path(name))
        if category and (path.is_symlink() or path.is_file()):
            yield category, path.lstat().st_size, name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd())
    rows = csv.writer(sys.stdout, lineterminator="\n")
    rows.writerow(("kind", "bytes", "path"))
    rows.writerows(inventory(parser.parse_args().root))
