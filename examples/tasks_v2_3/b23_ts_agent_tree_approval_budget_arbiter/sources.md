# Provenance (grader-side, not a contestant specification)

This Track B exercise develops the subagent example in `docs/PROJECT_CHARTER.md` §2.1: when a main agent can see delegated work, what it can do about that work, and when it should wait, stop, or report. It is a synthesis, not a reproduction of any one project or fix.

- [Claude Code #74133](https://github.com/anthropics/claude-code/issues/74133): child agents outlived the delegating agent and were invisible to the main loop even as the UI showed them still running. [#85066](https://github.com/anthropics/claude-code/issues/85066) reports a headless review ending with success after dispatching subagents but without producing the review.
- [OpenHands #3899](https://github.com/OpenHands/OpenHands/issues/3899): the reporter's agent stalled when the confirmation was submitted twice, and recovered only after a pause/continue intervention.
- [LangGraph #9252](https://github.com/langchain-ai/langgraph/pull/9252): parent resume commands needed to reach interrupted remote subgraphs without resending an old response on retries. [#9570](https://github.com/langchain-ai/langgraph/pull/9570) documents a resume accidentally authorizing a different interrupt when the rerun takes another path.

The benchmark combines these failure classes with a finite session spend and worker capacity. The physical host models quota and tool authorization, not actual tool execution. It injects partial observations by replaying callbacks, withholding progress and decisions, and jumping virtual time.
