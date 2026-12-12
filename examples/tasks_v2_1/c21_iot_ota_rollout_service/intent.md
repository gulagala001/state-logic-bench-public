# Make firmware rollouts safe to leave running

We roll out firmware in stages because a bad image can take a fleet offline.
Keep the prototype's HTTP interface and launch options so the console still
works. An operator chooses a fleet, a version, and an ordered list of devices.
Once accepted, work through the list and show progress and receipts by device.

If the console retries a create with the same rollout ID and plan, it should
get the same rollout back. Don't let a reused ID quietly change the plan.
Reject invalid plans without starting any installs.

A brief gateway outage should be retryable, not counted as a broken device.
A definitive install failure counts once. Keep a running failure total, and
pause before sending to more devices if failures exceed the stage's allowance.
If we choose to resume after that automatic stop, give the next stage a fresh
allowance without losing the earlier failures. A manual pause isn't a reset.

We need to pause, resume, and cancel while an install is underway. Pausing
holds the remaining work; cancelling abandons it for good. An install already
underway may still settle. Don't call it cancelled if it actually flashed,
and don't show a final outcome until you know what happened. Repeating an
operator action or retrying a finished rollout shouldn't undo those decisions.

Don't make another fleet wait to create or read a rollout, or flash its own
devices, just because one fleet is waiting for a slow provisioning gateway.

We sometimes kill the process without shutting it down cleanly. Keep accepted
plans, pause and cancel decisions, and device progress in SQLite at `--db`.
After restart we must still be able to pick up unfinished work. A missing
reply doesn't mean nothing flashed: use the gateway's retry support to settle
an uncertain install. Once a device is known to have flashed for a rollout,
never send that install again, even if the console retries after a restart.
