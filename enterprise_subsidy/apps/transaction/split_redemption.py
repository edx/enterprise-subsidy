"""
Steps of the split redemption contract (spec KD-15) that find what already holds an enrollment.

A split is identified by its enrollment: (enterprise customer, learner, content key). The request carries no
idempotency key. The guard (step 2) finds a redemption of the enrollment that already holds it, in any of the
customer's ledgers. See docs/references/split_redemptions.md.
"""
import logging
from dataclasses import dataclass
from uuid import UUID

from openedx_ledger.models import Transaction, TransactionStateChoices

from enterprise_subsidy.apps.subsidy.models import Subsidy
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.reconciliation import LIVE_TRANSACTION, find_legs

logger = logging.getLogger(__name__)

LOG_PREFIX = '[split redemption]'

IN_PROGRESS_TRANSACTION_STATES = (TransactionStateChoices.CREATED, TransactionStateChoices.PENDING)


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
