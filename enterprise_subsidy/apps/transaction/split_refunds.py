"""
The split refund cascade (spec KD-7): once any leg of a split enrollment is reversed, reverse every other leg.

Every reversal path (the learner unenrollment handler, the hourly ``write_reversals_from_enterprise_unenrollments``
command and the Django admin's "Unenroll & Refund" on either leg) ends in openedx-ledger's
``reverse_full_transaction()``. It sends the ``TRANSACTION_REVERSED`` Django signal from inside its durable atomic
block, and the receiver calls ``start_split_refund_cascade()`` there. A second reversal can't run inside that durable
block, so the other legs are reversed in an ``on_commit`` callback, once the first reversal has committed.

This is not behind any feature switch: splits that already exist must still refund after the multi-plan switch is
turned off.
See docs/references/split_enrollment_records.md.
"""
import logging
from uuid import UUID

from django.db import transaction as db_transaction
from openedx_ledger.api import reverse_full_transaction
from openedx_ledger.models import Transaction

from enterprise_subsidy.apps.transaction.models import SplitEnrollmentLeg, SplitEnrollmentRecord, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.reconciliation import split_leg_idempotency_key
from enterprise_subsidy.apps.transaction.utils import is_transaction_reversed

logger = logging.getLogger(__name__)

LOG_PREFIX = '[SPLIT_REFUND_CASCADE]'


def split_leg_reversal_idempotency_key(record_uuid: UUID, leg_order: int) -> str:
    """
    Return the idempotency key of the reversal the cascade writes for one leg of a split.

    It extends the key of the leg's own transaction, so the two formats can't drift apart.
    """
    return f'{split_leg_idempotency_key(record_uuid, leg_order)}-reversal'


def start_split_refund_cascade(reversed_transaction: Transaction) -> None:
    """
    Start the refund cascade if ``reversed_transaction`` is a leg of a split enrollment.

    Moves the split to ``reversing`` and schedules the reversal of its other legs for after the commit. Called by the
    ``TRANSACTION_REVERSED`` receiver, before it cancels the fulfillment, inside the durable atomic block that wrote
    the reversal, so the state change commits or rolls back with it. A transaction that isn't a split leg is left
    exactly as before. Only a ``committed`` (or already ``reversing``) split cascades. A ``reversed`` split has
    nothing left to do, and any other state is logged as a warning and left to reconciliation.
    """
    leg = SplitEnrollmentLeg.objects.filter(transaction=reversed_transaction).first()
    if leg is None:
        return

    with db_transaction.atomic():
        record = SplitEnrollmentRecord.objects.select_for_update().get(uuid=leg.split_record_id)
        if record.state == SplitEnrollmentStates.COMMITTED:
            record.transition_to(SplitEnrollmentStates.REVERSING)
            logger.info(
                '%s Leg %s (transaction %s) of split %s was reversed. The split is now reversing.',
                LOG_PREFIX, leg.leg_order, reversed_transaction.uuid, record.uuid,
            )
        elif record.state == SplitEnrollmentStates.REVERSED:
            # Expected: openedx-ledger sends TRANSACTION_REVERSED again when a reversal is retried with the same
            # idempotency key, for example "Unenroll & Refund" submitted twice.
            logger.info(
                '%s Leg %s (transaction %s) of split %s was reported reversed again. The split is already reversed.',
                LOG_PREFIX, leg.leg_order, reversed_transaction.uuid, record.uuid,
            )
            return
        elif record.state != SplitEnrollmentStates.REVERSING:
            logger.warning(
                '%s Leg %s (transaction %s) of split %s was reversed while the split is %s, so its other legs are '
                'not reversed. Reconciliation reports it.',
                LOG_PREFIX, leg.leg_order, reversed_transaction.uuid, record.uuid, record.state,
            )
            return

        record_uuid = record.uuid

        # A plain function, not functools.partial: robust on_commit logs a failure using the callback's
        # __qualname__, which a partial doesn't have.
        def cascade():
            refund_split_legs(record_uuid)

        # robust=True: a failure is logged instead of raised, so it can't undo or hide the committed first reversal.
        db_transaction.on_commit(cascade, robust=True)


def refund_split_legs(record_uuid: UUID) -> bool:
    """
    Reverse every leg of a ``reversing`` split that has no reversal yet, then mark it ``reversed`` if all now are.

    Idempotent, so reconciliation can run it again for a split left ``reversing``. A leg that fails to reverse is
    logged and the other legs are still tried; the split then stays ``reversing`` for reconciliation.

    Returns:
        True if the split is reversed.
    """
    record = SplitEnrollmentRecord.objects.get(uuid=record_uuid)
    if record.state != SplitEnrollmentStates.REVERSING:
        logger.info('%s Split %s is %s, not reversing. Nothing to do.', LOG_PREFIX, record_uuid, record.state)
        return record.state == SplitEnrollmentStates.REVERSED

    for leg in record.legs.order_by('leg_order'):
        try:
            reverse_split_leg(leg)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception(
                '%s Failed to reverse leg %s (transaction %s) of split %s.',
                LOG_PREFIX, leg.leg_order, leg.transaction_id, record_uuid,
            )
    return _finish_split_refund(record_uuid)


def reverse_split_leg(leg: SplitEnrollmentLeg) -> bool:
    """
    Reverse one leg's ledger transaction, unless it already has a reversal.

    Idempotent: a leg with a reversal is skipped, so ``Reversal``'s one-to-one rule holds. Writing the reversal sends
    ``TRANSACTION_REVERSED`` again, so the receiver also cancels this leg's fulfillment (edx-enterprise answers 200
    for an enrollment that is already canceled) and emits ``LEDGER_TRANSACTION_REVERSED`` for this leg.

    Returns:
        True if a reversal was written.
    """
    transaction = Transaction.objects.select_related('reversal').get(uuid=leg.transaction_id)
    reversal = getattr(transaction, 'reversal', None)
    if reversal is not None:
        if not is_transaction_reversed(transaction):
            logger.warning(
                '%s Leg %s (transaction %s) of split %s has a %s reversal, so another can\'t be written.',
                LOG_PREFIX, leg.leg_order, transaction.uuid, leg.split_record_id, reversal.state,
            )
        return False

    # If another path reverses this transaction between the check above and this write, the ledger raises
    # IntegrityError on Reversal's one-to-one constraint (TR-18).
    reverse_full_transaction(
        transaction=transaction,
        idempotency_key=split_leg_reversal_idempotency_key(leg.split_record_id, leg.leg_order),
    )
    logger.info(
        '%s Reversed leg %s (transaction %s) of split %s.',
        LOG_PREFIX, leg.leg_order, transaction.uuid, leg.split_record_id,
    )
    return True


def _finish_split_refund(record_uuid: UUID) -> bool:
    """
    Mark a ``reversing`` split ``reversed`` once every leg is reversed, releasing its enrollment.

    ``transition_to()`` sets ``is_live`` to NULL.

    Returns:
        True if the split is reversed.
    """
    with db_transaction.atomic():
        record = SplitEnrollmentRecord.objects.select_for_update().get(uuid=record_uuid)
        if record.state != SplitEnrollmentStates.REVERSING:
            return record.state == SplitEnrollmentStates.REVERSED
        unreversed = [
            leg.leg_order
            for leg in record.legs.select_related('transaction__reversal').order_by('leg_order')
            if not is_transaction_reversed(leg.transaction)
        ]
        if unreversed:
            logger.warning(
                '%s Split %s still has unreversed legs %s, so it stays reversing. Reconciliation reports it.',
                LOG_PREFIX, record_uuid, unreversed,
            )
            return False
        record.transition_to(SplitEnrollmentStates.REVERSED)
    logger.info('%s Split %s is reversed and its enrollment released.', LOG_PREFIX, record_uuid)
    return True
