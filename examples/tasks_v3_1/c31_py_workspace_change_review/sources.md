# Undoing one review, not the entire workspace

This is an original task authored 2026-12-12, not an upstream bug reproduction.
The date in task.json is the task's creation date, not the age of the underlying ideas.

- [VS Code #339363](https://github.com/microsoft/vscode/issues/339363) (opened 2026-10-02)
  discusses the loss of granular Keep/Undo controls in multi-file agent sessions.
- [VS Code #638](https://github.com/microsoft/vscode/issues/638) (opened 2015-11-25)
  documents how undoing a rename only in the active file breaks cross-file consistency.
- [Refactor Preview](https://code.visualstudio.com/docs/editing/refactoring#_refactor-preview)
  illustrates reviewing a diff and accepting only a subset.

The task combines these pressures with a persistent editor backend. Users undo a
chosen review, even past unrelated changes in the same file. Overlap is about
which text was edited, not whether a search can still find a matching string.
The service API, grouping, conflict rules and interruption scenarios are SLB's.
