# Split Redemptions

## Overview
`POST /api/v2/split-redemptions/` enrolls a learner once, paid for by two subsidies of the same enterprise customer
(Multi-Plan Learner Credit Funding, spec KD-2). enterprise-access decides the legs; this service checks them and
executes the split. The view is `SplitRedemptionCreate` in `apps/api/v2/views/split_redemption.py`; its contract
(request serializer, error envelope and documented responses) is in `apps/api/v2/serializers/split_redemptions.py`.

- **ENT-12422 (built):** route, authorization, validation and error codes. Nothing is written yet. A request that
  passes every check gets **501** `not_implemented`.
- **ENT-12426 (next):** the guard (an existing or in-flight redemption returns 200 or 409 `redemption_in_progress`)
  and the claim (the live `SplitEnrollmentRecord`).
- **ENT-12423 (next):** create both legs, enroll once with leg 1's id, commit; returns 201 or 202. It replaces
  `SplitRedemptionCreate._redeem()` and receives a `ValidatedSplitRedemption`.

The API schema already documents 200, 201, 202 and 409, but until ENT-12426 and ENT-12423 ship the endpoint returns
only errors and 501. Don't tell enterprise-access it works before then.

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

`split_leg_balance_exceeded` and `redemption_in_progress` are defined in `ErrorCodes` for ENT-12423 and ENT-12426.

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
