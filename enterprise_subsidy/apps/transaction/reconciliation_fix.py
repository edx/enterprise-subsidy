"""
The --fix rules of reconcile_split_enrollments for stale pending splits (ENT-12433; spec KD-3, KD-16 and
*Reconciliation*).

edx-enterprise's fulfillment record is the source of truth, because only it knows whether the learner was enrolled.
Before the enroll may have happened, a split fails all its legs; after it, the split only rolls forward (KD-3). Every
rule re-reads the legs before writing, is safe to re-run and never calls create_transaction(). Anything ambiguous is
left untouched and logged as a P1 for manual review. Reversing splits and duplicate live redemptions are ENT-12434's.
"""
import logging

from openedx_ledger.models import Transaction, TransactionStateChoices

from enterprise_subsidy.apps.core.utils import localized_utcnow
from enterprise_subsidy.apps.transaction import reconciliation
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentRecord, SplitEnrollmentStates

logger = logging.getLogger(__name__)

OUTCOME_FAILED = 'failed'
OUTCOME_MANUAL_REVIEW = 'manual_review'

FAILURE_ENROLL_NOT_ATTEMPTED = 'reconciliation_enroll_not_attempted'


class NeedsManualReview(Exception):
    """
    The record can't be settled safely. Raised before any leg is written.
    """


class ReconciliationConflict(Exception):
    """
    The record or its legs changed while being reconciled, so nothing more is done to it in this run.
    """


def manual_review(record, reason):
    """
    Logs the P1 that asks a person to settle this record, and returns the manual review outcome.
    """
    logger.error(
        f'[P1] SPLIT_RECONCILIATION_MANUAL_REVIEW record={record.uuid} customer={record.enterprise_customer_uuid} '
        f'lms_user_id={record.lms_user_id} content_key={record.content_key} reason: {reason}'
    )
    return OUTCOME_MANUAL_REVIEW


def fix_pending_record(record, legs, action):
    """
    Carries out ``action``, which ``reconciliation.describe_action()`` chose for this stale pending record from its
    ``legs``, and returns the outcome.
    """
    try:
        if action == reconciliation.ACTION_FAIL_ALL_LEGS:
            return _fail_legs(record, legs, FAILURE_ENROLL_NOT_ATTEMPTED)
        raise NeedsManualReview(f'no rule settles {action}')
    except NeedsManualReview as exc:
        return manual_review(record, str(exc))


def _reread(legs):
    """
    The found legs' transactions, read again with their subsidies, in leg order.
    """
    return [
        Transaction.objects.select_related('ledger__subsidy', 'reversal').get(uuid=leg.transaction.uuid)
        for leg in legs if leg.transaction
    ]


def _transition(record, state, **fields):
    """
    Moves the record from pending to ``state``, only if it is still pending, so two runs can't both move it.
    """
    moved = SplitEnrollmentRecord.objects.filter(uuid=record.uuid, state=SplitEnrollmentStates.PENDING).update(
        state=state, modified=localized_utcnow(), **fields,
    )
    if not moved:
        raise ReconciliationConflict(f'{record} is no longer pending.')
    record.refresh_from_db()


def _fail_legs(record, legs, failure_reason):
    """
    Fails every leg that isn't failed yet, which releases its funds, then fails the record and releases the enrollment.
    """
    transactions = _reread(legs)
    if any(tx.state == TransactionStateChoices.COMMITTED for tx in transactions):
        # A committed leg means the learner was enrolled. Failing the others would give the course away (KD-3).
        raise NeedsManualReview('a leg is committed, so the legs must not be failed')
    for tx in transactions:
        if tx.state in (TransactionStateChoices.CREATED, TransactionStateChoices.PENDING):
            tx.ledger.subsidy.rollback_transaction(tx)
    _transition(record, SplitEnrollmentStates.FAILED, failure_reason=failure_reason)
    return OUTCOME_FAILED
