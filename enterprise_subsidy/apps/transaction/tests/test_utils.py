"""
Tests for Transaction utils.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import ddt
from django.test import TestCase
from opaque_keys.edx.locator import CourseLocator
from openedx_ledger.models import TransactionStateChoices
from openedx_ledger.test_utils.factories import LedgerFactory, ReversalFactory, TransactionFactory

from enterprise_subsidy.apps.transaction.utils import (
    is_transaction_reversed,
    reserved_metadata_keys,
    unenrollment_can_be_refunded
)


@ddt.ddt
class TransactionUtilsTestCase(TestCase):
    """
    Tests for Transaction utils.
    """

    @ddt.data(
        # ALMOST non-refundable due to transaction_created_at.
        {
            "transaction_created_at": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 23, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": True,
        },
        # Non-refundable due to transaction_created_at.
        {
            "transaction_created_at": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 24, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": False,
        },
        # ALMOST non-refundable due to course_start_date.
        {
            "transaction_created_at": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 23, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": True,
        },
        # Non-refundable due to course_start_date.
        {
            "transaction_created_at": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 24, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": False,
        },
    )
    @ddt.unpack
    def test_unenrollment_can_be_refunded_courserun(
        self,
        transaction_created_at,
        course_start_date,
        unenrolled_at,
        expected_refundable,
    ):
        """
        Make sure the following formula is respected:

        MAX(transaction_created_at, course_start_date) + 14 days > unenrolled_at
        """
        test_content_metadata = {
            "content_type": "courserun",
            "start": course_start_date.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }
        test_enterprise_course_enrollment = {
            "unenrolled_at": unenrolled_at,
        }
        transaction = TransactionFactory(ledger=LedgerFactory())
        transaction.created = transaction_created_at
        transaction.save()

        assert unenrollment_can_be_refunded(
            test_content_metadata,
            test_enterprise_course_enrollment,
            transaction,
        ) == expected_refundable

    @ddt.data(
        # ALMOST non-refundable due to transaction_created_at.
        {
            "transaction_created_at": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 23, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": True,
        },
        # Non-refundable due to transaction_created_at.
        {
            "transaction_created_at": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 24, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": False,
        },
        # ALMOST non-refundable due to course_start_date.
        {
            "transaction_created_at": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 23, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": True,
        },
        # Non-refundable due to course_start_date.
        {
            "transaction_created_at": datetime(2020, 1, 1, tzinfo=ZoneInfo("UTC")),
            "course_start_date": datetime(2020, 1, 10, tzinfo=ZoneInfo("UTC")),
            "unenrolled_at": datetime(2020, 1, 24, tzinfo=ZoneInfo("UTC")),
            "expected_refundable": False,
        },
    )
    @ddt.unpack
    def test_unenrollment_can_be_refunded_course(
        self,
        transaction_created_at,
        course_start_date,
        unenrolled_at,
        expected_refundable,
    ):
        """
        Make sure the following formula is respected:

        MAX(transaction_created_at, course_start_date) + 14 days > unenrolled_at
        """
        test_content_metadata = {
            "content_type": "course",
            "course_runs": [
                {
                    "key": "course-v1:bin+bar+baz",
                    "start": course_start_date.strftime('%Y-%m-%dT%H:%M:%SZ'),
                },
            ],
        }
        test_enterprise_course_enrollment = {
            "unenrolled_at": unenrolled_at,
            "course_id": CourseLocator("bin", "bar", "baz", None, None),
        }
        transaction = TransactionFactory(ledger=LedgerFactory())
        transaction.created = transaction_created_at
        transaction.save()
        assert unenrollment_can_be_refunded(
            test_content_metadata,
            test_enterprise_course_enrollment,
            transaction,
        ) == expected_refundable


@ddt.ddt
class IsTransactionReversedTestCase(TestCase):
    """
    Tests for is_transaction_reversed(), the shared "reversed" rule.
    """
    @ddt.data(
        (None, False),
        (TransactionStateChoices.COMMITTED, True),
        (TransactionStateChoices.PENDING, False),
        (TransactionStateChoices.FAILED, False),
    )
    @ddt.unpack
    def test_only_a_committed_reversal_counts(self, reversal_state, expected):
        transaction = TransactionFactory(ledger=LedgerFactory(), quantity=-100)
        if reversal_state:
            ReversalFactory(transaction=transaction, state=reversal_state, quantity=100)
            transaction.refresh_from_db()

        assert is_transaction_reversed(transaction) is expected

    def test_no_transaction_is_not_reversed(self):
        assert is_transaction_reversed(None) is False


class ReservedMetadataKeysTestCase(TestCase):
    """
    Tests for reserved_metadata_keys().
    """

    def test_only_parameters_a_metadata_key_can_bind_to_are_reserved(self):
        """
        Positional-or-keyword and keyword-only parameters are reserved. Positional-only parameters, ``*args`` and
        ``**metadata`` are not, because a ``**metadata`` key can't bind to them.
        """
        # pylint: disable=unused-argument
        def _forward(positional_only, /, positional_or_keyword, *args, keyword_only, **metadata):
            """
            Stand-in for a ledger function that receives ``**metadata``.
            """

        assert reserved_metadata_keys(_forward) == {'positional_or_keyword', 'keyword_only'}

    def test_reserved_keys_are_collected_from_every_function(self):
        """
        Metadata forwarded through several functions can bind to a parameter of any of them.
        """
        # pylint: disable=unused-argument
        def _outer(ledger, quantity, **metadata):
            """
            Stand-in for ``openedx_ledger.api.create_deposit()``.
            """

        def _inner(ledger, state=None, **metadata):
            """
            Stand-in for ``openedx_ledger.api.create_transaction()``.
            """

        assert reserved_metadata_keys(_outer, _inner) == {'ledger', 'quantity', 'state'}
