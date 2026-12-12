# Keep my bookmarks when devices disagree

Finish the offline bookmark library. Each device runs its own copy; even the phone can relay
a laptop's changes before it has the whole history. No central server or shared directory.
Use Node 24 built-ins: `node src/cli.ts --port PORT --data-dir DIR` on loopback, `GET /health` for readiness.
Keep the JSON shapes in the starter. `POST /sync` imports a packet, `GET /sync` exports all accepted
edits once, and `GET /library` returns the current flat list, including items in the trash.
The permanent folder `root` is implicit. An add without a URL creates a folder. Names and URLs need not be unique.

An edit's `after` lists causal predecessors, not necessarily on the same device. Valid edits form a DAG
and refer to items and folders created in their past. Adds use fresh item IDs. Packets may overlap,
arrive backwards or race. Keep incomplete histories, but don't show an edit until its whole past
has arrived. Show ready edits immediately; gaps and stalled uploads must not block unrelated work.
Exact retries are harmless. Reject reuse of an edit ID with different contents (4xx).
Import a packet all or nothing, including across crashes. A successful response (2xx) must survive restart.

Devices with the same edits must agree, regardless of arrival order. Later edits supersede their
predecessors on the same field. Merge independent changes. For concurrent alternatives choose a
consistent winner. Preserve compatible moves; if two folders move inside one another, honor one move
without dropping either folder or any of its children. Never show cycles, orphans or duplicate items.
Trash affects only the named item. Keep each item's place, but display its nearest untrashed ancestor
as parent, even in the trash. Restoring a folder brings its contents back beneath it unless moved away.
Renaming or moving an item doesn't untrash it. Only an explicit restore does.
