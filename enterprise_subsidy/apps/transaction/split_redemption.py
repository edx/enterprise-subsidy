"""
Steps 2 and 3 of the split redemption contract (spec KD-15): the duplicate guard and the enrollment claim.

A split is identified by its enrollment: (enterprise customer, learner, content key). The request carries no
idempotency key. The guard finds a redemption of the enrollment that already holds it, in any of the customer's
ledgers. The claim inserts the live ``SplitEnrollmentRecord`` that holds the enrollment while the split runs; the
``unique_live_split`` constraint lets only one live record exist per enrollment.

``POST /api/v2/split-redemptions/`` runs the guard, but doesn't claim yet: ENT-12423 calls ``claim_split_enrollment()``
together with the legs, the enrollment and the commit. See docs/references/split_redemptions.md.
"""
import logging
from dataclasses import dataclass
from uuid import UUID

from django.db import IntegrityError, transaction
from openedx_ledger.models import Transaction, TransactionStateChoices

from enterprise_subsidy.apps.subsidy.models import Subsidy
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentRecord, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.reconciliation import LIVE_TRANSACTION, find_legs

logger = logging.getLogger(__name__)

LOG_PREFIX = '[split redemption]'

UNIQUE_LIVE_SPLIT = 'unique_live_split'
# SQLite doesn't name the violated constraint, only its columns, so its message for unique_live_split is built from
# the constraint's fields. MySQL and PostgreSQL name the constraint.
_SQLITE_UNIQUE_LIVE_SPLIT_MESSAGE = 'UNIQUE constraint failed: ' + ', '.join(
    f'{SplitEnrollmentRecord._meta.db_table}.{SplitEnrollmentRecord._meta.get_field(field_name).column}'
    for constraint in SplitEnrollmentRecord._meta.constraints if constraint.name == UNIQUE_LIVE_SPLIT
    for field_name in constraint.fields
)

IN_PROGRESS_TRANSACTION_STATES = (TransactionStateChoices.CREATED, TransactionStateChoices.PENDING)

# A claim that conflicts with a live split which ends before it can be read is retried once.
CLAIM_ATTEMPTS = 2


@dataclass(frozen=True)
class SplitLeg:
    """
    One leg of a split redemption: the amount, in positive USD cents, that ``subsidy`` pays through the given budget.
    """
    leg_order: int
    subsidy: Subsidy
    subsidy_access_policy_uuid: UUID
    quantity: int


@dataclass(frozen=True)
class ValidatedSplitRedemption:
    """
    A split redemption request that passed every check, ready for the guard, claim and execution steps.
    """
    enterprise_customer_uuid: UUID
    lms_user_id: int
    content_key: str
    metadata: dict
    legs: tuple  # SplitLeg, in draw order: leg 1 first
    canonical_price_cents: int


@dataclass(frozen=True)
class ExistingRedemption:
    """
    A redemption that already holds the enrollment. The endpoint returns ``transaction`` with 200 when the redemption
    is done, or 409 ``redemption_in_progress`` when it is ``in_progress``.

    For a split, ``transaction`` is its leg 1, the transaction edx-enterprise's enrollment names. It is None only for a
    live split whose leg 1 doesn't exist yet, which is always in progress.
    """
    transaction: Transaction | None
    in_progress: bool


@dataclass(frozen=True)
class SplitClaim:
    """
    The result of ``claim_split_enrollment()``. ``record`` is the new pending record when ``existing`` is None;
    otherwise it is the live split that already holds the enrollment, and ``existing`` is what to return for it.
    """
    record: SplitEnrollmentRecord
    existing: ExistingRedemption | None = None

    @property
    def created(self) -> bool:
        return self.existing is None


def find_existing_redemption(
    enterprise_customer_uuid: UUID, lms_user_id: int, content_key: str,
) -> ExistingRedemption | None:
    """
    Step 2, the guard. Returns the ``ExistingRedemption`` that holds this enrollment in any of the customer's ledgers,
    or None if there is none, so a new split may start.

    Only this learner's transactions for exactly this content key are considered: KD-15 identifies an enrollment by
    its content key, so a redemption of the course, or of another run, doesn't hold this run. The non-split redemption
    and ``unique_live_split`` match the same way (on MySQL, with the column's case-insensitive collation).

    A ``created`` or ``pending`` transaction is in progress and wins over a committed one. A committed one counts only
    without a committed reversal (``LIVE_TRANSACTION``, as in reconciliation); ``failed`` ones never count. Ties go to
    the oldest. A split leg is returned as its split's leg 1, and is done only once its split is ``committed``: a
    ``pending`` or ``reversing`` split (or any other state) is in progress, even if the leg found is committed.
    Soft-deleted subsidies' ledgers count: their redemptions still hold the enrollment.
    """
    live_transactions = list(
        Transaction.objects.filter(
            LIVE_TRANSACTION,
            ledger__subsidy__enterprise_customer_uuid=enterprise_customer_uuid,
            lms_user_id=lms_user_id,
            content_key=content_key,
        ).select_related('split_leg__split_record').order_by('created', 'uuid')
    )
    if not live_transactions:
        return None
    in_progress = [
        ledger_transaction for ledger_transaction in live_transactions
        if ledger_transaction.state in IN_PROGRESS_TRANSACTION_STATES
    ]
    found = (in_progress or live_transactions)[0]
    split_leg = getattr(found, 'split_leg', None)
    # A reversing split still has committed legs, but its refund is under way: it doesn't hold a done enrollment.
    split_in_progress = split_leg is not None and split_leg.split_record.state != SplitEnrollmentStates.COMMITTED
    return ExistingRedemption(transaction=_as_leg_1(found), in_progress=bool(in_progress) or split_in_progress)


def claim_split_enrollment(redemption: ValidatedSplitRedemption) -> SplitClaim:
    """
    Step 3, the claim. Inserts a ``pending``, live ``SplitEnrollmentRecord`` for the enrollment of ``redemption`` (the
    endpoint's ``ValidatedSplitRedemption``), with the legs it plans to create, and returns ``SplitClaim(record)``.

    If a live split already holds the enrollment, nothing is written and it returns
    ``SplitClaim(live_record, existing)``: the endpoint returns ``existing.transaction`` with 200 if the split is
    committed, else 409 ``redemption_in_progress``. A ``failed`` or ``reversed`` split doesn't hold its enrollment
    (``is_live`` is NULL), so a new claim succeeds.

    The insert runs in its own savepoint, so a caller's outer transaction survives the conflict. Only a violation of
    ``unique_live_split`` is handled; any other ``IntegrityError`` is raised.
    """
    enrollment = {
        'enterprise_customer_uuid': redemption.enterprise_customer_uuid,
        'lms_user_id': redemption.lms_user_id,
        'content_key': redemption.content_key,
    }
    attempt = 0
    while True:
        attempt += 1
        try:
            with transaction.atomic():
                record = SplitEnrollmentRecord.objects.create(
                    state=SplitEnrollmentStates.PENDING,
                    planned_legs=_planned_legs(redemption),
                    total_quantity=-sum(leg.quantity for leg in redemption.legs),
                    **enrollment,
                )
        except IntegrityError as exc:
            if not is_unique_live_split_violation(exc):
                raise
            live_records = SplitEnrollmentRecord.objects.filter(is_live=True, **enrollment)
            with transaction.atomic():
                # A locking read sees the latest committed row even in a REPEATABLE READ snapshot. It is the fallback
                # because requests that lost the same race inside outer transactions deadlock if they all lock the row.
                live_record = live_records.first() or live_records.select_for_update().first()
            if live_record is not None:
                logger.info('%s %s already holds the enrollment.', LOG_PREFIX, live_record)
                return SplitClaim(live_record, existing=existing_redemption_for_split(live_record))
            # The live split ended between the insert and the read, so the enrollment is free again.
            logger.info(
                '%s The live split of learner %s for %s ended during claim attempt %s.', LOG_PREFIX,
                redemption.lms_user_id, redemption.content_key, attempt,
            )
            if attempt >= CLAIM_ATTEMPTS:
                raise
        else:
            logger.info('%s Claimed the enrollment: %s.', LOG_PREFIX, record)
            return SplitClaim(record)


def existing_redemption_for_split(record):
    """Returns the ``ExistingRedemption`` for a live split: its leg 1, done only if the split is ``committed``."""
    leg_1 = _leg_1_transaction(record)
    is_committed = record.state == SplitEnrollmentStates.COMMITTED
    if is_committed and leg_1 is None:
        logger.error('%s Committed %s has no leg 1 transaction.', LOG_PREFIX, record)
    return ExistingRedemption(transaction=leg_1, in_progress=not (is_committed and leg_1 is not None))


def is_unique_live_split_violation(exc):
    """Returns whether the ``IntegrityError`` ``exc`` violates ``unique_live_split``."""
    message = str(exc)
    return UNIQUE_LIVE_SPLIT in message or message == _SQLITE_UNIQUE_LIVE_SPLIT_MESSAGE


def _planned_legs(redemption):
    """
    The record's ``planned_legs``: one entry per leg, in leg order, with the ledger sign (spend is negative cents), so
    they sum to ``total_quantity`` and match each leg transaction's ``quantity``.
    """
    return [
        {
            'leg_order': leg.leg_order,
            'subsidy_uuid': str(leg.subsidy.uuid),
            'subsidy_access_policy_uuid': str(leg.subsidy_access_policy_uuid),
            'quantity': -leg.quantity,
        }
        for leg in redemption.legs
    ]


def _leg_1_transaction(record):
    """
    Leg 1's ledger transaction, found by its leg row or, if the row isn't written yet, its ledger key; else None.
    """
    return next((leg.transaction for leg in find_legs(record) if leg.leg_order == 1), None)


def _as_leg_1(ledger_transaction):
    """
    Returns the transaction, or its split's leg 1 if it is another leg. Falls back to the transaction itself if leg 1
    can't be found or isn't the same learner's, so the guard never returns another learner's transaction.
    """
    split_leg = getattr(ledger_transaction, 'split_leg', None)
    if split_leg is None or split_leg.leg_order == 1:
        return ledger_transaction
    leg_1 = _leg_1_transaction(split_leg.split_record)
    if leg_1 is None or leg_1.lms_user_id != ledger_transaction.lms_user_id:
        logger.error(
            '%s %s has no leg 1 transaction of learner %s; returning leg %s, transaction %s.', LOG_PREFIX,
            split_leg.split_record, ledger_transaction.lms_user_id, split_leg.leg_order, ledger_transaction.uuid,
        )
        return ledger_transaction
    return leg_1
