# Engineering anchors (not exported)

This is a new mechanism-design exercise authored 2026-12-12 (the task's
origin_date), not a claim that these established ideas or bugs are new.

- [Bazel Skyframe](https://github.com/bazelbuild/bazel/blob/master/docs/reference/skyframe.mdx)
  describes dynamic dependency discovery, recording all reads for sound
  incremental builds, and change pruning when an artifact is unchanged.
- [Gopls design](https://github.com/golang/tools/blob/master/gopls/doc/design/implementation.md)
  (document's last major update: 2024-01-16) describes editor overlays,
  snapshots, dependency analysis and invalidation. Its [memoize implementation](https://raw.githubusercontent.com/golang/tools/master/gopls/internal/util/memoize/memoize.go)
  illustrates why a shared computation must outlive one waiter's cancellation
  but not be tied to future consumers after the last waiter has left.

This task combines these pressures in a preview daemon. A local tool fixture
discovers conditional imports and emits opaque content fingerprints. It is not
a benchmark of compiler performance, disk persistence or either upstream API.
The fixture records physical scan and compile calls; time is not used to infer
cache hits. The two designs use whole-demand reconciliation and per-build
dataflow notifications, respectively.
