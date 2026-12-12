# Design evidence (not exported)

The task was composed on 2026-12-12 (`origin_date`). This is not the date of an
upstream fix. The scenario combines several distinct pieces of engineering evidence:

- [Figma's multiplayer design, 2019-10-16](https://www.figma.com/blog/how-figmas-multiplayer-technology-works/)
  describes reconnecting after offline edits, a hierarchy of layers, parent
  conflicts and collaborative undo. Figma uses a server; this exercise does not
  require its ordering policy.
- [Kleppmann et al., 2021-10-07](https://martin.kleppmann.com/2021/10/07/crdt-tree-move-operation.html)
  demonstrate failures of simultaneous moves in Google Drive and Dropbox. Each
  local move can be legal yet their union can contain a cycle.
- [Excalidraw #6927, opened 2023-08-24](https://github.com/excalidraw/excalidraw/issues/6927)
  records the request for personal rather than global multiplayer undo.
  [Aquamarine, CHI 2015](https://www.cs.cmu.edu/~NatProg/papers/pn2296-myers-preprint.pdf)
  explores selectively omitting operations from painting history.

The product choice here is selective history for nested storyboard frames, not
a claim about any one product. The durable record store handles transport; the
candidate decides what to replicate, how to keep a causally complete view, how
to resolve concurrent nesting, and how to preserve the artist's selection.
The checker observes only the UI and envelope deliveries. It considers all legal
causal drop orders, never a particular tie break or wire representation.
