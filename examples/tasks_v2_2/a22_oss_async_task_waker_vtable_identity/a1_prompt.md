# A1 — Reconstruct the task lifecycle

Inspect the pinned `async-task` code in `workspace/` without changing it. Submit
only `a1_submission.json`, conforming to `a1_schema.json`. Describe the code as
it exists, not as you would repair it.

- **`scenario_predictions`**: Use `a1_scenarios.json` to predict what each
  experiment observes and whether it violates the contract. For this task,
  poll-context wakers and owned wakers for the same live task are expected to
  compare as waking the same task. Use the benchmark's default offline Rust
  build for identity observations. Waking is a request to make progress, not
  a guarantee of another poll once a task has closed or completed.
- **`state_carriers`**: Identify the stored scheduling and lifetime state, the
  stored join waiter, the task-level dispatch record and its waker dispatch
  member, and the per-run local that supplies the waker to the future.
- **`affected_entrypoints`**: Identify the internal run dispatch, borrowed-wake
  dispatch, owned-waker construction, and the paths that request cancellation
  and poll for the result. Give qualified Rust identifiers where needed.
- **`reconstructed_state_machine`**: Model one allocated task from its initial
  runnable through storage release, using the supplied vocabulary. Model
  identity comparisons during a poll before any wake has been requested.
  Comparisons are observations, not wake requests. Treat the handle and
  reference count as guards. For `request_cancel`, model the cancellation
  request itself, not any subsequent polling of the handle or executor work.
  Combine cancellation during polling with and without a deferred wake.
  `poll_join` checks a cancelled or closed task through a fallible join;
  `take_output` and `discard_output` concern an unclaimed completed result.
  A transition to `closed` ends task work, but only the explicit release event
  models freeing its storage. Model ordinary poll results, not panics.
  Mark each transition by its observed status and select the broken invariant.
