# Approval details on the admin transaction list

Endpoint: `GET /api/v2/subsidies/<subsidy_uuid>/admin/transactions/?include_approval_details=true`
(`TransactionApprovalSerializer` in `enterprise_subsidy/apps/api/v2/serializers/transactions.py`).

Adds two fields to each transaction, for spend that came from an approved Browse and Request learner credit request:

| Field | Value |
| --- | --- |
| `approved_by` | Email of the admin who approved the request. |
| `approved_on` | When it was approved, ISO 8601 in UTC with a `Z` suffix (same format as `created`). |

Both are `null` for any other transaction (a direct redemption, a deposit, an old transaction).

## Where the data comes from

This service stores no approval data of its own. The approval lives in enterprise-access
(`LearnerCreditRequest.reviewer` and `reviewed_at`). When enterprise-access redeems an assignment that came from an
approved request, it adds `approved_by` and `approved_on` to the `metadata` of the transaction create request, and the
ledger stores them in `Transaction.metadata`. The serializer lifts them out of metadata. There is no migration, and no
call to enterprise-access at read time.

So a transaction made before enterprise-access started sending them has `null` for both.

## Gotchas

- **Opt-in, never the default.** enterprise-access's can-redeem reads this list for one learner and returns the
  transactions to the learner as-is, so the default response must not carry an admin's email. Don't make the flag
  default on, and don't send it from can-redeem. The learner-scoped list (`transaction-user-list`) ignores the flag.
  It is a separate flag from `include_split_funding`, and the two can be combined
  (`TransactionAdminApprovalSerializer`).
- **`metadata` never shows the two keys.** Learners read `metadata`: their own transaction list, and enterprise-access
  returns the create response and the admin list rows to them (redeem, can-redeem). So
  `TransactionSerializer.get_metadata()` removes `APPROVAL_METADATA_KEYS` (defined in `transaction/constants.py`) from
  every response. Django admin still shows the stored metadata.
- **Metadata is free-form and set by the caller.** This service doesn't verify the two keys. Operators create
  transactions, and enterprise-access is expected to set them only from its own approval record, never from metadata
  a learner sent. A missing, null, empty or wrongly typed value is returned as `null` rather than failing the page,
  and so is a timestamp that is not a real date or is out of range once converted to UTC (DRF raises its own
  `ValidationError` for that, so `get_approved_on()` catches both it and `ValueError`).
  A timestamp with no offset is read as UTC, and one that isn't a valid date is `null`.
- **The keys have to survive the ledger call.** `metadata` is splatted into `create_transaction(..., **metadata)`, so
  a key that matched one of its named parameters would silently set a column instead of landing in
  `Transaction.metadata` (see `deposit_metadata.md`). `approved_by` and `approved_on` are not parameters.
  `test_approval_sent_on_redemption_is_listed` guards this end to end.
- **The approver's email outlives the admin's account.** It stays in `Transaction.metadata` (and the warehouse copy)
  after that admin is retired, and this service has no retirement path for it. The planned ledger scrub (ENT-12467,
  fix F5) must add `metadata.approved_by`: it is the reviewer's email, so a scrub keyed on the transaction's
  `lms_user_id` won't find it.
- **No extra queries.** The values come from the row itself, so unlike `split_funding` there is nothing to prefetch.
