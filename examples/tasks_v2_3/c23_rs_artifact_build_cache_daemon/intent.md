# Keep a build cache useful when the remote is slow or down

Builds on this host share binary artifacts. Keep the starter's `artifact-cache`
CLI, local HTTP and remote wire formats, and interactive `gc --review` workflow.
The program must build offline with Cargo and only the Rust standard library.

A successful PUT is a durable local hit even while the remote is down. An exact
retry is fine; a key must not silently change to a different artifact. A bad
checksum or interrupted PUT must not publish a hit. A key that never published
and is absent remotely should return not found.

Prefer local reads, and check integrity before sending any bytes. A damaged
copy can be repaired from the remote, but must never pass for a valid artifact.
Store payloads as raw bytes. Stream large uploads to disk, and share identical
payloads across keys rather than paying for each copy separately.

Accepted uploads should reach the remote without another client request, even
after a restart. If a reply is lost, reconcile with the remote receipt before
sending again. Daemons sharing a root should avoid duplicate work on the same
key, without letting a slow or stalled transfer hold other keys up.

GC runs separately against the live root. Reclaim abandoned uploads and prefer
cold data, but spare payloads still pinned, being read, or awaiting upload.
Review is a plan, not permission to delete; respect changes while it is open.
