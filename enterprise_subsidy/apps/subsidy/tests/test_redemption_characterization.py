"""
Characterization tests for single-budget redemption: ``Subsidy.redeem()`` and ``Subsidy._create_redemption()``.

These tests pin how single-budget redemption behaves on ``main`` today (ENT-12411). They describe current
behavior, not desired behavior. The KD-17 refactor (ENT-12431) and the split redemption work (ENT-12423) must keep
them green and unchanged; if one fails, the change under review altered single-budget redemption.

To keep them usable as that regression gate:

* Mock only external boundaries: the enterprise catalog (``ContentMetadataApi``), the LMS enterprise API
  (``Subsidy.enterprise_client``), the LMS user API, GetSmarter (``GEAGFulfillmentHandler._fulfill_in_geag`` and
  ``cancel_fulfillment``) and the event bus (``enterprise_subsidy.apps.core.event_bus``). Never patch the
  ``Subsidy`` redemption methods themselves, so a refactor of them cannot silently bypass these tests.
* Every test asserts the transaction state, the ledger balance and the number of enroll calls.

Run only this suite with ``pytest -m characterization``. See ``docs/references/redemption_characterization_tests.md``.
"""
from unittest import mock
from uuid import uuid4

import ddt
import pytest
from django.db import DatabaseError
from django.test import TestCase
from openedx_ledger.models import Transaction, TransactionStateChoices
from openedx_ledger.test_utils.factories import ReversalFactory, TransactionFactory
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError
from rest_framework import status

from enterprise_subsidy.apps.content_metadata.constants import ProductSources
from enterprise_subsidy.apps.fulfillment.exceptions import InvalidFulfillmentMetadataException
from enterprise_subsidy.apps.subsidy.models import PriceValidationError
from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from test_utils.utils import MockResponse

pytestmark = pytest.mark.characterization

STARTING_BALANCE = 100000
PRICE = 10000
LMS_USER_ID = 42
LMS_USER_EMAIL = 'learner@example.com'
CONTENT_KEY = 'course-v1:edX+Demo+2026'
PARENT_CONTENT_KEY = 'edX+Demo'
CONTENT_TITLE = 'edX: Demo Course'
FULFILLMENT_UUID = str(uuid4())
GEAG_ORDER_UUID = str(uuid4())
GEAG_METADATA = {
    'geag_first_name': 'Ada',
    'geag_last_name': 'Lovelace',
    'geag_email': LMS_USER_EMAIL,
    'geag_date_of_birth': '1990-01-01',
    'geag_terms_accepted_at': '2026-01-01T00:00:00Z',
    'geag_data_share_consent': True,
}

# Entries in ``self.calls``: (boundary that was called, transaction state in the database at that moment).
CREATED_EVENT = ('created_event', TransactionStateChoices.CREATED)
GEAG_FULFILL = ('geag_fulfill', TransactionStateChoices.PENDING)
ENROLL = ('enroll', TransactionStateChoices.PENDING)
COMMITTED_EVENT = ('committed_event', TransactionStateChoices.COMMITTED)
FAILED_EVENT = ('failed_event', TransactionStateChoices.FAILED)


@ddt.ddt
class SingleBudgetRedemptionCharacterizationTests(TestCase):
    """
    Pins the five single-budget redemption paths listed in ENT-12411.
    """

    def setUp(self):
        super().setUp()
        self.subsidy = SubsidyFactory.create(starting_balance=STARTING_BALANCE)
        self.policy_uuid = str(uuid4())
        self.subsidy.lms_user_client = mock.MagicMock()
        self.subsidy.lms_user_client.return_value.best_effort_user_data.return_value = {'email': LMS_USER_EMAIL}

        # Ordered log of boundary calls, so tests can pin create -> pending -> (GEAG) -> enroll -> commit.
        self.calls = []

        self.mock_enterprise_client = self._patch('enterprise_subsidy.apps.subsidy.models.Subsidy.enterprise_client')
        self.mock_enterprise_client.enroll.side_effect = self._enroll_succeeds
        self.mock_enterprise_client.get_enterprise_customer_data.return_value = {
            'auth_org_id': 'test-org-id',
            'enable_data_sharing_consent': True,
        }

        content_metadata_api = 'enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi'
        self.mock_get_course_price = self._patch(f'{content_metadata_api}.get_course_price', return_value=PRICE)
        self.mock_get_product_source = self._patch(
            f'{content_metadata_api}.get_product_source', return_value=ProductSources.EDX.value,
        )
        self.mock_get_content_summary = self._patch(
            f'{content_metadata_api}.get_content_summary',
            return_value=self._content_summary(ProductSources.EDX.value, geag_variant_id=None),
        )

        geag_handler = 'enterprise_subsidy.apps.fulfillment.api.GEAGFulfillmentHandler'
        self.mock_fulfill_in_geag = self._patch(f'{geag_handler}._fulfill_in_geag', side_effect=self._geag_fulfills)
        self.mock_cancel_geag_fulfillment = self._patch(f'{geag_handler}.cancel_fulfillment')

        event_bus = 'enterprise_subsidy.apps.core.event_bus'
        self.mock_committed_event = self._patch(
            f'{event_bus}.send_transaction_committed_event', side_effect=self._record('committed_event'),
        )
        self._patch(f'{event_bus}.send_transaction_created_event', side_effect=self._record('created_event'))
        self._patch(f'{event_bus}.send_transaction_failed_event', side_effect=self._record('failed_event'))

    def _patch(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def _content_summary(source, geag_variant_id):
        return {
            'content_uuid': str(uuid4()),
            'content_key': PARENT_CONTENT_KEY,
            'content_title': CONTENT_TITLE,
            'source': source,
            'mode': 'verified',
            'content_price': PRICE,
            'geag_variant_id': geag_variant_id,
            'course_run_start_date': None,
        }

    def _use_exec_ed_content(self, geag_variant_id=None):
        """
        Make the content Executive Education (product source 2u), which routes redemption through GEAG.
        """
        self.mock_get_product_source.return_value = ProductSources.TWOU.value
        self.mock_get_content_summary.return_value = self._content_summary(
            ProductSources.TWOU.value,
            geag_variant_id=geag_variant_id or str(uuid4()),
        )

    def _record(self, name):
        """
        Return a side effect that logs ``name`` with the transaction's state as stored in the database.
        """
        def side_effect(ledger_transaction):
            self.calls.append((name, Transaction.objects.get(uuid=ledger_transaction.uuid).state))
        return side_effect

    def _enroll_succeeds(self, lms_user_id, content_key, ledger_transaction):  # pylint: disable=unused-argument
        self._record('enroll')(ledger_transaction)
        return FULFILLMENT_UUID

    def _enroll_raises(self, error):
        def side_effect(lms_user_id, content_key, ledger_transaction):  # pylint: disable=unused-argument
            self._record('enroll')(ledger_transaction)
            raise error
        return side_effect

    def _geag_fulfills(self, allocation_payload):
        self._record('geag_fulfill')(Transaction.objects.get(uuid=allocation_payload['payment_reference']))
        response = mock.MagicMock()
        response.json.return_value = {'orderUuid': GEAG_ORDER_UUID}
        return response

    def _redeem(self, **kwargs):
        return self.subsidy.redeem(LMS_USER_ID, CONTENT_KEY, self.policy_uuid, **kwargs)

    def _learner_transactions(self):
        return Transaction.objects.filter(
            ledger=self.subsidy.ledger,
            lms_user_id=LMS_USER_ID,
            content_key=CONTENT_KEY,
        ).order_by('created')

    def assert_outcome(self, expected_states, expected_balance, expected_enroll_calls):
        """
        Assert the three things every characterization test pins: state, balance and enroll calls.

        ``expected_states`` lists the learner's transactions for the content, oldest first.
        """
        self.assertEqual(list(self._learner_transactions().values_list('state', flat=True)), expected_states)
        self.assertEqual(self.subsidy.ledger.balance(), expected_balance)
        self.assertEqual(self.mock_enterprise_client.enroll.call_count, expected_enroll_calls)

    # Path 1: create -> pending -> (GEAG) -> enroll -> commit.

    @ddt.data(
        # An OCM course: no GEAG fulfillment.
        {'is_exec_ed': False},
        # An Exec Ed course: fulfilled in GEAG before enrolling.
        {'is_exec_ed': True},
    )
    @ddt.unpack
    def test_happy_path_creates_pending_enrolls_once_then_commits(self, is_exec_ed):
        """
        The transaction is created with the caller's idempotency key, saved as pending, (fulfilled in GEAG for Exec
        Ed,) enrolled once and committed with the enrollment's fulfillment uuid. The subsidy is charged the price.
        """
        metadata = None
        if is_exec_ed:
            self._use_exec_ed_content()
            metadata = GEAG_METADATA

        transaction, created = self._redeem(metadata=metadata, idempotency_key='caller-idempotency-key')

        self.assertTrue(created)
        self.assert_outcome(
            expected_states=[TransactionStateChoices.COMMITTED],
            expected_balance=STARTING_BALANCE - PRICE,
            expected_enroll_calls=1,
        )
        self.mock_enterprise_client.enroll.assert_called_once_with(LMS_USER_ID, CONTENT_KEY, transaction)
        expected_calls = [CREATED_EVENT, ENROLL, COMMITTED_EVENT]
        if is_exec_ed:
            expected_calls = [CREATED_EVENT, GEAG_FULFILL, ENROLL, COMMITTED_EVENT]
        self.assertEqual(self.calls, expected_calls)

        transaction.refresh_from_db()
        # enterprise-access sends a new key after a failed or reversed redemption, so the caller's key must be used:
        # a generated one would make a redeem after a reversal re-commit the reversed row.
        self.assertEqual(transaction.idempotency_key, 'caller-idempotency-key')
        self.assertEqual(transaction.quantity, -PRICE)
        self.assertEqual(transaction.fulfillment_identifier, FULFILLMENT_UUID)
        self.assertEqual(transaction.lms_user_email, LMS_USER_EMAIL)
        self.assertEqual(transaction.parent_content_key, PARENT_CONTENT_KEY)
        self.assertEqual(transaction.content_title, CONTENT_TITLE)
        self.assertEqual(str(transaction.subsidy_access_policy_uuid), self.policy_uuid)
        self.assertEqual(transaction.metadata, metadata or {})
        self.assertEqual(
            list(transaction.external_reference.values_list('external_reference_id', flat=True)),
            [GEAG_ORDER_UUID] if is_exec_ed else [],
        )

    # Path 2: enroll error -> transaction failed.

    @ddt.data(
        # The LMS rejects the enrollment (4xx).
        {'is_exec_ed': False, 'error': HTTPError(response=MockResponse(None, status.HTTP_422_UNPROCESSABLE_ENTITY))},
        # The LMS fails (5xx).
        {'is_exec_ed': False, 'error': HTTPError(response=MockResponse(None, status.HTTP_500_INTERNAL_SERVER_ERROR))},
        # The LMS can't be reached, as on a timeout.
        {'is_exec_ed': False, 'error': RequestsConnectionError('LMS unreachable')},
        # Exec Ed: the GEAG fulfillment made before enrolling is cancelled.
        {'is_exec_ed': True, 'error': HTTPError(response=MockResponse(None, status.HTTP_500_INTERNAL_SERVER_ERROR))},
    )
    @ddt.unpack
    def test_enroll_error_fails_transaction_and_reraises(self, is_exec_ed, error):
        """
        Any enroll error, including a timeout-like connection error or a 5xx, fails the transaction, refunds nothing
        (it was never counted against the balance once failed), cancels a GEAG fulfillment, and re-raises.
        """
        metadata = None
        if is_exec_ed:
            self._use_exec_ed_content()
            metadata = GEAG_METADATA
        self.mock_enterprise_client.enroll.side_effect = self._enroll_raises(error)

        with self.assertRaises(type(error)):
            self._redeem(metadata=metadata)

        self.assert_outcome(
            expected_states=[TransactionStateChoices.FAILED],
            expected_balance=STARTING_BALANCE,
            expected_enroll_calls=1,
        )
        expected_calls = [CREATED_EVENT, ENROLL, FAILED_EVENT]
        if is_exec_ed:
            expected_calls = [CREATED_EVENT, GEAG_FULFILL, ENROLL, FAILED_EVENT]
        self.assertEqual(self.calls, expected_calls)
        self.assertEqual(self.mock_cancel_geag_fulfillment.call_count, 1 if is_exec_ed else 0)

    def test_geag_error_fails_transaction_without_enrolling(self):
        """
        For Exec Ed, a GEAG fulfillment error fails the transaction before the LMS is ever called.
        """
        self._use_exec_ed_content()
        incomplete_metadata = {'geag_first_name': 'Ada'}

        with self.assertRaises(InvalidFulfillmentMetadataException):
            self._redeem(metadata=incomplete_metadata)

        self.assert_outcome(
            expected_states=[TransactionStateChoices.FAILED],
            expected_balance=STARTING_BALANCE,
            expected_enroll_calls=0,
        )
        self.assertEqual(self.calls, [CREATED_EVENT, FAILED_EVENT])

    def test_retry_after_enroll_error_reuses_the_failed_transaction(self):
        """
        Without a caller idempotency key, the generated key depends only on the ledger, price, learner, content and
        policy. A retry after an enroll error therefore picks up the same (failed) transaction row and moves it back
        through pending to committed, rather than creating a new row.
        """
        self.mock_enterprise_client.enroll.side_effect = self._enroll_raises(
            HTTPError(response=MockResponse(None, status.HTTP_500_INTERNAL_SERVER_ERROR)),
        )
        with self.assertRaises(HTTPError):
            self._redeem()
        failed_transaction = self._learner_transactions().get()

        self.mock_enterprise_client.enroll.side_effect = self._enroll_succeeds
        transaction, created = self._redeem()

        self.assertTrue(created)
        self.assertEqual(transaction.uuid, failed_transaction.uuid)
        self.assert_outcome(
            expected_states=[TransactionStateChoices.COMMITTED],
            expected_balance=STARTING_BALANCE - PRICE,
            expected_enroll_calls=2,
        )
        self.assertEqual(
            self.calls,
            [
                CREATED_EVENT, ENROLL, FAILED_EVENT,
                ('created_event', TransactionStateChoices.FAILED), ENROLL, COMMITTED_EVENT,
            ],
        )

    # Path 3: commit error after a successful enroll.

    @ddt.data(
        # Saving the committed state fails.
        {'failure_point': 'commit_write'},
        # The committed state is saved, then publishing the committed event fails.
        {'failure_point': 'committed_event'},
    )
    @ddt.unpack
    def test_commit_error_after_enroll_fails_transaction_and_learner_stays_enrolled(self, failure_point):
        """
        If anything raises after the LMS enrolled the learner, the transaction is still failed. Nothing unenrolls the
        learner, so they keep the enrollment and the subsidy is not charged.

        * ``commit_write``: saving the committed state fails.
        * ``committed_event``: the committed state is saved, then publishing the committed event fails. Consumers see
          a committed event followed by a failed event for the same transaction.
        """
        if failure_point == 'commit_write':
            original_save = Transaction.save

            def save_fails_on_commit(transaction, *args, **kwargs):
                if transaction.state == TransactionStateChoices.COMMITTED:
                    raise DatabaseError('simulated failure writing the committed state')
                return original_save(transaction, *args, **kwargs)

            self._patch(
                'openedx_ledger.models.Transaction.save', autospec=True, side_effect=save_fails_on_commit,
            )
            expected_error = DatabaseError
            expected_calls = [CREATED_EVENT, ENROLL, FAILED_EVENT]
        else:
            record_committed_event = self.mock_committed_event.side_effect

            def committed_event_fails(ledger_transaction):
                record_committed_event(ledger_transaction)
                raise RuntimeError('simulated event bus failure')

            self.mock_committed_event.side_effect = committed_event_fails
            expected_error = RuntimeError
            expected_calls = [CREATED_EVENT, ENROLL, COMMITTED_EVENT, FAILED_EVENT]

        with self.assertRaises(expected_error):
            self._redeem()

        self.assert_outcome(
            expected_states=[TransactionStateChoices.FAILED],
            expected_balance=STARTING_BALANCE,
            expected_enroll_calls=1,
        )
        self.assertEqual(self.calls, expected_calls)
        # The learner stays enrolled: enroll is the only LMS call, with no unenrollment or fulfillment cancel.
        transaction = self._learner_transactions().get()
        self.assertEqual(
            self.mock_enterprise_client.mock_calls,
            [mock.call.enroll(LMS_USER_ID, CONTENT_KEY, transaction)],
        )
        # The fulfillment uuid set while committing is kept on the failed row.
        self.assertEqual(transaction.fulfillment_identifier, FULFILLMENT_UUID)

    # Path 4: duplicate committed redemption short-circuit.

    @ddt.data(
        # The same request again.
        {'idempotency_key': None, 'use_other_policy': False},
        # The same learner and content, with a different idempotency key.
        {'idempotency_key': 'a-different-idempotency-key', 'use_other_policy': False},
        # The same learner and content, through a different subsidy access policy.
        {'idempotency_key': None, 'use_other_policy': True},
    )
    @ddt.unpack
    def test_duplicate_committed_redemption_short_circuits(self, idempotency_key, use_other_policy):
        """
        A committed, unreversed transaction for the same learner and content in this subsidy is returned as-is with
        created=False. Price, enrollment and the ledger are not touched, whatever the idempotency key or policy.
        """
        first_transaction, _ = self._redeem()
        self.calls.clear()
        if use_other_policy:
            self.policy_uuid = str(uuid4())

        transaction, created = self._redeem(idempotency_key=idempotency_key)

        self.assertFalse(created)
        self.assertEqual(transaction.uuid, first_transaction.uuid)
        self.assert_outcome(
            expected_states=[TransactionStateChoices.COMMITTED],
            expected_balance=STARTING_BALANCE - PRICE,
            expected_enroll_calls=1,
        )
        self.assertEqual(self.calls, [])
        self.assertEqual(self.mock_get_course_price.call_count, 1)

    @ddt.data(
        # The prior redemption failed.
        {'prior_outcome': 'failed'},
        # The prior redemption was committed, then reversed (refunded).
        {'prior_outcome': 'reversed'},
    )
    @ddt.unpack
    def test_prior_failed_or_reversed_redemption_does_not_short_circuit(self, prior_outcome):
        """
        Only a committed, unreversed transaction short-circuits. After a failed or reversed redemption (with its own
        idempotency key), a new redemption creates a new transaction.
        """
        prior_transaction = TransactionFactory.create(
            ledger=self.subsidy.ledger,
            lms_user_id=LMS_USER_ID,
            content_key=CONTENT_KEY,
            quantity=-PRICE,
            subsidy_access_policy_uuid=self.policy_uuid,
            state=(
                TransactionStateChoices.FAILED if prior_outcome == 'failed' else TransactionStateChoices.COMMITTED
            ),
        )
        if prior_outcome == 'reversed':
            ReversalFactory.create(transaction=prior_transaction, quantity=PRICE)
        self.assertEqual(self.subsidy.ledger.balance(), STARTING_BALANCE)

        transaction, created = self._redeem()

        self.assertTrue(created)
        self.assertNotEqual(transaction.uuid, prior_transaction.uuid)
        self.assert_outcome(
            expected_states=[prior_transaction.state, TransactionStateChoices.COMMITTED],
            expected_balance=STARTING_BALANCE - PRICE,
            expected_enroll_calls=1,
        )

    # Path 5: is_redeemable() price check.

    @ddt.data(
        # A balance equal to the price is enough.
        {'price': STARTING_BALANCE, 'requested_price_cents': None, 'expected_quantity': -STARTING_BALANCE},
        # A requested price within the allowed bounds replaces the catalog price.
        {'price': PRICE, 'requested_price_cents': 9000, 'expected_quantity': -9000},
        # A requested price of 0 is ignored: the catalog price is charged.
        {'price': PRICE, 'requested_price_cents': 0, 'expected_quantity': -PRICE},
        # Content the catalog has no price for is priced at 0 (DEFAULT_CONTENT_PRICE) and redeemed free.
        {'price': 0, 'requested_price_cents': None, 'expected_quantity': 0},
    )
    @ddt.unpack
    def test_price_check_passes(self, price, requested_price_cents, expected_quantity):
        """
        Redemption goes ahead when the balance covers the price (equal is enough), even a price of 0. A requested
        price within the allowed bounds replaces the catalog price; a requested price of 0 is ignored.
        """
        self.mock_get_course_price.return_value = price

        transaction, created = self._redeem(requested_price_cents=requested_price_cents)

        self.assertTrue(created)
        self.assertEqual(transaction.quantity, expected_quantity)
        self.assert_outcome(
            expected_states=[TransactionStateChoices.COMMITTED],
            expected_balance=STARTING_BALANCE + expected_quantity,
            expected_enroll_calls=1,
        )

    @ddt.data(
        # The balance is 1 cent short of the price.
        {'price': STARTING_BALANCE + 1, 'requested_price_cents': None, 'expected_error': None},
        # The price is None. The catalog API never returns None (it prices missing prices at 0); this pins the guard.
        {'price': None, 'requested_price_cents': None, 'expected_error': None},
        # A requested price below the allowed bounds (80% of the catalog price).
        {'price': PRICE, 'requested_price_cents': 5000, 'expected_error': PriceValidationError},
        # A requested price above the allowed bounds (120% of the catalog price).
        {'price': PRICE, 'requested_price_cents': 12001, 'expected_error': PriceValidationError},
    )
    @ddt.unpack
    def test_price_check_fails_without_writing(self, price, requested_price_cents, expected_error):
        """
        When the balance can't cover the price, or the price is None, redeem() returns (None, False). A requested
        price outside the allowed bounds raises PriceValidationError. Either way nothing is written or enrolled.
        """
        self.mock_get_course_price.return_value = price

        if expected_error:
            with self.assertRaises(expected_error):
                self._redeem(requested_price_cents=requested_price_cents)
        else:
            self.assertEqual(self._redeem(requested_price_cents=requested_price_cents), (None, False))

        self.assert_outcome(expected_states=[], expected_balance=STARTING_BALANCE, expected_enroll_calls=0)
        self.assertEqual(self.calls, [])
