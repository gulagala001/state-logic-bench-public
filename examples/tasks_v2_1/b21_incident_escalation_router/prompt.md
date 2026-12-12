# Make the on-call page count

Implement `IncidentRouter` in `solution.py`. A responder must be able to trust that a page needs attention and that unanswered incidents won't disappear in a noisy shift.

**Monitoring.** Group a storm of `firing` signals for the same service and fingerprint into one live incident, even when the signals carry different event IDs. Retrying an `event_id` must never repeat its effects. A `resolved` signal closes that incident. New firing after resolution must still reach on-call; old delivery retries must not reopen or close a newer occurrence.

**Paging.** Page the current primary promptly. If nobody acknowledges, escalate to secondary and then manager, allowing time to respond between tiers. Choose your own bounded escalation policy. Don't repeat a tier just because another alert, clock tick, or shift change arrived. At each page use the current roster for that service, not the roster from when the incident began.

**Responders.** An `ack` stops escalation. A responder can `snooze` an acknowledged incident for the requested positive duration, capped by a sensible maximum. When snooze expires, if the incident is still live, notify the current owner or current on-call once without restarting unacknowledged escalation. A responder can also `resolve` an incident. Replays of an `action_id` must not apply twice. Competing actions and monitoring updates must not cause pages after closure or disrupt unrelated incidents.

**Dashboard.** Publish a live-only snapshot through `emit_incident_view`. Each row has `service` and `fingerprint`; add any other useful information you design. Use the same incident key in the snapshot, pages, and responder actions.

**Boundary.** Use only the standard library and `contract.py`. The world supplies the initial primary, secondary, and manager for each service, later shift changes, and monotonic virtual time. Callbacks arrive in delivery order, possibly at the same instant or several between ticks. Use that order for races; don't use real time or inspect the backend. The coordination mechanism and notification wording are yours to design.
