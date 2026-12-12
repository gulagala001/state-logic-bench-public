# A2 — Scheduled jobs stop running after a brief job-store outage

I run recurring jobs with APScheduler's `AsyncIOScheduler` and a persistent job
store. When the database connection drops briefly while the scheduler is
handling a scheduled run, that run can still execute, but later runs never
start. The scheduler still reports that it's running, and the database can be
healthy again for a long time without another job firing. Adding an unrelated
job gets things moving again.

I expect the failure to be visible in the logs and scheduled jobs to keep
running once the store recovers, without restarting the scheduler or changing
any jobs. Normal scheduling and pausing should still work.

Submit a unified diff against the supplied checkout.
