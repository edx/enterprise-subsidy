"""
Streams Learner Credit spend (transactions) as CSV rows, for the admin "Spent" report download.
"""
import csv
import logging
from decimal import Decimal

from openedx_ledger.models import UnitChoices

from enterprise_subsidy.apps.subsidy.constants import CENTS_PER_DOLLAR
from enterprise_subsidy.apps.transaction.utils import is_transaction_reversed

logger = logging.getLogger(__name__)

# https://owasp.org/www-community/attacks/CSV_Injection
FORMULA_TRIGGER_CHARACTERS = ('=', '+', '-', '@', '\t', '\r', '\n')

# Excel only detects UTF-8 (rather than the system code page) when the file starts with a byte order mark.
UTF8_BOM = '\ufeff'


def escape_formula(value):
    """
    Prefix a cell that a spreadsheet would evaluate as a formula with a single quote, so it's shown as text.
    """
    if isinstance(value, str) and value.startswith(FORMULA_TRIGGER_CHARACTERS):
        return "'" + value
    return value


def format_spend_quantity(quantity, ledger_unit):
    """
    Returns (amount, unit label) for a ledger quantity. Spend is negative, so it is negated (not ``abs()``-ed) to keep
    a stray credit visible.
    """
    spent = -quantity
    if ledger_unit == UnitChoices.SEATS:
        return str(spent), 'Seats'
    return f'{Decimal(spent) / CENTS_PER_DOLLAR:.2f}', 'USD'


def format_amount_spent(transaction):
    """
    Returns (amount, unit label) for the transaction's own quantity.
    """
    return format_spend_quantity(transaction.quantity, transaction.ledger.unit)


def get_spend_status(transaction):
    """
    A committed reversal means the spend was refunded, as in the admin portal's Spent table. Otherwise the row is
    plain spend: only committed transactions are exported, and "Committed" is ledger jargon admins wouldn't recognize.
    """
    return 'Refunded' if is_transaction_reversed(transaction) else 'Spent'


def format_datetime(value):
    """
    A UTC timestamp cell, or blank when the value is unknown (e.g. a course run start date that was never captured).
    """
    return value.strftime('%Y-%m-%d %H:%M:%S') if value else ''


def get_split_record(transaction):
    """
    The split enrollment record ``transaction`` is a leg of, or None for a single-budget spend. A missing reverse
    one-to-one raises ``RelatedObjectDoesNotExist`` (an AttributeError), which ``getattr`` turns into None.

    Also None, with an error logged, if the record belongs to another enterprise customer than the transaction's
    subsidy, as for ``split_funding`` on the admin list: nothing in the database enforces it, and the report must not
    show another customer's split.
    """
    split_leg = getattr(transaction, 'split_leg', None)
    if split_leg is None:
        return None
    record = split_leg.split_record
    subsidy = getattr(transaction.ledger, 'subsidy', None)
    if getattr(subsidy, 'enterprise_customer_uuid', None) != record.enterprise_customer_uuid:
        logger.error(
            'Split enrollment %s belongs to enterprise customer %s, not to the subsidy of transaction %s; '
            'exporting the transaction as single-budget spend.',
            record.uuid,
            record.enterprise_customer_uuid,
            transaction.uuid,
        )
        return None
    return record


def optimize_spend_report_queryset(queryset):
    """
    Join everything ``spend_report_row()`` reads into the report's one query, so rows make no queries of their own.
    """
    return queryset.select_related('ledger__subsidy', 'reversal', 'split_leg__split_record')


SPEND_REPORT_HEADERS = (
    'Learner Email',
    'Learner ID',
    'Course Title',
    'Course Key',
    'Date Spent (UTC)',
    'Course Start Date (UTC)',
    'Amount Spent',
    'Unit',
    'Status',
    'Policy UUID',
    # Spec OQ-24. A split-funded enrollment stays one row per leg; Split Record UUID pairs a split's rows.
    'Split Funded',
    'Total Price',
    'Split Record UUID',
)


def split_funding_cells(transaction, amount_spent):
    """
    The Split Funded, Total Price and Split Record UUID cells. A split leg's Total Price is its split record's total,
    formatted like Amount Spent (so both legs of a split show the same total); a single-budget spend's is its own
    ``amount_spent``.
    """
    split_record = get_split_record(transaction)
    if split_record is None:
        return 'No', amount_spent, ''
    total_price, _ = format_spend_quantity(split_record.total_quantity, transaction.ledger.unit)
    return 'Yes', total_price, split_record.uuid


def spend_report_row(transaction):
    """
    One transaction's cells, in ``SPEND_REPORT_HEADERS`` order, with untrusted text escaped.
    """
    amount, unit = format_amount_spent(transaction)
    return (
        escape_formula(transaction.lms_user_email),
        transaction.lms_user_id,
        escape_formula(transaction.content_title),
        escape_formula(transaction.content_key),
        format_datetime(transaction.created),
        format_datetime(transaction.course_run_start_date),
        amount,
        unit,
        get_spend_status(transaction),
        transaction.subsidy_access_policy_uuid,
        *split_funding_cells(transaction, amount),
    )


class _Echo:
    """
    Lets ``csv.writer`` return each row instead of writing it.
    """
    def write(self, value):
        return value


def iter_spend_report_csv(transactions):
    """
    Yields the report as CSV text, one row at a time.
    """
    writer = csv.writer(_Echo())
    yield UTF8_BOM + writer.writerow(SPEND_REPORT_HEADERS)
    for transaction in transactions:
        yield writer.writerow(spend_report_row(transaction))
