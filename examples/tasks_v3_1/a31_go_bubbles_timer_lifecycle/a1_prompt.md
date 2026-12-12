# Countdown drift in a terminal dashboard

A panel can show several countdowns. An active countdown sometimes speeds up
after a burst of controls. Re-delivered callbacks also take extra time off the clock.
Trace the pinned version in workspace/. For every schedule in a1_scenarios.json predict
what the public model actually does, and whether that behavior violates the stated contract.

Submit a1_submission.json matching a1_schema.json. Include one offline Go test in
timer/slb_repro_test.go (package timer_test), TestSLBTimerReplay. Exercise the public
component with actual commands, without reading source or repository state. Assert healthy
behavior so the test fails on the supplied version and passes on a repaired version.
