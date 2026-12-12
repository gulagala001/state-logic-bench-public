# Make the local key/value log safe to keep

I use this CLI to record job state on a shared local disk. Keep the starter's
commands and their output conventions. `--dir` selects the store and a new
path should work without an init step. Build with `go build .` and only the Go
standard library; the tool must work on macOS and Linux local filesystems.

A successful write must be there when I reopen the store, even after a process
or machine crash. Keep an append-only write-ahead log in size-limited segments,
with a CRC32 on each record. Use `--segment-bytes` to set the rollover limit:
roll before exceeding it on a nonempty segment, but let a single large record
have a segment to itself. Deleting a key, even an absent key, records its deletion.
`stats` counts the live keys and the segments the store is actually using.

When I run `compact`, keep only the latest live values. Publish the replacement
as one durable switch of the manifest, then reclaim obsolete files. A deleted
key must not reappear, even if compaction is interrupted. Overlapping commands
from several processes must not lose acknowledged writes or expose inconsistent
state. A worker dying must not strand the store or leave temporary files piling up.

Reopening after a torn write should drop only an incomplete active tail, without
losing any earlier records. `verify` should report a healthy recovered store,
not pass off corruption in a complete record or a sealed segment as an empty
or healthy store. Errors go to stderr and have a nonzero exit status.

Keep the starter's opt-in pause interface for crash drills. Pause for the requested
interval and announce the selected stage on stderr with `paused STAGE`. `locked`
is just after getting exclusive access; `append` is after writing part of a
record; `compact-data` is while writing the replacement data, `compact-publish`
after staging the manifest but before switching it, and `compact-reclaim` after
the durable switch but before reclaiming old data. These hooks are off by default.
