# Keep an edge cache fast without resurrecting purged content

Design `EdgeCache` in `solution.py` for a CDN edge. Many clients may read the same object while the origin is slow. Give each read one reply, share origin work among overlapping reads for a key, and let unrelated keys make progress independently.

Serve fresh content from the cache without fetching it again. During the origin's grace window, keep reads fast by serving the retained body while revalidating in the background. Use the replacement once revalidation succeeds, and never serve a retained body once its grace runs out. Bodies are opaque, including empty strings; freshness starts when a successful response arrives, with grace immediately after freshness.

An operator's purge takes effect immediately for that key. A fetch started before the purge may still report, even after cancellation or a successful replacement fetch. Its response must not refill the cache or be used for a reply after the purge. Unanswered reads may be retried against the origin or given a temporary failure.

The origin can fail, report late or twice, or never report at all. Respect the fetch deadline. Keep failures from turning a burst into a retry storm; don't leave waiting clients stranded or let a transient failure wedge a key. Reads should work again once the origin recovers.

Use the standard library and `contract.py`. The world calls you serially, with no nested callbacks, but reads, reports, purges and ticks can interleave at the same virtual time. Request and attempt IDs are unique at creation. Cancellation is optional; purged or timed-out attempts must not hold up replacement work. Do not use real time or make network calls yourself.
