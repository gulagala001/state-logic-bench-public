# Domain provenance (not exported to contestants)

- [Stripe webhook delivery behavior](https://docs.stripe.com/webhooks#event-delivery-behaviors)
  documents timeouts, automatic retries and duplicate events. In particular,
  timeout is an observation about the sender's reply, not proof that the
  receiver didn't act; Stripe recommends tracking event IDs at the receiver.
- [GitHub's incident write-up: Delays for Pull Requests and Webhook deliveries](https://stspg.io/gnnt0tx9nxmk)
  reports webhook delays of up to 25 minutes and the need to drain backlogs.
  [Handling failed webhook deliveries](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)
  gives the distinct policy that GitHub does not automatically redeliver failures.
- [Svix incident: Delayed delivery for some throttled messages](https://stspg.io/8cfbj3sgqy47)
  records an endpoint-throttling race that delayed affected messages much longer
  than intended while normal delivery was unaffected. Its
  [retry schedule](https://docs.svix.com/retries) documents automatic retries,
  in contrast to GitHub's policy.

These sources motivate backlog recovery, destination isolation and ambiguous
external effects. They do not claim the same root cause, exactly-once delivery,
or that these services implement this fixture's wire protocol. The receipt and
expiry contract is explicit because ordinary webhook POST alone cannot guarantee
both crash recovery and no duplicate effects when a response vanishes.

The primary documentation, incident reports (GitHub Status and the Svix Status
API), and [FeatureBench](https://arxiv.org/abs/2602.10975) were checked live.
FeatureBench reports 11.0% resolved for Claude 4.5 Opus on complex feature tasks;
this motivates testing full multi-component behavior, not a difficulty claim
for this task or a reason to calibrate the verifier on model failures.
