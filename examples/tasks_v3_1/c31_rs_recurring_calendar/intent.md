# Edit one meeting without losing the calendar

Finish the team's shared all-day calendar. Keep the starter's tab-separated TCP protocol
(see `src/wire.rs`), `calendar --port PORT --data-dir DIR` and offline, standard-library Cargo build.
DAILY, WEEKLY and MONTHLY series have a fixed count of original slots. Skip nonexistent
month days, don't clamp them. Identify each slot by its original date forever.

ONE moves and renames an instance, CANCEL hides it, RESET removes its exception.
A new single-slot choice replaces the previous one. FUTURE sets the title and day
shift (new date minus original) from that original slot onwards, replacing earlier
plans for that suffix. Keep individual exceptions, including cancellations, above
the plan; resetting reveals the latest plan. A moved meeting can share a day with
another. VIEW shows every visible meeting in the requested half-open range by actual date.

CREATE starts a unique series at revision 1. Each accepted change advances it once.
Reject unknown slots, invalid dates, impossible revisions and duplicate creates without
changing anything. Devices edit from the revision they saw. Accept stale edits exactly
when their original slots are disjoint from every intervening edit, even if a change
was later undone. FUTURE touches the whole suffix, including hidden slots.

Each reply must reflect one coherent revision. A slow client must not stall other users.
After a kill and restart with the same directory, keep acknowledged changes and the
ability to resolve stale edits. An interrupted change may be present or absent, never partial.
