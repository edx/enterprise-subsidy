"""
Tests for the split redemption's duplicate guard and enrollment claim (ENT-12426, spec KD-15).

The claim tests rely on the real ``unique_live_split`` constraint, so run them on MySQL 8 too: MySQL is the production
engine, and the reason liveness is a nullable column.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import mock, skipUnless
from uuid import uuid4

import ddt
import pytest
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase
from openedx_ledger.models import Transaction, TransactionStateChoices
from openedx_ledger.test_utils.factories import ReversalFactory, TransactionFactory

from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from enterprise_subsidy.apps.transaction import split_redemption
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentRecord, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.split_redemption import (
    ExistingRedemption,
    SplitLeg,
    ValidatedSplitRedemption,
    claim_split_enrollment,
    find_existing_redemption,
    is_unique_live_split_violation
)
from enterprise_subsidy.apps.transaction.tests.test_reconcile_split_enrollments import REVERSED, ReconciliationTestMixin

CREATED = TransactionStateChoices.CREATED
PENDING = TransactionStateChoices.PENDING
COMMITTED = TransactionStateChoices.COMMITTED
FAILED = TransactionStateChoices.FAILED
SQLITE_UNIQUE_LIVE_SPLIT = (
    'UNIQUE constraint failed: transaction_splitenrollmentrecord.enterprise_customer_uuid, '
    'transaction_splitenrollmentrecord.lms_user_id, transaction_splitenrollmentrecord.content_key, '
    'transaction_splitenrollmentrecord.is_live'
)
MYSQL_UNIQUE_LIVE_SPLIT = (
    "(1062, \"Duplicate entry 'abc-42-course-v1:edX+DemoX+2026-1' for key "
    "'transaction_splitenrollmentrecord.unique_live_split'\")"
)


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


class ClaimTestMixin(ReconciliationTestMixin):
    """Builds the validated request that the claim reads."""
    def _redemption(self, **changes):
        """A validated request for this enrollment: 60 + 40 dollars from the two subsidies, with ``changes``."""
        policy_uuids = [uuid4(), uuid4()]
        legs = tuple(
            SplitLeg(leg_order, subsidy, policy_uuid, quantity)
            for leg_order, subsidy, policy_uuid, quantity in zip((1, 2), self.subsidies, policy_uuids, (6000, 4000))
        )
        return ValidatedSplitRedemption(**{
            'enterprise_customer_uuid': self.customer_uuid,
            'lms_user_id': self.lms_user_id,
            'content_key': self.content_key,
            'metadata': {},
            'legs': legs,
            'canonical_price_cents': 10000,
            **changes,
        })


@ddt.ddt
class ClaimSplitEnrollmentTests(ClaimTestMixin, TestCase):
    """Tests for ``claim_split_enrollment()``, the claim (step 3)."""
    def test_claim_inserts_a_pending_live_record_with_the_planned_legs(self):
        redemption = self._redemption()

        claim = claim_split_enrollment(redemption)

        assert claim.created
        record = SplitEnrollmentRecord.objects.get()
        assert claim.record == record
        assert (record.enterprise_customer_uuid, record.lms_user_id, record.content_key) == (
            self.customer_uuid, self.lms_user_id, self.content_key,
        )
        assert (record.state, record.is_live, record.total_quantity) == (SplitEnrollmentStates.PENDING, True, -10000)
        assert record.planned_legs == [
            {
                'leg_order': leg.leg_order,
                'subsidy_uuid': str(leg.subsidy.uuid),
                'subsidy_access_policy_uuid': str(leg.subsidy_access_policy_uuid),
                'quantity': -leg.quantity,
            }
            for leg in redemption.legs
        ]
        assert sum(leg['quantity'] for leg in record.planned_legs) == record.total_quantity

    @ddt.data(
        # Committed: done (200).
        {'state': SplitEnrollmentStates.COMMITTED, 'leg_states': (COMMITTED, COMMITTED), 'in_progress': False},
        # Both legs are pending: in progress (409).
        {'state': SplitEnrollmentStates.PENDING, 'leg_states': (PENDING, PENDING), 'in_progress': True},
        # Only leg 1 exists so far: in progress (409).
        {'state': SplitEnrollmentStates.PENDING, 'leg_states': (CREATED,), 'in_progress': True},
        # No leg exists yet: in progress (409), without a transaction.
        {'state': SplitEnrollmentStates.PENDING, 'leg_states': (), 'in_progress': True},
        # Being refunded, leg 1 already reversed: in progress (409).
        {'state': SplitEnrollmentStates.REVERSING, 'leg_states': (REVERSED, COMMITTED), 'in_progress': True},
    )
    @ddt.unpack
    def test_second_claim_returns_the_live_split_and_writes_nothing(self, state, leg_states, in_progress):
        """
        The second insert violates unique_live_split. It runs in a savepoint, so the outer transaction survives and
        the live split is read in it.
        """
        live_record = claim_split_enrollment(self._redemption()).record
        legs = [
            self.make_leg_transaction(live_record, leg_order, state=leg_state)
            for leg_order, leg_state in enumerate(leg_states, start=1)
        ]
        live_record.transition_to(state)

        with transaction.atomic():
            claim = claim_split_enrollment(self._redemption())
            assert SplitEnrollmentRecord.objects.count() == 1

        assert not claim.created
        assert claim.record == live_record
        assert claim.existing == ExistingRedemption(next(iter(legs), None), in_progress=in_progress)

    def test_conflict_finds_leg_1_by_its_ledger_key_before_its_leg_row_is_written(self):
        live_record = claim_split_enrollment(self._redemption()).record
        leg_1 = self.make_leg_transaction(live_record, 1, state=CREATED, with_leg_row=False)

        assert claim_split_enrollment(self._redemption()).existing == ExistingRedemption(leg_1, in_progress=True)

    def test_committed_split_without_leg_1_is_logged_and_in_progress(self):
        live_record = claim_split_enrollment(self._redemption()).record
        live_record.transition_to(SplitEnrollmentStates.COMMITTED)

        with self.assertLogs(split_redemption.logger, level='ERROR'):
            claim = claim_split_enrollment(self._redemption())

        assert claim.existing == ExistingRedemption(None, in_progress=True)

    @ddt.data(
        # The earlier split failed: nothing was charged.
        {'ended_state': SplitEnrollmentStates.FAILED},
        # The earlier split was refunded.
        {'ended_state': SplitEnrollmentStates.REVERSED},
    )
    @ddt.unpack
    def test_claim_after_a_failed_or_reversed_split_starts_a_new_attempt(self, ended_state):
        ended_record = claim_split_enrollment(self._redemption()).record
        ended_record.transition_to(ended_state)

        claim = claim_split_enrollment(self._redemption())

        assert claim.created
        assert claim.record != ended_record
        assert claim.record.is_live is True
        assert SplitEnrollmentRecord.objects.filter(is_live=None).get() == ended_record

    @ddt.data(
        # Another learner.
        {'other': {'lms_user_id': 43}},
        # Another run of the same course.
        {'other': {'content_key': 'course-v1:edX+DemoX+2027'}},
        # The same learner and content, for another customer.
        {'other': {'enterprise_customer_uuid': uuid4()}},
    )
    @ddt.unpack
    def test_live_split_of_another_enrollment_does_not_conflict(self, other):
        claim_split_enrollment(self._redemption(**other))

        assert claim_split_enrollment(self._redemption()).created

    def test_other_integrity_errors_are_raised(self):
        claim_split_enrollment(self._redemption())  # A live split exists, but this isn't its conflict.
        error = IntegrityError('NOT NULL constraint failed: transaction_splitenrollmentrecord.planned_legs')

        with mock.patch.object(SplitEnrollmentRecord.objects, 'create', side_effect=error):
            with pytest.raises(IntegrityError, match='NOT NULL'):
                claim_split_enrollment(self._redemption())

    def test_live_split_ending_during_the_claim_is_retried(self):
        """If the conflicting split ends before it is read, the enrollment is free again: claim once more."""
        conflict = IntegrityError(SQLITE_UNIQUE_LIVE_SPLIT)

        with mock.patch.object(
            SplitEnrollmentRecord.objects, 'create',
            wraps=SplitEnrollmentRecord.objects.create, side_effect=[conflict, mock.DEFAULT],
        ) as create:
            claim = claim_split_enrollment(self._redemption())

        assert create.call_count == 2
        assert claim.created
        assert claim.record == SplitEnrollmentRecord.objects.get()

    def test_live_split_ending_during_both_claim_attempts_is_raised(self):
        conflict = IntegrityError(SQLITE_UNIQUE_LIVE_SPLIT)

        with mock.patch.object(SplitEnrollmentRecord.objects, 'create', side_effect=conflict) as create:
            with pytest.raises(IntegrityError):
                claim_split_enrollment(self._redemption())

        assert create.call_count == 2
        assert not SplitEnrollmentRecord.objects.exists()

    @ddt.data(
        # SQLite names the constraint's columns.
        {'message': SQLITE_UNIQUE_LIVE_SPLIT, 'expected': True},
        # MySQL names the constraint.
        {'message': MYSQL_UNIQUE_LIVE_SPLIT, 'expected': True},
        # SQLite: another unique column of the same table.
        {'message': 'UNIQUE constraint failed: transaction_splitenrollmentrecord.uuid', 'expected': False},
        # MySQL: another key of the same table.
        {'message': "(1062, \"Duplicate entry 'abc' for key 'transaction_splitenrollmentrecord.PRIMARY'\")",
         'expected': False},
    )
    @ddt.unpack
    def test_is_unique_live_split_violation(self, message, expected):
        assert is_unique_live_split_violation(IntegrityError(message)) is expected


@skipUnless(connection.vendor == 'mysql', 'Needs MySQL: two connections, and REPEATABLE READ snapshots.')
class ClaimIsolationTests(ClaimTestMixin, TransactionTestCase):
    """Tests for ``claim_split_enrollment()`` racing a request on another connection."""
    def _claim_on_other_connections(self, requests=1):
        """Runs the guard and claim ``requests`` times at once, each in a transaction on its own connection."""
        def claim(_):
            try:
                with transaction.atomic():
                    find_existing_redemption(self.customer_uuid, self.lms_user_id, self.content_key)
                    return claim_split_enrollment(self._redemption())
            finally:
                connection.close()

        with ThreadPoolExecutor(requests) as executor:
            return list(executor.map(claim, range(requests)))

    def test_simultaneous_conflicts_do_not_deadlock(self):
        """Each conflict leaves a shared lock on the live record, so locking it to read it would deadlock."""
        live_record = claim_split_enrollment(self._redemption()).record
        both_conflicted = Barrier(2)

        def wait_for_the_other_conflict(exc):
            both_conflicted.wait()
            return is_unique_live_split_violation(exc)

        with mock.patch.object(split_redemption, 'is_unique_live_split_violation', wait_for_the_other_conflict):
            claims = self._claim_on_other_connections(requests=2)

        assert [claim.record for claim in claims] == [live_record] * 2

    def test_conflict_is_read_past_a_repeatable_read_snapshot(self):
        """
        The guard's read fixes the snapshot, then another request commits its claim. The conflict must still return
        that live split, although the snapshot doesn't have it.
        """
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')  # Only for the next transaction.
        with transaction.atomic():
            assert find_existing_redemption(self.customer_uuid, self.lms_user_id, self.content_key) is None
            self._claim_on_other_connections()
            assert not SplitEnrollmentRecord.objects.exists()  # Not in this transaction's snapshot.

            claim = claim_split_enrollment(self._redemption())

        assert not claim.created
        assert claim.record == SplitEnrollmentRecord.objects.get()
        assert claim.existing == ExistingRedemption(None, in_progress=True)
