# Take back one drag, not the whole storyboard
A film crew arranges nested frames on a shared canvas, often on disconnected tablets. Design the editor's collaboration and history mechanism.
Every frame starts at the top level at (0,0). Dropping a frame into another frame or back on the canvas changes only its parent, not its world position.
Dragging a selection shifts it and all its nested contents as seen by the artist at that instant. Overlapping selections move each frame only once.
Everyone's displacements add up. Neither regrouping nor reconnecting should change which frames a drag moved.
The history palette lets artists switch any of their own drags or drops off and back on, even after more edits. Never let them change a colleague's history.
Take the original gesture out or restore it in place, not as a new edit. Repeating the same choice is harmless.
Keep every frame in one acyclic hierarchy. The result must make sense in some order of enabled drops respecting what each artist had already seen.
Skip a drop if it would create a cycle at that point. You decide how to reconcile concurrent choices, but the same enabled drops must always give the same hierarchy.
Show local work immediately. A remote action belongs on screen only once its own record and every record visible to its author have arrived, then immediately.
A gap must not block unrelated work. Late, reversed and repeated delivery, including rebuilding a view after reopening, must work without another gesture.
Export `Editor` from `solution.ts` for Node 24, standard library only. Use the tablet and opaque record store in `contract.ts`; no other communication.
