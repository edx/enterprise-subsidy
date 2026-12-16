# Redemption Characterization Tests

## Overview
`enterprise_subsidy/apps/subsidy/tests/test_redemption_characterization.py` pins how single-budget redemption
(`Subsidy.redeem()` and `Subsidy._create_redemption()`) behaves today (**ENT-12411**). It is the regression gate for
the KD-17 refactor (**ENT-12431**) and the split redemption (**ENT-12423**). Both must keep it green without editing
it. A failure means the change altered single-budget redemption.

Run only this suite:

```
pytest -c pytest.local.ini enterprise_subsidy -m characterization
```

The `characterization` marker is registered in `pytest.ini` and `pytest.local.ini`. The suite also runs as part of
the normal test run.

## What it pins
Every test asserts the learner's transaction states, the ledger balance and the number of LMS enroll calls. Most also
assert the ordered boundary calls (events, GEAG, enroll), each with the transaction's state in the database at that
moment.

1. **Happy path:** created event → saved as `pending` → (Exec Ed only: GEAG fulfillment) → one enroll call → saved as
   `committed` with the enrollment's fulfillment uuid → committed event. Balance drops by the price. The transaction
   keeps the caller's idempotency key.
2. **Enroll error:** any error from enroll (4xx, 5xx, connection error) fails the transaction, cancels a GEAG
   fulfillment and re-raises. A GEAG error fails the transaction without calling enroll.
3. **Commit error after a successful enroll:** the transaction is still failed and nothing unenrolls the learner,
   so the learner keeps the enrollment and the subsidy is not charged. The fulfillment uuid stays on the failed row.
   If the committed event fails to publish, consumers see a committed event followed by a failed one.
4. **Duplicate short-circuit:** a committed, unreversed transaction for the same learner and content in this subsidy
   is returned with `created=False`, whatever the idempotency key or policy. No price lookup, enroll or events. A
   failed or reversed prior transaction does not short-circuit.
5. **Price check (`is_redeemable()`):** a balance equal to the price is enough. A requested price within the bounds
   replaces the catalog price, and a requested price of `0` is ignored. Content the catalog has no price for is priced
   at 0 and redeemed free. Insufficient balance (or a `None` price, which the catalog API never returns) gives
   `(None, False)`, and an out-of-bounds requested price raises `PriceValidationError`. Nothing is written either way.

## Gotchas
- **Mock only external boundaries.** The suite (through `RedemptionTestMixin` in `apps/subsidy/tests/mixins.py`, which
  other redemption tests reuse) patches `ContentMetadataApi`, `Subsidy.enterprise_client`, the LMS
  user client, `GEAGFulfillmentHandler._fulfill_in_geag` / `cancel_fulfillment` and the functions in
  `enterprise_subsidy.apps.core.event_bus`. It never patches `Subsidy` redemption methods, so a refactor can't bypass
  it. Refactored helpers must keep calling the event bus as `event_bus.send_transaction_*()` through the module, or
  the patches stop intercepting them.
- **Retries without an idempotency key reuse the same row.** With no caller key, `_create_redemption()` derives the
  key from the ledger, price, learner, content and policy, plus the learner's reversed redemptions of the content. A
  retry after a failure gets the failed row back from `get_or_create()` and moves it through `pending` to
  `committed`. enterprise-access sends a key that changes after each failed or reversed redemption, which is why the
  happy path pins the caller's key.
- **A redeem after a reversal never re-commits the reversed row** (fixed in ENT-12581, tested in `test_models.py` and
  the API tests rather than here): without a key it gets a new transaction, and a key that leads to a reversed row is
  refused. See `redemption_idempotency.md`.
