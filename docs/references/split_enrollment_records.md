# Split Enrollment Records

## Overview
Multi-Plan Learner Credit Funding funds one enrollment from more than one subsidy (**ENT-12412**, spec KD-4 and
KD-15). The ledger assumes one transaction per enrollment, so `apps/transaction/models.py` links the transactions that
together fund one enrollment, without changing openedx-ledger.

- **`SplitEnrollmentRecord`:** one enrollment (enterprise customer, learner, content key) funded by more than one
  subsidy. Holds `state`, `planned_legs`, `total_quantity` (negative USD cents) and `fulfillment_identifier`.
- **`SplitEnrollmentLeg`:** one ledger `Transaction` paying part of a record. Its amount, subsidy and budget are read
  from the transaction, not copied.
- **Created by:** migration `transaction.0001_split_enrollment_models`. Phase 1a ships these tables dormant: no split
  is created until ENT-12423 ships. Until then they are only read, by the split redemption endpoint's guard
  (ENT-12426, see split_redemptions.md), the refund cascade and reconciliation (both below).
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

## Refund cascade (`apps/transaction/split_refunds.py`)
**ENT-12413**, spec KD-7 (risk TR-12). When any leg of a split is reversed, its other legs are reversed too, so no
plan stays charged for a refunded enrollment.

**Why it lives in the `TRANSACTION_REVERSED` receiver.** Every reversal path ends in openedx-ledger's
`reverse_full_transaction()`, which sends the `TRANSACTION_REVERSED` Django signal (synchronous, not Kafka or Celery)
to `listen_for_transaction_reversal()` in `apps/transaction/signals/handlers.py`. That covers:

| Path | Trigger | Leg | Refund window checked |
|---|---|---|---|
| Learner unenrollment | `LEARNER_CREDIT_COURSE_ENROLLMENT_REVOKED` event → `handle_lc_enrollment_revoked()` | leg 1 only (edx-enterprise stores leg 1's transaction id) | yes |
| Hourly backstop | `write_reversals_from_enterprise_unenrollments` command | leg 1 only | yes |
| ECS "Unenroll & Refund" | Django admin, openedx-ledger's `ReverseTransactionView` | either leg | no |
| Reconciliation (Phase 1b) | `refund_split_legs()` for a split left `reversing` | any leg without a reversal | no |

**Flow.**
1. Before the existing fulfillment cancel and event, the receiver calls `start_split_refund_cascade()`. It looks the
   leg up by transaction (`SplitEnrollmentLeg.transaction`), never by fulfillment uuid. A transaction that isn't a
   leg is left exactly as before.
2. A `committed` split moves to `reversing` in the same database transaction as the reversal, so the two commit or
   roll back together. If the fulfillment cancel then fails, the receiver raises, both roll back and the cascade
   never runs. If this step fails (a lock timeout, say), the reversal rolls back before the learner is unenrolled or
   enterprise-access is told.
3. The cascade, `refund_split_legs()`, runs in `on_commit(robust=True)`: it reverses each leg that has no reversal
   (`reverse_split_leg()`, idempotency key `split-<record uuid>-<leg_order>-reversal`), then marks the split
   `reversed`, which sets `is_live` to NULL and releases the enrollment.
4. Each cascade reversal sends `TRANSACTION_REVERSED` again, so the receiver cancels the fulfillment again
   (edx-enterprise answers 200, "Enrollment is already canceled") and emits `LEDGER_TRANSACTION_REVERSED` for that leg.
   The split is already `reversing` and every leg has a reversal, so no further reversal is written.

**Rules.**
- **Only a `committed` split cascades** (or one already `reversing`, so refunding a remaining leg by hand finishes a
  split whose cascade failed). A leg reversed while its split is `pending` or `failed` is logged as a warning and the
  split keeps its state; reconciliation reports a pending split with a reversed leg for manual review. A `reversed`
  split is only logged at info: openedx-ledger sends `TRANSACTION_REVERSED` again when a reversal is retried with the
  same idempotency key, for example "Unenroll & Refund" submitted twice.
- **The refund window is decided once,** by the path that reverses the first leg. The cascade follows it, and still
  reverses a leg whose subsidy has expired (ECS reconciles that ledger, as for any refund).
- **Not behind any feature switch,** so splits that already exist still refund after the multi-plan switch is
  turned off.
- **A failed cascade leaves the split `reversing`,** holding its enrollment (for example, when edx-enterprise fails
  to cancel the fulfillment for a cascaded leg). Per-leg errors are logged with the split and transaction uuids and
  the other legs are still tried; `robust=True` logs anything else instead of raising it to the path that made the
  first reversal. Reconciliation reports `reversing` splits older than 15 minutes as `reverse_remaining_legs`; its
  `--fix` (not built yet) will rerun `refund_split_legs()`, which is idempotent.
- **Some legs can't be reversed by any path,** so their split stays `reversing` until someone fixes the leg: a leg
  whose transaction has no `fulfillment_identifier` (the receiver refuses to reverse one) or isn't `committed`. Both
  break the split's contract. Reconciliation still reports them as `reverse_remaining_legs`, which would fail the same
  way, so its `--fix` (ENT-12434) must send them to manual review instead.

**Gotchas.**
- **Every reversal now looks up a split leg, split or not.** `start_split_refund_cascade()` runs inside every
  reversal's durable block, so if the `SplitEnrollmentLeg` query fails (for example, its table is missing), every
  refund fails. It is one indexed lookup on the one-to-one `transaction_id`.
- **Siblings must be reversed after the commit.** The receiver runs inside `reverse_full_transaction()`'s durable
  atomic block, where a second `reverse_full_transaction()` raises `RuntimeError` (a durable block can't be nested).
  This is the first `on_commit` in the repo.
- **The `on_commit` callback must be a plain function or lambda, not `functools.partial`.** With `robust=True`, Django
  logs a failing callback using its `__qualname__`, which a partial doesn't have, so the logging itself raises
  `AttributeError` and the failure escapes.
- **Never call `reverse_full_transaction()` for a leg that already has a reversal.** With the same idempotency key it
  returns the existing reversal but sends `TRANSACTION_REVERSED` again; with a different key it raises
  `IntegrityError` on `Reversal`'s one-to-one constraint. `reverse_split_leg()` checks first.
- **Two paths can still race between that check and the write** (TR-18, ENT-12418): the cascade and the learner
  unenrollment handler on leg 1, or, for any transaction, the handler and ECS's "Unenroll &
  Refund". Both the cascade and `reverse_transaction()` write through `reverse_full_transaction_once()`: when its
  write raises `IntegrityError` and the transaction now has another path's reversal, it logs `[REVERSAL_RACE]` at INFO
  with the transaction uuid and returns `None`. Any other `IntegrityError` is raised. The loser sends no second
  reversed event, and the handler returns False (no reversal written). `reverse_full_transaction()` runs in a durable
  atomic block, so the helper never runs inside an outer `atomic()`: don't wrap it in one, or Django raises
  `RuntimeError`. The re-read after the failed write runs in autocommit and sees the other path's committed reversal
  at READ COMMITTED (Django's MySQL default) or REPEATABLE READ.
- **Tests run on-commit callbacks in a different order than production.** In a `TestCase`,
  `captureOnCommitCallbacks(execute=True)` runs a callback registered by another callback only after it returns; in
  production, the cascade scheduled by a sibling's own reversal runs as soon as that reversal commits, and finishes
  the split first. Both end `reversed`; `SplitRefundCascadeCommitTests` covers the production order with real commits.

## Reconciliation (`reconcile_split_enrollments`)
**ENT-12420, ENT-12433.** A management command that finds split enrollments needing attention and logs what
reconciliation would do with each. Selection and actions live in `apps/transaction/reconciliation.py`. `--fix`
(ENT-12433, `apps/transaction/reconciliation_fix.py`) settles stale pending splits; it raises unless
`ENABLE_SPLIT_RECONCILIATION_FIX` is set. See "`--fix` rules" below.

```
./manage.py reconcile_split_enrollments [--fix] [--record <uuid>] [--max-records 200]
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

A `reversing` record's action is `reverse_remaining_legs`, for ENT-12434 to carry out with the refund cascade's
`refund_split_legs()` (except for legs no path can reverse; see "Refund cascade"). Each run logs counts per rule and
per action, and exits non-zero if any record errored. A dry run never writes. Neither mode calls
`create_transaction()`: the ledger checks the balance before its idempotency lookup, so re-creating a leg that drained
its ledger would raise instead of returning the leg.

### `--fix` rules (ENT-12433)
`--fix` acts only on `stale_pending` records. Duplicates and `reversing` records are still only reported (outcomes
`no_action_duplicate`, `no_action_reversing`; ENT-12434 owns them). edx-enterprise's fulfillment F decides, read with
`EnterpriseApiClient.get_fulfillment()`. Before the enroll may have happened, the split fails all legs; after it, it
only rolls forward (KD-3).

| Action | What `--fix` does | Outcome |
|---|---|---|
| `fail_all_legs` | rolls back every created or pending leg, then fails the record | `failed` |
| `resend_enroll_to_learn_fulfillment` | re-sends the enroll with leg 1's transaction id and `force_enrollment`, saves F, then settles as below. A definitive 4xx fails the legs and record | `failed`, or as below |
| `verify_fulfillment_then_commit`, `commit_remaining_legs` | F holds leg 1: commits the pending legs with F, then the record. If F's enrollment has `unenrolled_at`, it then runs `shared_handle_lc_enrollment_revoked()` for leg 1 (refund window applies; the cascade refunds the other legs). F holds another transaction: fails the legs and record | `committed`, `committed_then_refunded`, `committed_unenrolled_not_refunded`, `failed` |
| anything else, or any check below fails | changes nothing; logs `[P1] SPLIT_RECONCILIATION_MANUAL_REVIEW` with the reason | `manual_review` |

An outcome that stays unknown (5xx, timeout, malformed enroll response, or a 401/403/408/429, which say nothing about
the enrollment) is raised: the record stays pending, counts as an error, and is tried on the next run. Each settled
record's state, F and legs are logged after the fix, and the run summary adds counts per outcome. Re-running is a
no-op: settled records are no longer selected.

Gotchas:
- **edx-enterprise re-links an existing fulfillment to whatever transaction id it is sent**, even an active one
  (`reactivate()` overwrites `transaction_id`). So `--fix` never re-sends the enroll while another live transaction
  exists for the learner and course (`other_live_redemptions()`, no time window); that's a manual review.
- **The fulfillment GET has no `is_revoked`.** Revoked means `enterprise_course_enrollment.unenrolled_at` is set. It
  also needs `enterprise.can_access_admin_dashboard` (or staff) for the subsidy worker's OAuth user.
- **Never fail legs when one is committed**: that would give the course away. It's a manual review instead.
- **Every write is compare-and-set** (record still pending, F still empty; legs re-read before each write), so a
  record that changed under the run raises `ReconciliationConflict` and is left for the next run.

**Gotcha:** the split redemption must create each leg's transaction with `split_leg_idempotency_key()` from
`reconciliation.py`, or reconciliation can't find legs whose rows were never written.
