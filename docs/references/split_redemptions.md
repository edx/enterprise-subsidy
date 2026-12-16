# Split Redemptions

## Overview
`POST /api/v2/split-redemptions/` enrolls a learner once, paid for by two subsidies of the same enterprise customer
(Multi-Plan Learner Credit Funding, spec KD-2). enterprise-access decides the legs; this service checks them and
executes the split. The view is `SplitRedemptionCreate` in `apps/api/v2/views/split_redemption.py`; its contract
(request serializer, error envelope and documented responses) is in `apps/api/v2/serializers/split_redemptions.py`.

- **ENT-12422 (built):** route, authorization, validation and error codes.
- **ENT-12426 (built):** the guard, wired into the endpoint: an existing or in-flight redemption of the enrollment is
  returned with 200 or 409 `redemption_in_progress`. The claim is built but **not called** by the endpoint. Nothing
  is written yet: a valid request with no existing redemption gets **501** `not_implemented`.
- **ENT-12423 (next):** claim, create both legs, enroll once with leg 1's id, commit; returns 201 or 202. It extends
  `SplitRedemptionCreate._redeem()`, which receives a `ValidatedSplitRedemption`.

The API schema already documents 201 and 202, but until ENT-12423 ships a valid request gets 200, 409 or 501. Don't
tell enterprise-access it works before then.

## Request
`lms_user_id`, `content_key`, optional `metadata` (copied to each leg) and `legs`: exactly two
`{subsidy_uuid, subsidy_access_policy_uuid, quantity}` in draw order, `quantity` in positive USD cents. There is no
idempotency key: the enrollment (customer, learner, content) identifies a split (KD-15). There is no price override.

## Checks, in order
Nothing is written when one fails. Every error, including DRF's own 401, 403, 405 and 415 and the Django `Http404`
and `PermissionDenied` it converts, has the `{"detail", "code"}` envelope (`SplitRedemptionCreate.handle_exception`
reads `code` from the response's `detail`). Only the 422 schema documents `canonical_price_cents`.

| # | Check | Failure |
|---|---|---|
| 1 | Body: types, required fields, `lms_user_id` within the ledger's 32-bit range, exactly two legs on different subsidies and different budgets, each `quantity` ≥ 1, `metadata` a JSON object without reserved keys | 422 `invalid_split_request` (the detail names each field, e.g. `legs[1].quantity: ...`) |
| 2 | Both subsidies exist (not soft-deleted) and belong to one customer, and the caller has `subsidy.can_create_transactions` for it | 403 `permission_denied`, same message for every reason |
| 3 | Both subsidies are `usd_cents` | 422 `invalid_split_request` |
| 4 | The content is in the customer's catalog | 422 `content_not_found` |
| 5 | The content isn't Executive Education (product source `2u`), and its price is at least 2 cents | 422 `split_not_supported_for_content` |
| 6 | Both subsidies are active | 422 `inactive_subsidy_creation_error` |
| 7 | The legs sum to `Subsidy.price_for_content()` | 422 `split_price_mismatch`, with `canonical_price_cents` |

`split_leg_balance_exceeded` is defined in `ErrorCodes` for ENT-12423.

## Guard and claim (ENT-12426, spec KD-15)
A split is identified by its enrollment, (customer, learner, content key); the request has no idempotency key. Both
steps live in `apps/transaction/split_redemption.py`.

**Guard (step 2), `find_existing_redemption()`, wired.** Runs after validation. It looks in every ledger of the
customer (soft-deleted subsidies included) for this learner's transactions of exactly this `content_key`:

| Found (the oldest wins) | Response |
|---|---|
| a `created` or `pending` transaction (wins over a committed one) | 409 `redemption_in_progress`, `{"detail", "code", "transaction"}` |
| else a `committed` leg of a split that isn't `committed` (`pending` or `reversing`) | 409 `redemption_in_progress`, as above |
| else a `committed` one without a committed reversal | 200, the transaction as the body |
| only `failed` ones, reversed ones, or none | no hit: the request goes on (today, 501) |

The transaction is serialized with `TransactionAdminSerializer`, so it has `split_funding` (`null` for a redemption
from one subsidy). A split leg is returned as its split's **leg 1**, the transaction edx-enterprise's enrollment names;
if leg 1 can't be found or isn't the same learner's, the leg found is returned and an error is logged. "Live" is
`reconciliation.LIVE_TRANSACTION`, the query form of `is_transaction_reversed()`. Nothing is written, so replaying a
request returns the same redemption with no new rows.

**Claim (step 3), `claim_split_enrollment(redemption)`, not wired.** Inserts a `pending`, live record with
`planned_legs` and `total_quantity`, and returns a `SplitClaim`:

- `SplitClaim(record)`, `created` True: the new record. ENT-12423 then creates the legs.
- `SplitClaim(live_record, existing)`, `created` False: a live split already holds the enrollment and nothing was
  written. Return `existing` with `SplitRedemptionCreate._existing_redemption_response()`: 200 with leg 1 if the split
  is `committed`, else 409. `existing.transaction` is None (409 with `"transaction": null`) while the split has no
  leg 1; enterprise-access maps that to 429 (ENT-12440, "409 without transaction").

A `failed` or `reversed` record has `is_live` NULL, so a new claim for its enrollment succeeds. The endpoint doesn't
claim yet because, without ENT-12423's later steps, every valid request would leave a `pending` live record that
answers the learner's retries with 409 until reconciliation fails it.

## Gotchas (guard and claim)
- **A reversing split is in progress, not done.** Its legs stay committed until the refund cascade reverses them, so
  both steps read the split record's state: only a `committed` split gets 200; `pending` and `reversing` get 409.
- **`planned_legs` quantities carry the ledger sign:** negative cents, the opposite of the request's positive
  `quantity`, so they sum to `total_quantity` and equal each leg transaction's `quantity`.
- **Only a `unique_live_split` violation is handled.** The insert runs in its own `transaction.atomic()` savepoint, so
  an outer transaction survives it. MySQL names the constraint in the message
  (`... for key 'transaction_splitenrollmentrecord.unique_live_split'`); SQLite names only its columns, so
  `is_unique_live_split_violation()` matches that column list exactly. Any other `IntegrityError` is raised.
- **If the conflicting split ends before it is read,** the enrollment is free, so the claim tries once more.
- **Call the claim outside any outer transaction**, as the ledger writes after it require anyway. Inside one it still
  works under READ COMMITTED, Django's MySQL default. In a REPEATABLE READ transaction, the plain read after a conflict
  can miss the other request's record, so a locking read follows it. It is only the fallback: each conflict keeps a
  shared lock on the live record, so simultaneous conflicts that all lock it deadlock (MySQL error 1213).
- **Content keys match case-insensitively on MySQL** (the column's collation), in both the guard's query and the
  `unique_live_split` constraint, and exactly on SQLite. Reconciliation's duplicate rule matches exactly, in Python.
- **The guard runs after every check,** as KD-15 orders the steps. So a replay of a committed redemption gets 422
  `split_price_mismatch` if the price has changed since, or `inactive_subsidy_creation_error` if a subsidy has expired,
  not the 200. Nothing is charged, and a request re-planned with the new price finds the redemption.
- **The 409 nests the transaction** under `transaction`, next to the error envelope, the way `split_price_mismatch`
  adds `canonical_price_cents`. The 200 body is the transaction itself.
- **`split_funding` must not reach learners.** This is an operator endpoint; enterprise-access must return only the
  transaction's own fields to the learner portal (KD-14).

## Gotchas
- **The body is checked before authorization.** The customer to authorize against comes from the legs, so a
  malformed body is a 422 even for a caller who isn't an operator. It reveals nothing beyond the published schema.
- **Mixed-customer legs are a 403, not `invalid_split_request`.** This follows ENT-12422's acceptance criteria; the
  spec's error table lists mixed customers under `invalid_split_request`. A subsidy that doesn't exist is also a 403,
  as on the other operator endpoints, and the message is the same, so a caller can't probe other customers.
- **The missing-customer 403 is explicit, not left to edx-rbac.** The rules deny a `None` context, but Django's
  `has_perm()` returns True for an active superuser whatever the context. Once the legs name one customer, a superuser
  passes without an operator role, as on the other operator endpoints. That is deliberate.
- **Every 403 is logged with its reason.** The response is the same for every reason, so trace a 403 that
  enterprise-access reports through the log line `[split redemption] Denied user <id> for subsidies [...]: <reason>`,
  where the reason is a missing subsidy, the customers the subsidies belong to, or the customer the caller isn't an
  operator for.
- **enterprise-access sends its JWT in the Authorization header,** not a cookie. The edx-rbac rules find it through
  the DRF request's `auth`, so `_authorize()` calls `crum.set_current_request(request)` before `has_perm()`; without it
  a JWT-only operator gets a 403.
- **`canonical_price_cents` is an integer.** `APIException` turns every value in a dict `detail` into a string, so
  `SplitPriceMismatchAPIException` sets it after `__init__`.
- **Reserved metadata keys** come from the signatures of `Subsidy.create_transaction()` and
  `openedx_ledger.api.create_transaction()` (via `reserved_metadata_keys()`), plus `split_record_uuid`, which the split
  writes. If ENT-12423 forwards metadata through other functions, add them to `RESERVED_SPLIT_METADATA_KEYS`.
- **Precedence matters to the caller.** Errors it must not retry (`invalid_split_request`, `content_not_found`,
  `split_not_supported_for_content`) come before `inactive_subsidy_creation_error` and `split_price_mismatch`, which
  make enterprise-access re-plan once (KD-12). So a request that can never succeed doesn't cost a re-plan.
- **Content without a price costs 0.** `ContentMetadataApi.price_for_content()` falls back to
  `DEFAULT_CONTENT_PRICE` (0), never None. Two legs of at least 1 cent can't pay 0 or 1 cent, and re-planning can't
  help, so prices below 2 cents are `split_not_supported_for_content`, not `split_price_mismatch`.
- **Error details never echo an exception's message** (CodeQL's information-exposure rule): a parse error or a
  missing catalog entry gets a fixed message.
- **A catalog outage is a 500.** A 404 from either catalog lookup (price or product source) maps to
  `content_not_found`; anything else propagates, and enterprise-access treats a 5xx as an unknown outcome and replays
  once.
- **Known pre-existing catalog issues, shared with single-budget redemption:** a float catalog price is converted with
  `int(Decimal(float) * 100)`, so 19.99 becomes 1998 cents; and an empty catalog response raises `AttributeError` in
  `get_course_run()` (a 500). enterprise-access plans from this service's own integer price, so the split stays
  consistent, but both are worth fixing in `content_metadata/api.py`.
