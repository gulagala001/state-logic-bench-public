# Design context (not exported)

This is an original synthesis dated 2026-12-12, not a claim about the
implementation, release dates or present behavior of any provider.

* [Codex #32203, 2026-07-10](https://github.com/openai/codex/issues/32203)
  reports a follow-up to a descendant waking its spawn parent instead of
  the requester. Here one worker can be answering several different callers.
* [Codex #16386, 2026-04-01](https://github.com/openai/codex/issues/16386)
  reports a parent losing the completion of delegated work after reconnect.
* [Codex #13244, 2026-03-02](https://github.com/openai/codex/issues/13244)
  describes a child disappearing before a completion watcher has subscribed.

The exercise gives the agent host responsibility for running work. It tests
what humans and agents can see and do when ownership moves, not scheduling,
staff limits, permission prompts or a particular protocol used by these projects.
The reporting forest is fixed for a session; reconnecting a reviewer is not
the same event as replacing the context of the entire coordinator. The latter
uses real process replacement with a contestant-defined checkpoint, not a
requirement to survive a disk crash. A click can still arrive from an old screen.
