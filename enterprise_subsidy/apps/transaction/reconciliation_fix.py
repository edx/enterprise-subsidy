"""
The --fix rules of reconcile_split_enrollments for stale pending splits (ENT-12433; spec KD-3, KD-16 and
*Reconciliation*).

edx-enterprise's fulfillment record is the source of truth, because only it knows whether the learner was enrolled.
Before the enroll may have happened, a split fails all its legs; after it, the split only rolls forward (KD-3). Every
rule re-reads the legs before writing, is safe to re-run and never calls create_transaction(). Anything ambiguous is
left untouched and logged as a P1 for manual review. Reversing splits and duplicate live redemptions are ENT-12434's.
"""
import logging
from uuid import UUID

from openedx_ledger.models import Transaction, TransactionStateChoices
from requests.exceptions import HTTPError

from enterprise_subsidy.apps.core.utils import localized_utcnow
from enterprise_subsidy.apps.transaction import reconciliation
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentRecord, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.signals.handlers import shared_handle_lc_enrollment_revoked
from enterprise_subsidy.apps.transaction.utils import is_transaction_reversed

logger = logging.getLogger(__name__)

OUTCOME_FAILED = 'failed'
OUTCOME_COMMITTED = 'committed'
OUTCOME_COMMITTED_THEN_REFUNDED = 'committed_then_refunded'
OUTCOME_COMMITTED_UNENROLLED_NOT_REFUNDED = 'committed_unenrolled_not_refunded'
OUTCOME_MANUAL_REVIEW = 'manual_review'
OUTCOME_NO_ACTION_DUPLICATE = 'no_action_duplicate'
OUTCOME_NO_ACTION_REVERSING = 'no_action_reversing'

FAILURE_ENROLL_NOT_ATTEMPTED = 'reconciliation_enroll_not_attempted'
FAILURE_ENROLLMENT_REJECTED = 'reconciliation_enrollment_rejected'
FAILURE_OTHER_TRANSACTION_ENROLLED = 'reconciliation_other_transaction_enrolled'

# 4xx answers to the enroll that say nothing about the enrollment itself (credentials, throttling, a timeout). The
# outcome stays unknown, so they are raised like a 5xx and the split is tried again on the next run.
UNKNOWN_ENROLL_STATUSES = frozenset({401, 403, 408, 429})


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
    ``legs``, and returns the outcome. Errors that leave the outcome unknown (a timeout or 5xx from edx-enterprise, a
    malformed enroll response) are raised, so the split stays pending for the next run.
    """
    try:
        if action == reconciliation.ACTION_FAIL_ALL_LEGS:
            return _fail_legs(record, legs, FAILURE_ENROLL_NOT_ATTEMPTED)
        if action == reconciliation.ACTION_RESEND_ENROLL:
            return _resend_enroll(record, legs)
        if action in (reconciliation.ACTION_VERIFY_FULFILLMENT, reconciliation.ACTION_COMMIT_REMAINING_LEGS):
            return _settle_from_fulfillment(record, legs, record.fulfillment_identifier)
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


def _leg_1(legs):
    for leg in legs:
        if leg.leg_order == 1 and leg.transaction:
            return Transaction.objects.select_related('ledger__subsidy').get(uuid=leg.transaction.uuid)
    raise NeedsManualReview('leg 1 was not found')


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


def _resend_enroll(record, legs):
    """
    Every leg is pending and no fulfillment uuid F was saved, so the enroll may or may not have happened. Re-sending
    it with leg 1's transaction id finds out: edx-enterprise's enroll is idempotent per learner and course, so it
    returns the existing fulfillment or enrolls the learner. Then the fulfillment decides, as for a saved F.
    """
    others = reconciliation.other_live_redemptions(record)
    if others:
        # edx-enterprise re-links an existing fulfillment to whatever transaction it is sent, even an active one, so
        # the re-send could take the enrollment away from another live redemption.
        raise NeedsManualReview(f'other live transactions {others} exist for this enrollment')
    transactions = _reread(legs)
    if len(transactions) != len(record.planned_legs) or any(
        tx.state != TransactionStateChoices.PENDING for tx in transactions
    ):
        raise ReconciliationConflict(f'The legs of {record} are no longer all pending.')
    leg_1 = _leg_1(legs)
    try:
        fulfillment_uuid = leg_1.ledger.subsidy.enterprise_client.enroll(
            record.lms_user_id,
            record.content_key,
            leg_1,
            # The enrollment deadline may have passed since the first attempt. If that attempt did enroll the learner,
            # a refused re-send would fail the split and leave the course free.
            force_enrollment=True,
        )
    except HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status is None or not 400 <= status < 500 or status in UNKNOWN_ENROLL_STATUSES:
            raise
        logger.warning(f'[FIX] record={record.uuid} edx-enterprise refused the re-sent enroll with {status}.')
        return _fail_legs(record, legs, FAILURE_ENROLLMENT_REJECTED)

    saved = SplitEnrollmentRecord.objects.filter(
        uuid=record.uuid, state=SplitEnrollmentStates.PENDING, fulfillment_identifier__isnull=True,
    ).update(fulfillment_identifier=fulfillment_uuid, modified=localized_utcnow())
    if not saved:
        raise ReconciliationConflict(f'{record} changed while its enroll was re-sent.')
    record.refresh_from_db()
    return _settle_from_fulfillment(record, legs, fulfillment_uuid)


def _settle_from_fulfillment(record, legs, fulfillment_uuid):
    """
    Reads fulfillment F from edx-enterprise and settles the split by the transaction it holds.
    """
    leg_1 = _leg_1(legs)
    try:
        fulfillment = leg_1.ledger.subsidy.enterprise_client.get_fulfillment(fulfillment_uuid)
    except HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            raise NeedsManualReview(f'edx-enterprise has no fulfillment {fulfillment_uuid}') from exc
        raise
    enrollment = fulfillment.get('enterprise_course_enrollment') or {}
    held_transaction_uuid = fulfillment.get('transaction_id')
    logger.info(
        f'[FIX] record={record.uuid} evidence: fulfillment={fulfillment_uuid} transaction_id={held_transaction_uuid} '
        f'course_id={enrollment.get("course_id")} unenrolled_at={enrollment.get("unenrolled_at")}'
    )
    if not held_transaction_uuid or str(enrollment.get('course_id')) != record.content_key:
        raise NeedsManualReview(f'fulfillment {fulfillment_uuid} is not a learner credit enrollment in this course')

    if UUID(str(held_transaction_uuid)) != leg_1.uuid:
        # Another transaction holds the enrollment, so this split never paid for it.
        return _fail_legs(record, legs, FAILURE_OTHER_TRANSACTION_ENROLLED)

    _commit_legs(record, legs, fulfillment_uuid)
    if not enrollment.get('unenrolled_at'):
        return OUTCOME_COMMITTED
    # The learner unenrolled while the split was pending. Run the existing revoke handler for leg 1, so the refund
    # window applies as for any unenrollment. If it refunds leg 1, the refund cascade refunds the other legs (KD-7).
    refunded = shared_handle_lc_enrollment_revoked(
        fulfillment_uuid=UUID(str(fulfillment_uuid)),
        transaction_uuid=leg_1.uuid,
        enterprise_course_enrollment=enrollment,
    )
    return OUTCOME_COMMITTED_THEN_REFUNDED if refunded else OUTCOME_COMMITTED_UNENROLLED_NOT_REFUNDED


def _commit_legs(record, legs, fulfillment_uuid):
    """
    Commits each pending leg with F, then commits the record. Legs already committed must carry F.
    """
    transactions = _reread(legs)
    if len(transactions) != len(record.planned_legs) or any(
        tx.state not in (TransactionStateChoices.PENDING, TransactionStateChoices.COMMITTED)
        or is_transaction_reversed(tx)
        for tx in transactions
    ):
        raise ReconciliationConflict(f'The legs of {record} changed while it was being reconciled.')
    for tx in transactions:
        if tx.state == TransactionStateChoices.COMMITTED and str(tx.fulfillment_identifier) != str(fulfillment_uuid):
            raise NeedsManualReview(
                f'leg transaction {tx.uuid} is committed with fulfillment {tx.fulfillment_identifier}, '
                f'not {fulfillment_uuid}'
            )
    for tx in transactions:
        if tx.state == TransactionStateChoices.PENDING:
            tx.ledger.subsidy.commit_transaction(tx, fulfillment_identifier=fulfillment_uuid)
    _transition(record, SplitEnrollmentStates.COMMITTED)
