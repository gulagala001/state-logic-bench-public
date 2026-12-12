# A2 — A cancelled stream changes the next screen

Our feed uses Query Core's experimental_streamedQuery. After cancelling a
request and loading a new result for the same key, we sometimes see rows
from the previous screen. A removed feed can even reappear. Our transport
cannot always stop a pending read.

Once a fetch is cancelled, its stream must not publish any more results,
including a buffered refresh, or begin streaming if startup was deferred.
This also applies to persisted requests and page fetches. Keep all live
stream modes working. Navigating away without an explicit cancellation
must still allow a stream that ignores the abort signal to warm the cache;
keep the existing unsubscribe behavior for transports that use the signal.
