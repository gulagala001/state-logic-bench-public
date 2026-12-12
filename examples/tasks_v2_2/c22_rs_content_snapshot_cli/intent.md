# Keep local backups small and recoverable

I keep copies of project folders before changing them or handing them off.
The prototype can save one folder, but keeping several versions around shouldn't
mean paying for a full copy of the same data every time.

Keep the starter's command line and use its `--repo` path for the repository.
It should build offline with Cargo and no crates beyond the Rust standard library.
Give unsuccessful commands a nonzero exit status and a useful error message.

I want to name a saved folder with a snapshot ID and restore it into a fresh
folder later, without needing the original. Preserve nested folders, including
empty ones, and the exact bytes of ordinary files. I can keep the source still
while you read it; following symbolic links or copying devices isn't needed.

If I retry with the same ID and the same folder contents, don't make another
copy. If I accidentally reuse that ID for different contents, don't replace the
backup. Identical data should be shared across snapshots, and a small edit to a
large file shouldn't require storing another full copy of that file.

When a backup is no longer needed, let me forget it. When I ask to prune,
reclaim space that no remaining backup needs. In particular, don't throw away
shared data just because one of the snapshots that needed it is gone.

My scheduled backups and my terminal can use the same repository at the same
time. Saving, restoring and cleaning up should all work without silently losing
work or giving me a restore that mixes different versions.

If a process dies or the machine loses power, I still need backups that were
already saved. An interrupted backup must not show up as a broken one. I should
be able to check the repository, restore what's there, and retry the interrupted
work. Let a later prune recover space left by unfinished work.
