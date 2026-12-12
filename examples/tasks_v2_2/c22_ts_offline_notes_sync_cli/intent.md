# Keep my notes when my devices go offline

I take notes on my laptop and another device, often while one is offline.
When both are back, I want to exchange changes between their local vaults
without an account, a server, or an internet connection.
The prototype is a starting point for the command line I already use.
Keep those commands usable with Node and no packages to install.

A vault should remember which device it belongs to when I reopen it.
I organize notes by path, including folders and names with spaces.
Text should come back just as I wrote it, whether I type it directly
or bring it in from a file. An empty note is still a note.
List the paths I can read, and give me a useful error when a command fails.

Either device may have new notes, newer edits, or deliberate deletions.
A normal sync should carry those changes in both directions.
Deleting one note should not bring back its old contents or affect its neighbors.

Sometimes I edit the same note on both devices before they meet.
I need those drafts, not whichever device happened to sync last.
Keep a consistent version at the original path and let me read the other
version in full at a separate path that appears in my list.
That copy should stay available if I later change or remove the original.
If I delete a note on one device while editing it on another,
do not make the edit disappear without a trace.

I might go back and forth between devices or later add another one.
Syncing what they already agree on should not create more copies.
My editor, terminal, and scheduled sync may use a vault at the same time.
I should never read half a note or silently lose an independent change.

If a process is killed, preserve the work I was already told was saved.
I want to reopen the vault, see complete notes, and retry the sync.
The devices should agree afterward without extra copies to clean up.
