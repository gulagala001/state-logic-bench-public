# Saga coordinator provenance (grader-side; not part of the contestant export)

Public sources checked live on 2026-11-27.

## Workflow failure reports

- **Cancellation racing completion.** [Temporal Go SDK #2512](https://github.com/temporalio/sdk-go/issues/2512)
  reproduces an Activity completing before a pending cancellation is sent. A
  custom Activity ID causes the stale cancellation command to survive and the
  server to reject the Workflow Task. [Uber Cadence #1513](https://github.com/cadence-workflow/cadence/issues/1513)
  reports a different boundary failure: an immediate Activity cancellation was
  recorded without waking the decider, so the workflow could get stuck.
- **Work completed, result not observed.** In [Temporal Go SDK #480](https://github.com/temporalio/sdk-go/issues/480),
  the reporter shows work returning during worker shutdown while the workflow
  still waits for its result; a maintainer confirms the reproduction.
  [Uber Cadence #3086](https://github.com/cadence-workflow/cadence/issues/3086)
  reports a parent stuck waiting after its child had been marked completed
  following a worker restart. [Temporal Server #4151](https://github.com/temporalio/temporal/issues/4151)
  describes a timeout or worker interruption during handoff of an async
  completion token to an external service, and possible duplicate handoffs on
  retry. [Stripe's idempotency engineering note](https://stripe.com/blog/idempotency)
  covers the separate business effect: a lost response can leave a client
  unsure whether a payment mutation took effect.
- **Compensation and the point of no return.** [Temporal Java SDK #305](https://github.com/temporalio/sdk-java/issues/305)
  identifies why saga compensations do not run in an already-cancelled scope.
  [Temporal's compensation guide](https://temporal.io/blog/compensating-actions-part-of-a-complete-breakfast-with-sagas)
  explains the different problem of timing out *after* a side effect that
  would need undoing. In [Temporal Server #8901](https://github.com/temporalio/temporal/issues/8901),
  a reporter describes a workflow-level retry reattempting creation of an
  external case record that other teams already depend on and cannot safely
  delete.
- **Human repair.** [Temporal Server #987](https://github.com/temporalio/temporal/issues/987)
  requests a way to force-complete a persistently failing Activity without
  restarting the workflow, including when it is in retry backoff. A [Temporal
  support thread](https://community.temporal.io/t/restart-workflow-from-a-failed-activity/5116)
  describes engineers wanting to authorize retries after correcting persistent
  failures in external services rather than blindly retrying on a timer. These
  are not reports of the exercise's case protocol.

## Cross-border operations and adaptation

[Temporal's Maersk case study](https://temporal.io/resources/case-studies/maersk)
reports that outages in downstream payment-flow services complicated retries,
delayed some shipments, and left support staff manually checking payment
steps. It separately describes cross-border booking workflows lasting days to
weeks, including human document uploads. This is a vendor case study, not an
incident postmortem. [Maersk's own Spot amendment FAQ](https://www.maersk.com/support/faqs/can-maersk-spot-booking-be-amended)
shows that real booking changes are subject to vessel availability, deadlines,
and possible charge or fee changes; it does not establish a universal
irreversible milestone.

This is an incident-informed Track B design task, not a reproduction or patch
for Temporal, Cadence, or Maersk. An ordered itinerary with at most one
irreversible step, ticketed receipts and lookups, and case-scoped retry,
waiver, and manual attestation are benchmark abstractions. The task retains
concurrent bookings and partial external effects but replaces real partner
APIs, persistence and elapsed time with a black-box event/effect port and
virtual time. It does not claim to test production durability or throughput.
The private NDJSON bridge replaces the coordinator on `init`, passes `event`
to `Handle`, and returns only `effects` (`[]` for no effects). Errors fail the
process on stderr; the bridge does not simulate partners or inspect state.

## Benchmark selection methodology

- [Terminal-Bench 4.1](https://www.tbench.ai/leaderboard/terminal-bench/4.1)
  showed a leading public resolution rate of 71.2% at this check. Its
  [4.1 release notes](https://www.tbench.ai/news/terminal-bench-4-1) document
  running untrusted code separately from grading and fixing verifier
  assumptions that rejected valid solutions. We take the separation of
  executable behavior from grading logic, not its terminal task format.
- The live [SWE-bench Pro public leaderboard](https://labs.scale.com/leaderboard/swe_bench_pro)
  showed a leading listed result of 61.50%. Its mix of long-horizon work in
  business applications, B2B services, and developer tools supports sampling
  workflow coordination as a real engineering domain and retaining ambiguity
  without making the public boundary ambiguous.
- [FeatureBench](https://arxiv.org/abs/2602.10975) reports 11.0% for Claude 4.5
  Opus in its published evaluation of end-to-end feature development. Its
  executable checks for both the target capability and unaffected behavior
  reinforce testing independent bookings alongside fault handling.

These results apply only to those suites and are not difficulty measurements
for this exercise. The task was selected for the operational failure modes
above, not because a model failed a blind run.
