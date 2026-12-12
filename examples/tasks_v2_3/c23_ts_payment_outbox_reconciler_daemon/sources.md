# Domain provenance (not part of the contestant export)

- [Stripe Engineering: Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency)
  describes the ambiguous result of a connection breaking mid-exchange: a failed
  response does not imply a failed charge. Retrying by a per-attempt identity can
  turn loss of a response into a duplicate debit.
- [WooCommerce Stripe issue #4878](https://github.com/woocommerce/woocommerce-gateway-stripe/issues/4878)
  records duplicate orders after a checkout reload before the response arrives.
  The proposed fixes [#5899](https://github.com/woocommerce/woocommerce-gateway-stripe/pull/5899)
  and [#5897](https://github.com/woocommerce/woocommerce-gateway-stripe/pull/5897)
  separately document renewals charged despite a timeout and races over payment
  lock ownership. The task keeps the same order reference across retries, so it
  isolates settlement recovery from browser/session identity.
- [Adyen API idempotency](https://docs.adyen.com/development-resources/api-idempotency/)
  documents the payment-specific retry boundary, including transient failures
  and concurrent requests with the same idempotency key.

The service is a merchant-side settlement daemon, not an implementation of either
provider's API. The fixture separates the merchant order reference (used to look
up transactions) from the idempotency key (used to deduplicate mutations), and
uses an independent acquirer journal as the source of truth for money movement.
A refund is a second transaction, not deletion of a charge. The benchmark also
combines these real failure modes with worker failover; it does not attribute
its synthetic schedules to a named outage.
