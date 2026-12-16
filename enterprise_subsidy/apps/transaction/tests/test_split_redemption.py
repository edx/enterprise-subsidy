"""
Tests for the split redemption's duplicate guard (ENT-12426, spec KD-15).
"""
from uuid import uuid4

import ddt
from django.test import TestCase
from openedx_ledger.models import Transaction, TransactionStateChoices
from openedx_ledger.test_utils.factories import ReversalFactory, TransactionFactory

from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from enterprise_subsidy.apps.transaction import split_redemption
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.split_redemption import ExistingRedemption, find_existing_redemption
from enterprise_subsidy.apps.transaction.tests.test_reconcile_split_enrollments import REVERSED, ReconciliationTestMixin

CREATED = TransactionStateChoices.CREATED
PENDING = TransactionStateChoices.PENDING
COMMITTED = TransactionStateChoices.COMMITTED
FAILED = TransactionStateChoices.FAILED


@ddt.ddt
class FindExistingRedemptionTests(ReconciliationTestMixin, TestCase):
    """
    Tests for ``find_existing_redemption()``, the guard (step 2).
    """
    def _guard(self, lms_user_id=None, content_key=None):
        return find_existing_redemption(
            self.customer_uuid, lms_user_id or self.lms_user_id, content_key or self.content_key,
        )

    def _make_split(self, record_state, leg_1_state, leg_2_state):
        """A split of this enrollment with both legs, returning the record and the legs' transactions."""
        record = self.make_record(state=record_state)
        return record, [
            self.make_leg_transaction(record, leg_order, state=state)
            for leg_order, state in ((1, leg_1_state), (2, leg_2_state))
        ]

    def test_no_redemption(self):
        assert self._guard() is None

    @ddt.data(
        # Created: in progress.
        {'state': CREATED, 'in_progress': True},
        # Pending: in progress.
        {'state': PENDING, 'in_progress': True},
        # Committed with no reversal: done.
        {'state': COMMITTED, 'in_progress': False},
    )
    @ddt.unpack
    def test_redemption_from_one_subsidy_holds_the_enrollment(self, state, in_progress):
        ledger_transaction = self.make_single_redemption(state=state, subsidy=self.subsidies[1])

        assert self._guard() == ExistingRedemption(ledger_transaction, in_progress=in_progress)

    @ddt.data(
        # Committed with a committed reversal: the refund frees the enrollment.
        {'state': REVERSED},
        # Failed: never held the enrollment.
        {'state': FAILED},
    )
    @ddt.unpack
    def test_reversed_or_failed_redemption_from_one_subsidy_does_not_hold_the_enrollment(self, state):
        self.make_single_redemption(state=state, subsidy=self.subsidies[1])

        assert self._guard() is None

    def test_committed_redemption_whose_reversal_is_not_committed_still_holds_the_enrollment(self):
        """The rule for "reversed" is ``is_transaction_reversed()``: a reversal counts only once committed."""
        ledger_transaction = self.make_single_redemption()
        ReversalFactory(transaction=ledger_transaction, state=FAILED)

        assert self._guard() == ExistingRedemption(ledger_transaction, in_progress=False)

    def test_redemption_in_progress_wins_over_a_committed_one(self):
        self.make_single_redemption(state=COMMITTED, subsidy=self.subsidies[0])
        pending = self.make_single_redemption(state=PENDING, subsidy=self.subsidies[1])

        assert self._guard() == ExistingRedemption(pending, in_progress=True)

    @ddt.data(
        # Committed: done.
        {
            'record_state': SplitEnrollmentStates.COMMITTED,
            'leg_1_state': COMMITTED, 'leg_2_state': COMMITTED, 'in_progress': False,
        },
        # Pending: in progress.
        {
            'record_state': SplitEnrollmentStates.PENDING,
            'leg_1_state': PENDING, 'leg_2_state': PENDING, 'in_progress': True,
        },
        # Reversing, before any leg is refunded: both legs are still committed, but the refund is under way.
        {
            'record_state': SplitEnrollmentStates.REVERSING,
            'leg_1_state': COMMITTED, 'leg_2_state': COMMITTED, 'in_progress': True,
        },
        # Reversing: leg 1 is refunded, so the committed leg 2 is found. It is returned as leg 1, in progress.
        {
            'record_state': SplitEnrollmentStates.REVERSING,
            'leg_1_state': REVERSED, 'leg_2_state': COMMITTED, 'in_progress': True,
        },
        # Leg 1 committed but leg 2's commit failed: leg 2, in progress, is found. It is returned as leg 1.
        {
            'record_state': SplitEnrollmentStates.PENDING,
            'leg_1_state': COMMITTED, 'leg_2_state': PENDING, 'in_progress': True,
        },
    )
    @ddt.unpack
    def test_split_leg_is_returned_as_its_splits_leg_1(self, record_state, leg_1_state, leg_2_state, in_progress):
        _, (leg_1, _) = self._make_split(record_state, leg_1_state, leg_2_state)

        assert self._guard() == ExistingRedemption(leg_1, in_progress=in_progress)

    @ddt.data(
        # Failed: neither leg was committed.
        {'record_state': SplitEnrollmentStates.FAILED, 'leg_state': FAILED},
        # Refunded: both legs are reversed.
        {'record_state': SplitEnrollmentStates.REVERSED, 'leg_state': REVERSED},
    )
    @ddt.unpack
    def test_failed_or_refunded_split_does_not_hold_the_enrollment(self, record_state, leg_state):
        self._make_split(record_state, leg_state, leg_state)

        assert self._guard() is None

    @ddt.data(
        # The split has no leg 1.
        {'leg_1_learners': []},
        # Its leg 1 is another learner's.
        {'leg_1_learners': [43]},
    )
    @ddt.unpack
    def test_leg_2_without_its_learners_leg_1_is_returned_itself(self, leg_1_learners):
        """Never another learner's transaction, even if the split's leg rows are wrong."""
        record = self.make_record(state=SplitEnrollmentStates.COMMITTED)
        for lms_user_id in leg_1_learners:
            leg_1 = self.make_leg_transaction(record, 1, state=COMMITTED)
            Transaction.objects.filter(uuid=leg_1.uuid).update(lms_user_id=lms_user_id)
        leg_2 = self.make_leg_transaction(record, 2, state=COMMITTED)

        with self.assertLogs(split_redemption.logger, level='ERROR'):
            assert self._guard() == ExistingRedemption(leg_2, in_progress=False)

    @ddt.data(
        # Another learner.
        {'other': {'lms_user_id': 43}},
        # Another run of the same course.
        {'other': {'content_key': 'course-v1:edX+DemoX+2027'}},
        # The course itself: KD-15 matches the exact content key.
        {'other': {'content_key': 'edX+DemoX'}},
    )
    @ddt.unpack
    def test_only_this_learners_redemptions_of_this_content_count(self, other):
        TransactionFactory(
            ledger=self.subsidies[0].ledger, state=PENDING, parent_content_key='edX+DemoX',
            **{'lms_user_id': self.lms_user_id, 'content_key': self.content_key, **other},
        )

        assert self._guard() is None
        assert self._guard(**other) is not None

    def test_other_customers_ledgers_do_not_count(self):
        other_customers_subsidy = SubsidyFactory(enterprise_customer_uuid=uuid4())
        self.make_single_redemption(state=PENDING, subsidy=other_customers_subsidy)

        assert self._guard() is None

    def test_any_of_the_customers_ledgers_counts_even_a_soft_deleted_subsidys(self):
        """A redemption from a subsidy that is not a leg of the request, or no longer listed, still holds it."""
        third_subsidy = SubsidyFactory(enterprise_customer_uuid=self.customer_uuid)
        ledger_transaction = self.make_single_redemption(subsidy=third_subsidy)
        third_subsidy.delete()  # Soft delete.

        assert self._guard() == ExistingRedemption(ledger_transaction, in_progress=False)
