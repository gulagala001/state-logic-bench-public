# Make the migration runner safe for shared deployments

The prototype works when I run one schema change by hand. Our CI jobs need
it to work against several named databases, sometimes at the same time.
Keep the prototype's HTTP routes and launch options so we can use the same
clients to submit a migration and read a database's ordered history.

Each submission has a positive version number, a script, and the checksum
from our release manifest. Once a version has applied, submitting its
checksum again should succeed without sending the script to the gateway.
If the checksum differs, tell us the applied script has drifted and leave
both the history and the target database alone.

Versions rise within each database, but they don't have to be consecutive.
Don't let a lower version slip in ahead of a change already underway or
applied. If a version still hasn't applied after an attempt, turn later
versions away. Jobs on the same database mustn't run DDL in parallel.

A temporary gateway outage should leave the migration eligible for retry.
If the gateway definitively rejects a script, show the failure in history
and let us correct that version with a new checksum and script, then retry.
Don't replace a script while its original outcome is still in doubt.

A connection may close even though the gateway made the schema change.
The gateway recognizes repeat submissions of the same migration and can
return the original receipt. Don't mark a change applied on a missing reply,
and don't apply the DDL twice just because we didn't see the first receipt.

A slow schema change mustn't keep jobs from applying changes to another
named database or reading that database's history.

We sometimes lose the runner process without warning during a deployment.
Keep registered versions, checksums, and progress in SQLite at `--db`.
After a restart we need to see our history and be able to retry unfinished
work without redoing completed changes or claiming anything that didn't run.
