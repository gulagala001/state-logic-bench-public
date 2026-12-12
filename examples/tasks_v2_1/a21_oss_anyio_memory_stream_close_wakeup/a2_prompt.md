# A2 — Closing a memory object stream can leave tasks stuck

I'm using AnyIO memory object streams to pass work between tasks. During
shutdown, I close a stream handle to stop using it. A task already blocked
reading from that handle can hang indefinitely instead of waking with a
closed-resource error. The same thing can happen to a task blocked writing.

I also see this when the stream has clones. Closing just one handle should
end the pending calls on that handle without interrupting calls on the
handles that are still open. An item that hasn't been handed off yet should
not be transferred through the closed handle afterward, but a transfer
that already happened should still count as successful.

Submit a unified diff against the supplied checkout.
