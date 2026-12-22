"""
Core business logic around transactions.
"""
import logging
from datetime import datetime
from typing import Optional

import requests
from django.db import IntegrityError
from django.utils import timezone
from openedx_ledger.api import reverse_full_transaction
from openedx_ledger.models import Reversal, Transaction, TransactionStateChoices

from enterprise_subsidy.apps.api_client.enterprise import EnterpriseApiClient
from enterprise_subsidy.apps.core.event_bus import send_transaction_reversed_event
from enterprise_subsidy.apps.fulfillment.api import GEAGFulfillmentHandler
from enterprise_subsidy.apps.transaction.utils import generate_transaction_reversal_idempotency_key

from .exceptions import TransactionFulfillmentCancelationException

logger = logging.getLogger(__name__)


def cancel_transaction_fulfillment(transaction):
    """
    Cancels the edx-platform fulfillment (typically the verified enrollment gets moved
    to the ``audit`` mode).
    """
    if transaction.state != TransactionStateChoices.COMMITTED:
        logger.error(
            "[fulfillment cancelation] %s is not committed, will not cancel fulfillment",
            transaction.uuid,
        )
        raise TransactionFulfillmentCancelationException(
            "Transaction is not committed"
        )
    if not transaction.fulfillment_identifier:
        logger.error(
            "[fulfillment cancelation] %s has no fulfillment uuid, will not cancel fulfillment",
            transaction.uuid,
        )
        raise TransactionFulfillmentCancelationException(
            "Transaction has no associated platform fulfillment identifier"
        )

    try:
        EnterpriseApiClient().cancel_fulfillment(transaction.fulfillment_identifier)
    except requests.exceptions.HTTPError as exc:
        error_msg = (
            "Error canceling platform fulfillment "
            f"{transaction.fulfillment_identifier}: {exc}"
        )
        logger.exception("[fulfillment cancelation] %s", error_msg)
        raise TransactionFulfillmentCancelationException(error_msg) from exc


def cancel_transaction_external_fulfillment(transaction) -> None:
    """
    Cancels all related external fulfillments for the given transaction.

    Note: All related external fulfillments that do NOT refer to a GEAG allocation _are skipped_, as only GEAG external
    fulfillments are currently supported. A warning will be logged.

    Returns: None

    Raises:
        TransactionFulfillmentCancelationException:
            Either when:
                1. The transaction is not committed.
                2. The transaction was committed and there are external fulfillments, but
                   none of the external fulfillment providers were understood.
        requests.exceptions.HTTPError:
            Calling the external platform API to cancel an external fulfillment failed for at least one external
            reference related to the given transaction.

    """
    if transaction.state != TransactionStateChoices.COMMITTED:
        logger.info(
            "[fulfillment cancelation] %s is not committed, will not cancel fulfillment",
            transaction.uuid,
        )
        raise TransactionFulfillmentCancelationException(
            "Transaction is not committed"
        )

    references = list(transaction.external_reference.all())
    if not references:
        return

    fulfillment_cancelation_successful = False
    for external_reference in references:
        provider_slug = external_reference.external_fulfillment_provider.slug
        geag_handler = GEAGFulfillmentHandler()
        if provider_slug == geag_handler.EXTERNAL_FULFILLMENT_PROVIDER_SLUG:
            geag_handler.cancel_fulfillment(external_reference)
            fulfillment_cancelation_successful = True
        else:
            logger.warning(
                "[cancel_transaction_external_fulfillment] Don't know how to cancel transaction %s with provider %s",
                transaction.uuid,
                provider_slug,
            )

    if not fulfillment_cancelation_successful:
        raise TransactionFulfillmentCancelationException(
            "External fulfillments exist, but none were successfully canceled."
        )


def reverse_full_transaction_once(transaction: Transaction, idempotency_key: str) -> Optional[Reversal]:
    """
    Reverse ``transaction`` in full, unless another path reverses it at the same moment (TR-18).

    openedx-ledger's ``reverse_full_transaction()`` takes no lock, and each path (the unenrollment handler, the split
    refund cascade, the admin's "Unenroll & Refund") uses its own idempotency key. So when two paths
    reverse one transaction at once, the second write violates ``Reversal``'s one-to-one constraint. The transaction
    is then reversed, as the caller wanted, so that ``IntegrityError`` is logged and swallowed. Any other
    ``IntegrityError`` (the transaction still has no reversal) is raised.

    Returns:
        The reversal written, or None if another path's reversal won.
    """
    # reverse_full_transaction() is durable, so this never runs inside an outer atomic(); don't wrap it in one.
    try:
        return reverse_full_transaction(transaction=transaction, idempotency_key=idempotency_key)
    except IntegrityError:
        # The failed write has rolled back and this read runs in autocommit, so it sees the reversal the other
        # path committed, at READ COMMITTED (Django's MySQL default) or REPEATABLE READ.
        existing_reversal = Reversal.objects.filter(transaction=transaction).first()
        if existing_reversal is None:
            raise
        logger.info(
            '[REVERSAL_RACE] Transaction %s was reversed by another path at the same moment (reversal %s, key %s), '
            'so the reversal with key %s was not written.',
            transaction.uuid, existing_reversal.uuid, existing_reversal.idempotency_key, idempotency_key,
        )
        return None


def reverse_transaction(transaction, unenroll_time: Optional[datetime] = None) -> Optional[Reversal]:
    """
    Creates a reversal for the provided transaction.

    Returns:
        The reversal, or None if another path reversed the transaction at the same moment. That path's reversal has
        already sent the reversed event, so it isn't sent again.
    """
    idempotency_key = generate_transaction_reversal_idempotency_key(
        transaction.fulfillment_identifier,
        unenroll_time or timezone.now(),
    )
    reversal = reverse_full_transaction_once(transaction, idempotency_key)
    if reversal is None:
        return None
    transaction.refresh_from_db()
    send_transaction_reversed_event(transaction)
    return reversal
