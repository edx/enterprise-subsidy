# Redemption idempotency keys

`Subsidy.redeem()` gets or creates the ledger transaction for a redemption by its idempotency key: openedx-ledger's
`create_transaction()` does `get_or_create(ledger, idempotency_key)` and returns any existing row for the key. What
`_create_redemption()` (`enterprise_subsidy/apps/subsidy/models.py`) does with that row decides whether a repeat
request retries, creates or refuses.

Both create endpoints pass the request's optional `idempotency_key` to `redeem()`:
`POST /api/v1/transactions/` and `POST /api/v2/subsidies/<subsidy_uuid>/admin/transactions/`. Both are operator-only.
enterprise-access always sends a key, and changes it after each failed or reversed redemption
(`_redemptions_for_idempotency_key()` in its `subsidy_access_policy/models.py`).

| Situation | Result |
|-----------|--------|
| The learner already has a committed, unreversed transaction for the content | That transaction, `created=False` (200), whatever the key or policy |
| New key | New transaction (201) |
| Key of a failed transaction | The failed row is retried: pending, enroll, committed (201) |
| Key of another learner's transaction, or of one for other content (any state) | `OtherRedemptionIdempotencyKeyError`; nothing is changed or enrolled. v1: 422 `{"Error": ...}`. v2: 422 `transaction_creation_error` |
| Key of a reversed transaction | `ReversedTransactionRedemptionError`; nothing is changed or enrolled. v1: 422 `{"Error": ...}`. v2: 422 `transaction_creation_error` |

Both refusals subclass `RedemptionIdempotencyKeyError`, which the endpoints catch. They answer with the same fixed
message (`IDEMPOTENCY_KEY_NOT_USABLE_MESSAGE`), never the exception's text: it names the existing transaction, which may
be another learner's, and enterprise-access passes v2's `detail` on to the learner. To find the transaction and the
reason, search this service's logs for `Refusing to redeem`.

## Keys generated without a caller key (ENT-12581)

`_redemption_idempotency_key()` starts from openedx-ledger's `create_idempotency_key_for_transaction()` (ledger,
quantity, learner, content, policy). If the learner has reversed redemptions of the content in this ledger, it appends
a SHA-256 hash of their sorted uuids. So:

- **A retry after a failure reuses the failed row.** Nothing new is reversed between the two attempts, so the key is
  the same. The ENT-12411 characterization test pins this.
- **The first attempt after a refund gets a new transaction** and charges the subsidy again. Before ENT-12581 it got
  the reversed row back and committed it again: the learner was enrolled again and the balance didn't change.
- **Without reversals the key is unchanged**, so transactions that failed before the deploy are still retried.

## Non-obvious details

- **openedx-ledger's key helper ignores extra inputs.** `create_idempotency_key_for_transaction()` hashes only
  `lms_user_id`, `content_key` and `subsidy_access_policy_uuid` and silently drops any other keyword, so the reversed
  uuids are hashed into a suffix here instead.
- **"Reversed" means the transaction has a `Reversal` row, in any state.** The key and the refusal use the same test,
  so a reversed row is never reachable without a caller key. Reversals are only ever created committed today.
  It is deliberately not `is_transaction_reversed()` (committed reversals only), which the split redemption guard,
  reconciliation and the spend CSV use. The ledger balance adds back a reversal's quantity whatever its state, and
  `redeem()` returns the learner's existing transaction only if it has no reversal at all
  (`get_committed_transaction_no_reversal()`, pinned by `test_existing_transaction_with_reversal`). With the narrower
  test, a transaction with a non-committed reversal would be neither returned nor refused, and would be committed
  again for free. The two rules give the same answer for every reversal written today.
- **The refusal is a backstop.** It covers a caller re-sending the key of a reversed transaction and a reversal
  written between generating the key and creating the transaction. It runs after `create_transaction()`, so the
  `created` event has already been sent for the existing row, as it is when a failed row is retried.
- **Both refusals must stay between creating the transaction and marking it pending.** The KD-17 refactor (ENT-12431)
  splits `_create_redemption()` into helpers at exactly that point. `SubsidyRedemptionAfterReversalTestCase` fails if
  either check, or the reversals in the generated key, are lost.
- **A key is bound to the learner and content it was first used for.** The ledger's `get_or_create()` matches on the
  key alone (the learner is only in its `defaults`), so without this check a caller key that matched another learner's
  failed row would enroll this learner against it and commit it. `lms_user_id` is compared as a string, because
  form-encoded v1 requests send it as one.
- **v1 validates the key itself.** It reads `request.data` directly, so it returns 400 when the key isn't a string of
  at most 255 characters (the ledger's column length). v2 validates it with `TransactionCreationRequestSerializer`.
