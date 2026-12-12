# Engineering anchors

- [Google Calendar: recurring events](https://developers.google.com/workspace/calendar/api/guides/recurringevents)
  distinguishes a series from individual exceptions, including cancellation and the original
  start used to identify an instance even after a move.
- [RFC 5545 §3.8.4.4](https://datatracker.ietf.org/doc/html/rfc5545#section-3.8.4.4)
  (September 2009) defines recurrence identity and the ordering of a range change.
  [§3.3.10](https://datatracker.ietf.org/doc/html/rfc5545#section-3.3.10) excludes
  nonexistent dates from the count.
- [Nextcloud Tasks #3227](https://github.com/nextcloud/tasks/issues/3227)
  (reported 2026-08-04) describes how completing a single recurring task affected
  every future instance. The failure mode is loss of scope, not a claim that the
  calendar services use the same implementation.

This is an original all-day editor task authored 2026-12-12, not a claim these
behaviors were first documented that day. We choose a narrow civil-date subset.
Overlapping-edit conflict detection, persistent exceptions, undoing an exception
and replacing previous future edits are product choices here, not Google API
compatibility requirements. A future edit and restoring an exception must commute
only when their original slots are disjoint.

Two designs: A snapshots materialized occurrence cells, tracking each cell's last edit.
B records immutable decisions and interprets the applicable history at read time.
The hidden tests observe only the client protocol before and after real process loss.
