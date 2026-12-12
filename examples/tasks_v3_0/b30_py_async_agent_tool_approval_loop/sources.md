# Design context (not exported)

The agent-loop example in the project charter (§2.1) asks what happens to a live conversation while tools run and a person is still deciding. Two concrete failure modes motivating this task are [OpenHands #3899](https://github.com/OpenHands/OpenHands/issues/3899) (a repeated confirmation stalls the session) and [LangGraph #9570](https://github.com/langchain-ai/langgraph/pull/9570) (a resume value reaching the wrong interrupt). This is a synthesis, not a reproduction of either implementation.

In this task invocation is a physical coroutine, not a record of a requested launch. A stop can arrive while a tool is awaiting I/O, and that I/O can finish during teardown. Displaying stale output and reporting a clean stop before the runner has actually exited are distinct failures.
