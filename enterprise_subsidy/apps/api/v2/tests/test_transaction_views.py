"""
Tests for the v2 transaction views.
"""
import csv
import io
import urllib
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import ddt
from django.db import connection
from django.test.utils import CaptureQueriesContext
from drf_spectacular.generators import SchemaGenerator
from edx_rbac.utils import ALL_ACCESS_CONTEXT
from openedx_ledger.models import LedgerLockAttemptFailed, Transaction, TransactionStateChoices, UnitChoices
from openedx_ledger.test_utils.factories import AdjustmentFactory, DepositFactory, ReversalFactory, TransactionFactory
from requests.exceptions import HTTPError
from rest_framework import status
from rest_framework.reverse import reverse

from enterprise_subsidy.apps.api.exceptions import ErrorCodes
from enterprise_subsidy.apps.api.v1.serializers import TransactionCreationError, TransactionSerializer
from enterprise_subsidy.apps.api.v1.tests.mixins import STATIC_ENTERPRISE_UUID, STATIC_LMS_USER_ID, APITestMixin
from enterprise_subsidy.apps.core.utils import localized_utcnow
from enterprise_subsidy.apps.fulfillment.api import FulfillmentException
from enterprise_subsidy.apps.subsidy.constants import (
    ENTERPRISE_SUBSIDY_LEARNER_ROLE,
    SYSTEM_ENTERPRISE_ADMIN_ROLE,
    SYSTEM_ENTERPRISE_LEARNER_ROLE
)
from enterprise_subsidy.apps.subsidy.models import ContentNotFoundForCustomerException
from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentRecord, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.reconciliation import split_leg_idempotency_key
from enterprise_subsidy.apps.transaction.tests.factories import SplitEnrollmentLegFactory, SplitEnrollmentRecordFactory

SERIALIZED_DATE_PATTERN = '%Y-%m-%dT%H:%M:%S.%fZ'


class APITestBase(APITestMixin):
    """
    Provides shared test resource setup between curation-related API test classes.

    Contains boilerplate to create a couple of subsidies with related ledgers and starting transactions.
    """

    lms_user_email = 'edx@example.com'
    enterprise_1_uuid = STATIC_ENTERPRISE_UUID
    enterprise_2_uuid = str(uuid.uuid4())
    enterprise_3_uuid = str(uuid.uuid4())

    subsidy_1_uuid = str(uuid.uuid4())
    subsidy_2_uuid = str(uuid.uuid4())
    subsidy_3_uuid = str(uuid.uuid4())
    subsidy_4_uuid = str(uuid.uuid4())

    subsidy_1_transaction_1_uuid = str(uuid.uuid4())
    subsidy_1_transaction_2_uuid = str(uuid.uuid4())
    subsidy_1_transaction_3_uuid = str(uuid.uuid4())
    subsidy_2_transaction_1_uuid = str(uuid.uuid4())
    subsidy_2_transaction_2_uuid = str(uuid.uuid4())
    subsidy_3_transaction_1_uuid = str(uuid.uuid4())
    subsidy_3_transaction_2_uuid = str(uuid.uuid4())
    subsidy_4_transaction_1_uuid = str(uuid.uuid4())
    subsidy_4_transaction_2_uuid = str(uuid.uuid4())
    # Add an extra UUID for any failed transaction that
    # a subclass may need to use
    failed_transaction_uuid = str(uuid.uuid4())

    subsidy_access_policy_1_uuid = str(uuid.uuid4())
    subsidy_access_policy_2_uuid = str(uuid.uuid4())
    subsidy_access_policy_3_uuid = str(uuid.uuid4())

    content_key_1 = "course-v1:edX+test+course.1"
    content_key_2 = "course-v1:edX+test+course.2"
    content_title_1 = "edX: Test Course 1"
    content_title_2 = "edx: Test Course 2"
    transaction_quantity_1 = -1
    transaction_quantity_2 = -2
    failed_content_title = "Studebaker"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_subsidies()
        cls._setup_transactions()

    @classmethod
    def _setup_subsidies(cls):
        # Create a subsidy that the test learner, test admin, and test operater should all be able to access.
        cls.subsidy_1 = SubsidyFactory.create(
            uuid=uuid.UUID(cls.subsidy_1_uuid),
            enterprise_customer_uuid=uuid.UUID(cls.enterprise_1_uuid),
            starting_balance=15000,
        )
        cls.subsidy_1_transaction_initial = cls.subsidy_1.ledger.transactions.first()

        # Create an extra subsidy with the same enterprise_customer_uuid
        cls.subsidy_2 = SubsidyFactory.create(
            uuid=cls.subsidy_2_uuid,
            enterprise_customer_uuid=cls.enterprise_1_uuid,
            starting_balance=15000
        )
        cls.subsidy_2_transaction_initial = cls.subsidy_2.ledger.transactions.first()

        # Create third subsidy with a different enterprise_customer_uuid.
        # Neither test learner nor the test admin should be able to access this one.
        # Only the operator should have privileges.
        cls.subsidy_3 = SubsidyFactory(
            uuid=cls.subsidy_3_uuid,
            enterprise_customer_uuid=cls.enterprise_2_uuid,
            starting_balance=15000
        )
        cls.subsidy_3_transaction_initial = cls.subsidy_3.ledger.transactions.first()

        cls.subsidy_4 = SubsidyFactory(
            uuid=cls.subsidy_4_uuid,
            enterprise_customer_uuid=cls.enterprise_3_uuid,
            starting_balance=15000
        )
        cls.subsidy_4_transaction_initial = cls.subsidy_4.ledger.transactions.first()

    @classmethod
    def _setup_transactions(cls):
        cls.subsidy_1_transaction_1 = TransactionFactory(
            uuid=cls.subsidy_1_transaction_1_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_1.ledger,
            lms_user_id=STATIC_LMS_USER_ID,  # This is the only transaction belonging to the requester.
            subsidy_access_policy_uuid=cls.subsidy_access_policy_1_uuid,
            content_key=cls.content_key_1,
        )
        cls.subsidy_1_transaction_2 = TransactionFactory(
            uuid=cls.subsidy_1_transaction_2_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_1.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
            lms_user_email=cls.lms_user_email,
            subsidy_access_policy_uuid=cls.subsidy_access_policy_2_uuid,
            content_key=cls.content_key_2,
            content_title=cls.content_title_2,
        )
        # Also create a reversed transaction, and also include metadata on both the transaction and reversal.
        cls.subsidy_1_transaction_3 = TransactionFactory(
            uuid=cls.subsidy_1_transaction_3_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_1.ledger,
            lms_user_id=STATIC_LMS_USER_ID,
            lms_user_email=cls.lms_user_email,
            subsidy_access_policy_uuid=cls.subsidy_access_policy_2_uuid,
            content_key=cls.content_key_2,
            content_title=cls.content_title_2,
            metadata={"bin": "baz"},
        )
        cls.subsidy_1_transaction_3_reversal = ReversalFactory(
            transaction=cls.subsidy_1_transaction_3,
            state=TransactionStateChoices.COMMITTED,
            quantity=1000,
            metadata={"foo": "bar"},
        )

        # In the extra subsidy with the same enterprise_customer_uuid,
        # the static learner does not have any transactions in this one.
        cls.subsidy_2_transaction_1 = TransactionFactory(
            uuid=cls.subsidy_2_transaction_1_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_2.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
        )
        cls.subsidy_2_transaction_1 = TransactionFactory(
            uuid=cls.subsidy_2_transaction_2_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_2.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
        )

        cls.subsidy_3_transaction_1 = TransactionFactory(
            uuid=cls.subsidy_3_transaction_1_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_3.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
        )
        cls.subsidy_3_transaction_2 = TransactionFactory(
            uuid=cls.subsidy_3_transaction_2_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=cls.subsidy_3.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
        )

        cls.subsidy_4_transaction_1 = TransactionFactory(
            uuid=cls.subsidy_4_transaction_1_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=cls.transaction_quantity_1,
            ledger=cls.subsidy_4.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
        )
        cls.subsidy_4_transaction_2 = TransactionFactory(
            uuid=cls.subsidy_4_transaction_2_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=cls.transaction_quantity_2,
            ledger=cls.subsidy_4.ledger,
            lms_user_id=STATIC_LMS_USER_ID+1000,
        )

    def _prepend_initial_transaction_uuid(self, subsidy_uuid, user_transaction_uuids):
        """
        Helper to put the appropriate initial transaction uuid for a subsidy at the start
        of a list.
        """
        if subsidy_uuid == self.subsidy_1_uuid:
            user_transaction_uuids.insert(0, str(self.subsidy_1_transaction_initial.uuid))
        if subsidy_uuid == self.subsidy_2_uuid:
            user_transaction_uuids.insert(0, str(self.subsidy_2_transaction_initial.uuid))
        if subsidy_uuid == self.subsidy_3_uuid:
            user_transaction_uuids.insert(0, str(self.subsidy_3_transaction_initial.uuid))


@ddt.ddt
class TransactionUserListViewTests(APITestBase):
    """
    Test list operations on transactions via the transaction-user-list view.
    """

    @ddt.data(
        # Test that a learner can only list their own transaction.
        {
            "subsidy_uuid": APITestBase.subsidy_1_uuid,
            "expected_response_status": status.HTTP_200_OK,
            "expected_response_uuids": [
                APITestBase.subsidy_1_transaction_1_uuid,
                APITestBase.subsidy_1_transaction_3_uuid,
            ],
        },
        # Test that a learner can't list other learners' transactions in a different subsidy, but part of the same
        # enterprise customer.
        {
            "subsidy_uuid": APITestBase.subsidy_2_uuid,
            "expected_response_status": status.HTTP_200_OK,
            "expected_response_uuids": [],
        },
    )
    @ddt.unpack
    def test_list_transactions_happy_path(
        self, subsidy_uuid, expected_response_status, expected_response_uuids
    ):
        """
        Test listing of Transaction records for a user with the learner role.
        """
        self.set_up_learner()
        url = reverse("api:v2:transaction-user-list", args=[subsidy_uuid])

        response = self.client.get(url)

        assert response.status_code == expected_response_status
        list_response_data = response.json()["results"]
        response_uuids = [tx["uuid"] for tx in list_response_data]
        self.assertEqual(response_uuids, expected_response_uuids)

    def test_list_no_permission_for_customer_responds_with_403(self):
        """
        Tests that an authenticated learner without role-based access
        to a given customer gets a 403 when requesting access to transactions therein.
        """
        self.set_up_learner()
        url = reverse("api:v2:transaction-user-list", args=[self.subsidy_3.uuid])

        response = self.client.get(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_list_no_lms_user_id_responds_with_404(self):
        """
        Tests that an authenticated learner without an inferrable lms_user_id
        gets a 404 response when requesting access to transactions of any customer.
        """
        self.set_up_learner(include_jwt_user_id=False)

        url = reverse("api:v2:transaction-user-list", args=[self.subsidy_1_uuid])

        response = self.client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND


@ddt.ddt
class TransactionAdminListViewTests(APITestBase):
    """
    Test list operations on transactions via the transaction-admin-list-create view.
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        # setup a failed transaction to test our state filtering
        cls.subsidy_1_transaction_1 = TransactionFactory(
            uuid=cls.failed_transaction_uuid,
            state=TransactionStateChoices.FAILED,
            quantity=0,
            ledger=cls.subsidy_1.ledger,
            lms_user_id=STATIC_LMS_USER_ID,  # This is the only transaction belonging to the requester.
            lms_user_email=cls.lms_user_email,
            subsidy_access_policy_uuid=cls.subsidy_access_policy_1_uuid,
            content_key=cls.content_key_1,
            content_title=cls.failed_content_title,
        )

    def test_list_transactions_metadata_format(self):
        """
        Test that the serialized metadata in the response body is well formed.
        """
        self.set_up_operator()
        url = reverse("api:v2:transaction-admin-list-create", args=[APITestBase.subsidy_1_uuid])

        # These query params are designed to return self.subsidy_1_transaction_3
        query_params = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_2,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_2_uuid,
        }
        response = self.client.get(url, data=query_params)

        assert response.status_code == status.HTTP_200_OK
        list_response_data = response.json()["results"]
        assert isinstance(list_response_data[0]["metadata"], dict)
        assert isinstance(list_response_data[0]["reversal"]["metadata"], dict)

    @ddt.data(
        # Test that an admin can list all transactions in a subsidy within their enterprise.
        {
            "role": "admin",
            "subsidy_uuid": APITestBase.subsidy_1_uuid,
            "expected_response_status": status.HTTP_200_OK,
            "expected_response_uuids": [
                APITestBase.subsidy_1_transaction_1_uuid,
                APITestBase.subsidy_1_transaction_2_uuid,
                APITestBase.subsidy_1_transaction_3_uuid,
                APITestBase.failed_transaction_uuid,
            ],
        },
        # Test that an admin can list transactions in a different subsidy, but part of the same
        # enterprise customer.
        {
            "role": "admin",
            "subsidy_uuid": APITestBase.subsidy_2_uuid,
            "expected_response_status": status.HTTP_200_OK,
            "expected_response_uuids": [
                APITestBase.subsidy_2_transaction_1_uuid,
                APITestBase.subsidy_2_transaction_2_uuid,
            ],
        },
        # Test that an operator can list transactions in any subsidy.
        {
            "role": "operator",
            "subsidy_uuid": APITestBase.subsidy_3_uuid,
            "expected_response_status": status.HTTP_200_OK,
            "expected_response_uuids": [
                APITestBase.subsidy_3_transaction_1_uuid,
                APITestBase.subsidy_3_transaction_2_uuid,
            ],
        },

    )
    @ddt.unpack
    def test_admin_list_transactions_happy_path_no_filters(
        self, role, subsidy_uuid, expected_response_status, expected_response_uuids
    ):
        """
        Test listing of Transaction records for an admin or operator.
        """
        if role == 'admin':
            self.set_up_admin()
        if role == 'operator':
            self.set_up_operator()

        url = reverse("api:v2:transaction-admin-list-create", args=[subsidy_uuid])

        response = self.client.get(url)

        assert response.status_code == expected_response_status

        list_response_data = response.json()["results"]
        response_uuids = [tx["uuid"] for tx in list_response_data]
        # admins and operators can see the initial transactions
        # of their subsidies' ledgers.
        self._prepend_initial_transaction_uuid(subsidy_uuid, expected_response_uuids)
        self.assertEqual(sorted(response_uuids), sorted(expected_response_uuids))

    def test_admin_list_transactions_default_pagination_behavior(self):
        """
        Test listing of Transaction records for an admin or operator adheres to edx rest framework default pagination.
        """
        self.set_up_operator()
        subsidy_uuid = APITestBase.subsidy_3_uuid
        url = reverse("api:v2:transaction-admin-list-create", args=[subsidy_uuid])

        response = self.client.get(url)
        assert "num_pages" in response.data.keys()
        assert "count" in response.data.keys()
        assert "current_page" in response.data.keys()
        assert "results" in response.data.keys()

    @ddt.data('admin', 'operator')
    def test_admin_list_transactions_happy_path_with_filters(self, role):
        """
        Test filtering of Transaction records for an admin or operator.
        """
        if role == 'admin':
            self.set_up_admin()
        if role == 'operator':
            self.set_up_operator()

        query_params = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_1,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'state': [TransactionStateChoices.COMMITTED, TransactionStateChoices.FAILED],
            'include_aggregates': 'true',
        }
        query_string = urllib.parse.urlencode(query_params, doseq=True)
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1_uuid])
        url += '?' + query_string

        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        response_json = response.json()
        list_response_data = response_json["results"]
        response_aggregates = response_json['aggregates']
        response_uuids = [tx["uuid"] for tx in list_response_data]
        expected_response_uuids = [
            self.subsidy_1_transaction_1_uuid,
            self.failed_transaction_uuid,
        ]
        self.assertEqual(sorted(response_uuids), sorted(expected_response_uuids))
        self.assertEqual(response_aggregates, {
            'total_quantity': -1000,
            'unit': UnitChoices.USD_CENTS,
            'remaining_subsidy_balance': 13000,
        })

    def test_list_no_permission_for_customer_responds_with_403(self):
        """
        Tests that an authenticated admin without role-based access
        to a given customer gets a 403 when requesting access to transactions therein.
        """
        self.set_up_admin()
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_3.uuid])

        response = self.client.get(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_list_with_mixed_wildcard_admin_and_learner_access_gets_200(self):
        """
        Test list Transactions permissions as an all-access admin even though they still have an
        enterprise-scoped learner role.
        """
        self.set_up_admin()
        self.set_jwt_cookie([
            (SYSTEM_ENTERPRISE_ADMIN_ROLE, ALL_ACCESS_CONTEXT),
            (SYSTEM_ENTERPRISE_LEARNER_ROLE, self.enterprise_1_uuid),
        ])

        query_params = {
            'state': TransactionStateChoices.COMMITTED,
        }
        query_string = urllib.parse.urlencode(query_params)
        # The all-access admin role assignment should let the admin
        # user read the transactions for subsidy_1
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1_uuid])
        url += '?' + query_string

        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        list_response_data = response.json()["results"]
        response_uuids = [tx["uuid"] for tx in list_response_data]
        expected_response_uuids = [
            APITestBase.subsidy_1_transaction_1_uuid,
            APITestBase.subsidy_1_transaction_2_uuid,
            APITestBase.subsidy_1_transaction_3_uuid,
        ]
        self._prepend_initial_transaction_uuid(self.subsidy_1_uuid, expected_response_uuids)
        self.assertEqual(sorted(response_uuids), sorted(expected_response_uuids))

    def test_learner_cannot_use_admin_list(self):
        """
        Tests that an authenticated learner, even one with role-based access
        to a given customer, gets a 403 when requesting admin list access to transactions therein.
        """
        self.set_up_learner()
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])

        response = self.client.get(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data('admin', 'operator')
    def test_list_no_matching_subsidy_uuid_error_response(self, role):
        """
        Tests that an authenticated admin or operator receives a 403 response
        when requesting a subsidy uuid that does not exist.
        """
        if role == 'admin':
            self.set_up_admin()
        if role == 'operator':
            self.set_up_operator()

        url = reverse("api:v2:transaction-admin-list-create", args=[uuid.uuid4()])

        response = self.client.get(url)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(
        {
            "request_subsidy_uuid": APITestBase.subsidy_1_uuid,
            "request_search_query": "edx@example.com",
            "expected_response_status": 200,
            "expected_response_uuids": [
                APITestBase.failed_transaction_uuid,
                APITestBase.subsidy_1_transaction_2_uuid,
                APITestBase.subsidy_1_transaction_3_uuid,
            ],
        },
        {
            "request_subsidy_uuid": APITestBase.subsidy_1_uuid,
            "request_search_query": APITestBase.failed_content_title,
            "expected_response_status": 200,
            "expected_response_uuids": [
                APITestBase.failed_transaction_uuid,
            ],
        },
    )
    @ddt.unpack
    def test_list_search(
        self,
        request_subsidy_uuid,
        request_search_query,
        expected_response_status,
        expected_response_uuids,
    ):
        """
        Test list Transactions search.
        """
        self.set_up_admin()
        url = reverse("api:v2:transaction-admin-list-create", args=[request_subsidy_uuid])
        query_string = urllib.parse.urlencode({"search": request_search_query})
        if query_string:
            query_string = "?" + query_string
        response = self.client.get(url + query_string)
        assert response.status_code == expected_response_status
        if response.status_code < 300:
            list_response_data = response.json()["results"]
            response_uuids = [tx["uuid"] for tx in list_response_data]
            self.assertEqual(sorted(response_uuids), sorted(expected_response_uuids))

    @ddt.data(
        {
            "request_subsidy_uuid": APITestBase.subsidy_4_uuid,
            "request_ordering_query": "created",
            "expected_response_status": 200,
            "expected_response_uuid_order": [
                APITestBase.subsidy_4_transaction_1_uuid,
                APITestBase.subsidy_4_transaction_2_uuid,
            ],
        },
        {
            "request_subsidy_uuid": APITestBase.subsidy_4_uuid,
            "request_ordering_query": "quantity",
            "expected_response_status": 200,
            "expected_response_uuid_order": [
                APITestBase.subsidy_4_transaction_2_uuid,
                APITestBase.subsidy_4_transaction_1_uuid,
            ],
        },
    )
    @ddt.unpack
    def test_list_ordering(
        self,
        request_subsidy_uuid,
        request_ordering_query,
        expected_response_status,
        expected_response_uuid_order,
    ):
        """
        Test list Transactions search.
        """
        self.set_up_admin(enterprise_uuids=[self.enterprise_3_uuid])
        url = reverse("api:v2:transaction-admin-list-create", args=[request_subsidy_uuid])
        query_string = urllib.parse.urlencode({"ordering": request_ordering_query})
        if query_string:
            query_string = "?" + query_string
        response = self.client.get(url + query_string)
        assert response.status_code == expected_response_status
        if response.status_code < 300:
            list_response_data = response.json()["results"]
            response_uuids = [tx["uuid"] for tx in list_response_data]
            response_uuids.remove(str(self.subsidy_4_transaction_initial.uuid))
            self.assertEqual(response_uuids, expected_response_uuid_order)


@ddt.ddt
class TransactionAdminCreateViewTests(APITestBase):
    """
    Test transaction creation operations via the transaction-admin-list-create view.
    """
    @classmethod
    def setUpClass(cls):
        """
        We only need to setup subsidies for the creation tests.
        """
        APITestMixin.setUpClass()
        cls._setup_subsidies()

    def tearDown(self):
        """
        Deletes any transactions with a non-null lms_user_id (i.e. everything
        except the initializing transactions for the subsidies).
        """
        Transaction.objects.exclude(lms_user_id__isnull=True).delete()

    @ddt.data('learner', 'admin')
    def test_learners_and_admins_cannot_create_transactions(self, role):
        """
        Neither learner or admin roles should provide the ability to create transactions.
        """
        if role == 'admin':
            self.set_up_admin()
        if role == 'learner':
            self.set_up_learner()

        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])

        response = self.client.post(url, {'anything': 'goes'})
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_operator_creation_with_no_matching_subsidy_uuid_gets_403(self):
        """
        Tests that an authenticated operator receives a 403 response
        when creating in a subsidy uuid that does not exist.
        """
        self.set_up_operator()

        url = reverse("api:v2:transaction-admin-list-create", args=[uuid.uuid4()])
        creation_request_payload = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_2,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
        }

        response = self.client.post(url, creation_request_payload)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(
        # check case where subsidy is only active in future
        {
            'active_datetime': localized_utcnow() + timedelta(days=1),
            'expiration_datetime': localized_utcnow() + timedelta(days=10),
        },
        # check case where subsidy has expired
        {
            'active_datetime': localized_utcnow() - timedelta(days=10),
            'expiration_datetime': localized_utcnow() - timedelta(days=1),
        },
    )
    @ddt.unpack
    def test_operator_creation_with_inactive_subsidy_gets_422(self, active_datetime, expiration_datetime):
        """
        Tests that an authenticated operator receives a 422 response
        when attempting to create a transaction in an inactive subsidy uuid.
        """
        self.set_up_operator()
        inactive_subsidy = SubsidyFactory.create(
            uuid=uuid.uuid4(),
            enterprise_customer_uuid=uuid.UUID(self.enterprise_1_uuid),
            starting_balance=15000,
            active_datetime=active_datetime,
            expiration_datetime=expiration_datetime,
        )

        url = reverse("api:v2:transaction-admin-list-create", args=[inactive_subsidy.uuid])
        creation_request_payload = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_2,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
        }

        response = self.client.post(url, creation_request_payload)
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json() == {
            'detail': 'Cannot create a transaction in an inactive subsidy',
            'code': ErrorCodes.INACTIVE_SUBSIDY_CREATION_ERROR,
        }

    def test_operator_creation_with_lock_failure_gets_429(self):
        """
        Tests that an authenticated operator receives a 429 response
        when creation leads to a LedgerLockAttemptFailed exception.
        """
        self.set_up_operator()

        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        creation_request_payload = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_2,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
        }

        with mock.patch(
            'enterprise_subsidy.apps.subsidy.models.Subsidy.redeem',
            side_effect=LedgerLockAttemptFailed,
            autospec=True,
        ) as mocked_redeem:
            response = self.client.post(url, creation_request_payload)

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        mocked_redeem.assert_called_once_with(
            self.subsidy_1,  # redeem is a bound method, but we have to patch via the module.
            STATIC_LMS_USER_ID,
            self.content_key_2,
            uuid.UUID(self.subsidy_access_policy_1_uuid),
            idempotency_key='my-idempotency-key',
            requested_price_cents=None,
            metadata=None,
        )
        assert response.json() == {'detail': 'Attempt to lock the Ledger failed, please try again.'}

    @ddt.data(
        {
            'exception_to_raise': HTTPError('Error from the enrollment API'),
            'expected_error_code': ErrorCodes.ENROLLMENT_ERROR,
        },
        {
            'exception_to_raise': ContentNotFoundForCustomerException('No ticket'),
            'expected_error_code': ErrorCodes.CONTENT_NOT_FOUND,
        },
        {
            'exception_to_raise': FulfillmentException('Fulfillment failure'),
            'expected_error_code': ErrorCodes.FULFILLMENT_ERROR,
        },
    )
    @ddt.unpack
    def test_operator_creation_expected_422_errors(self, exception_to_raise, expected_error_code):
        """
        Test the cases where we catch expected exceptions and raise a custom 422 APIException.
        """
        self.set_up_operator()

        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        creation_request_payload = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_2,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
        }

        with mock.patch(
            'enterprise_subsidy.apps.subsidy.models.Subsidy.redeem',
            side_effect=exception_to_raise,
            autospec=True,
        ) as mocked_redeem:
            response = self.client.post(url, creation_request_payload)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        mocked_redeem.assert_called_once_with(
            self.subsidy_1,  # redeem is a bound method, but we have to patch via the module.
            STATIC_LMS_USER_ID,
            self.content_key_2,
            uuid.UUID(self.subsidy_access_policy_1_uuid),
            idempotency_key='my-idempotency-key',
            requested_price_cents=None,
            metadata=None,
        )
        assert response.json() == {
            'detail': str(exception_to_raise),
            'code': expected_error_code,
        }

    def test_operator_creation_unexpected_error_text_is_only_logged(self):
        """
        Any other exception is a generic 422: its text can hold internal details, and enterprise-access shows the detail
        to learners. The text is logged instead.
        """
        self.set_up_operator()
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        creation_request_payload = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_2,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
        }

        with mock.patch(
            'enterprise_subsidy.apps.subsidy.models.Subsidy.redeem',
            side_effect=Exception('internal details'),
            autospec=True,
        ), self.assertLogs('enterprise_subsidy.apps.api.v1.serializers', level='ERROR') as logs:
            response = self.client.post(url, creation_request_payload)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert response.json() == {
            'detail': 'Error creating transaction.',
            'code': ErrorCodes.TRANSACTION_CREATION_ERROR,
        }
        assert 'internal details' in logs.output[0]

    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.enterprise_client")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.price_for_content")
    @mock.patch("enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi.get_content_summary")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.lms_user_client")
    def test_operator_creation_requested_price_invalid(
        self,
        mock_lms_user_client,
        mock_get_content_summary,
        mock_price_for_content,
        mock_enterprise_client
    ):
        """
        Tests that the admin transaction creation endpoint responds with a 422
        when creating a transaction for an invalid requested price.
        """
        self.set_up_operator()

        canonical_price_cents = 1000
        # request only half of the canonical price, which falls outside default allowable interval
        requested_price_cents = 500
        mock_lms_user_client.return_value.best_effort_user_data.return_value = {
            'email': self.lms_user_email,
        }
        mock_enterprise_client.enroll.return_value = 'my-fulfillment-id'
        mock_price_for_content.return_value = canonical_price_cents
        mock_get_content_summary.return_value = {
            'content_uuid': self.content_key_1,
            'content_key': self.content_key_1,
            'content_title': self.content_title_1,
            'source': 'edX',
            'mode': 'verified',
            'content_price': canonical_price_cents,
            'geag_variant_id': None,
        }
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        # use the same inputs as existing_transaction
        request_data = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_1,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
            'requested_price_cents': requested_price_cents,
            'metadata': {
                'foo': 'bar',
            },
        }

        response = self.client.post(url, request_data)

        self.assertEqual(response.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        expected_error_detail = [
            f'Requested price {requested_price_cents} for {self.content_key_1} outside of '
            f'acceptable interval on canonical course price of {canonical_price_cents}.'
        ]
        assert response.json() == {
            'detail': str(expected_error_detail),
            'code': ErrorCodes.INVALID_REQUESTED_PRICE,
        }

    def test_operator_creation_required_fields_validation_eror(self):
        """
        Tests that an authenticated operator receives a 400 response
        when attempting to create without all of the required fields being present.
        """
        self.set_up_operator()

        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        payload = {
            'anything': 'goes',
            'requested_price_cents': -100,
        }

        response = self.client.post(url, payload)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            'content_key': ['This field is required.'],
            'lms_user_id': ['This field is required.'],
            'subsidy_access_policy_uuid': ['This field is required.'],
            'requested_price_cents': ['Ensure this value is greater than or equal to 0.'],
        }

    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.enterprise_client")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.price_for_content")
    def test_operator_creation_happy_path_transaction_exists(self, mock_price_for_content, mock_enterprise_client):
        """
        Tests that the admin transaction creation endpoint responds with a 200
        when creating a transaction that already exists.
        """
        self.set_up_operator()

        existing_transaction = TransactionFactory(
            uuid=self.subsidy_1_transaction_1_uuid,
            state=TransactionStateChoices.COMMITTED,
            quantity=-1000,
            ledger=self.subsidy_1.ledger,
            lms_user_id=STATIC_LMS_USER_ID,
            subsidy_access_policy_uuid=self.subsidy_access_policy_1_uuid,
            content_key=self.content_key_1,
            fulfillment_identifier=uuid.uuid4(),
            idempotency_key='my-idempotency-key',
        )

        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        # use the same inputs as existing_transaction
        request_data = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_1,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
        }

        response = self.client.post(url, request_data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(mock_price_for_content.called)
        self.assertFalse(mock_enterprise_client.called)

        response_data = response.json()
        assert response_data["idempotency_key"] == request_data['idempotency_key']
        assert response_data["content_key"] == request_data["content_key"]
        assert response_data["lms_user_id"] == request_data["lms_user_id"]
        assert response_data["subsidy_access_policy_uuid"] == request_data["subsidy_access_policy_uuid"]
        assert response_data["metadata"] is None
        assert response_data["unit"] == existing_transaction.ledger.unit
        assert response_data["quantity"] == -1000
        assert response_data["fulfillment_identifier"] == str(existing_transaction.fulfillment_identifier)
        assert response_data["reversal"] is None
        assert response_data["state"] == TransactionStateChoices.COMMITTED

    @mock.patch('enterprise_subsidy.apps.subsidy.models.is_geag_fulfillment', return_value=False)
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.enterprise_client")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.price_for_content")
    @mock.patch("enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi.get_content_summary")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.lms_user_client")
    @ddt.data(True, False)
    def test_operator_creation_happy_path_201(
        self,
        use_requested_price,
        mock_lms_user_client,
        mock_get_content_summary,
        mock_price_for_content,
        mock_enterprise_client,
        mock_is_geag_fulfillment,
    ):
        """
        Tests that the admin transaction creation endpoint responds with a 201
        when creating a transaction, and no matching transaction already exists.
        """
        self.set_up_operator()

        canonical_price_cents = 1000
        requested_price_cents = 900  # only in use if use_requested_price is True
        mock_lms_user_client.return_value.best_effort_user_data.return_value = {
            'email': self.lms_user_email,
        }
        mock_enterprise_client.enroll.return_value = 'my-fulfillment-id'
        mock_price_for_content.return_value = canonical_price_cents
        mock_get_content_summary.return_value = {
            'content_uuid': self.content_key_1,
            'content_key': self.content_key_1,
            'content_title': self.content_title_1,
            'source': 'edX',
            'mode': 'verified',
            'content_price': canonical_price_cents,
            'geag_variant_id': None,
        }
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        # use the same inputs as existing_transaction
        request_data = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_1,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            'idempotency_key': 'my-idempotency-key',
            'metadata': {
                'foo': 'bar',
            },
        }
        if use_requested_price:
            request_data['requested_price_cents'] = requested_price_cents

        response = self.client.post(url, request_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Read the transaction and also assert we passed it through to the enroll() call
        created_transaction = Transaction.objects.get(idempotency_key='my-idempotency-key')
        mock_price_for_content.assert_called_with(self.content_key_1)
        mock_enterprise_client.enroll.assert_called_once_with(
            STATIC_LMS_USER_ID,
            self.content_key_1,
            created_transaction,
        )

        response_data = response.json()
        assert response_data["idempotency_key"] == request_data['idempotency_key']
        assert response_data["content_key"] == request_data["content_key"]
        assert response_data["lms_user_id"] == request_data["lms_user_id"]
        assert response_data["subsidy_access_policy_uuid"] == request_data["subsidy_access_policy_uuid"]
        assert response_data["metadata"] == {'foo': 'bar'}
        assert response_data["unit"] == self.subsidy_1.ledger.unit
        assert response_data["fulfillment_identifier"] == 'my-fulfillment-id'
        assert response_data["reversal"] is None
        assert response_data["state"] == TransactionStateChoices.COMMITTED
        expected_quantity = -1 * (requested_price_cents if use_requested_price else canonical_price_cents)
        assert response_data["quantity"] == expected_quantity
        # Only the admin list (GET) adds split_funding; the create response keeps the base shape.
        assert 'split_funding' not in response_data

    @mock.patch('enterprise_subsidy.apps.subsidy.models.is_geag_fulfillment', return_value=False)
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.enterprise_client")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.price_for_content", return_value=1000)
    @mock.patch("enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi.get_content_summary")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.lms_user_client")
    @ddt.data(
        # No key: the second request creates, charges and enrolls a new transaction.
        {
            'extra_request_data': {},
            'expected_status': status.HTTP_201_CREATED,
            'expected_body': {'state': TransactionStateChoices.COMMITTED},
            'expected_new_transaction_count': 1,
        },
        # The reversed transaction's key: the second request is refused, and nothing is created, charged or enrolled.
        {
            'extra_request_data': {'idempotency_key': 'my-idempotency-key'},
            'expected_status': status.HTTP_422_UNPROCESSABLE_ENTITY,
            'expected_body': {
                'detail': "This idempotency_key can't be used. Retry with a new one.",
                'code': ErrorCodes.TRANSACTION_CREATION_ERROR,
            },
            'expected_new_transaction_count': 0,
        },
    )
    @ddt.unpack
    def test_operator_creation_again_after_reversal(
        self,
        mock_lms_user_client,
        mock_get_content_summary,
        mock_price_for_content,  # pylint: disable=unused-argument
        mock_enterprise_client,
        mock_is_geag_fulfillment,  # pylint: disable=unused-argument
        extra_request_data,
        expected_status,
        expected_body,
        expected_new_transaction_count,
    ):
        """
        Create, reverse, then send the same create request again. The reversed transaction is never committed or
        enrolled again.
        """
        self.set_up_operator()
        mock_lms_user_client.return_value.best_effort_user_data.return_value = {'email': self.lms_user_email}
        mock_get_content_summary.return_value = {
            'content_key': self.content_key_1, 'source': 'edX', 'geag_variant_id': None,
        }
        mock_enterprise_client.enroll.return_value = 'my-fulfillment-id'
        url = reverse("api:v2:transaction-admin-list-create", args=[self.subsidy_1.uuid])
        request_data = {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': self.content_key_1,
            'subsidy_access_policy_uuid': self.subsidy_access_policy_1_uuid,
            **extra_request_data,
        }
        starting_balance = self.subsidy_1.current_balance()

        first_response = self.client.post(url, request_data)
        assert first_response.status_code == status.HTTP_201_CREATED
        reversed_transaction = Transaction.objects.get(uuid=first_response.json()['uuid'])
        ReversalFactory(transaction=reversed_transaction, quantity=1000)
        assert self.subsidy_1.current_balance() == starting_balance
        transaction_count = Transaction.objects.count()

        second_response = self.client.post(url, request_data)

        assert second_response.status_code == expected_status
        response_data = second_response.json()
        assert {key: response_data[key] for key in expected_body} == expected_body
        assert Transaction.objects.count() == transaction_count + expected_new_transaction_count
        assert self.subsidy_1.current_balance() == starting_balance - 1000 * expected_new_transaction_count
        assert mock_enterprise_client.enroll.call_count == 1 + expected_new_transaction_count
        reversed_transaction.refresh_from_db()
        assert reversed_transaction.state == TransactionStateChoices.COMMITTED
        assert reversed_transaction.get_reversal() is not None


@ddt.ddt
class TransactionAdminExportViewTests(APITestMixin):
    """
    Tests for the transaction-admin-export view (the Learner Credit "Spent" CSV report).
    """
    content_title = 'Intro to Testing'
    content_key = 'course-v1:edX+test+export'
    lms_user_email = 'learner@example.com'
    policy_uuid = uuid.uuid4()

    def setUp(self):
        super().setUp()
        self.subsidy = SubsidyFactory(enterprise_customer_uuid=self.enterprise_uuid, starting_balance=100000)
        self.spend = self._create_spend(quantity=-1050, created=datetime(2024, 1, 10, 15, 30, tzinfo=timezone.utc))

    def _create_spend(self, ledger=None, created=None, **kwargs):
        """
        Create a committed learner spend transaction, optionally backdated to ``created``.
        """
        transaction_kwargs = {
            'state': TransactionStateChoices.COMMITTED,
            'quantity': -1000,
            'ledger': ledger or self.subsidy.ledger,
            'lms_user_id': STATIC_LMS_USER_ID,
            'lms_user_email': self.lms_user_email,
            'content_key': self.content_key,
            'content_title': self.content_title,
            'subsidy_access_policy_uuid': self.policy_uuid,
            **kwargs,
        }
        transaction = TransactionFactory(**transaction_kwargs)
        if created:
            Transaction.objects.filter(uuid=transaction.uuid).update(created=created)
            transaction.refresh_from_db()
        return transaction

    def _url(self, subsidy_uuid=None):
        return reverse('api:v2:transaction-admin-export', args=[subsidy_uuid or self.subsidy.uuid])

    def _export(self, subsidy_uuid=None, **params):
        """
        Request the export and return (response, rows as dicts).  Rows are empty for non-200 responses.
        """
        response = self.client.get(self._url(subsidy_uuid), params)
        rows = []
        if response.status_code == status.HTTP_200_OK:
            content = b''.join(response.streaming_content).decode('utf-8-sig')
            rows = list(csv.DictReader(io.StringIO(content, newline='')))
        return response, rows

    def test_admin_exports_csv(self):
        """A download client may ask for text/csv; the file starts with a BOM so Excel reads non-ASCII as UTF-8."""
        self.spend.content_title = 'Introducción a la programación'
        self.spend.course_run_start_date = datetime(2024, 2, 1, 9, 0, tzinfo=timezone.utc)
        self.spend.save()
        self.set_up_admin()

        response = self.client.get(self._url(), HTTP_ACCEPT='text/csv')
        content = b''.join(response.streaming_content)

        assert response.status_code == status.HTTP_200_OK
        assert response['Content-Type'] == 'text/csv; charset=utf-8'
        assert response['Content-Disposition'] == f'attachment; filename="spent_report_{self.subsidy.uuid}.csv"'
        assert content.startswith('\ufeff'.encode('utf-8'))
        assert list(csv.DictReader(io.StringIO(content.decode('utf-8-sig'), newline=''))) == [{
            'Learner Email': self.lms_user_email,
            'Learner ID': str(STATIC_LMS_USER_ID),
            'Course Title': 'Introducción a la programación',
            'Course Key': self.content_key,
            'Date Spent (UTC)': '2024-01-10 15:30:00',
            'Course Start Date (UTC)': '2024-02-01 09:00:00',
            'Amount Spent': '10.50',
            'Unit': 'USD',
            'Status': 'Spent',
            'Policy UUID': str(self.policy_uuid),
            'Split Funded': 'No',
            'Total Price': '10.50',
            'Split Record UUID': '',
        }]

    def test_header_row(self):
        """
        Golden header: the original columns keep their names and order, and the split columns (OQ-24) are appended.
        """
        self.set_up_admin()

        response = self.client.get(self._url())
        header_line = b''.join(response.streaming_content).decode('utf-8').split('\r\n')[0]

        assert header_line == (
            '\ufeffLearner Email,Learner ID,Course Title,Course Key,Date Spent (UTC),Course Start Date (UTC),'
            'Amount Spent,Unit,Status,Policy UUID,Split Funded,Total Price,Split Record UUID'
        )

    def test_unknown_course_start_date_is_blank(self):
        """A spend whose course run start date was never captured exports a blank cell, as the Spent table does."""
        self.spend.course_run_start_date = None
        self.spend.save()
        self.set_up_admin()

        _, rows = self._export()

        assert [row['Course Start Date (UTC)'] for row in rows] == ['']

    def test_only_committed_spend_unpaginated_newest_first_with_refunds(self):
        """Only committed spend, unpaginated and newest first; only a committed reversal is a refund."""
        DepositFactory(ledger=self.subsidy.ledger, desired_deposit_quantity=50000)
        AdjustmentFactory(ledger=self.subsidy.ledger, adjustment_quantity=-2000)
        for state in (TransactionStateChoices.CREATED, TransactionStateChoices.PENDING, TransactionStateChoices.FAILED):
            self._create_spend(state=state)
        refunded = self._create_spend(quantity=-250, created=datetime(2024, 1, 12, tzinfo=timezone.utc))
        ReversalFactory(transaction=refunded, state=TransactionStateChoices.COMMITTED, quantity=250)
        pending_reversal = self._create_spend(created=datetime(2024, 1, 11, tzinfo=timezone.utc))
        ReversalFactory(transaction=pending_reversal, state=TransactionStateChoices.PENDING, quantity=1000)
        for _ in range(30):
            self._create_spend(created=datetime(2023, 1, 1, tzinfo=timezone.utc))
        self.set_up_admin()

        _, rows = self._export()

        assert len(rows) == 33
        assert [(row['Amount Spent'], row['Status']) for row in rows[:3]] == [
            ('2.50', 'Refunded'), ('10.00', 'Spent'), ('10.50', 'Spent'),
        ]

    @ddt.data(
        # The end date is inclusive of the whole day: a 15:30 spend on the end date is included.
        ({'end_date': '2024-01-10'}, True),
        ({'end_date': '2024-01-09'}, False),
        ({'start_date': '2024-01-10'}, True),
        ({'start_date': '2024-01-11'}, False),
        ({'start_date': '2024-01-10', 'end_date': '2024-01-10'}, True),
    )
    @ddt.unpack
    def test_date_filters_cover_whole_days(self, params, expect_included):
        # Spends just either side of 2024-01-10, which must never be included by a filter for that day alone.
        self._create_spend(content_title='Day before', created=datetime(2024, 1, 9, 23, 59, 59, tzinfo=timezone.utc))
        self._create_spend(content_title='Day after', created=datetime(2024, 1, 11, 0, 0, 0, tzinfo=timezone.utc))
        self.set_up_admin()

        response, rows = self._export(**params)

        assert response.status_code == status.HTTP_200_OK
        assert (self.content_title in [row['Course Title'] for row in rows]) is expect_included
        if 'start_date' in params and 'end_date' in params:
            assert [row['Course Title'] for row in rows] == [self.content_title]

    def test_policy_and_search_filters(self):
        """``search`` matches the learner email as well as the course title."""
        self._create_spend(subsidy_access_policy_uuid=uuid.uuid4(), content_title='Other budget')
        self._create_spend(content_title='Other search', lms_user_email='findme@example.com')
        self.set_up_admin()

        _, rows = self._export(subsidy_access_policy_uuid=self.policy_uuid, search=self.content_title)
        _, email_rows = self._export(search='findme@example.com')

        assert [row['Course Title'] for row in rows] == [self.content_title]
        assert [row['Learner Email'] for row in email_rows] == ['findme@example.com']

    @ddt.data(
        {'start_date': 'not-a-date'},
        {'end_date': '2024-02-30'},
        {'end_date': '01/31/2024'},
        {'start_date': '2024-02-01', 'end_date': '2024-01-31'},
        {'subsidy_access_policy_uuid': 'abc'},
        {'enterprise_customer_uuid': 'abc'},
    )
    @mock.patch('enterprise_subsidy.apps.api.v2.views.transaction.logger')
    def test_invalid_params_return_bad_request(self, params, mock_logger):
        """Invalid input is refused before the export is recorded as started."""
        self.set_up_admin()

        response, _ = self._export(**params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response['Content-Type'] == 'application/json'
        mock_logger.info.assert_not_called()

    @ddt.data(True, False)
    def test_enterprise_customer_uuid_must_own_the_subsidy(self, owns_subsidy):
        """All-access callers acting for another enterprise can't read this subsidy."""
        self.set_up_operator()
        customer_uuid = self.enterprise_uuid if owns_subsidy else uuid.uuid4()

        response = self.client.get(self._url(), {'enterprise_customer_uuid': customer_uuid}, HTTP_ACCEPT='text/csv')

        if owns_subsidy:
            assert response.status_code == status.HTTP_200_OK
        else:
            # Errors are still JSON, and labelled as such, for a client that asked for text/csv.
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response['Content-Type'] == 'application/json'
            assert 'detail' in response.json()

    @ddt.data('=1+1', '+1', '-1', '@A1', '\tx', '\rx', '\nx')
    def test_formula_cells_are_escaped(self, value):
        """Untrusted text must not run as a spreadsheet formula (OWASP CSV injection)."""
        self.spend.content_title = value
        self.spend.lms_user_email = value
        self.spend.content_key = value
        self.spend.save()
        self.set_up_admin()

        _, rows = self._export()

        assert rows[0]['Course Title'] == rows[0]['Learner Email'] == rows[0]['Course Key'] == "'" + value

    @ddt.data(
        (UnitChoices.USD_CENTS, 0, '0.00', 'USD'),
        (UnitChoices.USD_CENTS, -1, '0.01', 'USD'),
        (UnitChoices.USD_CENTS, -123456789, '1234567.89', 'USD'),
        # A positive (credit) quantity shows up as negative spend rather than being hidden.
        (UnitChoices.USD_CENTS, 500, '-5.00', 'USD'),
        (UnitChoices.SEATS, -2, '2', 'Seats'),
    )
    @ddt.unpack
    def test_amounts(self, unit, quantity, expected_amount, expected_unit):
        """
        USD amounts use exact decimal arithmetic; seats are not converted from cents. A single-budget spend isn't
        split, so its Total Price is its Amount Spent.
        """
        subsidy = SubsidyFactory(enterprise_customer_uuid=self.enterprise_uuid, unit=unit, starting_balance=100000)
        self._create_spend(ledger=subsidy.ledger, quantity=quantity)
        self.set_up_admin()

        _, rows = self._export(subsidy_uuid=subsidy.uuid)

        assert (rows[0]['Amount Spent'], rows[0]['Unit']) == (expected_amount, expected_unit)
        assert (rows[0]['Split Funded'], rows[0]['Total Price'], rows[0]['Split Record UUID']) == (
            'No', expected_amount, '',
        )

    @ddt.data(
        ('operator', status.HTTP_200_OK),
        ('admin_of_another_enterprise', status.HTTP_403_FORBIDDEN),
        ('learner', status.HTTP_403_FORBIDDEN),
        # A learner role from a DB assignment (not the JWT) must not be enough to export everyone's spend.
        ('learner_with_only_database_role', status.HTTP_403_FORBIDDEN),
        ('unauthenticated', status.HTTP_401_UNAUTHORIZED),
    )
    @ddt.unpack
    def test_access(self, requester, expected_status):
        if requester == 'operator':
            self.set_up_operator()
        elif requester == 'admin_of_another_enterprise':
            self.set_up_admin(enterprise_uuids=[str(uuid.uuid4())])
        elif requester == 'learner':
            self.set_up_learner()
        elif requester == 'learner_with_only_database_role':
            self.set_up_user()
            self.set_jwt_cookie([])
            self.assign_explicit_db_feature_role(feature_role=ENTERPRISE_SUBSIDY_LEARNER_ROLE)

        response, _ = self._export()

        assert response.status_code == expected_status

    @ddt.data(
        # Matches the admin list: there's no customer to check permissions against.
        (str(uuid.uuid4()), status.HTTP_403_FORBIDDEN),
        # The uuid route converter answers 404; a plain one would let the lookup raise a ValidationError (500).
        ('abc', status.HTTP_404_NOT_FOUND),
    )
    @ddt.unpack
    def test_unknown_or_malformed_subsidy(self, subsidy_uuid, expected_status):
        self.set_up_admin()

        response = self.client.get(f'/api/v2/subsidies/{subsidy_uuid}/admin/transactions/export/')

        assert response.status_code == expected_status

    @ddt.data('head', 'post', 'put', 'patch', 'delete')
    def test_other_methods_are_not_allowed(self, method):
        """HEAD included: DRF would otherwise run a whole export for it."""
        self.set_up_admin()

        response = getattr(self.client, method)(self._url())

        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_query_count_does_not_grow_with_rows(self):
        """Guards against N+1 queries (e.g. on ledger or reversal) as the report grows."""
        self.set_up_admin()

        def count_queries():
            with CaptureQueriesContext(connection) as queries:
                self._export()
            return len(queries)

        count_queries()  # The first JWT-authenticated request also updates the user record; exclude that.
        queries_for_one_row = count_queries()
        for _ in range(10):
            reversed_spend = self._create_spend()
            ReversalFactory(transaction=reversed_spend, state=TransactionStateChoices.COMMITTED, quantity=1000)

        assert count_queries() == queries_for_one_row


class SplitFundingTestMixin:
    """
    Two subsidies of one enterprise customer, and helpers to create spend and split enrollments across them.
    """
    def setUp(self):
        super().setUp()
        self.primary_subsidy = SubsidyFactory(enterprise_customer_uuid=self.enterprise_uuid, starting_balance=100000)
        self.secondary_subsidy = SubsidyFactory(enterprise_customer_uuid=self.enterprise_uuid, starting_balance=100000)
        self.primary_policy_uuid = uuid.uuid4()
        self.secondary_policy_uuid = uuid.uuid4()

    def _create_spend(self, ledger, quantity, policy_uuid, **kwargs):
        return TransactionFactory(
            state=TransactionStateChoices.COMMITTED,
            ledger=ledger,
            quantity=quantity,
            subsidy_access_policy_uuid=policy_uuid,
            lms_user_id=STATIC_LMS_USER_ID,
            **kwargs,
        )

    def _create_split(
        self,
        state=SplitEnrollmentStates.COMMITTED,
        leg_quantities=(-3000, -2000),
        reversed_legs=(),
        leg_orders=(2, 1),
    ):
        """
        Create a split record whose leg 1 draws from the primary subsidy and leg 2 from the secondary one.  Legs are
        written in ``leg_orders`` order, leg 2 first by default, so the response's leg order can't be an accident of
        insertion order.  Leave a leg out of ``leg_orders`` for an incomplete split: the record's total still covers
        every planned leg.

        Returns (record, {leg_order: transaction}).
        """
        content_key = f'course-v1:edX+split+{uuid.uuid4().hex[:8]}'
        record = SplitEnrollmentRecordFactory(
            enterprise_customer_uuid=self.enterprise_uuid,
            lms_user_id=STATIC_LMS_USER_ID,
            content_key=content_key,
            state=state,
            total_quantity=sum(leg_quantities),
        )
        sources = {
            1: (self.primary_subsidy.ledger, self.primary_policy_uuid),
            2: (self.secondary_subsidy.ledger, self.secondary_policy_uuid),
        }
        transactions = {}
        for leg_order in leg_orders:
            ledger, policy_uuid = sources[leg_order]
            transactions[leg_order] = self._create_spend(
                ledger,
                leg_quantities[leg_order - 1],
                policy_uuid,
                content_key=content_key,
                idempotency_key=split_leg_idempotency_key(record.uuid, leg_order),
            )
            SplitEnrollmentLegFactory(split_record=record, leg_order=leg_order, transaction=transactions[leg_order])
        for leg_order in reversed_legs:
            ReversalFactory(
                transaction=transactions[leg_order],
                state=TransactionStateChoices.COMMITTED,
                quantity=-transactions[leg_order].quantity,
            )
        return record, transactions


@ddt.ddt
class TransactionAdminListSplitFundingTests(SplitFundingTestMixin, APITestMixin):
    """
    Tests for ``split_funding`` on the admin transaction list (ENT-12419, spec KD-13 / REQ-008).
    """
    def _expected_split_funding(self, record, transactions, reversed_flags=(False, False)):
        subsidies = {1: self.primary_subsidy, 2: self.secondary_subsidy}
        policies = {1: self.primary_policy_uuid, 2: self.secondary_policy_uuid}
        return {
            'split_record_uuid': str(record.uuid),
            'state': record.state,
            'total_quantity': record.total_quantity,
            'legs': [
                {
                    'leg_order': leg_order,
                    'transaction_uuid': str(transactions[leg_order].uuid),
                    'subsidy_uuid': str(subsidies[leg_order].uuid),
                    'subsidy_access_policy_uuid': str(policies[leg_order]),
                    'quantity': transactions[leg_order].quantity,
                    'reversed': reversed_flags[leg_order - 1],
                }
                for leg_order in (1, 2)
            ],
        }

    def _list(self, subsidy=None, include_split_funding='true', **params):
        """
        GET the admin list, opted in to split_funding unless ``include_split_funding`` is None.
        """
        url = reverse('api:v2:transaction-admin-list-create', args=[(subsidy or self.primary_subsidy).uuid])
        if include_split_funding is not None:
            params['include_split_funding'] = include_split_funding
        response = self.client.get(url, {'page_size': 100, **params})
        assert response.status_code == status.HTTP_200_OK
        return response

    def _rows_by_uuid(self, subsidy=None, **params):
        return {row['uuid']: row for row in self._list(subsidy, **params).json()['results']}

    @ddt.data('admin', 'operator')
    def test_split_and_single_budget_rows(self, role):
        """
        A split leg's row carries the whole split; single-budget rows (spend and the initial deposit) carry an
        explicit null.
        """
        getattr(self, f'set_up_{role}')()
        record, transactions = self._create_split()
        single_spend = self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)
        initial_deposit = self.primary_subsidy.ledger.transactions.order_by('created').first()

        rows = self._rows_by_uuid()

        assert set(rows) == {str(transactions[1].uuid), str(single_spend.uuid), str(initial_deposit.uuid)}
        assert rows[str(transactions[1].uuid)]['split_funding'] == self._expected_split_funding(record, transactions)
        for single_budget_uuid in (single_spend.uuid, initial_deposit.uuid):
            row = rows[str(single_budget_uuid)]
            assert 'split_funding' in row
            assert row['split_funding'] is None
        # The existing fields are still there, unchanged.
        split_row = rows[str(transactions[1].uuid)]
        assert split_row['quantity'] == -3000
        assert split_row['subsidy_access_policy_uuid'] == str(self.primary_policy_uuid)
        assert split_row['reversal'] is None

    def test_either_leg_resolves_to_the_same_split(self):
        """
        Each subsidy lists only its own leg, and both rows describe the same parent split and siblings.
        """
        self.set_up_admin()
        record, transactions = self._create_split(state=SplitEnrollmentStates.PENDING, leg_quantities=(-7001, -2999))

        primary_rows = self._rows_by_uuid(self.primary_subsidy)
        secondary_rows = self._rows_by_uuid(self.secondary_subsidy)

        assert str(transactions[2].uuid) not in primary_rows
        assert str(transactions[1].uuid) not in secondary_rows
        leg_1_split = primary_rows[str(transactions[1].uuid)]['split_funding']
        leg_2_split = secondary_rows[str(transactions[2].uuid)]['split_funding']
        assert leg_1_split == leg_2_split == self._expected_split_funding(record, transactions)
        assert leg_1_split['state'] == SplitEnrollmentStates.PENDING
        # Negative integer cents, as stored: not converted to positive amounts or dollars.
        assert leg_1_split['total_quantity'] == -10000
        assert [leg['quantity'] for leg in leg_1_split['legs']] == [-7001, -2999]
        assert all(isinstance(leg['quantity'], int) for leg in leg_1_split['legs'])

    @ddt.data(
        (SplitEnrollmentStates.COMMITTED, (), (False, False)),
        (SplitEnrollmentStates.REVERSING, (1,), (True, False)),
        (SplitEnrollmentStates.REVERSING, (2,), (False, True)),
        (SplitEnrollmentStates.REVERSED, (1, 2), (True, True)),
        # The flags come from each leg's own reversal, never from the record's state.
        (SplitEnrollmentStates.REVERSED, (2,), (False, True)),
        (SplitEnrollmentStates.COMMITTED, (1,), (True, False)),
    )
    @ddt.unpack
    def test_reversed_flag_per_leg(self, record_state, reversed_legs, expected_flags):
        self.set_up_admin()
        record, transactions = self._create_split(state=record_state, reversed_legs=reversed_legs)

        for leg_order, subsidy in ((1, self.primary_subsidy), (2, self.secondary_subsidy)):
            split_funding = self._rows_by_uuid(subsidy)[str(transactions[leg_order].uuid)]['split_funding']
            assert split_funding == self._expected_split_funding(record, transactions, expected_flags)

    def test_filters_pagination_and_aggregates_unchanged(self):
        """
        The split joins don't change filtering, paging or the aggregate total.
        """
        self.set_up_admin()
        _, transactions = self._create_split()
        single_spend = self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)

        response = self._list(
            state=TransactionStateChoices.COMMITTED,
            lms_user_id=STATIC_LMS_USER_ID,
            include_aggregates='true',
            page_size=1,
            ordering='quantity',
        )

        data = response.json()
        assert data['count'] == 2
        assert data['num_pages'] == 2
        assert [row['uuid'] for row in data['results']] == [str(transactions[1].uuid)]
        assert data['aggregates']['total_quantity'] == transactions[1].quantity + single_spend.quantity

    @ddt.data(
        (None, False),
        ('true', True),
        ('TRUE', True),
        ('false', False),
        ('', False),
        ('1', False),
        # enterprise-access's can-redeem: an operator lists one learner's transactions (2u-enterprise-subsidy-client's
        # list_subsidy_transactions()) and returns them to the learner as-is, so it must get no split_funding and make
        # no split queries, even when the learner has a split (KD-14, REQ-009).
        (None, False, 'operator', {
            'state': [
                TransactionStateChoices.COMMITTED, TransactionStateChoices.PENDING, TransactionStateChoices.CREATED,
            ],
            'lms_user_id': STATIC_LMS_USER_ID,
        }),
    )
    @ddt.unpack
    def test_split_funding_is_opt_in(self, include_split_funding, expect_split_funding, role='admin', params=None):
        """
        Only ``?include_split_funding=true`` adds split_funding and queries the split tables; otherwise every row has
        exactly the base fields.
        """
        getattr(self, f'set_up_{role}')()
        _, transactions = self._create_split()

        with CaptureQueriesContext(connection) as queries:
            rows = self._list(include_split_funding=include_split_funding, **(params or {})).json()['results']

        assert str(transactions[1].uuid) in [row['uuid'] for row in rows]
        for row in rows:
            if expect_split_funding:
                assert list(row) == TransactionSerializer.Meta.fields + ['split_funding']
            else:
                assert list(row) == TransactionSerializer.Meta.fields
        split_queries = [query for query in queries.captured_queries if 'transaction_splitenrollment' in query['sql']]
        assert bool(split_queries) == expect_split_funding

    def _assert_matches_schema(self, data, schema, components):
        """
        Assert ``data`` has every property ``schema`` requires and no undocumented ones, recursing through ``$ref``
        components into nested objects (split_funding and its legs).
        """
        assert set(schema.get('required', [])) <= set(data) <= set(schema['properties']), sorted(data)
        for name, value in data.items():
            prop = schema['properties'][name]
            ref = prop.get('$ref') or next((s['$ref'] for s in prop.get('allOf', []) if '$ref' in s), None)
            ref = ref or prop.get('items', {}).get('$ref')
            nested = components.get(ref.split('/')[-1], {}) if ref else {}
            if 'properties' in nested and value is not None:
                for item in value if isinstance(value, list) else [value]:
                    self._assert_matches_schema(item, nested, components)

    def test_responses_match_the_documented_schema(self):
        """
        The admin list's OpenAPI schema matches both default and opted-in responses.  split_funding must be optional
        and nullable there, because default rows omit it, and drf-spectacular marks read-only fields as required.
        """
        schema = SchemaGenerator().get_schema(request=None, public=True)
        components = schema['components']['schemas']
        operation = schema['paths']['/api/v2/subsidies/{subsidy_uuid}/admin/transactions/']['get']
        page_ref = operation['responses']['200']['content']['application/json']['schema']['$ref']
        row_ref = components[page_ref.split('/')[-1]]['properties']['results']['items']['$ref']
        row_schema = components[row_ref.split('/')[-1]]
        assert 'split_funding' not in row_schema['required']
        assert row_schema['properties']['split_funding']['nullable'] is True

        self.set_up_admin()
        self._create_split(reversed_legs=(2,))
        self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)
        default_rows = self._list(include_split_funding=None).json()['results']
        opted_in_rows = self._list().json()['results']

        assert any(row['split_funding'] for row in opted_in_rows)  # so a populated split_funding is checked too
        for row in default_rows + opted_in_rows:
            self._assert_matches_schema(row, row_schema, components)

    def test_learner_list_has_no_split_funding(self):
        """
        The learner-scoped v2 list shares the base view mixin but must keep the base serializer.
        """
        self.set_up_learner()
        _, transactions = self._create_split()

        url = reverse('api:v2:transaction-user-list', args=[self.primary_subsidy.uuid])
        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        rows = response.json()['results']
        assert [row['uuid'] for row in rows] == [str(transactions[1].uuid)]
        assert 'split_funding' not in rows[0]

    def test_incomplete_split_shows_its_existing_legs_and_the_record_total(self):
        """
        A pending split may have fewer legs than planned: legs lists only the legs that exist, and total_quantity is the
        record's planned total, so it needn't equal the sum of the legs.
        """
        self.set_up_admin()
        record, transactions = self._create_split(
            state=SplitEnrollmentStates.PENDING, leg_quantities=(-3000, -2000), leg_orders=(1,),
        )

        split_funding = self._rows_by_uuid()[str(transactions[1].uuid)]['split_funding']

        assert split_funding == {
            'split_record_uuid': str(record.uuid),
            'state': SplitEnrollmentStates.PENDING,
            'total_quantity': -5000,
            'legs': [{
                'leg_order': 1,
                'transaction_uuid': str(transactions[1].uuid),
                'subsidy_uuid': str(self.primary_subsidy.uuid),
                'subsidy_access_policy_uuid': str(self.primary_policy_uuid),
                'quantity': -3000,
                'reversed': False,
            }],
        }
        assert sum(leg['quantity'] for leg in split_funding['legs']) != split_funding['total_quantity']

    def test_query_count_does_not_grow_with_rows(self):
        """
        Guards against N+1 queries in split_funding: the same query count for a page with one split record as for a
        page with many distinct split records, single-budget rows and reversed legs. (The serializer tests pin the
        split cost itself at a fixed number of queries.)
        """
        self.set_up_admin()
        self._create_split()
        self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)
        self._list()  # The first JWT-authenticated request also updates the user record; exclude that.

        with CaptureQueriesContext(connection) as small_page_queries:
            small_rows = self._list().json()['results']

        for i in range(6):
            self._create_split(
                state=SplitEnrollmentStates.REVERSING if i % 2 else SplitEnrollmentStates.COMMITTED,
                reversed_legs=(2,) if i % 2 else (),
            )
            self._create_spend(self.primary_subsidy.ledger, -100 * (i + 1), self.primary_policy_uuid)

        with CaptureQueriesContext(connection) as large_page_queries:
            large_rows = self._list().json()['results']

        assert len(large_page_queries) == len(small_page_queries)
        assert len(small_rows) == 3  # deposit, one split leg, one single spend
        assert len(large_rows) == 15
        split_rows = [row for row in large_rows if row['split_funding']]
        assert len(split_rows) == 7
        assert len({row['split_funding']['split_record_uuid'] for row in split_rows}) == 7
        assert all(len(row['split_funding']['legs']) == 2 for row in split_rows)

    def test_learner_list_query_count_unaffected_by_splits(self):
        """
        The learner list doesn't serialize split_funding, so split rows add no queries to it either.
        """
        self.set_up_learner()
        url = reverse('api:v2:transaction-user-list', args=[self.primary_subsidy.uuid])
        self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)
        self.client.get(url)  # Exclude the first request's user update.

        with CaptureQueriesContext(connection) as without_splits:
            self.client.get(url)
        for _ in range(3):
            self._create_split()
        with CaptureQueriesContext(connection) as with_splits:
            response = self.client.get(url)

        assert len(response.json()['results']) == 4
        assert len(with_splits) == len(without_splits)
        assert not any('transaction_splitenrollment' in query['sql'] for query in with_splits.captured_queries)


@ddt.ddt
class TransactionAdminExportSplitColumnsTests(SplitFundingTestMixin, APITestMixin):
    """
    Tests for the spend CSV's Split Funded, Total Price and Split Record UUID columns (ENT-12450, spec OQ-24).
    """
    def _export_rows(self, subsidy):
        response = self.client.get(reverse('api:v2:transaction-admin-export', args=[subsidy.uuid]))
        assert response.status_code == status.HTTP_200_OK
        content = b''.join(response.streaming_content).decode('utf-8-sig')
        return {row['Amount Spent']: row for row in csv.DictReader(io.StringIO(content, newline=''))}

    @ddt.data('admin', 'operator')
    def test_each_leg_row_shows_the_split(self, role):
        """
        A split stays one row per leg, each in its own subsidy's report, with its own Amount Spent and Policy UUID.
        Both rows show Split Funded, the split's total and the same Split Record UUID, which pairs them.
        """
        getattr(self, f'set_up_{role}')()
        record, _ = self._create_split(leg_quantities=(-3000, -2025))
        self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)

        primary_rows = self._export_rows(self.primary_subsidy)
        secondary_rows = self._export_rows(self.secondary_subsidy)

        assert len(primary_rows) == 2
        assert len(secondary_rows) == 1
        for row, policy_uuid in (
            (primary_rows['30.00'], self.primary_policy_uuid),
            (secondary_rows['20.25'], self.secondary_policy_uuid),
        ):
            assert row['Policy UUID'] == str(policy_uuid)
            assert (row['Unit'], row['Status']) == ('USD', 'Spent')
            assert (row['Split Funded'], row['Total Price'], row['Split Record UUID']) == (
                'Yes', '50.25', str(record.uuid),
            )
        single_budget_row = primary_rows['15.00']
        assert (
            single_budget_row['Split Funded'], single_budget_row['Total Price'], single_budget_row['Split Record UUID']
        ) == ('No', '15.00', '')

    @ddt.data(
        # (state of the split record, legs with a committed reversal)
        (SplitEnrollmentStates.REVERSING, (2,)),
        (SplitEnrollmentStates.REVERSING, (1,)),
        (SplitEnrollmentStates.REVERSED, (1, 2)),
    )
    @ddt.unpack
    def test_reversed_leg_still_shows_its_split(self, record_state, reversed_legs):
        """
        A refunded leg is still a leg of its split: its row says Refunded and keeps the split's columns, including
        the record's total (not net of refunds).
        """
        self.set_up_admin()
        record, _ = self._create_split(state=record_state, reversed_legs=reversed_legs)

        rows = [*self._export_rows(self.primary_subsidy).values(), *self._export_rows(self.secondary_subsidy).values()]

        assert [row['Status'] for row in rows] == [
            'Refunded' if leg_order in reversed_legs else 'Spent' for leg_order in (1, 2)
        ]
        assert {(row['Split Funded'], row['Total Price'], row['Split Record UUID']) for row in rows} == {
            ('Yes', '50.00', str(record.uuid)),
        }

    @ddt.data('=1+1', '@SUM(A1)', '-2+3')
    def test_split_leg_text_cells_are_still_escaped(self, content_title):
        """
        The split columns don't bypass the CSV-injection escaping of untrusted text on the same row.
        """
        self.set_up_admin()
        record, transactions = self._create_split()
        Transaction.objects.filter(uuid=transactions[1].uuid).update(
            content_title=content_title, lms_user_email=content_title,
        )

        row = self._export_rows(self.primary_subsidy)['30.00']

        assert row['Course Title'] == row['Learner Email'] == "'" + content_title
        assert (row['Split Funded'], row['Split Record UUID']) == ('Yes', str(record.uuid))

    @mock.patch('enterprise_subsidy.apps.api.csv_exports.logger')
    def test_split_of_another_customer_is_not_shown(self, mock_logger):
        """
        As for split_funding on the admin list, a split record of another enterprise customer is withheld: the row is
        exported as single-budget spend and an error is logged.
        """
        self.set_up_admin()
        record, _ = self._create_split()
        SplitEnrollmentRecord.objects.filter(uuid=record.uuid).update(enterprise_customer_uuid=uuid.uuid4())

        row = self._export_rows(self.primary_subsidy)['30.00']

        assert (row['Split Funded'], row['Total Price'], row['Split Record UUID']) == ('No', '30.00', '')
        mock_logger.error.assert_called_once()

    def test_query_count_does_not_grow_with_rows(self):
        """
        Guards against N+1 queries in the split columns: one single-budget row costs as many queries as many split
        legs (some refunded) and single-budget rows.
        """
        self.set_up_admin()
        self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid)
        self._export_rows(self.primary_subsidy)  # The first JWT-authenticated request also updates the user record.

        with CaptureQueriesContext(connection) as one_row_queries:
            self._export_rows(self.primary_subsidy)
        for i in range(6):
            self._create_split(
                state=SplitEnrollmentStates.REVERSING if i % 2 else SplitEnrollmentStates.COMMITTED,
                leg_quantities=(-3000 - i, -2000),
                reversed_legs=(1,) if i % 2 else (),
            )
            self._create_spend(self.primary_subsidy.ledger, -100 * (i + 1), self.primary_policy_uuid)
        with CaptureQueriesContext(connection) as many_rows_queries:
            rows = self._export_rows(self.primary_subsidy)

        assert len(many_rows_queries) == len(one_row_queries)
        assert len(rows) == 13
        assert sum(row['Split Funded'] == 'Yes' for row in rows.values()) == 6


@ddt.ddt
class TransactionAdminListApprovalDetailsTests(SplitFundingTestMixin, APITestMixin):
    """
    Tests for ``approved_by`` and ``approved_on`` on the admin transaction list: read from ``Transaction.metadata``,
    returned only with ``?include_approval_details=true``.
    """
    APPROVER_EMAIL = 'approver@example.com'
    APPROVED_ON = '2026-12-14T09:30:00Z'
    APPROVAL_METADATA = {'approved_by': APPROVER_EMAIL, 'approved_on': APPROVED_ON}
    APPROVAL_FIELDS = ['approved_by', 'approved_on']

    def _list(self, include_approval_details='true', **params):
        """
        GET the admin list, opted in to the approval details unless ``include_approval_details`` is None.
        """
        url = reverse('api:v2:transaction-admin-list-create', args=[self.primary_subsidy.uuid])
        if include_approval_details is not None:
            params['include_approval_details'] = include_approval_details
        response = self.client.get(url, {'page_size': 100, **params})
        assert response.status_code == status.HTTP_200_OK
        return response.json()['results']

    def _spend(self, metadata=None):
        return self._create_spend(self.primary_subsidy.ledger, -1500, self.primary_policy_uuid, metadata=metadata)

    @ddt.data('admin', 'operator')
    def test_approved_and_unapproved_rows(self, role):
        """
        A spend whose metadata records an approval carries it; every other row (spend with other or no metadata, and
        the initial deposit) carries explicit nulls. ``metadata`` doesn't repeat the approval.
        """
        getattr(self, f'set_up_{role}')()
        approved = self._spend(self.APPROVAL_METADATA)
        other_metadata = self._spend({'foo': 'bar'})
        no_metadata = self._spend()
        initial_deposit = self.primary_subsidy.ledger.transactions.order_by('created').first()

        rows = {row['uuid']: row for row in self._list()}

        assert set(rows) == {str(tx.uuid) for tx in (approved, other_metadata, no_metadata, initial_deposit)}
        assert rows[str(approved.uuid)]['approved_by'] == self.APPROVER_EMAIL
        assert rows[str(approved.uuid)]['approved_on'] == self.APPROVED_ON
        assert rows[str(approved.uuid)]['metadata'] == {}
        for unapproved in (other_metadata, no_metadata, initial_deposit):
            row = rows[str(unapproved.uuid)]
            assert row['approved_by'] is None
            assert row['approved_on'] is None

    @ddt.data(
        (APPROVAL_METADATA, APPROVER_EMAIL, APPROVED_ON),
        # An offset is normalized to UTC.
        ({'approved_by': APPROVER_EMAIL, 'approved_on': '2026-12-14T15:00:00+05:30'}, APPROVER_EMAIL, APPROVED_ON),
        # What enterprise-access sends: isoformat() of an aware UTC datetime, with microseconds.
        ({'approved_on': '2026-12-14T09:30:00.123456+00:00'}, None, '2026-12-14T09:30:00.123456Z'),
        # A timestamp with no offset is read as UTC.
        ({'approved_on': '2026-12-14T09:30:00'}, None, APPROVED_ON),
        # Metadata is free-form: nothing here may fail the whole page.
        (None, None, None),
        ({}, None, None),
        (['not', 'an', 'object'], None, None),
        ({'approved_by': None, 'approved_on': None}, None, None),
        ({'approved_by': '', 'approved_on': ''}, None, None),
        ({'approved_by': 7, 'approved_on': 1765704600}, None, None),
        ({'approved_by': ['a@example.com'], 'approved_on': {'when': APPROVED_ON}}, None, None),
        ({'approved_by': APPROVER_EMAIL, 'approved_on': 'yesterday'}, APPROVER_EMAIL, None),
        # Well-formed but not a real date.
        ({'approved_by': APPROVER_EMAIL, 'approved_on': '2026-13-45T00:00:00Z'}, APPROVER_EMAIL, None),
        # A real date at the edge of the range that overflows once converted to UTC (DRF raises its own error).
        ({'approved_by': APPROVER_EMAIL, 'approved_on': '0001-01-01T00:00:00+05:00'}, APPROVER_EMAIL, None),
        ({'approved_by': APPROVER_EMAIL, 'approved_on': '9999-12-31T23:59:59-05:00'}, APPROVER_EMAIL, None),
    )
    @ddt.unpack
    def test_values_are_validated_and_normalized(self, metadata, expected_approved_by, expected_approved_on):
        self.set_up_admin()
        spend = self._spend(metadata)

        row = next(row for row in self._list() if row['uuid'] == str(spend.uuid))

        assert (row['approved_by'], row['approved_on']) == (expected_approved_by, expected_approved_on)

    @ddt.data(
        ('admin', 'api:v2:transaction-admin-list-create', {}),  # what enterprise-access's can-redeem relays
        ('admin', 'api:v2:transaction-admin-list-create', {'include_approval_details': 'true'}),
        ('operator', 'api:v2:transaction-admin-list-create', {'lms_user_id': STATIC_LMS_USER_ID}),
        ('learner', 'api:v2:transaction-user-list', {}),
    )
    @ddt.unpack
    def test_metadata_never_shows_approval(self, role, url_name, params):
        """
        Learners read ``metadata`` (their own list, and enterprise-access's redeem and can-redeem responses), so it
        never shows the approver; only the opt-in fields do. Other metadata is kept.
        """
        getattr(self, f'set_up_{role}')()
        spend = self._spend({**self.APPROVAL_METADATA, 'foo': 'bar'})

        response = self.client.get(reverse(url_name, args=[self.primary_subsidy.uuid]), {'page_size': 100, **params})

        row = next(row for row in response.json()['results'] if row['uuid'] == str(spend.uuid))
        assert row['metadata'] == {'foo': 'bar'}

    @ddt.data(
        ('true', True),
        ('TRUE', True),
        ('false', False),
        ('', False),
        ('1', False),
        (None, False),
    )
    @ddt.unpack
    def test_approval_details_are_opt_in(self, include_approval_details, expect_approval_details):
        """
        Only ``?include_approval_details=true`` adds the fields: by default (what enterprise-access's can-redeem gets,
        and relays to learners) each row has exactly the base fields, even if its metadata records an approval.
        Opting in costs no queries: the details come from the row itself.
        """
        self.set_up_admin()
        self._spend(self.APPROVAL_METADATA)
        self._list(include_approval_details=None)  # The first JWT-authenticated request also updates the user record.
        with CaptureQueriesContext(connection) as default_queries:
            self._list(include_approval_details=None)

        with CaptureQueriesContext(connection) as queries:
            rows = self._list(include_approval_details=include_approval_details)

        assert len(queries) == len(default_queries)
        assert rows
        for row in rows:
            if expect_approval_details:
                assert list(row) == TransactionSerializer.Meta.fields + self.APPROVAL_FIELDS
            else:
                assert list(row) == TransactionSerializer.Meta.fields

    def test_budget_activity_query_with_split_funding(self):
        """
        The budget activity query (state, budget, paging, an unsupported ordering, and both opt-ins): the filters still
        apply, every row has both sets of fields, and a refunded approved spend keeps its approval beside its reversal.
        """
        self.set_up_admin()
        _, legs = self._create_split()  # leg 1 is in the primary budget
        approved = self._spend(self.APPROVAL_METADATA)
        refunded = self._spend(self.APPROVAL_METADATA)
        ReversalFactory(transaction=refunded, state=TransactionStateChoices.COMMITTED, quantity=-refunded.quantity)
        TransactionFactory(  # not committed: filtered out
            state=TransactionStateChoices.PENDING, ledger=self.primary_subsidy.ledger, quantity=-1500,
            subsidy_access_policy_uuid=self.primary_policy_uuid, metadata=self.APPROVAL_METADATA,
        )
        self._create_spend(  # another budget: filtered out
            self.primary_subsidy.ledger, -1500, self.secondary_policy_uuid, metadata=self.APPROVAL_METADATA,
        )

        rows = {row['uuid']: row for row in self._list(
            state='committed', subsidy_access_policy_uuid=str(self.primary_policy_uuid), page=1, page_size=25,
            ordering='-enrollment_date', include_split_funding='true',
        )}

        assert set(rows) == {str(legs[1].uuid), str(approved.uuid), str(refunded.uuid)}
        for row in rows.values():
            assert list(row) == TransactionSerializer.Meta.fields + ['split_funding'] + self.APPROVAL_FIELDS
        assert rows[str(legs[1].uuid)]['split_funding'] and rows[str(legs[1].uuid)]['approved_by'] is None
        for spend in (approved, refunded):
            row = rows[str(spend.uuid)]
            assert (row['approved_by'], row['approved_on'], row['split_funding']) == (
                self.APPROVER_EMAIL, self.APPROVED_ON, None,
            )
        assert rows[str(refunded.uuid)]['reversal'] is not None

    def test_learner_list_has_no_approval_details(self):
        """
        The learner-scoped v2 list shares the base view mixin but must keep the base serializer, even if asked, and
        the admin list refuses learners whatever the flag.
        """
        self.set_up_learner()
        spend = self._spend(self.APPROVAL_METADATA)

        url = reverse('api:v2:transaction-user-list', args=[self.primary_subsidy.uuid])
        response = self.client.get(url, {'include_approval_details': 'true'})

        assert response.status_code == status.HTTP_200_OK
        rows = response.json()['results']
        assert [row['uuid'] for row in rows] == [str(spend.uuid)]
        assert 'approved_by' not in rows[0]
        assert 'approved_on' not in rows[0]
        admin_url = reverse('api:v2:transaction-admin-list-create', args=[self.primary_subsidy.uuid])
        assert self.client.get(admin_url, {'include_approval_details': 'true'}).status_code == status.HTTP_403_FORBIDDEN

    def test_responses_match_the_documented_schema(self):
        """
        The admin list's OpenAPI schema documents the flag and the two fields as optional and nullable, since default
        rows omit them (drf-spectacular would mark read-only fields as required), and matches both kinds of response.
        """
        schema = SchemaGenerator().get_schema(request=None, public=True)
        components = schema['components']['schemas']
        operation = schema['paths']['/api/v2/subsidies/{subsidy_uuid}/admin/transactions/']['get']
        assert 'include_approval_details' in {parameter['name'] for parameter in operation['parameters']}
        page_ref = operation['responses']['200']['content']['application/json']['schema']['$ref']
        row_ref = components[page_ref.split('/')[-1]]['properties']['results']['items']['$ref']
        row_schema = components[row_ref.split('/')[-1]]
        for name in self.APPROVAL_FIELDS:
            assert name not in row_schema['required']
            assert row_schema['properties'][name]['nullable'] is True
        assert row_schema['properties']['approved_on']['format'] == 'date-time'

        self.set_up_admin()
        self._spend(self.APPROVAL_METADATA)
        self._spend()
        for row in self._list(include_approval_details=None) + self._list():
            assert set(row_schema['required']) <= set(row) <= set(row_schema['properties'])

    @mock.patch('enterprise_subsidy.apps.subsidy.models.is_geag_fulfillment', return_value=False)
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.enterprise_client")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.price_for_content", return_value=1000)
    @mock.patch("enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi.get_content_summary")
    @mock.patch("enterprise_subsidy.apps.subsidy.models.Subsidy.lms_user_client")
    def test_approval_sent_on_redemption_is_listed(
        self, mock_lms_user_client, mock_get_content_summary, _mock_price, mock_enterprise_client, _mock_is_geag,
    ):
        """
        End to end: approved_by and approved_on in the metadata of a transaction create request are stored in
        ``Transaction.metadata`` (not swallowed by a ledger function parameter) and come back from the list.
        """
        self.set_up_operator()
        mock_lms_user_client.return_value.best_effort_user_data.return_value = {'email': 'learner@example.com'}
        mock_enterprise_client.enroll.return_value = 'my-fulfillment-id'
        content_key = 'course-v1:edX+test+course.1'
        mock_get_content_summary.return_value = {
            'content_uuid': content_key,
            'content_key': content_key,
            'content_title': 'edX: Test Course 1',
            'source': 'edX',
            'mode': 'verified',
            'content_price': 1000,
            'geag_variant_id': None,
        }
        url = reverse('api:v2:transaction-admin-list-create', args=[self.primary_subsidy.uuid])

        response = self.client.post(url, {
            'lms_user_id': STATIC_LMS_USER_ID,
            'content_key': content_key,
            'subsidy_access_policy_uuid': str(self.primary_policy_uuid),
            'idempotency_key': 'approved-redemption-key',
            'metadata': self.APPROVAL_METADATA,
        })

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()['metadata'] == {}  # enterprise-access returns this response to the learner
        stored = Transaction.objects.get(idempotency_key='approved-redemption-key')
        assert stored.metadata == self.APPROVAL_METADATA
        row = next(row for row in self._list() if row['uuid'] == str(stored.uuid))
        assert (row['approved_by'], row['approved_on']) == (self.APPROVER_EMAIL, self.APPROVED_ON)
