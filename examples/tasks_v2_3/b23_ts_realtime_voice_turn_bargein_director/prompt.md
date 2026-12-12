# Keep a live voice assistant usable when the caller talks over it
Build the director for a voice assistant that listens while it speaks and can look things up in the background.
A cough, an echo of the assistant, or a quick “mm-hm” must not throw away a good answer or its work.
When the caller really takes the floor, stop the old speech promptly, even if recognition has yet to finish.
Answer what the caller actually said; a partial or late transcript must not become a phantom extra turn.
Never let two replies play over one another or let unheard fragments of an abandoned answer play later.
A proposed action with real consequences needs the caller’s permission; if the caller moves on, a late yes must not revive the old proposal.
A late lookup must not speak for the wrong reply, but a new reply asking for the same reusable lookup should benefit from work already started, whether pending or finished.
Keep independent lookups moving together, and let callers ask quick follow-up questions without restarting the session.
Receipts can arrive late or twice, old packets can replay after reconnect, and a recognizer or synthesizer can simply go quiet. The conversation must recover.
Use the physical ports in `contract.ts`; submit `solution.ts` for Node 24, with no external packages.
