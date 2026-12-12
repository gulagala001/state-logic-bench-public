# Keep two working folders in sync without losing edits

I keep a project on my workstation and on a removable drive. I can edit either
copy before they meet again. Like [Syncthing's shared conflict files](https://docs.syncthing.net/users/syncing.html#conflicting-changes),
I want both copies to contain any drafts I need to review. The starter works for
simple copies, but sometimes brings back a deletion or silently chooses a draft.
Make it dependable as a local tool on Linux and macOS. Keep the starter's CLI
(flags before the command) and build with Go 1.22 and no external dependencies.

The left, right, and metadata directories must already exist, be real
directories, and not overlap. `init` binds the metadata to this ordered pair with
an empty baseline. It doesn't copy files or reset an existing binding. The first
`sync` reconciles whatever is already there. Work with ordinary files, including
binary files and nested paths with spaces or Unicode. Empty directories don't
need to be mirrored; incompatible file/directory layouts may be rejected safely.
Reject symbolic links and special files instead of following or copying them.

Remember what both folders last agreed on using durable SHA-256 digests,
generations, and deletion records. Carry one-sided additions, edits, and
deletions to the opposite folder. If both sides made the same change, accept it
once without a conflict. If one deleted a file and the other edited it, keep the
edit and report the conflict without making an extra copy. If both independently
added or edited a file and their bytes differ, consistently pick one for the
original path and keep the other at the same new relative path in both folders.
Don't overwrite an existing file to make space for it. `sync` prints one JSON
object with a `conflicts` array of only the new conflicts. Each entry has a `path`
and a `copy` (the latter may be empty or omitted for a delete/edit conflict).

`status` prints one JSON object with a `clean` boolean: both folders must match
the committed baseline, not just each other, and unfinished work isn't clean.
`verify` succeeds only if the mirror is clean and consistent. Failed commands
must exit nonzero and say what's wrong on stderr.

A scheduled sync and my terminal may use the same mirror concurrently. Readers
using the tool must not see an in-progress publication. Other programs opening
an individual file should only ever see whole contents. If a process is killed,
I need to keep acknowledged work and be able to retry sync before editing again,
without losing a draft or accumulating copies of the same conflict. I can keep
inputs still while the tool runs. Retain the starter's optional debug pause hook
for observing writes and publication; ordinary commands should be quiet about it.
