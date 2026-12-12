# Make a directory migration safe to run twice

Our release scripts update a directory of configuration, assets, and small binaries in one step.
A release might replace some files, introduce new ones, and retire others at the same time.
Today the prototype can do that on a good day, but a failed release can leave a directory nobody recognizes.

Keep the command line and manifest language that the prototype exposes.
The working tree and its separate state directory belong to the same migration history.
Initialization should take stock of an existing tree, not reset its history or bless later edits.
Work on ordinary directories and files, including nested paths, empty files, and binary payloads.
Changes must stay inside the working tree and must never go through links.

A manifest describes both what to install and what the operator expected to find.
A stale plan, a missing or damaged payload, or an impossible operation must fail without changing the tree.
Do not mistake unrecorded edits to the tree for part of a release.
Retrying the same transaction with the same manifest acknowledges the original request without applying it again.
An identifier already used for one manifest cannot be reused for a different one.

Several release scripts may call the tool against the same tree at once.
Compatible changes should all get through; conflicting changes cannot both claim the same starting files.
Commands using the tool should observe whole releases, never a mixture of two releases.
Do not edit the tree directly while a release is active or awaiting recovery.

If a process is killed, the next invocation should settle any outstanding work before reporting a result.
The operator should be able to see which transactions committed and which were undone.
Verification must check the real tree, not just report that a transaction record exists.
A recovered tree must correspond to a whole release or to the state before it, without stray files or directories.

Undo the latest still-applied release without overwriting unrecorded edits.
Undo restores deleted and replaced files and removes additions, including directories made for them.
Repeated undo is harmless, and retrying an undone release under its original identifier must not resurrect it.
Errors should tell the operator what went wrong and leave the tool usable for a corrected request.
