# StateLogic-Bench

Can a coding agent keep software working when users change their minds, requests
race, or a process restarts? SLB grades observable behavior, not whether the
implementation uses an explicit state machine.

**[Explore the benchmark](https://gulagala001.github.io/state-logic-bench-public/)** ·
[中文实测报告](docs/release_report_v2027.03.0.md) ·
[Per-task results](web/src/data/v3Results.json) · [Citation](CITATION.cff)

**[Four releases, one live installation · 中文结果与复现](docs/continuity/README.md)** ·
[Design and referee audit](docs/continuity/method.md)

A queue starts with real pending work. Customers retain receipts as the agent
ships four changes to the same tree. Two migration faults passed on fresh data
but lost orders or identities in the installed history. Both contestant
configurations delivered this one project; it is a research trial, not a ranking.

The public v3 release contains **48 active problems** (16 per track) and 42
archived problems. In the 12-problem delta, agents passed the understanding
test but missed the independent fix seven times. Only nine problems have
outcomes for all five configurations. These single trials do **not** establish
a reliable model ranking. [What separates these configurations?](docs/discrimination.md)

| Track | What the agent gets | What a pass means |
| --- | --- | --- |
| B · Design | A need and an environment | The mechanism handles conflicts and still lets legitimate work finish. |
| C · Delivery | An intent or rough prototype | The same submission passes functional, concurrency and recovery checks. |
| A · Maintenance | An existing open-source project | The agent explains the behavior (A1) and, independently, fixes a reported symptom without regressions (A2). |

A pass covers the cases exercised. It is not a guarantee about a deployment.
The [release results](docs/release_report_v2027.03.0.md) show coverage, omissions
and uncertainty for the [published suite](examples/snapshots/v2027.03.0.public.json).
The [v3.1 research panel](docs/v31_candidates.md) is separate.

## Quick Start

Use Python 3.12 and uv. Clone the repository and grade a bundled reference
without calling a model or running untrusted code:

```sh
git clone https://github.com/gulagala001/state-logic-bench-public.git state-logic-bench-public
cd state-logic-bench-public
uv sync --frozen
task=examples/tasks_v3_1/c31_py_workspace_change_review
uv run --frozen slb grade --task "$task" --track C --profile functional --candidate "$task/reference_a" --fail-on-non-pass
uv run --frozen slb --help
```

This checks one component locally, not an official result. The full suite also
uses Node 24, Go 1.26, stable Rust and Docker. Run `uv run --frozen pytest` for
the repository tests. See [CI](.github/workflows/ci.yml) for image builds and
the checks that require Docker.

## Reproduce a suite

Select one row. The runner checks bundle digests before running; no manual copying or symlinking is needed.

| Suite | `--tasks-dir` | Snapshot under `examples/snapshots/` | Problems / calls / grades |
| --- | --- | --- | ---: |
| Active v3 | `examples` | `v2027.03.0.public.json` | 48 / 64 / 96 |
| v3 delta | `examples/tasks_v3_0` | `v2027.03.0_delta.public.json` | 12 / 17 / 27 |
| Research only | `examples/tasks_v3_1` | `v3.1-candidate-r2.public.json` | 12 / 16 / 24 |

From the repository root, verify the active roster without launching Docker
or contacting a model. Expect **64 scheduled**.

```sh
uv run --frozen slb run --dry-run --tasks-dir examples \
  --snapshot examples/snapshots/v2027.03.0.public.json \
  --out ../bench-eval-vault/preview-active --tracks B C A1 A2 \
  --track-a-joint --track-c-joint --sandbox docker --contestant-sandbox docker \
  --require-official --model preview --harness preview --contestant-cmd '["false"]'
```

For a real run give the contestant **only** the export, never this checkout.
The grader has access to answers and tests. Use the isolated paths below for
contestant code.
Each Track C submission is graded once per profile with the same SHA-256 digest. Track A uses separate clean A1 and A2 workspaces. Both parts must pass for credit.

```bash
uv sync --frozen
docker build -f docker/Dockerfile.multilang -t slb-multilang:2027 .
docker build --build-arg INSTALL_CODEX=1 -f docker/Dockerfile.contestant -t slb-contestant:2027 .

# Check an OSS task. The trusted scenario oracle runs locally.
task=examples/tasks_v3_0/a30_oss_redis_async_cluster_smigrated_reset
uv run --frozen slb verify-a-gt --task "$task" --sandbox docker
uv run --frozen slb export --task "$task" --track A1 --out ../bench-eval-vault/examples/a1
uv run --frozen slb export --task "$task" --track A2 --out ../bench-eval-vault/examples/a2
uv run --frozen slb grade --task "$task" --track A2 --sandbox docker \
  --candidate "$task/ground_truth.patch" --out ../bench-eval-vault/examples/a2.json

# Preview a dual-container run without invoking a model.
uv run --frozen slb run --dry-run \
  --tasks-dir examples/tasks_v3_0 \
  --snapshot examples/snapshots/v2027.03.0_delta.public.json \
  --out ../bench-eval-vault/my-delta \
  --tracks B C A1 A2 --track-a-joint --track-c-joint \
  --sandbox docker --contestant-sandbox docker --require-official \
  --contestant-env OPENAI_API_KEY --model gpt-6.3-astra --harness codex-exec \
  --contestant-cmd '["python3","/opt/slb-harnesses/codex_contestant.py","--export-dir","{export_dir}","--output","{output_path}","--track","{track}","--profile","{profile}","--sandbox","bypass"]'
```

For a live run, choose an available model, set the provider variable in the environment and remove `--dry-run` from the **delta command above**, not the preview with `false`. For another suite, change both the task root and the snapshot, choose a fresh output directory, and use the same snapshot when summarizing. The inner Codex setting shown here applies only inside the dedicated contestant container.

The DSH headless adapter supports `--no-subagents` for a per-invocation restriction on native delegation tools. It reads usage from linked sessions in the same task workspace. Record any change in tool availability alongside the model, effort and client version. The v3 scorecard discloses such a change on the 1017 row.

After the run, verify the full roster with the same joint settings.

```bash
uv run --frozen slb summarize \
  --reports ../bench-eval-vault/my-delta/reports \
  --snapshot examples/snapshots/v2027.03.0_delta.public.json \
  --tracks B C A1 A2 --track-a-joint --track-c-joint \
  --require-content-digest --require-official --knowledge-cutoff 2026-10-01 \
  --out ../bench-eval-vault/my-delta/verified.json
```


## Inspect the results

`uv run --frozen python scripts/audit_discrimination.py` compares only the v3
tasks with results from every configuration. It reads the checked-in
[scorecard](web/src/data/v3Results.json); no private archive or model is required.
For repeated trials, see the [independent replication protocol](docs/discrimination.md). For your own reports, see `slb summarize --help`, `slb profile --help` and
`slb audit-stats --help`.

From `web/`, run `npm ci`, `npm run check:tasks`, then `npm run build` or
`npm run dev`. The site uses checked-in data. Refreshing the data is separate:
`sync:delta` needs the local archive, and `sync:costs` contacts pricing services.
Historical cost figures are estimates, not invoices.

For a reproducible comparison, report the snapshot digest **and** the Git commit,
the exact model, client version, tool permissions, effort, timeout, number of
attempts and isolation mode. A grader revision can change independently of the
task content. A failed client call is not a wrong answer; a completed invocation
that submits nothing is invalid. Compare configurations on shared coverage.
To report a discrepancy, include a minimal public example, expected and observed
behavior and those settings. Do not upload session logs, credentials or private tasks.

For embedded upstream projects, see the task's `task.json` and license file in
its bundled Git tree at the base commit. No upstream endorsement is implied.

- [Previous cohort](docs/pilot_report_v2027.02.0.md), [reliability audit](docs/psychometric_audit_v2027.02.0.md), [holdout and repeated trials](docs/private_holdout_and_pass3_report_v2027.02.0.md)
- Earlier releases: [v2027.01.0](docs/pilot_report_v2027.01.0.md), [v2026.12.1](docs/pilot_report_v2026.12.1.md)
- [Human comparison protocol](docs/HUMAN_BASELINE_PROTOCOL.md)

## License

Original StateLogic-Bench code, problem statements and documentation are under
[MIT](LICENSE). Upstream software, derived material and third-party dependencies
retain their own terms. See [third-party notices](docs/THIRD_PARTY.md).
