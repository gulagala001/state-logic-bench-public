"""Certify an offline Zod A2 verifier candidate without altering the frozen task or scores."""

import argparse
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from slb.sandbox import SandboxConfig
from slb.snapshot import compute_task_content_sha256
from slb.v2.track_a_paired import grade_paired_a2, verify_paired_a_ground_truth


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "examples/tasks_v3_0/a30_oss_zod_union_shared_issue_coalesce"
FROZEN = "25fdb429a7acb6b3344cea1eed583a4de2ed97e3e7ec3e8a8e1b280e8bdf1bcc"
HIDDEN = "slb-tests/zod-union-shared-issue.test.ts"
MULTISET = """\
import { isDeepStrictEqual } from 'node:util';

// Only the order of the outer issues is unspecified. Match each full diagnostic once.
function assertIssueMultiset<T extends { path: Path }>(actual: unknown[], expected: T[]) {
  const remaining = [...actual];
  for (const issue of expected) {
    const index = remaining.findIndex(candidate => isDeepStrictEqual(candidate, issue));
    assert.notEqual(index, -1, `missing issue at ${JSON.stringify(issue.path)}`);
    remaining.splice(index, 1);
  }
  assert.deepEqual(remaining, []);
}

"""


def build_candidate(root: Path) -> Path:
    """Build a separate copy; callers supply an empty disposable directory."""
    if compute_task_content_sha256(TASK) != FROZEN:
        raise ValueError("Unexpected Zod source; refusing to transform an unknown verifier")
    candidate = shutil.copytree(TASK, root / TASK.name)
    work = root / "suite"
    work.mkdir()
    patch = candidate / "test.patch"
    subprocess.run(["git", "apply", "--no-index", patch.resolve()], cwd=work, check=True, timeout=10)
    target = work / HIDDEN
    # Include inline failure(safeParse(...)) expressions as well as named arrays.
    source, count = re.subn(r"assert\.deepEqual\((?=issues,|failure\()", "assertIssueMultiset(",
                            target.read_text(encoding="utf-8"))
    if count != 11:
        raise ValueError(f"Expected 11 outer-array comparisons; found {count}")
    target.write_text(MULTISET + source, encoding="utf-8")
    diff = subprocess.run(
        ["git", "diff", "--no-index", "--no-color", "--no-ext-diff", "--full-index",
         "--src-prefix=a/", "--dst-prefix=b/", "--", "/dev/null", HIDDEN],
        cwd=work, capture_output=True, timeout=10,
    )
    if diff.returncode != 1 or not diff.stdout.startswith(b"diff --git "):
        raise ValueError(f"Failed to generate Zod candidate patch: {diff.stderr!r}")
    patch.write_bytes(diff.stdout)
    return candidate


def shared_first_patch() -> str:
    """Same reference implementation, emitting the shared issues before the residual choice."""
    diff = (TASK / "ground_truth.patch").read_text(encoding="utf-8")
    conditional = (
        "+  if (own.every((list) => list.length))\n"
        '+    final.issues.push({ code: "invalid_union", input: final.value, inst, errors: own });\n'
    )
    shared = "+  final.issues.push(...shared);\n"
    if diff.count(conditional + shared) != 1:
        raise ValueError("Unexpected Zod reference implementation")
    # The transformed production diff no longer has the upstream after-image hash.
    return re.sub(r"^index .*\n", "", diff.replace(conditional + shared, shared + conditional), flags=re.M)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox", choices=("local", "docker"), default="local")
    parser.add_argument("--docker-image", default="slb-multilang:2027")
    args = parser.parse_args()
    sandbox = SandboxConfig(mode=args.sandbox, image=args.docker_image)
    with tempfile.TemporaryDirectory(prefix="slb-zod-candidate-") as tmp:
        root = Path(tmp)
        task = build_candidate(root)
        cert = verify_paired_a_ground_truth(task, a2_sandbox=sandbox)
        alternate = root / "shared-first.patch"
        alternate.write_text(shared_first_patch(), encoding="utf-8")
        grade = grade_paired_a2(task, alternate, sandbox=sandbox)
        print(json.dumps({
            "diagnostic_only": True, "sandbox": args.sandbox, "frozen_content_sha256": FROZEN,
            "candidate_content_sha256": compute_task_content_sha256(task),
            "certification": cert, "shared_first_verdict": grade["verdict"],
            "shared_first_coverage": grade["coverage"], "shared_first_error": grade.get("error_message"),
        }, indent=2))
        return 0 if cert["verified"] and grade["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
