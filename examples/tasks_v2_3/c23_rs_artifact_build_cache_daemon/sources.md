# Domain provenance (not part of the contestant export)

- [Bazel remote caching](https://bazel.build/remote/caching) distinguishes action
  results from content-addressed output blobs. [Bazel #29544](https://github.com/bazelbuild/bazel/issues/29544)
  reports a successful cache hit which materialized one chunk instead of a whole
  executable when disk and remote caching were used together. [Bazel #19005](https://github.com/bazelbuild/bazel/issues/19005)
  records a transient remote download with a digest mismatch. These motivate
  checking bytes on both sides of the cache, not just trusting a hit or receipt.
- [Bazel #32575](https://github.com/bazelbuild/bazel/issues/32575) describes a
  restarted repository computation publishing an incomplete output to a cache
  shared by other clients. Our interrupted publisher is a different failure,
  with the same unacceptable outcome: other builds seeing an unfinished result.
- [Nix #16845](https://github.com/NixOS/nix/issues/16845) reports an already
  realized content-addressed output disappearing in the middle of a dependent
  build. The [Nix GC manual](https://nix.dev/manual/nix/2.24/package-management/garbage-collection)
  explains why roots, not just age and size, determine which paths remain live.
- The [Remote Execution API](https://github.com/bazelbuild/remote-apis/blob/main/build/bazel/remote/execution/v2/remote_execution.proto)
  separates a digest-presence check (`FindMissingBlobs`) from blob transfer.
  The exercise's upstream uses HTTP instead of REAPI and makes loss of the
  upload response observable without changing the already committed result.

The incident descriptions and upstream references above were checked live.
This is a small build-farm cache, not a protocol emulator for Bazel or Nix and
not an incident replay. It brings the independently reported failure modes into
one local store shared by interacting producer, reader, and collector processes.
[FeatureBench](https://arxiv.org/abs/2602.10975) was checked live for benchmark
context: it reports 11.0% solved by Claude 4.5 Opus on multi-task feature work,
where the outcome is a working feature rather than a plausible isolated patch.
