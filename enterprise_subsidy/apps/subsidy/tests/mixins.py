"""
Test mixins for the subsidy app.
"""
from unittest import mock
from uuid import uuid4

from openedx_ledger.models import Transaction

from enterprise_subsidy.apps.content_metadata.constants import ProductSources
from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory

STARTING_BALANCE = 100000
PRICE = 10000
LMS_USER_ID = 42
LMS_USER_EMAIL = 'learner@example.com'
CONTENT_KEY = 'course-v1:edX+Demo+2026'
PARENT_CONTENT_KEY = 'edX+Demo'
CONTENT_TITLE = 'edX: Demo Course'
FULFILLMENT_UUID = str(uuid4())
GEAG_ORDER_UUID = str(uuid4())


class RedemptionTestMixin:
    """
    Creates a subsidy to redeem from, with only a redemption's external boundaries mocked.

    Those are the enterprise catalog, the LMS enterprise and user APIs, GetSmarter and the event bus. ``Subsidy``'s own
    redemption methods run for real.

    ``self.calls`` logs the boundary calls in order, each with the transaction's state in the database at that moment.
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
