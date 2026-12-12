# Keep a versioned storage engine available while it compacts
Build the arbiter in `src/lib.rs` for an LSM storage engine whose writes arrive as flushes and whose tables are merged by background workers.
A long transaction must keep reading the committed view it opened, even while other clients overwrite or delete the same keys.
A deletion must not turn back into an old value just because the table carrying its tombstone gets merged before a deeper table.
A client may go silent without saying goodbye. Its abandoned view must not pin disk space forever, but a slow client that's still reading or checking in must not lose its view.
Hot writes can fill the flush tier faster than compaction can drain it. Apply backpressure rather than running out of room, and resume writes once there's room again.
Healthy point and snapshot reads must stay responsive during stalled writes and slow merges. Independent ranges should still make progress together when workers are available.
Occasionally an operator needs maintenance on a range ahead of the normal queue, even if slower work has already occupied the workers.
A merge may fail after writing a file, or may be stopped and still report back after its replacement has finished. Repeated deliveries are possible too.
Never publish obsolete work, remove a file still in use, or leave disk space stranded by discarded work. Reclaim obsolete history once no view needs it.
The storage, worker, and virtual clock boundary is in `src/contract.rs`; use Rust's standard library only.
