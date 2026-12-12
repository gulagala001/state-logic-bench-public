# Keep a shared notebook editable on the train

Two colleagues can change different sections of a notebook before either sees the other's work. Both changes must survive. An edit replaces the whole text of a named section; the notebook starts empty. When replacements race on the same section, resolve them to one of those versions. Everyone who is online must eventually see exactly the same notebook.

Losing the connection must not disable the editor. Show local changes to the author immediately, even offline, and let connected colleagues keep working. After reconnection, reconcile without manual intervention, within bounded virtual time. Old packets, missing packets and retries must not corrupt the notebook or prevent the next change. A repeated user action with the same `op_id` is the same gesture, not another edit or another press of Undo.

Undo takes back this author's latest remaining edit, not a colleague's change. Undoing a creation can remove its section. Redo restores the undone edit when still applicable; a fresh edit discards that author's redo history. Neither button should damage unrelated text, including when used offline or when someone else has since edited the same section.

Implement `CollabSyncSystem(world, client_id, client_ids)` in `solution.py` using the standard library. Each address has its own instance and private memory; `client_ids` is the tuple of editor addresses. An additional always-connected address `"hub"` runs the same class if your design needs a shared service. All addresses start online. Actions and connectivity changes go to the affected instance; clock ticks reach every instance, even offline.

Use only the ports in `contract.py`. Publish only your own editor's view. Communicate between instances only by sending packets, never via shared memory or the filesystem. Packets carry copies, do not cross a disconnected link, and can arrive late, out of order, more than once, or not at all. Each gesture has a globally unique ID that stays the same on redelivery. After disruption, connected links resume delivering traffic. Your message format, conflict policy and coordination mechanism are yours to design.
