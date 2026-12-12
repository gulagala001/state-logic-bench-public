# Human approval for consequential agent tool calls

Agents propose actions such as refunds, deployments, and emails. A human must
approve a proposal before the tool runs. Denial is final, and a proposal that
waits too long for approval expires. Concurrent operators cannot both win.

Run `python main.py --port PORT --data-dir DIR --executor-url URL` with FastAPI
and Uvicorn. Serve on loopback; `GET /health` indicates readiness.
`POST /calls` takes `idempotency_key`, `tool`, `arguments` (a JSON object), and
`ttl_seconds` (positive seconds, fractions allowed). An exact replay returns
its current receipt without extending the deadline; reject conflicting reuse.
`POST /calls/{id}/approve` and `/deny` need no body; `GET /calls/{id}` inspects it.
Receipts include `id` and `status`: `pending`, `approved`, `denied`, `expired`,
or `executed`. An executed receipt also includes the executor's `execution_id`.

The executor accepts `POST /execute` with `id`, `tool`, and `arguments` and
uses the call `id` as its idempotency key. `GET /executions/{id}` looks up that
same call. Both return `execution_id` for committed work; a missing lookup is 404.

The executor can be unavailable or lose its reply after performing the action.
Resolve an uncertain dispatch with lookup before retrying; don't send a second
execute for work already found. Report execution only once confirmed.
Keep decisions and receipts across restarts, and pick up approved work without
another operator request, even past its approval deadline. An executor outage
must not stop agents and operators from using the gateway.
