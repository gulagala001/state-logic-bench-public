# Design an incremental build coordinator

An IDE and a CI worker share one long-lived build coordinator. Edits arrive while
workers are still compiling; cancelling one IDE action must not kill work needed
by CI. The build store must also be reclaimable without breaking either build.
This is the problem space of [Bazel's incremental evaluation][skyframe] and
[Nix's garbage-collection roots][roots]. For example, [Bazel #24108][incident]
reports an incremental build missing a changed header. Design the coordinator,
not a compiler.

**Graph and reuse.** `Source` registers or edits a source's content digest.
`Rule` registers or edits a rule's recipe digest and its set of direct
prerequisites (order and repeated names are immaterial). Digests are opaque
identifiers supplied by the client; equal digests mean equal content. A node's
kind cannot change (`KindConflict`). Forward references are allowed; an edit
that would create a cycle is rejected as `Cycle`, including a cycle closed by
filling in a forward reference. Rejected edits have no effect. A real edit
starts a new version of that node and of every rule that transitively depends on
it. Identical edits and edits outside a rule's prerequisite closure do not change
its version. Changing content back is still a new version. One current,
successfully built artifact per rule is reusable without relaunching work; do not
recompute clean branches of a build. Old cache entries cease to be publications
when their version is superseded.

**Overlapping work.** `Build` requests a rule as of admission, including its
transitive definitions and source digests. An unknown or non-rule target, or an
undefined prerequisite anywhere in its closure, returns `Unavailable` without
starting any work. Request IDs are unique. Every eligible rule needed by a live
request must start promptly (before returning from the event that made it
eligible) if there is no reusable result or shared job. There is no worker limit.
Pass the executor the rule's recipe digest and exactly one input per direct
prerequisite, keyed by node: a source digest or a completed prerequisite
artifact. Jobs can finish in any order. Simultaneous demand for the same rule
version shares one job, even across different targets; different versions must
make progress independently. Clients already building when an edit arrives
still receive the result for their admitted version. Finishing old work must
never publish a result for the current version, even if that version has no
publication yet or the old job finishes last.

**Cancellation and lifetime.** `Cancel` ends a live request with `Cancelled`;
for unknown or already terminal requests it does nothing. Stop each job that
loses its last interested request, including upstream work shared by overlapping
builds. The executor discards that job's scratch space on `abort`. Ignore late
and duplicate `Finished` notifications. A retry after cancellation must be able
to make progress. Every request has at most one terminal outcome, delivered in
the event that determines it via `Reply.outcomes`. `Reply.rejected` is only for
rejected graph edits. Job launch, input and outcome orderings are immaterial.

**Store.** The executor places a finished job's immutable artifact in the store
before delivering `Finished`. Each launch has a unique job ID and each successful
completion a unique artifact ID. Late delivery after abort produces no resident
artifact; duplicate delivery does not restore a collected artifact. An unfinished
rule pins its completed direct prerequisites, even if it is still waiting for
another input. Those pins end when the consumer finishes or no longer has demand.
On `Collect`, remove all completed artifacts that are neither current publications
nor pinned this way; never remove a protected artifact. A `Ready` reply itself
is not a permanent client pin. Artifacts are self-contained: a completed rule's
output does not keep its inputs alive. Only the executor owns scratch space;
only `Collect` removes completed artifacts. Node, request, job and artifact
identities are separate namespaces.

Use only Rust's standard library. In `src/lib.rs` export `contract` and `Engine`,
with `Engine::new() -> Self` and
`step(&mut self, event: Event, world: &mut dyn World) -> Reply`. `World` is the
executor/store interface; `launch` starts work but does not finish it inside the
call. The event loop serializes notifications while any number of jobs may be
active. Do not implement workers, wall-clock timers or out-of-band storage/I/O
inside the coordinator. The harness supplies the executor and controls delivery
order so races are reproducible. The types in `src/contract.rs` define only this
boundary; the graph, cache, coordination and lifetime model are yours to design.

[skyframe]: https://bazel.build/reference/skyframe
[roots]: https://nix.dev/manual/nix/latest/package-management/garbage-collection
[incident]: https://github.com/bazelbuild/bazel/issues/24108
