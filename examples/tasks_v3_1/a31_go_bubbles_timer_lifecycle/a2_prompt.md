# Dashboard countdowns run too fast

A terminal dashboard forwards control messages and clock events to several countdowns.
After the UI starts an already running countdown again, it sometimes loses time twice as fast.
Even on a normally advancing countdown, replaying a later scheduled tick after it has
already been processed can consume another interval and bring the alarm forward.

Make repeated starts harmless. Pausing must stop scheduling, and resuming must restore
one working stream. Once the countdown has begun advancing, consume each subsequent
scheduled tick at most once. Don't restart an expired countdown. Keep independent
timers isolated and preserve normal ticking, toggle and timeout notifications.
