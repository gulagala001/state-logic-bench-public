# Domain provenance (not part of the contestant export)

- [OpenAI Agents SDK: Human-in-the-loop](https://openai.github.io/openai-agents-python/human_in_the_loop/)
  shows sensitive tool calls interrupting a run for approval or rejection,
  with the suspended run state saved for a later decision.
- [Stripe Engineering: Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency)
  explains the ambiguous response-loss boundary and why a stable operation
  identity matters when retrying irreversible effects.
- [SEC: Knight Capital's August 2012 trading incident](https://www.sec.gov/newsroom/press-releases/2013-222)
  documents how an incomplete software deployment caused a router to send
  millions of erroneous orders. The SEC identified inadequate deployment and
  order controls, illustrating why a deployment tool is consequential.

The benchmark combines those boundaries: a logged approval authorizes a tool,
but does not prove that it ran. Its external ledger and signal schedules are
verification fixtures, not reproductions of a particular incident.
