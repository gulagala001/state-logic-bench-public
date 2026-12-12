# Keep build jobs and their published artifacts in sync

Run `job-scheduler --port PORT --data-dir DIR --sink-url HTTP_URL`. Keep the
HTTP interface and build offline with the supplied Cargo dependencies.

- `GET /health` reports readiness. `POST /jobs` takes `idempotency_key`,
  optional `parents` (job IDs), `group` with `group_limit`, and JSON `payload`;
  it returns `job_id`. An identical submission retry is the same job.
- `POST /claim` takes `worker_id` and `lease_ms`. Return JSON null when idle,
  otherwise `job_id`, `fencing_token`, `lease_ms`, and `payload`.
- `POST /jobs/{id}/heartbeat` extends a lease with `worker_id`,
  `fencing_token`, and `lease_ms`. `POST /jobs/{id}/complete` uses the same
  identity and token with JSON `output` instead of `lease_ms`.
- `GET /jobs/{id}` returns `state`, which is `succeeded` only after publish.

Only claim work whose parents succeeded, within the group's live-work limit.
Workers can pause and lose their leases; a new claim must fence off the old one.
An accepted completion still occupies its slot until its output is published.

Publish through the sink's `POST /commits` with `job_id`, `fencing_token`, and
`output`. `GET /commits/{id}` returns those same fields, or 404 if absent.
The sink is irreversible: losing a reply does not mean it failed to commit.

Keep accepted work safe through crashes and torn writes. Recover and finish
pending publications when the sink returns, without waiting for a client retry.
