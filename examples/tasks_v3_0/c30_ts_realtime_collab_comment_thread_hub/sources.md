# Maintainer sources (not in `slb export`)

- [Google Docs comments and action items](https://support.google.com/docs/answer/65129) and [GitHub pull request review comments](https://docs.github.com/en/rest/pulls/comments) motivate anchored threads, resolution, replies, and mentions.
- [Figma's multiplayer design](https://www.figma.com/blog/how-figmas-multiplayer-technology-works/) discusses reconnecting and reapplying offline edits. This task uses optimistic thread revisions rather than attempting to merge document content.
- [SQLite WAL](https://sqlite.org/wal.html), [Node SQLite](https://nodejs.org/docs/latest-v24.x/api/sqlite.html), and [Server-Sent Events](https://html.spec.whatwg.org/multipage/server-sent-events.html) are the native persistence and realtime surfaces.
- In [GitHub’s October 21–22, 2018 incident](https://github.blog/news-insights/company-news/oct21-post-incident-analysis/), GitHub paused webhook delivery to protect received data. The backlog grew to over five million hook events, and about 200,000 payloads expired and were dropped during recovery before GitHub changed the TTL. This motivates separating review writes from delivery and retaining pending notifications across an outage.
- [Making retries safe with idempotent APIs](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/) motivates the notifier's stable receipt key: losing an HTTP response does not undo an irreversible delivery.

This is a composite product exercise, not an implementation of a vendor's private sync protocol. The two reference trees share a small HTTP adapter; one maintains normalized tables and a transactional outbox, and the other projects an append-only journal and reconciles deliveries through the notifier's receipt API.
