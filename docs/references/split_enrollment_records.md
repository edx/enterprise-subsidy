# Split Enrollment Records

## Overview
Multi-Plan Learner Credit Funding funds one enrollment from more than one subsidy (**ENT-12412**, spec KD-4 and
KD-15). The ledger assumes one transaction per enrollment, so `apps/transaction/models.py` links the transactions that
together fund one enrollment, without changing openedx-ledger.

- **`SplitEnrollmentRecord`:** one enrollment (enterprise customer, learner, content key) funded by more than one
  subsidy. Holds `state`, `planned_legs`, `total_quantity` (negative USD cents) and `fulfillment_identifier`.
- **`SplitEnrollmentLeg`:** one ledger `Transaction` paying part of a record. Its amount, subsidy and budget are read
  from the transaction, not copied.
- **Created by:** migration `transaction.0001_split_enrollment_models`. Phase 1a ships these tables dormant: nothing
  reads or writes them yet.
- **Admin:** read-only, under **Transaction** in the Django admin. Legs are shown inline on the record.

## Admin API visibility (`split_funding`)
**ENT-12419**, spec KD-13 / REQ-008. `GET /api/v2/subsidies/<uuid>/admin/transactions/?include_split_funding=true`
adds a read-only `split_funding` to every row, through `TransactionAdminSerializer` in
`api/v2/serializers/transactions.py`. Without the parameter (or with any value but `true`), rows have exactly the
base `TransactionSerializer` fields and the list makes no split queries:

```json
{
  "split_record_uuid": "…", "state": "committed", "total_quantity": -5000,
  "legs": [
    {"leg_order": 1, "transaction_uuid": "…", "subsidy_uuid": "…", "subsidy_access_policy_uuid": "…",
     "quantity": -3000, "reversed": false},
    {"leg_order": 2, "transaction_uuid": "…", "subsidy_uuid": "…", "subsidy_access_policy_uuid": "…",
     "quantity": -2000, "reversed": true}
  ]
}
```

It is `null` for a transaction funded by one subsidy. Each subsidy's list shows only its own leg's row, but both rows
carry the same split, with every leg. `state` and `total_quantity` come from the record; each leg's amount, subsidy and
policy come from its own transaction, with ledger signs (spend is negative cents). A leg is `reversed` when its own
transaction has a committed reversal (`is_transaction_reversed()` in `apps/transaction/utils.py`, shared with the
spend CSV's "Refunded" status and reconciliation); it is never inferred from the record's state.

- **`total_quantity` may not equal the sum of the legs.** It is the record's planned total. A `pending` or `failed`
  split can have fewer legs than planned, so API users must not assume the two match.
- **Every leg must belong to the record's customer.** Nothing in the database enforces it, so the serializer checks
  each leg's subsidy against `SplitEnrollmentRecord.enterprise_customer_uuid` (using the prefetched subsidies, at no
  query cost). On a mismatch, or a leg whose ledger has no subsidy, it returns `split_funding: null` and logs an
  error, rather than show another customer's subsidies, budgets or amounts.
- **Opt-in, because enterprise-access relays this list to learners.** enterprise-access's can-redeem fetches a
  learner's transactions from this admin list (the v2 subsidy client's `list_subsidy_transactions()`, called as an
  operator) and returns them to the learner portal unfiltered, as `redemptions`. If `split_funding` were on by
  default, learners would receive split details (contrary to KD-14 and REQ-007), and can-redeem would pay for the
  split queries (REQ-009). Never make it the default, and never pass `include_split_funding` from enterprise-access.
  The admin portal passes it.
- **The OpenAPI schema documents rows with `TransactionAdminListItemSerializer`, not `TransactionAdminSerializer`.**
  drf-spectacular marks read-only fields as required (this repo doesn't set `COMPONENT_NO_READ_ONLY_REQUIRED`), so
  the runtime serializer's `split_funding` would be documented as always present, although default rows omit it.
  The documentation-only serializer declares it optional and nullable. A test checks both kinds of response
  against the generated schema.

- **Admin-only.** The learner-readable `/api/v1/transactions/<uuid>/` and the v2 learner list share the base
  `TransactionSerializer` and must never include it. Don't add `split_funding` to the base serializer or to
  `TransactionBaseViewMixin`.
- **No per-row queries.** When opted in, the view applies `TransactionAdminSerializer.optimize_queryset()`: the
  split leg and record are joined into the page query, and one prefetch loads every sibling leg with its
  transaction, subsidy and reversal. Legs are sorted in Python, since `order_by()` on a prefetched manager queries
  again.

## Spend CSV export
**ENT-12450**, spec OQ-24. The admin spend CSV keeps one row per leg and adds Split Funded, Total Price (the record's
`total_quantity`) and Split Record UUID columns; see `learner_credit_spend_export.md`.

## Gotchas
- **One live split per enrollment is enforced by the database.** The unique constraint `unique_live_split` covers
  (customer, learner, content key, `is_live`). `is_live` is True while `pending`, `committed` or `reversing`, and
  NULL otherwise, because NULLs never collide in a unique index. Django skips conditional unique constraints on
  MySQL, so don't replace this with `UniqueConstraint(condition=...)`.
- **`is_live` must never be False.** The unique index treats True, False and NULL as different values, so a live
  record saved with False can coexist with another live record (True) for the same enrollment, which defeats the
  one-live-split guarantee. Two False records for the same enrollment would also collide. `save()` always derives it
  from `state`.
- **Bulk paths keep `is_live` in sync too.** `QuerySet.update(state=...)` and `bulk_create()` bypass `save()`, so
  the model's QuerySet derives `is_live` on both. `update()` must set `state` to a plain value (not an expression),
  and can't set `is_live` directly; otherwise it raises `ValueError`. Prefer `transition_to()` for single records.
- **`planned_legs` and leg rows are write-once.** Changing them through `save()` or `QuerySet.update()`, or
  deleting a leg (one or in bulk), raises `SplitEnrollmentWriteOnceException`. `bulk_update()` goes through
  `update()`, so the same rules apply to it.
- **Nothing here can be deleted while legs exist.** Legs are `on_delete=PROTECT` to both the record and the ledger
  `Transaction`, so deleting either raises `ProtectedError`.
- **`fulfillment_identifier` is not unique.** The enterprise fulfillment uuid repeats across re-enrollments.
- **`makemigrations` generates unrelated drift.** On `main` it also writes an `openedx_ledger` migration into
  site-packages, from drift in the installed openedx-ledger. Don't commit it. The split migration depends on
  `openedx_ledger.0016_mariadb_uuid_conversion`.

## Reconciliation (`reconcile_split_enrollments`)
**ENT-12420.** A management command that finds split enrollments needing attention and logs what reconciliation would
do with each. Phase 1a only reports: `--fix` raises unless `ENABLE_SPLIT_RECONCILIATION_FIX` is set, and its rules
aren't implemented yet. The logic lives in `apps/transaction/reconciliation.py`, so the `--fix` work can reuse it.

```
./manage.py reconcile_split_enrollments [--record <uuid>] [--max-records 200]
```

It selects, in this order (the duplicate check runs first so a backlog of stale records under `--max-records` can't
hide its P1 alert; once the cap is hit, no new records are added, but records already selected still collect every
rule they match):

| Rule | Selects | Age measured from |
|---|---|---|
| `duplicate_live_redemption` | **live** records from the last 7 days whose enrollment has another live ledger transaction in any of the customer's ledgers. Logged as `[P1] SPLIT_RECONCILIATION_DUPLICATE_LIVE_REDEMPTION`. A failed or reversed split doesn't count: a later redemption of its enrollment is the expected retry. | `created` |
| `stale_pending` | `pending` records older than 10 minutes (a request owns one for at most the 300 s worker timeout) | `created` |
| `stale_reversing` | `reversing` records older than 15 minutes (a refund cascade step failed) | `modified`, the time it entered `reversing` (`transition_to()` updates it) |

For each record it logs the state, `age` (since `created`), `in_state` (since `modified`), rules, the legs found and
how (leg row, or the ledger idempotency key `split-<record uuid>-<leg_order>` when the leg row is missing), the
action, and evidence. `--record <uuid>` for a record that matches no rule logs its state and ages instead. A dry run
changes nothing, so when `--max-records` is hit the same records come first on the next run. A pending record's
action:

| Legs found | Action |
|---|---|
| none, or any `created` (and none `committed`), with no `fulfillment_identifier` | `fail_all_legs` (legs move to pending only after every leg exists, so the enroll was never attempted) |
| none, or any `created`, **with** a `fulfillment_identifier` | `manual_review` (the identifier is saved only after the enroll succeeds, so the legs were most likely not found; failing them could cancel a real enrollment) |
| all `pending`, no `fulfillment_identifier` | `resend_enroll_to_learn_fulfillment` |
| all `pending`, `fulfillment_identifier` set | `verify_fulfillment_then_commit` (the edx-enterprise lookup is part of `--fix`) |
| some or all `committed`, the rest `pending`, `fulfillment_identifier` set | `commit_remaining_legs` (`--fix` must still read F first, per the spec's "F known" row: if the fulfillment was revoked, commit and then run the revoke handler) |
| any `committed` leg with no `fulfillment_identifier` | `manual_review` (step 7 saves F before any commit, so this breaks the contract) |
| a leg missing next to pending or committed ones, `committed` next to `created`, a reversed leg, or anything else | `manual_review` (a missing leg there likely exists but wasn't found, so it's unknown whether the enroll happened; a committed leg means the enroll happened, so failing the others would lose credit) |

A `reversing` record's action is `reverse_remaining_legs`. Each run logs counts per rule and per action, and exits
non-zero if any record errored. It never writes and never calls `create_transaction()`: the ledger checks the balance
before its idempotency lookup, so re-creating a leg that drained its ledger would raise instead of returning the leg.

**Gotcha:** the split redemption must create each leg's transaction with `split_leg_idempotency_key()` from
`reconciliation.py`, or reconciliation can't find legs whose rows were never written.
