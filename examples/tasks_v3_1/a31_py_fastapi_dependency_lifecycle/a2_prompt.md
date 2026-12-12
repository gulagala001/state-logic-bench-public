# A2 — Borrowed resources never returned after cancelled requests

After a burst of cancelled requests our pool runs dry. The async dependencies
that lend out resources with `yield` do start their cleanup, but an awaited
release sometimes never finishes. We see this with HTTP and WebSocket handlers,
including when a later dependency prevents the handler from running.

Make sure already-entered dependencies finish their cleanup when the server
cancels the ASGI call through AnyIO, even if cancellation arrives during cleanup.
Keep application work and acquisition cancellable. Callers still need to observe
cancellation. Preserve function vs request lifetimes and normal error handling;
dependencies may manage their own task groups or task-local context.
A dependency's own cancellation or timeout of its work is not a server
cancellation and must not be overridden.
