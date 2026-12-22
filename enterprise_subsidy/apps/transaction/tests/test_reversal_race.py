"""
Tests for two paths reversing one transaction at the same moment (TR-18): the loser's write violates ``Reversal``'s
one-to-one constraint, and that ``IntegrityError`` must be treated as "already reversed".

Each test runs the winning path between the losing path's check for an existing reversal and its write, with real
commits, so the real constraint fires.
"""
import logging
from unittest import mock

import ddt
import pytest
from django.db import IntegrityError
from django.test import TransactionTestCase
from openedx_ledger.api import reverse_full_transaction
from openedx_ledger.models import Reversal
from openedx_ledger.test_utils.factories import LedgerFactory, TransactionFactory

from enterprise_subsidy.apps.core.utils import localized_utcnow
from enterprise_subsidy.apps.transaction import api, split_refunds
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.signals.handlers import shared_handle_lc_enrollment_revoked
from enterprise_subsidy.apps.transaction.tests.test_split_refunds import (
    FULFILLMENT_UUID,
    SPLIT_REFUNDS_LOGGER,
    SplitRefundTestMixin
)

API_LOGGER = 'enterprise_subsidy.apps.transaction.api'


@ddt.ddt
class ReversalRaceTests(SplitRefundTestMixin, TransactionTestCase):
    """
    The learner unenrollment handler races the split refund cascade on leg 1, or ECS's "Unenroll & Refund" on a
    single-budget transaction.
    """

    def setUp(self):
        super().setUp()
        self._patch('signals.handlers.ContentMetadataApi.get_content_metadata')
        # The handler checks the refund window after its check for an existing reversal, so tests run the winner here.
        self.mock_refundable = self._patch('signals.handlers.unenrollment_can_be_refunded')
        self.mock_refundable.return_value = True

    def unenroll(self, transaction):
        """
        Run the learner unenrollment handler (the event handler or the hourly command) for ``transaction``.

        Returns whether it wrote a reversal.
        """
        return shared_handle_lc_enrollment_revoked(
            fulfillment_uuid=transaction.fulfillment_identifier,
            transaction_uuid=transaction.uuid,
            enterprise_course_enrollment={'course_id': transaction.content_key, 'unenrolled_at': localized_utcnow()},
        )

    def assert_race_logged(self, logs, transaction):
        assert any(
            f'[REVERSAL_RACE] Transaction {transaction.uuid} was reversed by another path' in line
            for line in logs.output
        )

    def test_unenrollment_loses_to_the_cascade_on_leg_1(self):
        """
        ECS refunds leg 2 after the handler checked leg 1, so the cascade reverses leg 1 first. The handler writes
        nothing, raises nothing and sends no second reversed event.
        """
        leg_1 = self.legs[0]

        def cascade_reverses_leg_1_first(*args):
            self.reverse_via(self.legs[1])
            return True

        self.mock_refundable.side_effect = cascade_reverses_leg_1_first

        with self.assertLogs(API_LOGGER, level='INFO') as logs:
            assert self.unenroll(leg_1.transaction) is False

        leg_1_reversal = self.assert_reversed_once(leg_1)
        assert leg_1_reversal.idempotency_key == split_refunds.split_leg_reversal_idempotency_key(self.record.uuid, 1)
        self.assert_reversed_once(self.legs[1])
        self.assert_record_state(self.record, SplitEnrollmentStates.REVERSED, is_live=None)
        self.assert_race_logged(logs, leg_1.transaction)
        assert not self.mock_send_unenrollment_reversed_event.called

    def test_cascade_loses_to_the_unenrollment_on_leg_1(self):
        """
        ECS refunds leg 2, and the handler reverses leg 1 after the cascade checked it. The cascade logs no error
        and the split still ends reversed.
        """
        leg_1 = self.legs[0]
        cascade_key = split_refunds.split_leg_reversal_idempotency_key(self.record.uuid, 1)
        write_reversal = api.reverse_full_transaction

        def unenrollment_reverses_leg_1_first(transaction, idempotency_key):
            if idempotency_key == cascade_key:
                assert self.unenroll(transaction) is True
            return write_reversal(transaction=transaction, idempotency_key=idempotency_key)

        with mock.patch.object(api, 'reverse_full_transaction', side_effect=unenrollment_reverses_leg_1_first):
            with self.assertLogs(SPLIT_REFUNDS_LOGGER, level='INFO') as split_logs:
                with self.assertLogs(API_LOGGER, level='INFO') as logs:
                    self.reverse_via(self.legs[1])

        # The cascade lost leg 1: it logs no warning or error, and doesn't claim it reversed leg 1.
        assert all(record.levelno < logging.WARNING for record in split_logs.records)
        assert not any('Reversed leg 1 (' in line for line in split_logs.output)
        assert self.assert_reversed_once(leg_1).idempotency_key.startswith('unenrollment-reversal-')
        self.assert_reversed_once(self.legs[1])
        self.assert_record_state(self.record, SplitEnrollmentStates.REVERSED, is_live=None)
        self.assert_race_logged(logs, leg_1.transaction)

    def test_single_budget_unenrollment_loses_to_unenroll_and_refund(self):
        """
        The same race on an ordinary transaction: ECS's "Unenroll & Refund" wins after the handler's check.
        """
        transaction = TransactionFactory(ledger=LedgerFactory(), fulfillment_identifier=FULFILLMENT_UUID)
        admin_key = f'admin-invoked-reverse-{transaction.uuid}'

        def admin_reverses_first(*args):
            reverse_full_transaction(transaction, idempotency_key=admin_key)
            return True

        self.mock_refundable.side_effect = admin_reverses_first

        with self.assertLogs(API_LOGGER, level='INFO') as logs:
            assert self.unenroll(transaction) is False

        assert Reversal.objects.get(transaction=transaction).idempotency_key == admin_key
        self.assert_race_logged(logs, transaction)
        assert not self.mock_send_unenrollment_reversed_event.called

    @ddt.data(
        # The split refund cascade's write, in reverse_split_leg().
        {'reverse': lambda test: split_refunds.reverse_split_leg(test.legs[0])},
        # The learner unenrollment handler's write (the event handler and the hourly command), in reverse_transaction().
        {'reverse': lambda test: test.unenroll(test.legs[0].transaction)},
    )
    @ddt.unpack
    def test_other_integrity_error_is_raised(self, reverse):
        """
        An IntegrityError that leaves the transaction without a reversal isn't a race, so it is raised.
        """
        error = IntegrityError('NOT NULL constraint failed: openedx_ledger_reversal.quantity')

        with mock.patch.object(api, 'reverse_full_transaction', side_effect=error):
            with pytest.raises(IntegrityError):
                reverse(self)

        self.assert_not_reversed(self.legs[0])
