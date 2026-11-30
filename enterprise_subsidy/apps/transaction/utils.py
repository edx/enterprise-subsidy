"""
Utility functions used in the implementation of subsidy Transactions.
"""
import inspect
import logging
from datetime import datetime, timedelta
from uuid import UUID

from django.db.models import Q
from openedx_ledger.models import TransactionStateChoices

logger = logging.getLogger(__name__)


def is_transaction_reversed(transaction):
    """
    Return whether ``transaction`` has been refunded: it has a reversal, and that reversal is committed.

    The one rule for "reversed" outside the database: the spend CSV's "Refunded" status, split reconciliation and the
    admin API's ``split_funding`` all use it. Pass a transaction loaded with ``select_related('reversal')`` to avoid a
    query. ``None`` (no transaction) is not reversed.
    """
    reversal = getattr(transaction, 'reversal', None)
    return bool(reversal and reversal.state == TransactionStateChoices.COMMITTED)


def generate_transaction_reversal_idempotency_key(
    fulfillment_uuid: UUID,
    enrollment_unenrolled_at: datetime,
) -> str:
    """
    Generates a unique idempotency key for a transaction reversal using the fulfillment uuid and time at which the
    unenrollment occurred.
    """
    return f'unenrollment-reversal-{fulfillment_uuid}-{enrollment_unenrolled_at.isoformat()}'


def batch_by_pk(ModelClass, extra_filter=Q(), batch_size=10000):
    """
    yield per batch efficiently
    using limit/offset does a lot of table scanning to reach higher offsets
    this scanning can be slow on very large tables
    if you order by pk, you can use the pk as a pivot rather than offset
    this utilizes the index, which is faster than scanning to reach offset
    Example usage:
    filter_query = Q(column='value')
    for items_batch in batch_by_pk(Model, extra_filter=filter_query):
        for item in items_batch:
            ...
    """
    qs = ModelClass.objects.filter(extra_filter).order_by('pk')[:batch_size]
    while qs.exists():
        yield qs
        # qs.last() doesn't work here because we've already sliced
        # loop through so we eventually grab the last one
        for item in qs:
            start_pk = item.pk
        qs = ModelClass.objects.filter(pk__gt=start_pk).filter(extra_filter).order_by('pk')[:batch_size]


def normalize_to_datetime(datetime_or_str):
    """
    Given a datetime or ISO timestamp string, always return a datetime object.
    """
    try:
        parsed_dt = datetime.fromisoformat(datetime_or_str)
    except TypeError:
        parsed_dt = datetime_or_str
    return parsed_dt


def unenrollment_can_be_refunded(
    content_metadata,
    enterprise_course_enrollment,
    last_committed_transaction,
):
    """
    Helper method to determine if an unenrollment is refundable.

    Args:
      content_metadata (dict): Metadata for course from which the learner has been unenrolled.
      enterprise_course_enrollment: (dict):
        Serialized ECE object. If the caller has an instance of
        openedx_events.enterprise.data.EnterpriseCourseEnrollment, coerce to
        data object first: `ece_record.__dict__`
      last_committed_transaction (Transaction): The last committed, non-reversed transaction
          associated with this enrollment. It is the responsiblity of the caller to ensure
          that this Transaction is committed and not reversed.

    """
    # Retrieve the course start date from the content metadata
    enrollment_course_run_key = str(enterprise_course_enrollment.get("course_id"))
    course_start_date = None
    if content_metadata.get('content_type') == 'courserun':
        course_start_date = content_metadata.get('start')
    else:
        for run in content_metadata.get('course_runs', []):
            if run.get('key') == enrollment_course_run_key:
                course_start_date = run.get('start')
                break

    if not course_start_date:
        logger.warning(
            f"No course start date found for course run: {enrollment_course_run_key}. "
            "Unable to determine refundability."
        )
        return False

    # https://2u-internal.atlassian.net/browse/ENT-6825
    # OCM course refundability is defined as True IFF:
    # ie MAX(committed transaction creation time, course start date) + 14 days > unenrolled_at date
    transaction_creation_time = last_committed_transaction.created
    enrollment_unenrolled_at_datetime = normalize_to_datetime(enterprise_course_enrollment.get("unenrolled_at"))
    course_start_datetime = normalize_to_datetime(course_start_date)
    refund_cutoff_date = max(course_start_datetime, transaction_creation_time) + timedelta(days=14)
    if refund_cutoff_date > enrollment_unenrolled_at_datetime:
        logger.info(
            f"Course run: {enrollment_course_run_key} is refundable for enterprise customer user: "
            f"{enterprise_course_enrollment.get('enterprise_customer_user')}. Writing Reversal record."
        )
        return True
    else:
        logger.info(
            f"Unenrollment from course: {enrollment_course_run_key} by user: "
            f"{enterprise_course_enrollment.get('enterprise_customer_user')} is not refundable."
        )
        return False


def reserved_metadata_keys(*funcs):
    """
    Returns the parameter names of ``funcs`` that a ``**metadata`` key would bind to.

    Client-supplied metadata is forwarded to ledger functions such as ``openedx_ledger.api.create_transaction()`` as
    ``**metadata``. A key matching one of these names doesn't end up in ``Transaction.metadata``: it silently sets a
    ledger column or collides with an explicit argument, so callers should reject it. Pass every function the metadata
    is forwarded through. The names come from the signatures, so they stay correct when openedx-ledger is upgraded.
    """
    return frozenset(
        name
        for func in funcs
        for name, param in inspect.signature(func).parameters.items()
        if param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
    )
