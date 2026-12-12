# Compact a segmented log without stopping its readers

An edge database appends updates to a segmented log while clients scan consistent snapshots. A slow scan must not block writes or make unrelated files pile up. [SQLite WAL checkpoint starvation](https://www.sqlite.org/wal.html#checkpointing) is a real example of the tension between reading old data and reclaiming disk space.

The world starts with an empty writable head. Each fresh put or delete appends one record there (a delete has no value); the world numbers records in write order. Rotation seals a nonempty head and opens an empty one. Compaction may copy existing records verbatim into new sealed segments and remove sealed segments, but never rewrites or rotates the head. At every step, the newest resident record per key must represent the current contents. Deletes must not bring older values back during reclamation.

Opening a reader returns the resident segment IDs backing its view: every visible value must have its exact version on at least one of those segments. Keep every declared segment resident until that reader closes or expires. A read sees the value at open, even if the key was absent then or its segment has since grown. Different readers can see different versions. Reader IDs are unique; a read of an unavailable reader returns `Gone`.

Virtual time starts at zero and advances only with `Clock`. A reader expires at its last activity plus the supplied lease duration. Opening and live reads (including misses) count as activity. A client can crash without sending a close; do not rely on further messages from it. Event IDs are unique for fresh deliveries and carry no ordering. Redelivery of an event ID must have no effect, including no extra write, rotation or lease renewal; its reply is ignored.

Writes and rotation continue under readers. With regular compaction ticks, reclaim unrelated obsolete history even while a reader stays active. After rotation and reader cleanup, continued ticks with no new writes should leave only a small set of files and no obsolete records, including unneeded tombstones.

Use the world in `src/contract.rs` for all log storage; no real timers or out-of-band I/O. Use only the Rust standard library.
Export `contract` and `Compactor` from `src/lib.rs`, with `Compactor::new(lease_ticks: u64)` and `step(&mut self, id: u64, event: Event, world: &mut dyn World) -> Reply`. Opening returns `Opened`, reads return `Value` or `Gone`, and other fresh events return `Idle`.
