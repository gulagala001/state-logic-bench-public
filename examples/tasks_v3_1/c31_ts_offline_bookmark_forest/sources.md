# Maintainer notes (not exported)

The task origin is the date of this original composite exercise, 2026-12-12, **not**
the discovery date of the underlying sync problems.

- [Firefox Nightly, 2018-05-14: Deep Dive: New bookmark sync in Nightly](https://blog.nightly.mozilla.org/2018/05/14/deep-dive-new-bookmark-sync-in-nightly/)
  describes partial tree transfers and conflicting changes on disconnected clients.
  [Mozilla bug 1440518](https://bugzilla.mozilla.org/show_bug.cgi?id=1440518)
  documents the loss of new children on deletion of their containing folder.
- [Kleppmann, Mulligan, Gomes & Beresford, October 2021](https://martin.kleppmann.com/2021/10/07/crdt-tree-move-operation.html)
  study the difficulty of moving subtrees concurrently without creating cycles or losing convergence.

This is not a reimplementation of Firefox's protocol. It adds reversible trash, causal packet
relay and restartable independent peers. Order of siblings is outside the contract.
The SQLite reference replays a deterministic topological history and skips cycle-forming moves.
The atomic file reference elects per-field winners and builds a compatible parent forest from
ranked move proposals. The two can produce different legal winners. The verifier compares peers
running the same solution, not their conflict outcomes against a particular reference.
