# Keep the assistant listening while tools run
Implement `AgentLoop` in `solution.py` for a chat client where a user can interrupt an answer already in progress.
The model sends text a piece at a time, interspersed with tool requests. Show its words as they arrive, in order.
Run independent tools concurrently and show each successful result once, as soon as it is available.
A sensitive action needs the human’s permission for that particular request. Waiting for a decision must not hold up reads or conversation.
The service may replay a request. It is still one action with one decision, not another chance to run it.
A refusal, an expired approval, or a broken tool leaves the answer incomplete; salvage the rest rather than freezing the chat.
Starting a new turn redirects the assistant immediately. Stop supplanted work just as surely as if the user pressed cancel.
Old words, results and permissions have no place in the new conversation, even when a service races the stop and returns one last answer.
By the time a stop or replacement is acknowledged, the old work must no longer be running in the background.
Give each turn one honest closing receipt, once its work has settled. The next turn may ask for the same tools afresh.
`contract.py` describes the live model feed, user commands and service ports. Use Python’s standard library and real asyncio execution.
