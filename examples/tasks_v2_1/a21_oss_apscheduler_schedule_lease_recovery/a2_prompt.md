# A2 — A schedule is skipped after a scheduler is killed

I'm running APScheduler with a persistent datastore. I have one task
scheduled every minute and another that runs daily. If I kill the scheduler
while it holds the minute schedule and bring up a replacement with a different
identity, the replacement can ignore the minute schedule and sleep until the
next daily run.

The minute schedule stays stuck even after the old lease has expired and
housekeeping has run. Orphaned jobs are dealt with, but the orphaned schedule
still doesn't fire.

I expect the replacement to recover the overdue schedule after its lease
expires, without waiting for an unrelated daily run. A schedule still held
under a valid lease by another instance should remain protected.

Submit a unified diff against the supplied checkout.
