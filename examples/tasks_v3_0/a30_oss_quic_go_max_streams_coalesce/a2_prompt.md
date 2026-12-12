# A2 — Redundant stream-credit traffic

When many short peer-initiated streams finish together, a quic-go server can advertise several different MAX_STREAMS limits for the same direction in a single packet. With packet loss, captures also show older limits being sent again after more credit has become available.

Repair this behavior. The peer should receive the current allowance for each stream direction without obsolete advertisements. A peer that misses the current allowance must still be able to learn it after loss. Preserve existing stream-credit and packet-size semantics.
