# What survives the upgrade? / 升级之后，上个版本的承诺还算数吗？

**The unit is one installed project, not a test or a ticket.** A month of
calendar time is not a unit of software change. Compress an operating history
into releases, leave receipts in the hands of clients and change the rules.
This is a test of specific maintenance outcomes, not a prediction of six
months' reliability or an architectural style contest.

## Why the old score is insufficient

SLB v3 can already catch a lost acknowledgement, a concurrency bug and a
regression in an OSS repair. A's two independent workspaces measure reading
and fixing, B starts from a need, and C reuses a single submission for three
profiles. **None requires release n+1 to serve a customer created by the
agent's own release n.** Repeating the static tasks more precisely estimates
a different quantity.

The [original results](../../web/src/data/v3Results.json) illustrate why we
retain the strict verdict **and** preserve the failure mechanism. On the Zod
task all five configurations missed joint credit. Four had passed the
independent understanding part and one had not. On the scheduler task one
submission passed normal and concurrent service but failed recovery. Counting
test assertions as fractional points would let a destructive failure hide
behind many easy successes. Conversely, zero credit alone loses the needed
diagnosis. Neither example establishes a stable model effect.

## Alternatives considered

| Design | Valuable signal | What it cannot isolate on its own |
|---|---|---|
| Independent single-ticket repairs or one release-sized task, as in [SWE-EVO](https://arxiv.org/abs/2512.18470) | Scope, coordination, known regressions | Previous design decisions and customer data may never enter the next trial. |
| Sequential work in one repo, inspired by [ChainSWE](https://arxiv.org/abs/2607.02606) and [SWE-CI](https://arxiv.org/abs/2603.03823) | Compounding changes and regression | Recreating every fixture with the latest build can silently migrate away the problem. |
| Two inherited code histories, as in [SWE-Maintain](https://arxiv.org/abs/2610.14768) | Whether agent-written history changes later outcomes | A different codebase also changes today's implementation. It is not the same-binary data-history contrast. |
| Live operations and faults, as in [SRE-Marathon](https://arxiv.org/abs/2609.33023) | Intervention on persistent deployments | Operating a live service is complementary to implementing new features under a revised product contract. |
| **Installed history + rebuilt twin + isolated promise checks** | Same submitted code, different inherited state, real external clients, visible old harm | Needs domain-specific customer oracles. Does not identify latent architectural quality or blame all differences on technical debt. |

These are design tradeoffs, not claims that no earlier benchmark combines them.
A later study can cross *inherited code* as well, but it must separate an already
broken prefix from the marginal cost of the next change. This pilot holds the
current code fixed, not the agent's early design choices under intervention.

## What runs

The [upstream base](https://github.com/litements/litequeue/tree/9c146e025fa0017e911968a7660109fd980657db)
is a real Python library with a queue, persisted limits, failed jobs, caller
transactions and read connections. Its [later change](https://github.com/litements/litequeue/commit/44225b1143da12038243a0628c15f5c813481e34)
introduced producer keys and delivery claims. Tickets 1–2 adapt those problems.
Ticket 2 deliberately preserves work in flight with a transition claim of
zero, **not** the upstream policy that requeues old locks. Tickets 3–4 and the
print studio are authored follow-ups. There are no customer records or
claims of a real outage. The [brief](../../examples/continuity/litequeue/BRIEF.md)
is the contract; the reference implementation is not.

1. Upstream writes real SQLite files. Clients retain pending, finished,
   failed and locked orders and a separate full installation.
2. Reveal one request at a time. Preserve the same code, tests, notes and
   earlier requests; use fresh conversations. After each submission, deploy
   before disclosing the next ticket. The next author does not see grader
   files, verdicts or answers. Testers, not authors, own production data.
3. Carry the installed database and customer receipts forward. The clients
   retry after a lost acknowledgement, deliver an old worker result to a
   new owner, hand off work and change retention. One branch of historical
   traffic can be **blocked**; never replace damaged state with reference data.
4. In a separate networkless container, use the **identical source bytes**
   to create a fresh installation and replay the business flow using the
   current API. Compare obligations, not raw UUIDs or timestamps. The twin
   does not retroactively recreate obsolete retention rules. It is a diagnostic
   comparison, not a claim that every difference uniquely identifies a migration.
   Isolated probes also exercise each active customer promise.
5. Check side effects and availability, accepting either legal winner of a race
   consistent with [real-time order](https://jepsen.io/consistency/models/linearizable).
   Record invocation intervals separately; a barrier alone is not proof of
   overlap. Kill the actual writer with an open transaction or after commit
   before client retry. Confirm death and reopen. This is **process failure**,
   not torn pages or power loss. [SQLite's testing practices](https://www.sqlite.org/testing.html)
   motivate both fault cuts and mutation controls; this is not SQLite certification.
6. Bind the contract, judge, starting code, deployed packages and each prior
   installation to digests. Record observable traces. Re-derive verdicts from
   these traces, then rerun archived source in a separate fresh process. Trace
   rejudging and fresh execution catch different defects. Neither is independent
   model regeneration, third-party endorsement or tamper-proof attestation.

## Interpretation

* **Strict delivery** requires every required observation in every release,
  not merely the last working tree. A demonstrated failure vetoes success.
  A missing deployment, broken bridge or environmental interruption cannot
  establish failure or success for the whole project. A verdict only covers
  the declared probes. The local generation environment is not official isolation.
* **Diagnostic vector**: compatibility, identity, availability, ownership,
  concurrency, atomicity, recovery, retention, integrity and actual customer
  continuity. A failed prerequisite may block later observations; blocked is
  not a new failure or an independent task. Critical flags are observable
  harms, not severity weights. Multiple flags can describe one incident.
* **History**: compare the same still-active clean probe on adjacent releases.
  Record PASS→FAIL and FAIL→PASS separately. The worker API and required message
  shape change at release 2, so the pilot conservatively skips that boundary.
  Release 4 explicitly supersedes release-on-prune, not all previous contracts.
  A repair never erases the outage. A defect observed on a previously accepted
  prefix is not proof of a particular internal cause.
* **Cost**: report wall time, input, cache reads and output by ticket. No
  wallet inference from a provider's cache counter. Compare costs only after
  identifying equally successful deliveries under the same goal and limits.
* **Discrimination**: can a silent migration bug, stale worker, incomplete
  handoff or resurrection be distinguished from an alternative correct design?
  These controlled interventions test **instrument sensitivity**, not population
  differences. With one project, even four releases and dozens of probes are
  one project. No ranking, p-value or human-equivalent claim follows. Future
  comparisons must pair on held-out project families and cluster repeated runs;
  agreeing results may simply be ties.

## Referee audit

Our audit uses the visible contract, positive alternatives, deliberate faults,
and an environment-failure path. This addresses the distinction between
undercoverage and overspecific tests discussed in the
[OpenAI coding-evaluation audit](https://openai.com/index/separating-signal-from-noise-coding-evaluations/).

| Potential false signal | Decision and evidence |
|---|---|
| A2 Go expires, but Start returns a harmless envelope | [Corrected](../v31_candidates.md) in candidate R2. A1 explicitly asks for nil; A2 did not. Drive Update, observe alarms and neighboring timers. Retain the original snapshot. |
| Rust buffer ordering is always implementation detail | Not always. The pinned source already has a regression test named `wide_glyph_style_change_clears_trailing_cell_before_repaint`. Clearing a tail after writing a wide glyph can erase it. Retain this behavioral ordering; this is not a blanket certification of every rendering case. |
| Calendar treats a disconnected line as an accepted edit | The exported [wire contract](../../examples/tasks_v3_1/c31_rs_recurring_calendar/starter/src/wire.rs) specifies LF-terminated lines. A partial frame is not a request. Keep the requirement. |
| Loaded host misses a heartbeat | [Legacy lease audit](../v31_candidates.md): measure the observation gap; uncertainty is not a model failure. In this pilot compare mounted bytes before deployment, classify unavailable runtime/storage failures separately and record real overlap. |
| Upstream fixture was already red | The selected base's `test_queue_size` expects six, inconsistent with its own ready-only rule (4 − 1 + 2 = 5). Verified before agent exposure. The [other upstream test](../../examples/continuity/litequeue/base/tests/test_size_semantics.py) and user promise agree. Disclose it in the brief; do not charge it to an agent. |
| Mandatory database layout, exact error wording, migration internals | Grade public methods from outside the container. A row/trigger implementation and a separate bindings/delivery-ledger implementation must both work. The non-scoring upstream check also excludes tests requiring private pop functions, exact claim increments, different legacy semantics, invalid-input policy or exact error prose. |

## Admission rule

Do not enlarge a failing panel. If legitimate alternatives disagree, identify
the missing contract or erroneous oracle, version the instrument and retain
old records. If a harmful variant passes, first add a direct witness for the
customer-visible loss. A clean re-execution by our CI is an environment check;
a separate maintainer's run and downstream usage require separate evidence.
Future blind material must not be reused from the public demonstration.
