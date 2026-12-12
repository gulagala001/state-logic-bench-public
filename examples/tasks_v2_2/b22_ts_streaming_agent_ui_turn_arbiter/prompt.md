# Keep the agent responsive without letting old work leak into new replies

An operations assistant streams a reply while looking up a shipment and asking whether it may send a notification. The operator can queue another request or correct the current one immediately, even as the browser drops off Wi-Fi. In [Vercel AI SDK #18458](https://github.com/vercel/ai/issues/18458), stopping a resumed stream left replayed chunks writing into the chat.

Show every started turn in transcript order with its assistant text, pending approval requests and tool results. Keep queued IDs visible in order. Ordinary messages wait FIFO; a correction cancels the current reply and goes to the front without discarding queued messages. Cancel targets a particular active turn. Keep partial text and received results in its final transcript entry, but never let late work alter a final turn or the next reply.

A tool offer must not stall the stream or unrelated tools. Only a live approval can authorize a gated tool; denial never runs it. Accept a result only from a tool already launched for that turn. Closing the stream does not finish the turn while any of its tools still need a decision or result. Cancelling stops unfinished streaming and executing tools, and withdraws pending approvals.

New streams start only online. A stream starts at cursor zero; its numbered frames begin at one. Frames take effect in contiguous order, without duplicates. Reconnect unfinished streaming after the last applied frame; already received frames may not arrive again. Keep pending approvals and do not reopen resolved tools. Frame delivery is online, but local approval decisions, tool results and clock updates can arrive offline.

Use the supplied virtual inactivity limit: streaming has that long from first opening or last cursor advance, and each pending decision or executing tool has that long from offer or launch respectively. At the deadline, an idle stream times out the turn and stops unfinished work; an expired approval or executing tool releases only that call (stop it if executing). Connectivity changes do not reset these limits.

Use the external port in `contract.ts`. Turns have distinct IDs; tool IDs identify calls within a turn. Replaying an event ID must have no effect, even after a turn ends. Start online at virtual time zero. Export `Arbiter` from `solution.ts` for Node 24 native TypeScript, with no dependencies, real timers or out-of-band I/O.
