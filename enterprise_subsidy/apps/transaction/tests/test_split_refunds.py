"""
Tests for the split refund cascade (spec KD-7): reversing any leg of a split enrollment reverses its other legs.

Reversals go through openedx-ledger's real ``reverse_full_transaction()`` and the real ``TRANSACTION_REVERSED``
receiver; only the edx-enterprise HTTP client and the event bus producer are mocked.
"""
from datetime import timedelta
from unittest import mock

import ddt
import pytest
from django.db import DatabaseError
from django.test import TestCase, TransactionTestCase, override_settings
from openedx_ledger.api import reverse_full_transaction
from openedx_ledger.models import Reversal, TransactionStateChoices
from openedx_ledger.test_utils.factories import LedgerFactory, ReversalFactory, TransactionFactory

from enterprise_subsidy.apps.core.utils import localized_utcnow
from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from enterprise_subsidy.apps.transaction import split_refunds
from enterprise_subsidy.apps.transaction.api import reverse_transaction
from enterprise_subsidy.apps.transaction.exceptions import TransactionFulfillmentCancelationException
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.reconciliation import split_leg_idempotency_key
from enterprise_subsidy.apps.transaction.tests.factories import SplitEnrollmentLegFactory, SplitEnrollmentRecordFactory
from test_utils.utils import MockResponse

FULFILLMENT_UUID = '3b1c2f7e-5d4a-4f6b-9c8d-0e1f2a3b4c5d'
SPLIT_REFUNDS_LOGGER = 'enterprise_subsidy.apps.transaction.split_refunds'
CASCADE_START = 'enterprise_subsidy.apps.transaction.signals.handlers.start_split_refund_cascade'

# How each existing path reverses the first leg. Every one ends in reverse_full_transaction().
VIA_ADMIN = 'admin'  # ECS's "Unenroll & Refund", on either leg.
VIA_UNENROLLMENT = 'unenrollment'  # The learner unenrollment handler and hourly command, on leg 1.


class SplitRefundTestMixin:
    """
    Mocks edx-enterprise and the event bus, builds a committed two-leg split, and asserts on reversals.
    """

    def setUp(self):
        super().setUp()
        oauth_client_patcher = mock.patch('enterprise_subsidy.apps.api_client.base_oauth.OAuthAPIClient')
        self.mock_oauth_client = oauth_client_patcher.start().return_value
        self.addCleanup(oauth_client_patcher.stop)
        # edx-enterprise's cancel-fulfillment answers 200 for an enrollment that is already canceled.
        self.mock_oauth_client.post.return_value = MockResponse({}, 200)
        self.mock_send_reversed_event = self._patch('signals.handlers.send_transaction_reversed_event')
        self.mock_send_unenrollment_reversed_event = self._patch('api.send_transaction_reversed_event')
        self.record, self.legs = self.make_split()

    def _patch(self, target):
        patcher = mock.patch(f'enterprise_subsidy.apps.transaction.{target}')
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_split(self, leg_count=2, ledgers=None):
        """
        A committed split whose legs, one per ledger, were enrolled once with one fulfillment.
        """
        ledgers = ledgers or [LedgerFactory() for _ in range(leg_count)]
        record = SplitEnrollmentRecordFactory(
            state=SplitEnrollmentStates.COMMITTED, fulfillment_identifier=FULFILLMENT_UUID,
        )
        legs = [
            SplitEnrollmentLegFactory(
                split_record=record,
                leg_order=leg_order,
                transaction=TransactionFactory(
                    ledger=ledger,
                    idempotency_key=split_leg_idempotency_key(record.uuid, leg_order),
                    fulfillment_identifier=FULFILLMENT_UUID,
                    lms_user_id=record.lms_user_id,
                    content_key=record.content_key,
                ),
            )
            for leg_order, ledger in enumerate(ledgers, start=1)
        ]
        return record, legs

    def reverse_via(self, leg, via=VIA_ADMIN):
        """
        Reverse one leg the way an existing path does.
        """
        if via == VIA_UNENROLLMENT:
            reverse_transaction(leg.transaction, unenroll_time=localized_utcnow())
        else:
            reverse_full_transaction(leg.transaction, idempotency_key=f'admin-invoked-reverse-{leg.transaction_id}')

    def assert_reversed_once(self, leg):
        """
        Assert the leg's transaction has exactly one reversal, and that it is committed. Returns it.
        """
        reversal = Reversal.objects.get(transaction_id=leg.transaction_id)
        assert reversal.state == TransactionStateChoices.COMMITTED
        return reversal

    def assert_not_reversed(self, leg):
        assert not Reversal.objects.filter(transaction_id=leg.transaction_id).exists()

    def assert_record_state(self, record, state, is_live):
        record.refresh_from_db()
        assert record.state == state
        assert record.is_live is is_live


@ddt.ddt
# The cascade is not behind any switch, so every test here runs with the enterprise-subsidy switches off.
@override_settings(ENABLE_HANDLE_LC_ENROLLMENT_REVOKED=False, ENABLE_SPLIT_RECONCILIATION_FIX=False)
class SplitRefundCascadeTests(SplitRefundTestMixin, TestCase):
    """
    The cascade inside a ``TestCase``, where ``captureOnCommitCallbacks(execute=True)`` runs the on_commit callbacks.
    """

    def reverse(self, leg, via=VIA_ADMIN):
        """
        Reverse one leg the way an existing path does, then run the on_commit callbacks as a real commit would.
        """
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.reverse_via(leg, via=via)
        return callbacks

    @ddt.data(
        # The learner unenrolls: the unenrollment handler (or the hourly command) reverses leg 1.
        {'first_leg_order': 1, 'via': VIA_UNENROLLMENT},
        # ECS's "Unenroll & Refund" on leg 1.
        {'first_leg_order': 1, 'via': VIA_ADMIN},
        # ECS's "Unenroll & Refund" on leg 2.
        {'first_leg_order': 2, 'via': VIA_ADMIN},
    )
    @ddt.unpack
    def test_reversing_either_leg_reverses_the_other(self, first_leg_order, via):
        """
        The other leg is reversed too and the split ends reversed. Each reversal cancels the one fulfillment (the
        second cancel is a no-op in edx-enterprise) and emits its own reversed event.
        """
        first_leg, other_leg = self.legs[first_leg_order - 1], self.legs[2 - first_leg_order]

        self.reverse(first_leg, via=via)

        self.assert_reversed_once(first_leg)
        other_reversal = self.assert_reversed_once(other_leg)
        assert other_reversal.idempotency_key == f'split-{self.record.uuid}-{other_leg.leg_order}-reversal'
        self.assert_record_state(self.record, SplitEnrollmentStates.REVERSED, is_live=None)
        assert self.mock_oauth_client.post.call_count == 2
        reversed_event_transactions = {call.args[0].uuid for call in self.mock_send_reversed_event.call_args_list}
        assert reversed_event_transactions == {leg.transaction_id for leg in self.legs}

    @ddt.data(
        # No fulfillment_identifier: the receiver refuses to reverse it. This breaks the split's contract.
        {'leg_2_fields': {'fulfillment_identifier': None}, 'cancel_statuses': [200]},
        # Not committed: the ledger refuses to reverse it. This breaks the split's contract too.
        {'leg_2_fields': {'state': TransactionStateChoices.PENDING}, 'cancel_statuses': [200]},
        # edx-enterprise cancels the fulfillment for leg 1, then fails the cancel for the cascaded leg 2.
        {'leg_2_fields': {}, 'cancel_statuses': [200, 500]},
    )
    @ddt.unpack
    def test_leg_that_cannot_be_reversed_leaves_the_split_reversing(self, leg_2_fields, cancel_statuses):
        """
        The error names the leg and split, leg 1's refund stays, and the split stays reversing for reconciliation.
        """
        leg_2_transaction = self.legs[1].transaction
        for field, value in leg_2_fields.items():
            setattr(leg_2_transaction, field, value)
        leg_2_transaction.save()
        self.mock_oauth_client.post.side_effect = [MockResponse({}, status) for status in cancel_statuses]

        with self.assertLogs(SPLIT_REFUNDS_LOGGER, level='ERROR') as logs:
            self.reverse(self.legs[0])

        self.assert_reversed_once(self.legs[0])
        self.assert_not_reversed(self.legs[1])
        self.assert_record_state(self.record, SplitEnrollmentStates.REVERSING, is_live=True)
        assert self.mock_oauth_client.post.call_count == len(cancel_statuses)
        assert f'Failed to reverse leg 2 (transaction {self.legs[1].transaction_id}) of split {self.record.uuid}' in (
            logs.output[0]
        )

    def test_unexpected_cascade_error_does_not_surface(self):
        """
        on_commit(robust=True) logs the error instead of raising it to the path that made the first reversal.
        """
        unexpected_error = Exception('unexpected')
        with mock.patch.object(split_refunds, 'refund_split_legs', side_effect=unexpected_error):
            with self.assertLogs('django', level='ERROR') as logs:
                self.reverse(self.legs[0])

        self.assert_reversed_once(self.legs[0])
        self.assert_not_reversed(self.legs[1])
        self.assert_record_state(self.record, SplitEnrollmentStates.REVERSING, is_live=True)
        assert logs.records[0].exc_info[1] is unexpected_error

    @ddt.data(
        # Reconciliation reruns the cascade, which is idempotent.
        {'finish': lambda test: split_refunds.refund_split_legs(test.record.uuid)},
        # ECS refunds the remaining leg with "Unenroll & Refund". Submitting it again makes openedx-ledger send
        # TRANSACTION_REVERSED again, for a split that is already reversed.
        {'finish': lambda test: test.reverse_via(test.legs[1])},
    )
    @ddt.unpack
    def test_split_left_reversing_is_finished(self, finish):
        """
        A split whose cascade failed is finished; doing it twice writes no further reversal and logs no warning.
        """
        leg_1_reversal = ReversalFactory(transaction=self.legs[0].transaction)
        self.record.transition_to(SplitEnrollmentStates.REVERSING)

        with self.assertNoLogs(SPLIT_REFUNDS_LOGGER, level='WARNING'):
            for _ in range(2):
                with self.captureOnCommitCallbacks(execute=True):
                    finish(self)

        assert self.assert_reversed_once(self.legs[0]) == leg_1_reversal
        self.assert_reversed_once(self.legs[1])
        self.assert_record_state(self.record, SplitEnrollmentStates.REVERSED, is_live=None)

    @ddt.data(
        # Already reversed: skipped quietly.
        {'reversal_state': TransactionStateChoices.COMMITTED, 'warns': False},
        # A reversal that isn't committed can't be replaced either, so it is logged for a human.
        {'reversal_state': TransactionStateChoices.FAILED, 'warns': True},
    )
    @ddt.unpack
    def test_reverse_split_leg_skips_a_leg_with_a_reversal(self, reversal_state, warns):
        """
        reverse_split_leg() never writes a second reversal: Reversal is one-to-one with its transaction.
        """
        ReversalFactory(transaction=self.legs[0].transaction, state=reversal_state)

        with mock.patch.object(split_refunds.logger, 'warning') as mock_warning:
            assert split_refunds.reverse_split_leg(self.legs[0]) is False

        assert Reversal.objects.filter(transaction_id=self.legs[0].transaction_id).count() == 1
        assert mock_warning.called is warns

    @ddt.data(
        # Still being redeemed, so it holds the enrollment.
        {'state': SplitEnrollmentStates.PENDING, 'is_live': True},
        # Its redemption failed, so it holds nothing.
        {'state': SplitEnrollmentStates.FAILED, 'is_live': None},
    )
    @ddt.unpack
    def test_split_that_is_not_committed_does_not_cascade(self, state, is_live):
        """
        A leg reversed while its split is pending or failed is logged for reconciliation; the split keeps its state.
        """
        self.record.transition_to(state)

        with self.assertLogs(SPLIT_REFUNDS_LOGGER, level='WARNING') as logs:
            callbacks = self.reverse(self.legs[0])

        assert not callbacks
        self.assert_reversed_once(self.legs[0])
        self.assert_not_reversed(self.legs[1])
        self.assert_record_state(self.record, state, is_live=is_live)
        assert f'while the split is {state}' in logs.output[0]

    @ddt.data(
        # edx-enterprise fails the cancel, after the split moved to reversing and scheduled its cascade.
        {'cancel_status': 500, 'raised': TransactionFulfillmentCancelationException, 'cancels': 1},
        # Starting the cascade fails (a lock timeout, say). It runs before the cancel, so nothing is canceled.
        {'cancel_status': 200, 'start_error': DatabaseError('lock timeout'), 'raised': DatabaseError, 'cancels': 0},
    )
    @ddt.unpack
    def test_failed_first_reversal_rolls_back_the_split(self, cancel_status, raised, cancels, start_error=None):
        """
        The first reversal and the split's move to reversing roll back together, and no cascade runs.
        """
        self.mock_oauth_client.post.return_value = MockResponse({}, cancel_status)

        with mock.patch(CASCADE_START, wraps=split_refunds.start_split_refund_cascade, side_effect=start_error):
            with pytest.raises(raised):
                with self.captureOnCommitCallbacks(execute=True) as callbacks:
                    self.reverse_via(self.legs[0])

        assert not callbacks
        self.assert_not_reversed(self.legs[0])
        self.assert_record_state(self.record, SplitEnrollmentStates.COMMITTED, is_live=True)
        assert self.mock_oauth_client.post.call_count == cancels
        assert not self.mock_send_reversed_event.called

    def test_leg_with_an_expired_subsidy_is_still_reversed(self):
        """
        ECS reconciles the expired ledger afterwards, as for any refund.
        """
        now = localized_utcnow()
        expired_subsidy = SubsidyFactory(
            ledger=LedgerFactory(), active_datetime=now - timedelta(days=60),
            expiration_datetime=now - timedelta(days=1),
        )
        record, legs = self.make_split(ledgers=[LedgerFactory(), expired_subsidy.ledger])

        self.reverse(legs[0])

        self.assert_reversed_once(legs[1])
        self.assert_record_state(record, SplitEnrollmentStates.REVERSED, is_live=None)


@ddt.ddt
class SplitRefundCascadeCommitTests(SplitRefundTestMixin, TransactionTestCase):
    """
    The cascade with real commits, as in production. Each reversal commits in its own durable block, and the cascade
    that a cascaded reversal schedules runs, nested, before the one that scheduled it moves on to the next leg.
    """

    @ddt.data(
        # The two legs V1 creates.
        {'leg_count': 2},
        # More legs than V1 creates: the nested cascades still reverse each leg exactly once.
        {'leg_count': 3},
    )
    @ddt.unpack
    def test_reversing_a_leg_reverses_every_other_leg(self, leg_count):
        """
        Each other leg is reversed in its own durable block after the first reversal commits.
        """
        record, legs = self.make_split(leg_count=leg_count)

        with self.assertNoLogs(SPLIT_REFUNDS_LOGGER, level='WARNING'):
            self.reverse_via(legs[1])

        for leg in legs:
            self.assert_reversed_once(leg)
        self.assert_record_state(record, SplitEnrollmentStates.REVERSED, is_live=None)
        assert self.mock_oauth_client.post.call_count == leg_count
