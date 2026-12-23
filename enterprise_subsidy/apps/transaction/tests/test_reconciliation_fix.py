"""
Tests for the --fix rules of split enrollment reconciliation (reconciliation_fix.py): one or more tests per row of the
spec's decision table for a stale pending split.

edx-enterprise is mocked at the client methods (enroll, get_fulfillment); the ledger, the records and, in
RevokedFulfillmentCascadeTests, the revoke handler and the refund cascade are real.
"""
from datetime import timedelta
from unittest import mock

import ddt
import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from openedx_ledger.models import Reversal, Transaction, TransactionStateChoices
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, ReadTimeout

from enterprise_subsidy.apps.api_client.enterprise import EnrollmentException, EnterpriseApiClient
from enterprise_subsidy.apps.transaction import reconciliation, reconciliation_fix
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.tests.test_reconcile_split_enrollments import (
    COMMAND_MODULE,
    NOW,
    ReconciliationTestMixin
)
from test_utils.utils import MockResponse

FULFILLMENT_UUID = '3b1c2f7e-5d4a-4f6b-9c8d-0e1f2a3b4c5d'
FIX_LOGGER = 'enterprise_subsidy.apps.transaction.reconciliation_fix'
PENDING = TransactionStateChoices.PENDING
CREATED = TransactionStateChoices.CREATED
COMMITTED = TransactionStateChoices.COMMITTED
FAILED = TransactionStateChoices.FAILED


def http_error(status_code):
    return HTTPError(response=MockResponse(None, status_code))


class FixTestMixin(ReconciliationTestMixin):
    """
    Mocks edx-enterprise's client methods and the event bus, and runs the --fix rules on one record.
    """
    def setUp(self):
        super().setUp()
        self.mock_oauth_client = self._patch(mock.patch('enterprise_subsidy.apps.api_client.base_oauth.OAuthAPIClient'))
        self.mock_event_bus = self._patch(mock.patch('enterprise_subsidy.apps.subsidy.models.event_bus'))
        self.mock_enroll = self._patch(mock.patch.object(EnterpriseApiClient, 'enroll', return_value=FULFILLMENT_UUID))
        self.mock_get_fulfillment = self._patch(mock.patch.object(EnterpriseApiClient, 'get_fulfillment'))

    def _patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_pending(self, leg_states, fulfillment_identifier=None, leg_1_fulfillment=None):
        """
        A stale pending record with one leg per given state (None: no leg). Leg 1 carries ``leg_1_fulfillment``.
        """
        record = self.make_record(created_ago=timedelta(minutes=30), fulfillment_identifier=fulfillment_identifier)
        legs = [
            self.make_leg_transaction(
                record, leg_order, state=state,
                **({'fulfillment_identifier': leg_1_fulfillment} if leg_order == 1 and leg_1_fulfillment else {}),
            )
            if state else None
            for leg_order, state in enumerate(leg_states, start=1)
        ]
        return record, legs

    def fulfillment(self, transaction, unenrolled_at=None, course_id=None):
        """
        edx-enterprise's answer for FULFILLMENT_UUID, holding ``transaction``.
        """
        return {
            'uuid': FULFILLMENT_UUID,
            'transaction_id': str(transaction.uuid) if transaction else None,
            'enterprise_course_enrollment': {
                'enterprise_customer_user': 17,
                'course_id': course_id or self.content_key,
                'unenrolled_at': unenrolled_at,
                'created': '2026-11-10T11:30:00Z',
            },
        }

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

    def assert_legs_committed_with_fulfillment(self, legs):
        for leg in legs:
            leg.refresh_from_db()
            assert (leg.state, leg.fulfillment_identifier) == (COMMITTED, FULFILLMENT_UUID)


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
        self.mock_get_fulfillment.assert_not_called()

    def test_resend_enroll_learns_the_fulfillment_and_commits(self):
        record, legs = self.make_pending([PENDING, PENDING])
        self.mock_get_fulfillment.return_value = self.fulfillment(legs[0])

        assert self.fix(record) == reconciliation_fix.OUTCOME_COMMITTED

        self.mock_enroll.assert_called_once_with(
            self.lms_user_id, self.content_key, legs[0], force_enrollment=True,
        )
        self.mock_get_fulfillment.assert_called_once_with(FULFILLMENT_UUID)
        self.assert_states(record, SplitEnrollmentStates.COMMITTED, [COMMITTED, COMMITTED], FULFILLMENT_UUID)
        self.assert_legs_committed_with_fulfillment(legs)
        assert self.mock_event_bus.send_transaction_committed_event.call_count == 2

    @ddt.data(400, 404, 409, 422)
    def test_resend_enroll_refused_fails_the_split(self, status_code):
        record, _ = self.make_pending([PENDING, PENDING])
        self.mock_enroll.side_effect = http_error(status_code)

        assert self.fix(record) == reconciliation_fix.OUTCOME_FAILED

        self.assert_states(
            record, SplitEnrollmentStates.FAILED, [FAILED, FAILED],
            failure_reason=reconciliation_fix.FAILURE_ENROLLMENT_REJECTED,
        )
        self.mock_get_fulfillment.assert_not_called()

    @ddt.data(
        http_error(500), http_error(401), http_error(403), http_error(408), http_error(429),
        ReadTimeout(), RequestsConnectionError(), EnrollmentException('no successes'),
    )
    def test_resend_enroll_with_an_unknown_outcome_raises_and_changes_nothing(self, error):
        record, _ = self.make_pending([PENDING, PENDING])
        self.mock_enroll.side_effect = error

        with pytest.raises(type(error)):
            self.fix(record)

        self.assert_states(record, SplitEnrollmentStates.PENDING, [PENDING, PENDING])

    def test_resend_enroll_is_never_sent_while_another_redemption_is_live(self):
        """
        edx-enterprise would re-link the enrollment to leg 1, taking it from the other live redemption.
        """
        record, _ = self.make_pending([PENDING, PENDING])
        other = self.make_single_redemption(subsidy=self.subsidies[1])

        with self.assertLogs(FIX_LOGGER, level='ERROR') as logs:
            assert self.fix(record) == reconciliation_fix.OUTCOME_MANUAL_REVIEW

        assert f'[P1] SPLIT_RECONCILIATION_MANUAL_REVIEW record={record.uuid}' in logs.output[0]
        assert str(other.uuid) in logs.output[0]
        self.mock_enroll.assert_not_called()
        self.assert_states(record, SplitEnrollmentStates.PENDING, [PENDING, PENDING])

    @ddt.data(
        # F saved, every leg pending: the commit failed before any leg was committed.
        [PENDING, PENDING],
        # F saved, leg 1 committed: a commit failed after leg 1.
        [COMMITTED, PENDING],
    )
    def test_fulfillment_holding_leg_1_commits_the_remaining_legs(self, leg_states):
        record, legs = self.make_pending(
            leg_states, FULFILLMENT_UUID, leg_1_fulfillment=FULFILLMENT_UUID,
        )
        self.mock_get_fulfillment.return_value = self.fulfillment(legs[0])

        assert self.fix(record) == reconciliation_fix.OUTCOME_COMMITTED

        self.mock_enroll.assert_not_called()
        self.assert_states(record, SplitEnrollmentStates.COMMITTED, [COMMITTED, COMMITTED], FULFILLMENT_UUID)
        self.assert_legs_committed_with_fulfillment(legs)
        assert self.mock_event_bus.send_transaction_committed_event.call_count == leg_states.count(PENDING)

    def test_fulfillment_holding_another_transaction_fails_the_split(self):
        record, _ = self.make_pending([PENDING, PENDING], FULFILLMENT_UUID)
        self.mock_get_fulfillment.return_value = self.fulfillment(self.make_single_redemption())

        assert self.fix(record) == reconciliation_fix.OUTCOME_FAILED

        self.assert_states(
            record, SplitEnrollmentStates.FAILED, [FAILED, FAILED], FULFILLMENT_UUID,
            failure_reason=reconciliation_fix.FAILURE_OTHER_TRANSACTION_ENROLLED,
        )

    def test_fulfillment_holding_another_transaction_with_a_committed_leg_needs_review(self):
        record, _ = self.make_pending(
            [COMMITTED, PENDING], FULFILLMENT_UUID, leg_1_fulfillment=FULFILLMENT_UUID,
        )
        self.mock_get_fulfillment.return_value = self.fulfillment(self.make_single_redemption())

        assert self.fix(record) == reconciliation_fix.OUTCOME_MANUAL_REVIEW

        self.assert_states(record, SplitEnrollmentStates.PENDING, [COMMITTED, PENDING], FULFILLMENT_UUID)

    @ddt.data(True, False)
    def test_revoked_fulfillment_commits_then_runs_the_revoke_handler(self, refunded):
        record, legs = self.make_pending([PENDING, PENDING], FULFILLMENT_UUID)
        fulfillment = self.fulfillment(legs[0], unenrolled_at='2026-11-10T11:45:00Z')
        self.mock_get_fulfillment.return_value = fulfillment

        with mock.patch.object(
            reconciliation_fix, 'shared_handle_lc_enrollment_revoked', return_value=refunded,
        ) as mock_revoke_handler:
            outcome = self.fix(record)

        assert outcome == (
            reconciliation_fix.OUTCOME_COMMITTED_THEN_REFUNDED if refunded
            else reconciliation_fix.OUTCOME_COMMITTED_UNENROLLED_NOT_REFUNDED
        )
        self.assert_states(record, SplitEnrollmentStates.COMMITTED, [COMMITTED, COMMITTED], FULFILLMENT_UUID)
        mock_revoke_handler.assert_called_once_with(
            fulfillment_uuid=mock.ANY,
            transaction_uuid=legs[0].uuid,
            enterprise_course_enrollment=fulfillment['enterprise_course_enrollment'],
        )
        assert str(mock_revoke_handler.call_args.kwargs['fulfillment_uuid']) == FULFILLMENT_UUID

    @ddt.data(
        # edx-enterprise has no such fulfillment.
        {'error': http_error(404)},
        # A licensed fulfillment holds no transaction.
        {'fulfillment': {'uuid': FULFILLMENT_UUID, 'license_uuid': 'x', 'enterprise_course_enrollment': {}}},
        # The fulfillment is for another course.
        {'course_id': 'course-v1:edX+OtherX+2026'},
    )
    @ddt.unpack
    def test_unexpected_fulfillment_needs_review_and_changes_nothing(self, error=None, fulfillment=None,
                                                                     course_id=None):
        record, legs = self.make_pending([PENDING, PENDING], FULFILLMENT_UUID)
        self.mock_get_fulfillment.side_effect = error
        self.mock_get_fulfillment.return_value = fulfillment or self.fulfillment(legs[0], course_id=course_id)

        assert self.fix(record) == reconciliation_fix.OUTCOME_MANUAL_REVIEW

        self.assert_states(record, SplitEnrollmentStates.PENDING, [PENDING, PENDING], FULFILLMENT_UUID)

    @ddt.data(http_error(500), http_error(403), ReadTimeout())
    def test_fulfillment_read_error_raises_and_changes_nothing(self, error):
        record, _ = self.make_pending([PENDING, PENDING], FULFILLMENT_UUID)
        self.mock_get_fulfillment.side_effect = error

        with pytest.raises(type(error)):
            self.fix(record)

        self.assert_states(record, SplitEnrollmentStates.PENDING, [PENDING, PENDING], FULFILLMENT_UUID)

    def test_committed_leg_with_another_fulfillment_needs_review(self):
        record, legs = self.make_pending(
            [COMMITTED, PENDING], FULFILLMENT_UUID, leg_1_fulfillment='another-fulfillment',
        )
        self.mock_get_fulfillment.return_value = self.fulfillment(legs[0])

        assert self.fix(record) == reconciliation_fix.OUTCOME_MANUAL_REVIEW

        self.assert_states(record, SplitEnrollmentStates.PENDING, [COMMITTED, PENDING], FULFILLMENT_UUID)

    def test_manual_review_action_changes_nothing(self):
        record, _ = self.make_pending([COMMITTED, CREATED], FULFILLMENT_UUID)

        assert self.fix(record) == reconciliation_fix.OUTCOME_MANUAL_REVIEW

        self.assert_states(record, SplitEnrollmentStates.PENDING, [COMMITTED, CREATED], FULFILLMENT_UUID)
        self.mock_enroll.assert_not_called()
        self.mock_get_fulfillment.assert_not_called()

    def test_record_settled_by_another_run_is_a_conflict(self):
        record, _ = self.make_pending([CREATED, CREATED])
        legs = reconciliation.find_legs(record)
        stale_copy = type(record).objects.get(uuid=record.uuid)
        self.fix(record)

        with pytest.raises(reconciliation_fix.ReconciliationConflict):
            reconciliation_fix.fix_pending_record(stale_copy, legs, reconciliation.ACTION_FAIL_ALL_LEGS)

    def test_never_creates_a_transaction(self):
        cases = [
            ([CREATED, None], None, None),
            ([PENDING, PENDING], None, 0),
            ([COMMITTED, PENDING], FULFILLMENT_UUID, 0),
        ]
        with mock.patch('openedx_ledger.api.create_transaction') as ledger_create, \
                mock.patch('enterprise_subsidy.apps.subsidy.models.Subsidy.create_transaction') as subsidy_create:
            for case, (leg_states, fulfillment_identifier, held_leg) in enumerate(cases):
                self.content_key = f'course-v1:edX+Case{case}+2026'
                record, legs = self.make_pending(
                    leg_states, fulfillment_identifier, leg_1_fulfillment=fulfillment_identifier,
                )
                if held_leg is not None:
                    self.mock_get_fulfillment.return_value = self.fulfillment(legs[held_leg])
                self.fix(record)
        ledger_create.assert_not_called()
        subsidy_create.assert_not_called()


# The revoke event handler's own switch doesn't apply: --fix calls the shared handler directly.
@override_settings(ENABLE_HANDLE_LC_ENROLLMENT_REVOKED=False)
class RevokedFulfillmentCascadeTests(FixTestMixin, TestCase):
    """
    A learner who unenrolled while their split was pending is refunded on both legs, through the real revoke handler
    and the real refund cascade.
    """
    def setUp(self):
        super().setUp()
        # edx-enterprise's cancel-fulfillment answers 200 for an enrollment that is already canceled.
        self.mock_oauth_client.return_value.post.return_value = MockResponse({}, 200)
        for target, kwargs in (
            ('signals.handlers.send_transaction_reversed_event', {}),
            ('api.send_transaction_reversed_event', {}),
            ('signals.handlers.ContentMetadataApi.get_content_metadata', {'return_value': {}}),
        ):
            patcher = mock.patch(f'enterprise_subsidy.apps.transaction.{target}', **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    @mock.patch('enterprise_subsidy.apps.transaction.signals.handlers.unenrollment_can_be_refunded', return_value=True)
    def test_refundable_unenrollment_reverses_both_legs(self, _):
        record, legs = self.make_pending([PENDING, PENDING], FULFILLMENT_UUID)
        self.mock_get_fulfillment.return_value = self.fulfillment(legs[0], unenrolled_at='2026-11-10T11:45:00Z')

        with self.captureOnCommitCallbacks(execute=True):
            assert self.fix(record) == reconciliation_fix.OUTCOME_COMMITTED_THEN_REFUNDED

        record.refresh_from_db()
        assert (record.state, record.is_live) == (SplitEnrollmentStates.REVERSED, None)
        for leg in legs:
            assert Reversal.objects.get(transaction_id=leg.uuid).state == COMMITTED
        assert set(Transaction.objects.filter(uuid__in=[leg.uuid for leg in legs]).values_list(
            'state', flat=True)) == {COMMITTED}


@override_settings(ENABLE_SPLIT_RECONCILIATION_FIX=True)
@mock.patch(f'{COMMAND_MODULE}.localized_utcnow', return_value=NOW)
class ReconcileSplitEnrollmentsFixCommandTests(FixTestMixin, TestCase):
    """
    reconcile_split_enrollments --fix: settles stale pending splits, leaves the rest alone, and can be re-run.
    """
    def run_fix(self):
        with self.assertLogs(COMMAND_MODULE, level='INFO') as logs:
            call_command('reconcile_split_enrollments', '--fix')
        return '\n'.join(logs.output)

    def test_settles_stale_pending_records_and_a_rerun_is_a_no_op(self, _):
        never_enrolled, _ = self.make_pending([CREATED, None])
        self.content_key = 'course-v1:edX+ResendX+2026'
        resend, legs = self.make_pending([PENDING, PENDING])
        self.mock_get_fulfillment.return_value = self.fulfillment(legs[0])

        output = self.run_fix()

        assert f'[FIX] record={resend.uuid} state=pending' in output
        assert f"actions=['{reconciliation.ACTION_RESEND_ENROLL}']" in output
        assert (
            f'[FIX] record={resend.uuid} outcome={reconciliation_fix.OUTCOME_COMMITTED} state=committed '
            f'fulfillment_identifier={FULFILLMENT_UUID}'
        ) in output
        assert f'[FIX] record={never_enrolled.uuid} outcome={reconciliation_fix.OUTCOME_FAILED} state=failed' in output
        assert "outcomes={'committed': 1, 'failed': 1}, errors=0" in output

        with CaptureQueriesContext(connection) as queries:
            output = self.run_fix()

        assert '0 record(s) selected' in output
        assert not [q for q in queries.captured_queries if q['sql'].split()[0].upper() in ('INSERT', 'UPDATE')]
        self.mock_enroll.assert_called_once()

    def test_duplicates_and_reversing_records_are_only_reported(self, _):
        duplicate, _ = self.make_pending([PENDING, PENDING])
        self.make_single_redemption()
        reversing = self.make_record(state=SplitEnrollmentStates.REVERSING, created_ago=timedelta(days=1),
                                     lms_user_id=7)

        output = self.run_fix()

        assert f'[P1] SPLIT_RECONCILIATION_DUPLICATE_LIVE_REDEMPTION record={duplicate.uuid}' in output
        assert (
            f"outcomes={{'{reconciliation_fix.OUTCOME_NO_ACTION_DUPLICATE}': 1, "
            f"'{reconciliation_fix.OUTCOME_NO_ACTION_REVERSING}': 1}}"
        ) in output
        self.assert_states(duplicate, SplitEnrollmentStates.PENDING, [PENDING, PENDING])
        reversing.refresh_from_db()
        assert reversing.state == SplitEnrollmentStates.REVERSING
        self.mock_enroll.assert_not_called()

    def test_an_error_is_counted_leaves_the_record_pending_and_the_run_goes_on(self, _):
        unknown, _ = self.make_pending([PENDING, PENDING])
        self.mock_enroll.side_effect = http_error(503)
        self.content_key = 'course-v1:edX+OtherX+2026'
        never_enrolled, _ = self.make_pending([None, None])

        with self.assertLogs(COMMAND_MODULE, level='INFO') as logs, \
                pytest.raises(CommandError, match='1 split enrollment record'):
            call_command('reconcile_split_enrollments', '--fix')

        output = '\n'.join(logs.output)
        assert f'[FIX] Failed to reconcile split enrollment record {unknown.uuid}' in output
        assert "outcomes={'failed': 1}, errors=1" in output
        self.assert_states(unknown, SplitEnrollmentStates.PENDING, [PENDING, PENDING])
        never_enrolled.refresh_from_db()
        assert never_enrolled.state == SplitEnrollmentStates.FAILED
