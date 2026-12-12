# A2 — Async Redis Cluster after slot migration

Once a slot migration finishes, an application sometimes finds that a connection
it was already using still has the maintenance timeout, even when its node stayed
online and kept serving requests.

When a migration retires a node, operators also see `XREAD` fail trying to
contact the old endpoint, although ordinary key reads on the new topology work.

Repair the async cluster client so applications can continue on the live topology
with their configured timeouts. Preserve normal behavior while maintenance is
still in progress and on connections unaffected by it.
