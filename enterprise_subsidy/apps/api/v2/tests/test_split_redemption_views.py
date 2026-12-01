"""
Tests for the split redemption endpoint, ``POST /api/v2/split-redemptions/`` (ENT-12422). Nothing may be written
when a request is rejected.
"""
import uuid

import ddt
from django.db import connection
from django.test.utils import CaptureQueriesContext
from drf_spectacular.generators import SchemaGenerator
from openedx_ledger.models import Ledger, Transaction
from rest_framework import status
from rest_framework.reverse import reverse

from enterprise_subsidy.apps.api.exceptions import ErrorCodes
from enterprise_subsidy.apps.api.v1.tests.mixins import STATIC_ENTERPRISE_UUID, APITestMixin
from enterprise_subsidy.apps.subsidy.constants import ENTERPRISE_SUBSIDY_OPERATOR_ROLE, SYSTEM_ENTERPRISE_OPERATOR_ROLE
from enterprise_subsidy.apps.subsidy.tests.factories import USER_PASSWORD, SubsidyFactory, UserFactory
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentLeg, SplitEnrollmentRecord

LMS_USER_ID = 42
CONTENT_KEY = 'course-v1:edX+Demo+2026'
OTHER_CUSTOMER_UUID = str(uuid.uuid4())
# Tables a split redemption writes to, directly or through the ledger.
DOMAIN_TABLE_PREFIXES = ('openedx_ledger_', 'transaction_split', 'subsidy_')


def _leg(index, **changes):
    """Returns a body change that updates fields of one leg."""
    return lambda body: body['legs'][index].update(changes)


@ddt.ddt
class SplitRedemptionCreateTests(APITestMixin):
    """Tests for ``SplitRedemptionCreate``."""

    def setUp(self):
        super().setUp()
        self.url = reverse('api:v2:split-redemption-create')
        self.primary = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID)
        self.secondary = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID)

    def _body(self, change=None):
        body = {
            'lms_user_id': LMS_USER_ID,
            'content_key': CONTENT_KEY,
            'metadata': {'allow_late_enrollment': True},
            'legs': [
                {'subsidy_uuid': str(subsidy.uuid), 'subsidy_access_policy_uuid': str(uuid.uuid4()), 'quantity': cents}
                for subsidy, cents in ((self.primary, 6000), (self.secondary, 4000))
            ],
        }
        if change:
            change(body)
        return body

    def _set_up_operator_for(self, *enterprise_uuids, jwt=True, database=True):
        """An operator for only the given customers, granted through the JWT, the database, or both."""
        self.desired_system_wide_role = SYSTEM_ENTERPRISE_OPERATOR_ROLE
        self.desired_feature_role = ENTERPRISE_SUBSIDY_OPERATOR_ROLE
        self.set_up_user_with_assignments(is_staff=True, enterprise_uuids=list(enterprise_uuids))
        if not jwt:
            self.remove_implicit_jwt_system_wide_role()
        if not database:
            self.remove_explicit_db_feature_role()

    def _post(self, body, **kwargs):
        """POSTs ``body`` and asserts nothing was written to the ledger, split or subsidy tables."""
        counts_before = self._row_counts()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(self.url, body, **{'format': 'json', **kwargs})
        domain_writes = [
            query['sql'] for query in queries.captured_queries
            if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
            and any(prefix in query['sql'] for prefix in DOMAIN_TABLE_PREFIXES)
        ]
        assert not domain_writes, domain_writes
        assert self._row_counts() == counts_before
        return response

    @staticmethod
    def _row_counts():
        return [model.objects.count() for model in (Transaction, Ledger, SplitEnrollmentRecord, SplitEnrollmentLeg)]

    def _assert_error(self, response, status_code, code, detail_contains=''):
        """Asserts the ``{"detail", "code"}`` error envelope."""
        assert response.status_code == status_code, response.content
        body = response.json()
        price_key = {'canonical_price_cents'} if code == ErrorCodes.SPLIT_PRICE_MISMATCH else set()
        assert set(body) == {'detail', 'code'} | price_key, body
        assert body['code'] == code
        assert detail_contains in body['detail'], body['detail']
        return body

    def _assert_forbidden(self, response):
        """The 403 is the same whatever the reason, so a caller can't tell a missing subsidy from another customer's."""
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json() == {'detail': 'Missing: subsidy.can_create_transactions', 'code': 'permission_denied'}

    def _assert_validated(self, response):
        """A request that passed every check: until ENT-12426 and ENT-12423 ship, it gets 501."""
        self._assert_error(response, status.HTTP_501_NOT_IMPLEMENTED, 'not_implemented')

    # Route and the error envelope (AC 6).

    def test_get_is_405_with_the_error_envelope(self):
        self.set_up_operator()
        self._assert_error(self.client.get(self.url), status.HTTP_405_METHOD_NOT_ALLOWED, 'method_not_allowed')

    def test_unauthenticated_is_401_with_the_error_envelope(self):
        self._assert_error(self._post(self._body()), status.HTTP_401_UNAUTHORIZED, 'not_authenticated')

    # Authorization (AC 1).

    @ddt.data(
        lambda test: test.set_up_learner(),
        lambda test: test.set_up_admin(),
        lambda test: test._set_up_operator_for(OTHER_CUSTOMER_UUID),  # pylint: disable=protected-access
    )
    def test_non_operator_of_the_customer_is_403(self, set_up):
        set_up(self)
        self._assert_forbidden(self._post(self._body()))

    @ddt.data(
        {'jwt': True, 'database': True},
        {'jwt': True, 'database': False},
        {'jwt': False, 'database': True},
    )
    @ddt.unpack
    def test_operator_of_the_customer_is_authorized(self, jwt, database):
        self._set_up_operator_for(STATIC_ENTERPRISE_UUID, jwt=jwt, database=database)
        self._assert_validated(self._post(self._body()))

    @ddt.data('other_customer', 'unknown', 'soft_deleted')
    def test_legs_without_one_existing_customer_are_403_even_for_a_global_operator(self, case):
        """Mixed-customer legs, and legs naming a subsidy that doesn't exist, get the same 403 as a non-operator."""
        self.set_up_operator()
        secondary_uuid = self.secondary.uuid
        if case == 'other_customer':
            secondary_uuid = SubsidyFactory(enterprise_customer_uuid=OTHER_CUSTOMER_UUID).uuid
        elif case == 'unknown':
            secondary_uuid = uuid.uuid4()
        else:
            self.secondary.delete()
        self._assert_forbidden(self._post(self._body(_leg(1, subsidy_uuid=str(secondary_uuid)))))

    def test_superuser_is_still_denied_mixed_customer_legs(self):
        """
        Django grants superusers every permission whatever the context, so mixed customers must be denied explicitly.
        """
        superuser = UserFactory(is_staff=True, is_superuser=True)
        self.client.login(username=superuser.username, password=USER_PASSWORD)
        other_subsidy = SubsidyFactory(enterprise_customer_uuid=OTHER_CUSTOMER_UUID)

        self._assert_forbidden(self._post(self._body(_leg(1, subsidy_uuid=str(other_subsidy.uuid)))))
        self._assert_validated(self._post(self._body()))

    # Request body (AC 2): 422 invalid_split_request. The serializer tests cover each rule.

    def test_invalid_body_is_422_naming_each_field(self):
        self.set_up_operator()
        response = self._post(self._body(lambda body: [body.pop('content_key'), body['legs'][1].update(quantity=0)]))
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST,
            detail_contains='content_key: This field is required.; legs[1].quantity: Ensure this value is greater',
        )

    def test_malformed_json_is_422_without_the_parsers_message(self):
        self.set_up_operator()
        response = self._post('{"lms_user_id": ', content_type='application/json', format=None)
        body = self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST,
            detail_contains='the body is not valid JSON',
        )
        assert 'Expecting' not in body['detail']

    def test_body_is_checked_before_authorization(self):
        """
        The customer to authorize against comes from the legs, so an invalid body is a 422 even for a non-operator.
        """
        self.set_up_learner()
        response = self._post(self._body(lambda body: body.update(legs=[])))
        self._assert_error(response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST)

    # A valid request.

    def test_valid_request_is_501_until_execution_ships(self):
        self.set_up_operator()
        with self.assertLogs('enterprise_subsidy.apps.api.v2.views.split_redemption', level='INFO') as logs:
            self._assert_validated(self._post(self._body()))
        assert 'Validated, but not executed yet' in logs.output[-1]

    # API schema (AC 7).

    def test_endpoint_is_documented_in_the_api_schema(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        operation = schema['paths']['/api/v2/split-redemptions/']['post']
        components = schema['components']['schemas']

        def component(ref):
            return components[ref.split('/')[-1]]

        request_schema = component(operation['requestBody']['content']['application/json']['schema']['$ref'])
        assert set(request_schema['required']) == {'lms_user_id', 'content_key', 'legs'}
        leg_schema = component(request_schema['properties']['legs']['items']['$ref'])
        assert set(leg_schema['required']) == {'subsidy_uuid', 'subsidy_access_policy_uuid', 'quantity'}

        responses = operation['responses']
        assert {'200', '201', '202', '403', '409', '422', '429', '501'} <= set(responses)
        assert 'split_funding' in component(responses['201']['content']['application/json']['schema']['$ref'])[
            'properties'
        ]
        for error_status in ('403', '409', '422', '429', '501'):
            error_schema = component(responses[error_status]['content']['application/json']['schema']['$ref'])
            assert set(error_schema['required']) == {'detail', 'code'}
            assert error_schema['properties']['canonical_price_cents']['type'] == 'integer'
