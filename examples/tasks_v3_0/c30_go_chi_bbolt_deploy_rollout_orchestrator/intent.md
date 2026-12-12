# Make canary rollouts safe to operate

A release starts at its first traffic percentage and only moves one stage at a time.
Only the latest health report received by the server after the current stage applied
can authorize its next promotion, and only if it is healthy.
At 100% the target becomes the new baseline; abort before then must restore the old one.
Don’t accept a competing rollout for a service until the current one settles, including
its rollback. You can abort while a non-final stage apply is in flight; a successful
abort owns that rollback, and no delayed promotion may undo it.

Keep acknowledged work across hard restarts and resume it without another operator call.
A cluster outage or stuck apply must not block work on another service. A lost apply reply
may or may not mean the change landed; recover from cluster state without reposting a
change already recorded there.

Run with `--port`, `--data-dir`, and `--cluster-url`; `GET /health` reports readiness.
`POST /rollouts` takes `rollout_id`, `service`, `target_version`, and ascending `stages`
(percentages ending at 100). An exact repeat identifies the same rollout.
`GET /rollouts/{id}` adds `status` and applied `percent` to those fields (`active`,
`completed`, `aborted` for settled states). Writes may finish applying asynchronously.
`POST /rollouts/{id}/health` takes `healthy` (boolean); `/promote` and `/abort` take no body.

The cluster serves `GET /state/{service}` and `POST /apply` with `service`, `rollout_id`,
`stable_version`, `target_version`, `percent`, `revision`, and `idempotency_key`.
An untouched service has a baseline version, zero revision and percent, and empty IDs/target.
Apply with the rollout's original baseline; rollback uses zero percent and an empty target.
Use increasing revisions per service and a distinct idempotency key for each change.
