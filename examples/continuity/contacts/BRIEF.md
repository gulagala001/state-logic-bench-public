# A family address book on two devices

You maintain the synchronization engine of vdirsyncer 0.21.0. This is a
production-source slice, not a blank application: the sync engine, SQLite
status, vCard representation, and relevant storage implementations are here.
The two books are owned by other programs. A customer can edit them between
invocations. Your package is installed and used after every ticket. Keep the
tree, tests and engineering notes. A later maintainer sees the code and prior
tickets but not your conversation. Nothing will reset the two books or the
existing status file on an upgrade.

**Boundary.** Python 3.12, standard library. Edit the package in `src/`.
Callers use `await sync(a, b, SqliteStatus(path), conflict_resolution=...)`
and close status when finished; a fresh process may make each call. Status
is a persistent SQLite path per pair. You may add persistent data there or
beside it; never rely on in-memory history, inspect client directories, or
store anything in customer cards except customer data. Both books are
ordinary writable Storage implementations with independent lifetimes.
They may be remote: use only their asynchronous public protocol. A successful
write is externally visible immediately; no cross-book transaction is offered.
An update or delete uses the etag the decision was based on. Do not delete and
recreate an existing card to edit it. Do not rewrite a logically unchanged
card: unnecessary writes invalidate other clients' etags.

**Data.** These accounts use simple UTF-8 VCARD 3.0 contacts. One item per
UID, one uppercase property per unfolded line, name and value separated at
the first colon. BEGIN:VCARD, VERSION:3.0, UID, FN, N, END:VCARD are always
present; also allow optional EMAIL, TEL, NOTE, ORG and X- properties.
No duplicate field names unless a later ticket says so. Names, parameters
and values are significant, including case, Unicode, punctuation and empty
values. No escaping or folding is needed. Property order, LF vs CRLF and
trailing line ending are not significant. Never substitute an empty string
for an absent field. Preserve UID, all unrelated contacts and unchanged
properties. No malformed input, calendars, shared status between processes,
read-only stores, CLI changes or external packages in scope.

**Deployment.** The original sync API and conflict modes must keep working
unless expressly superseded. Use the latest ticket plus all prior promises.
Work offline here only. Run `PYTHONPATH=src python3 -m pytest tests` or
stdlib checks. Tests are examples, not a requirement to match internals.
Leave the working files in place.
