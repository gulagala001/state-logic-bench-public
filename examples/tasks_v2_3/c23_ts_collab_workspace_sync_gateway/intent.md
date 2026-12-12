# Keep our workspace in sync

People edit the same document from several devices, sometimes offline for hours.
Make the prototype a gateway they can trust when they reconnect. Devices use
`node cli.ts`; keep the commands and the audit adapter's wire format working.

A push carries a whole batch of block edits against the version the device saw.
The batch lands together, or the device catches up with `pull` and tries again.
A lost receipt isn't a second edit: retry the same request ID with the same
base and edits. Don't let that ID stand for different work.

The actor is the identity supplied by our trusted workspace front end.
An owner's removal cuts off both pushes and pulls from that member, including
old syncs trickling in over stdin. Changes accepted before removal still count.
A device that's still a member must be able to pick up from its last version.

`run` sends committed revisions to the `AUDIT_URL` service for audit and search.
Both edits and removals belong there, in document order and without duplicates.
A slow or briefly unavailable index must not stall unrelated documents.
Support the owner's `--wait-index` option when a removal needs an index receipt.

Workers may share `WORKSPACE_DIR` and can fail or pause without warning.
Keep acknowledged history, including removals, and catch up the index on restart.
Keep the document change files readable by maintenance tools; an interrupted
write can leave the final line unfinished, but must not cost anyone good edits.
