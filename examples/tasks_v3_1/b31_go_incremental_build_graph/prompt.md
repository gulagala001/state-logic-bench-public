# Keep IDE previews correct as the workspace changes
Several editors request builds from the same long-lived daemon, sometimes on different revisions at once.
Build each target as a clean build of its own snapshot would, even if an older build finishes last.
Imports are discovered while scanning. An edit, including the creation or deletion of an optional file, can redirect an entire branch.
Reuse a successful scan while the files it consulted are unchanged. Unrelated edits shouldn't cost another scan.
Share identical compiler work across requests and targets, including work already underway; reuse successful results throughout the session.
An edit that produces the same artifact shouldn't send an unchanged parent back to the compiler.
Independent targets and ready siblings must make progress even while another compile is stuck.
Withdrawing a preview silences its receipt but must not disturb other builds. Stop abandoned compiles, even deep in the graph.
Report a broken build (including cycles) without wedging the daemon. A corrected workspace or a retry after tool failure should work.
Deliver exactly one final receipt per live request. Don't substitute partial products or silently retry failed tools.
Implement NewBuilder in solution.go using the ports in contract.go and the Go standard library.
