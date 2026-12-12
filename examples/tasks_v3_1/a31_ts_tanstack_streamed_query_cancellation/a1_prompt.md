# A1 — A feed that survives navigation

An app using Query Core sometimes sees old feed rows after a cancellation.
Study the pinned source in `workspace/`. Do not patch it. Submit
`a1_submission.json` following `a1_schema.json`. Predict what actually happens
in each schedule in `a1_scenarios.json`, and separately whether that behavior
breaks the contract.

## Contract and schedules

Cancellation ends permission to publish stream data or start a delayed
stream. Eviction must not resurrect the feed. Merely removing the last
observer need not cancel the request: leave a transport that ignores the
abort signal running; respect the existing cancellation behavior when it
uses that signal. Normal cache updates and cancellation rollback still apply.

Each schedule starts with a new QueryClient, queryKey ['updates'], and
`client.query` using `experimental_streamedQuery` with its default array
reducer and default options unless specified. A seed means
`setQueryData(queryKey, ['seed'])` before fetching. The stream ignores its
context unless stated otherwise. A first chunk, if specified, is the string
'first', already processed when the source blocks. The source then waits
for release, yields 'late' and finishes even if the request was cancelled.

Cancel means await `client.cancelQueries({queryKey})` with default options.
Replacement means cancel and then await `client.query` for the same key with
an ordinary query function returning ['fresh']. Perform those operations
while the source is blocked unless otherwise specified, then release it and
drain the promise chain. Handle cancellations; there are no other errors.

Outcome tokens: join three fields with `__`. OPEN if the stream source
started at least once, otherwise CLOSED. The final getQueryData array in
uppercase joined by `_` (NONE for undefined). Then the uppercase fetchStatus
from getQueryState (ABSENT if the entry is gone). Only the final state counts.

## Reproducer

Include one offline TypeScript `node:test` named `repro_cancelled_updates`
in `repro_test.content`, path `slb-tests/slb-a1-repro.test.ts`. Import the
public API from `../packages/query-core/src/index.ts`; Node 24 runs with
the supplied source resolver. Assert the healthy behavior in the test body
so it fails on this checkout and passes on repair. Use only public behavior,
not file contents, versions or implementation details.
