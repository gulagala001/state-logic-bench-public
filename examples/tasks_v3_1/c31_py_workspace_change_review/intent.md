# Review a coding assistant's edits without losing later work

Several editor windows share one workspace. A reviewer can inspect a proposed refactor,
accept just the groups they want, then undo that review without rolling back other work.
Finish the prototype. Keep its JSON HTTP interface and launch it with Python 3.12:
`python main.py --port PORT --workspace TREE --state DIR` (loopback, GET /health).

TREE contains ordinary UTF-8 files under relative paths. Only this service edits them.
Preserve exact text, including line endings. Keep private state outside TREE, under DIR.
POST /preview takes a fresh id and nonempty edits (see starter); offsets are Unicode code
points in the original files, start inclusive, end exclusive. Both old and new text are
nonempty. Reject overlapping ranges. Show the resulting text of all affected files, but
don't write it yet. A group can span files; edit order in the request doesn't matter.
POST /apply chooses a nonempty subset of groups once. Only selected files must still
match their preview inputs. Retrying the same selection while applied is harmless.
POST /undo names an applied review. Preserve later independent edits even in the same
file and even when offsets have moved. Refuse the whole undo if any later live edit
touched its replacement text; undoing the blocker should make it possible again.
Never resurrect an undone review. Reject conflicts and invalid selections with 4xx.

GET /snapshot shows all files and review states. Concurrent requests must observe whole
operations; independent changes must succeed. Write the actual files before acknowledging.
After a process kill, restore files, previews and undo history before serving requests.
An interrupted operation may take effect or not, but never in part.
