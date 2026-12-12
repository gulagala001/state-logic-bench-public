# Keep a multi-agent workspace responsive when delegation goes wrong
Implement `Arbiter` in `solution.ts` for an assistant that works on several user goals at once. A worker can delegate real work to another worker, which can delegate again.
Users can redirect a goal or cancel an entire goal or just one branch. Stopped work must not keep spending in the background, and an obsolete answer must not arrive as if it were current.
A worker may finish its own part before its descendants do. The user needs one honest final summary for the goal, including trustworthy outputs, not a success while delegated work is still outstanding.
Sensitive tool actions wait for a human decision. A slow human should still be able to approve or refuse live work; an answer to an abandoned action must never authorize it.
Running workers and those waiting for a decision compete for the same slots and credits. Already spent credits are gone for the session, but unused capacity should be available to other work. Tell the user if their goal can no longer be funded.
Do not make healthy independent branches wait when there is room for both, or sacrifice a healthy sibling when a local cancellation or reclaiming a blocked branch would suffice.
Urgent work cannot be left behind a lower-priority approval no one answers. A silent worker can be just as blocking even though no crash is ever reported.
Goals have deadlines. Neither an abandoned approval nor a silent worker should last indefinitely before then, but ordinary slow work should not be mistaken for a failure.
Progress, completions, and approval deliveries may be repeated or arrive out of order, even after replacement or cancellation. Virtual time can move in jumps.
`contract.ts` describes the worker host and user-facing boundary. Use Node 24's native TypeScript and only its standard library; the grader supplies the host and the clock.
