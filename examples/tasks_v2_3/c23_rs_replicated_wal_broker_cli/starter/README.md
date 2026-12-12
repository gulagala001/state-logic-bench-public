# Replicated spool prototype

From this directory, `cargo build --offline`. Run the resulting `replicated-wal`:

```text
replicated-wal --dir DIR --replica HOST:PORT --epoch N [--segment-bytes BYTES] append TOPIC PARTITION ID BODY
replicated-wal --dir DIR --replica HOST:PORT --epoch N [--segment-bytes BYTES] read TOPIC PARTITION OFFSET
replicated-wal --dir DIR --replica HOST:PORT --epoch N [--segment-bytes BYTES] verify TOPIC PARTITION
replicated-wal --dir DIR --replica HOST:PORT --epoch N [--segment-bytes BYTES] sync TOPIC PARTITION
```

Topics and IDs use ASCII letters, digits, `_` and `-`. Partitions and offsets
are nonnegative integers (partition fits in `u32`, offset in `u64`); epochs are
positive `u64`s. `BODY` is a single UTF-8 argument (quote it for the shell).
`append` prints the decimal offset on success. `read` prints one
`OFFSET ID HEX` line per visible record, starting at the requested offset.
Use lowercase hex for body bytes, or `-` for empty bytes. Offsets start at 0.
`verify` checks a single local partition; `sync` catches that partition up.
Read and verify work offline and don't change the writer generation.
The segment size target defaults to 4096 bytes; roll to a new segment rather
than split a record that doesn't fit. A large record may have its own segment.
Local segment files have a `.wal` suffix so operators can identify them.

## Existing replica interface

The replica is a separate TCP service: one newline-terminated request and reply
per connection, with space-separated ASCII fields. Use the same topic,
partition, ID and body encoding as the CLI.

| Request | Reply |
| --- | --- |
| `FENCE TOPIC PARTITION EPOCH` | `OK` installs or reuses that epoch; `STALE` for a lower one. |
| `STATE TOPIC PARTITION` | `STATE EPOCH NEXT` reports the current epoch and next offset; both start at 0. |
| `GET TOPIC PARTITION OFFSET` | `RECORD ID HEX`, or `MISSING`. |
| `PUT TOPIC PARTITION EPOCH OFFSET ID HEX` | `OK` for a new record at the next offset or an exact replay; `STALE` unless the epoch matches; `CONFLICT` for a gap, a different record at that offset or an ID already used at another offset. |

The replica retains accepted records and its current epoch across disconnects.
A reply may fail independently of whether the operation took effect.
