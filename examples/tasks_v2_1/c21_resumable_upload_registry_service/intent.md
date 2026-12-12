# Make artifact uploads safe to resume

Our build workers and customers send large files over unreliable links.
Keep the prototype's HTTP interface and launch options so existing clients
can start an upload, send chunks, check progress, finish, or abandon it.
A new session declares how much data we're expecting and its SHA-256.

Clients need to know where to pick up after a disconnect. Report the exact
byte offset the service has accepted, not bytes it is still receiving.
A chunk belongs at the next offset. If the client resends exactly the same
chunk at its original offset, acknowledge it without writing it again.
Don't let different bytes, overlaps, or gaps change what's been accepted.

Finishing an upload should publish one artifact to our object store gateway.
Don't send it until the full length and checksum match what we were promised.
The store recognizes the same object on a retry and returns its receipt.
An outage should leave a way to try again, without resending all the chunks.
A lost reply doesn't tell us whether the object made it to the store.
Reconcile that uncertainty before claiming an outcome, and keep the confirmed
receipt so subsequent finish requests can return it without publishing again.

We also need to abandon uploads that are no longer wanted and free their
staged bytes. Don't accept more chunks or finish an abandoned session.
A settled upload shouldn't keep a second staged copy of the file around.
If finishing and abandoning collide, report one honest outcome: never tell a
client its upload was abandoned if the artifact went to the store.

The store can take a while on large files. One stalled publish mustn't keep
other clients from sending chunks, checking progress, or publishing their files.
Several finish requests on the same upload must still produce one artifact.

Deployments sometimes kill the process without warning. Keep accepted progress
in the SQLite database at the supplied path, so a partial file can resume from
its last accepted byte. Keep abandoned sessions abandoned and confirmed receipts
available after a restart. Clients must be able to finish interrupted publishes
without leaving extra objects behind, even if the first receipt never came back.
