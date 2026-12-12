# Keep a shared document usable when editors go offline
Build the collaboration mechanism for a document made of editable text blocks. Each browser must show its own edits immediately, even with no connection.
People first open the shared document online; after that, closing a connection does not close their working copy.
When people reconnect, their shared copies must agree without losing one person's lawful changes just because someone else worked in the same place.
An owner can change access while another browser is away. Viewers can follow the shared document but cannot change it; removed members must not receive new shared content.
The service's acceptance of a change, not a browser's clock or a lost acknowledgment, determines whether it made it into the shared document before access was cut.
Keep work not accepted before a loss of write access available in a private working copy; it must not quietly join the shared document, even if the person is invited back later.
If access was never interrupted, being offline is not a reason to lose edits. A returned editor must also be able to make new shared changes without publishing the old private work.
Undo and redo are personal: people can retrace their own work, including in their private copies, without rolling back a colleague's changes.
Neither undo nor redo gives an editor a way around a loss of write access, and a fresh invitation must not publish actions made in the meantime.
Connections may fail in one direction, lose or repeat deliveries, and deliver old messages after new ones. Browser clocks can jump; a member who never returns must not hold up everyone else.
Implement `Merger` in `solution.ts` using Node 24's native TypeScript and standard library. `contract.ts` describes the browsers, the service, and what the host can observe.
