# Learner Credit Spend CSV Export

## Overview
`GET /api/v2/subsidies/<subsidy_uuid>/admin/transactions/export/` streams a subsidy's learner spend as a CSV file,
for the admin portal's "Spent" report download (**ENT-10608**). Enterprise admins reach it through
enterprise-access (`GET /api/v1/subsidy-access-policies/transactions/export/`), which checks the admin's access and
calls this endpoint with its own operator credentials.

- **View:** `TransactionAdminExport` in `apps/api/v2/views/transaction.py`
- **CSV formatting:** `apps/api/csv_exports.py`
- **Filters:** `TransactionExportFilterSet` in `apps/api/filters.py`

## Contract

| Query param | Notes |
|---|---|
| `enterprise_customer_uuid` | Optional. If given and it doesn't own the subsidy, the response is 404. |
| `subsidy_access_policy_uuid` | Optional. Only spend redeemed via this policy (budget). |
| `start_date` / `end_date` | Optional, `YYYY-MM-DD` only, UTC, both inclusive whole days. `end_date` before `start_date` is a 400. |
| `search` | Optional. Matches learner email or course title. |

| Status | When |
|---|---|
| 200 | `text/csv; charset=utf-8` attachment, streamed. |
| 400 | Invalid params (JSON body). |
| 401 / 403 | Not authenticated / lacks `PERMISSION_CAN_READ_ALL_TRANSACTIONS` (admin-level) for the subsidy's customer, or the subsidy doesn't exist (same as the admin list). |
| 404 | Malformed `subsidy_uuid` (the route uses a `uuid` converter; a plain one would 500), or `enterprise_customer_uuid` doesn't own the subsidy. |
| 405 | Any method other than GET, including HEAD (DRF would otherwise run the whole export for it). |

Columns: Learner Email, Learner ID, Course Title, Course Key, Date Spent (UTC), Course Start Date (UTC), Amount
Spent, Unit, Status (`Spent` / `Refunded`), Policy UUID, Split Funded (`Yes` / `No`), Total Price, Split Record UUID.
New columns go at the end, so existing columns keep their position for anyone parsing the file.

## Split-funded enrollments
**ENT-12450**, spec OQ-24 (Data asked for "Split funded", "Total price" and `split_record_uuid`; the headers follow
this file's Title Case). A split-funded enrollment (see `split_enrollment_records.md`) stays one row per leg: each leg
is a transaction in its own subsidy, so each subsidy's report has only its own leg's row, with that leg's Amount Spent,
Policy UUID and Status.

| Column | Single-budget row | Split leg row |
|---|---|---|
| Split Funded | `No` | `Yes` |
| Total Price | Same as its Amount Spent | The split record's `total_quantity`, formatted like Amount Spent (both legs show the same total) |
| Split Record UUID | Blank | The `SplitEnrollmentRecord` uuid. Both legs' rows show it, which is how to pair them |

- **Total Price is the record's total, not the sum of the rows.** It isn't reduced when a leg is refunded: a refunded
  leg's row says `Refunded` and keeps its split's columns. Sum Amount Spent, not Total Price, for spend totals.
- **Another customer's split is never shown.** As for `split_funding` on the admin list, if the split record's
  `enterprise_customer_uuid` isn't the row's subsidy's customer, the row is exported as single-budget spend and an
  error is logged. Nothing in the database enforces that they match.
- enterprise-access streams this file through unchanged, so it needs no change for new columns.

## Gotchas

- **Admin-level permission, not the v1 viewset.** The v1 `TransactionViewSet` uses the learner-level
  `PERMISSION_CAN_READ_TRANSACTIONS`, and only filters a learner's rows using roles from the JWT. A learner whose role
  comes from a database assignment would pass the check without that filter. A bulk export of learner emails must use
  the admin-level permission, like the v2 admin list.
- **What counts as spend:** only `COMMITTED` transactions that are neither deposits (including the starting balance)
  nor adjustments; see `Subsidy.spend_transactions()`. A committed reversal is reported as `Refunded`;
  everything else as `Spent` (not the ledger's `Committed`, which means nothing to an admin).
- **Course Start Date** mirrors the Spent table's "Start Date" column: it is `Transaction.course_run_start_date`,
  captured when the spend was made (or by `backpopulate_transaction_course_run_start_date`), so it can be stale if
  the run was rescheduled, and is blank when it was never captured.
- **Amounts:** spend is a negative quantity. It is negated (not `abs()`-ed) so an unexpected positive row is visible
  as a negative amount. `usd_cents` is converted to dollars with `Decimal`; `seats` is reported as a count.
- **Spreadsheet formula injection:** email, course title and course key come from learners or partners. Cells
  starting with `= + - @ \t \r \n` are prefixed with `'` (OWASP CSV injection guidance).
- **Excel encoding:** the file starts with a UTF-8 BOM so Excel doesn't garble non-ASCII titles.
- **Dates:** on Python 3.11+, Django's `parse_datetime('2024-01-10')` returns midnight rather than `None`, so
  hand-rolled "date means end of day" parsing silently breaks. Use `DateFilter` with `lookup_expr='date__lte'`
  instead.
- **Streaming and query count:** rows are produced from `queryset.iterator()` through `StreamingHttpResponse`. The
  view's queryset goes through `optimize_spend_report_queryset()` in `csv_exports.py`, which joins everything a row
  reads (ledger and subsidy, reversal, split leg and record). Use `select_related`, not `prefetch_related`, for new
  row data: on Django 5, `iterator()` without a `chunk_size` raises `ValueError` on a queryset with prefetches. The
  query count is constant in the number of rows, including split legs (there are tests).
  Note that on MySQL this does **not** avoid buffering the result set: the driver reads the whole result before
  Django yields the first row, so `iterator()` bounds the *model instances* held at once, not the raw rows. What
  streaming buys here is a response that starts before the CSV is fully rendered, not constant memory. A subsidy
  large enough to be a memory problem would need a different approach (chunked queries or an async job).
- **Content negotiation:** a client may send `Accept: text/csv`. Error responses are still JSON (served as
  `text/csv` in that case); the CSV body itself never goes through a renderer.
