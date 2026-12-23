"""
Tests for the --fix rules of split enrollment reconciliation (reconciliation_fix.py): one or more tests per row of the
spec's decision table for a stale pending split.

edx-enterprise is mocked at the client methods (enroll); the ledger and the records are real.
"""
from datetime import timedelta
from unittest import mock

import ddt
import pytest
from django.test import TestCase
from openedx_ledger.models import TransactionStateChoices

from enterprise_subsidy.apps.api_client.enterprise import EnterpriseApiClient
from enterprise_subsidy.apps.transaction import reconciliation, reconciliation_fix
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.tests.test_reconcile_split_enrollments import ReconciliationTestMixin

FULFILLMENT_UUID = '3b1c2f7e-5d4a-4f6b-9c8d-0e1f2a3b4c5d'
PENDING = TransactionStateChoices.PENDING
CREATED = TransactionStateChoices.CREATED
COMMITTED = TransactionStateChoices.COMMITTED
FAILED = TransactionStateChoices.FAILED


class FixTestMixin(ReconciliationTestMixin):
    """
    Mocks edx-enterprise's client methods and the event bus, and runs the --fix rules on one record.
    """
    def setUp(self):
        super().setUp()
        self.mock_oauth_client = self._patch(mock.patch('enterprise_subsidy.apps.api_client.base_oauth.OAuthAPIClient'))
        self.mock_event_bus = self._patch(mock.patch('enterprise_subsidy.apps.subsidy.models.event_bus'))
        self.mock_enroll = self._patch(mock.patch.object(EnterpriseApiClient, 'enroll', return_value=FULFILLMENT_UUID))

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_pending(self, leg_states, fulfillment_identifier=None):
        """
        A stale pending record with one leg per given state (None: no leg).
        """
        record = self.make_record(created_ago=timedelta(minutes=30), fulfillment_identifier=fulfillment_identifier)
        legs = [
            self.make_leg_transaction(record, leg_order, state=state) if state else None
            for leg_order, state in enumerate(leg_states, start=1)
        ]
        return record, legs

    def fix(self, record):
        """
        Runs the --fix rule describe_action() picks for ``record``.
        """
        legs = reconciliation.find_legs(record)
        return reconciliation_fix.fix_pending_record(record, legs, reconciliation.describe_action(record, legs))

    def assert_states(self, record, record_state, leg_states, fulfillment_identifier=None, failure_reason=None):
        """
        The record's state, liveness, F and failure reason, and its legs' states, as stored.
        """
        record.refresh_from_db()
        assert record.state == record_state
        live_states = (SplitEnrollmentStates.PENDING, SplitEnrollmentStates.COMMITTED)
        assert record.is_live is (True if record_state in live_states else None)
        assert record.fulfillment_identifier == fulfillment_identifier
        assert record.failure_reason == failure_reason
        assert [leg.state for leg in reconciliation.find_legs(record)] == leg_states


@ddt.ddt
class FixPendingRecordTests(FixTestMixin, TestCase):
    """
    The decision table for a stale pending split, row by row.
    """
    @ddt.data(
        # No legs: crashed before creating any.
        [None, None],
        # Leg 1 created, leg 2 never created.
        [CREATED, None],
        [CREATED, CREATED],
        # Crashed while moving the legs to pending, before the enroll.
        [PENDING, CREATED],
    )
    def test_enroll_never_attempted_fails_every_leg(self, leg_states):
        record, _ = self.make_pending(leg_states)

        assert self.fix(record) == reconciliation_fix.OUTCOME_FAILED

        self.assert_states(
            record, SplitEnrollmentStates.FAILED, [FAILED if state else None for state in leg_states],
            failure_reason=reconciliation_fix.FAILURE_ENROLL_NOT_ATTEMPTED,
        )
        assert self.mock_event_bus.send_transaction_failed_event.call_count == sum(1 for s in leg_states if s)
        self.mock_enroll.assert_not_called()

    def test_manual_review_action_changes_nothing(self):
        record, _ = self.make_pending([COMMITTED, CREATED], FULFILLMENT_UUID)

        assert self.fix(record) == reconciliation_fix.OUTCOME_MANUAL_REVIEW

        self.assert_states(record, SplitEnrollmentStates.PENDING, [COMMITTED, CREATED], FULFILLMENT_UUID)
        self.mock_enroll.assert_not_called()

    def test_record_settled_by_another_run_is_a_conflict(self):
        record, _ = self.make_pending([CREATED, CREATED])
        legs = reconciliation.find_legs(record)
        stale_copy = type(record).objects.get(uuid=record.uuid)
        self.fix(record)

        with pytest.raises(reconciliation_fix.ReconciliationConflict):
            reconciliation_fix.fix_pending_record(stale_copy, legs, reconciliation.ACTION_FAIL_ALL_LEGS)

    def test_never_creates_a_transaction(self):
        with mock.patch('openedx_ledger.api.create_transaction') as ledger_create, \
                mock.patch('enterprise_subsidy.apps.subsidy.models.Subsidy.create_transaction') as subsidy_create:
            record, _ = self.make_pending([CREATED, None])
            self.fix(record)
        ledger_create.assert_not_called()
        subsidy_create.assert_not_called()
