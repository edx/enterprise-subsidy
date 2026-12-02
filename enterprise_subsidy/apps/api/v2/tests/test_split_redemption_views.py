"""
Tests for the split redemption endpoint, ``POST /api/v2/split-redemptions/`` (ENT-12422): route, authorization,
validation and error codes. Nothing may be written when a request is rejected.
"""
import uuid
from datetime import timedelta
from unittest import mock

import ddt
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from openedx_ledger.models import Ledger, Transaction, UnitChoices
from requests.exceptions import HTTPError
from rest_framework import status
from rest_framework.reverse import reverse

from enterprise_subsidy.apps.api.exceptions import ErrorCodes
from enterprise_subsidy.apps.api.v1.tests.mixins import STATIC_ENTERPRISE_UUID, APITestMixin
from enterprise_subsidy.apps.api.v2.serializers.split_redemptions import RESERVED_SPLIT_METADATA_KEYS
from enterprise_subsidy.apps.content_metadata.constants import ProductSources
from enterprise_subsidy.apps.subsidy.constants import ENTERPRISE_SUBSIDY_OPERATOR_ROLE, SYSTEM_ENTERPRISE_OPERATOR_ROLE
from enterprise_subsidy.apps.subsidy.tests.factories import USER_PASSWORD, SubsidyFactory, UserFactory
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentLeg, SplitEnrollmentRecord
from test_utils.utils import MockResponse

CONTENT_METADATA_API = 'enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi'
PRICE = 10000
LMS_USER_ID = 42
CONTENT_KEY = 'course-v1:edX+Demo+2026'
PRIMARY_POLICY_UUID = str(uuid.uuid4())
SECONDARY_POLICY_UUID = str(uuid.uuid4())
OTHER_CUSTOMER_UUID = str(uuid.uuid4())
# Tables a split redemption writes to, directly or through the ledger.
DOMAIN_TABLE_PREFIXES = ('openedx_ledger_', 'transaction_split', 'subsidy_')


def _set_leg(index, **changes):
    """
    Returns a body change that updates (or, with a None value, removes) fields of one leg.
    """
    def change(body):
        for key, value in changes.items():
            if value is None:
                body['legs'][index].pop(key)
            else:
                body['legs'][index][key] = value
    return change


def _set(**changes):
    """
    Returns a body change that updates (or, with a None value, removes) top-level fields.
    """
    def change(body):
        for key, value in changes.items():
            if value is None:
                body.pop(key)
            else:
                body[key] = value
    return change


@ddt.ddt
class SplitRedemptionCreateTests(APITestMixin):
    """
    Tests for ``SplitRedemptionCreate``.
    """

    def setUp(self):
        super().setUp()
        self.url = reverse('api:v2:split-redemption-create')
        self.primary = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID)
        self.secondary = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID)
        self.mock_get_course_price = self._patch(f'{CONTENT_METADATA_API}.get_course_price', return_value=PRICE)
        self.mock_get_product_source = self._patch(
            f'{CONTENT_METADATA_API}.get_product_source', return_value=ProductSources.EDX.value,
        )

    def _patch(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _body(self, change=None):
        body = {
            'lms_user_id': LMS_USER_ID,
            'content_key': CONTENT_KEY,
            'metadata': {'allow_late_enrollment': True},
            'legs': [
                {
                    'subsidy_uuid': str(self.primary.uuid),
                    'subsidy_access_policy_uuid': PRIMARY_POLICY_UUID,
                    'quantity': 6000,
                },
                {
                    'subsidy_uuid': str(self.secondary.uuid),
                    'subsidy_access_policy_uuid': SECONDARY_POLICY_UUID,
                    'quantity': 4000,
                },
            ],
        }
        if change:
            change(body)
        return body

    def _set_up_operator_for(self, *enterprise_uuids, jwt=True, database=True):
        """
        An operator for only the given customers, granted through the JWT, the database, or both.
        """
        self.desired_system_wide_role = SYSTEM_ENTERPRISE_OPERATOR_ROLE
        self.desired_feature_role = ENTERPRISE_SUBSIDY_OPERATOR_ROLE
        self.set_up_user_with_assignments(is_staff=True, enterprise_uuids=list(enterprise_uuids))
        if not jwt:
            self.remove_implicit_jwt_system_wide_role()
        if not database:
            self.remove_explicit_db_feature_role()

    def _post(self, body, **kwargs):
        """
        POSTs ``body`` and asserts nothing was written to the ledger, split or subsidy tables.
        """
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
        """
        Asserts the ``{"detail", "code"}`` error envelope.
        """
        assert response.status_code == status_code, response.content
        body = response.json()
        expected_keys = {'detail', 'code', 'canonical_price_cents'} if code == ErrorCodes.SPLIT_PRICE_MISMATCH else {
            'detail', 'code',
        }
        assert set(body) == expected_keys, body
        assert body['code'] == code
        assert detail_contains in body['detail'], body['detail']
        return body

    def _assert_forbidden(self, response):
        """
        The 403 is the same whatever the reason, so a caller can't tell a missing subsidy from another customer's.
        """
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json() == {'detail': 'Missing: subsidy.can_create_transactions', 'code': 'permission_denied'}

    def _assert_validated(self, response):
        """
        A request that passed every check: until ENT-12426 and ENT-12423 ship, it gets 501.
        """
        self._assert_error(response, status.HTTP_501_NOT_IMPLEMENTED, 'not_implemented')

    # Route and authentication.

    def test_get_is_405_with_the_error_envelope(self):
        self.set_up_operator()
        self._assert_error(self.client.get(self.url), status.HTTP_405_METHOD_NOT_ALLOWED, 'method_not_allowed')

    def test_unauthenticated_is_401_with_the_error_envelope(self):
        self._assert_error(self._post(self._body()), status.HTTP_401_UNAUTHORIZED, 'not_authenticated')

    def test_unsupported_media_type_is_415_with_the_error_envelope(self):
        self.set_up_operator()
        response = self._post('lms_user_id=42', content_type='text/plain', format=None)
        self._assert_error(response, status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, 'unsupported_media_type')

    # Authorization (AC 1).

    @ddt.data('set_up_learner', 'set_up_admin')
    def test_non_operator_of_the_customer_is_403(self, set_up):
        getattr(self, set_up)()
        self._assert_forbidden(self._post(self._body()))

    def test_operator_of_another_customer_is_403(self):
        self._set_up_operator_for(OTHER_CUSTOMER_UUID)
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
        """
        Mixed-customer legs, and legs naming a subsidy that doesn't exist, get the same 403 as a non-operator.
        """
        self.set_up_operator()
        secondary_uuid = self.secondary.uuid
        if case == 'other_customer':
            secondary_uuid = SubsidyFactory(enterprise_customer_uuid=OTHER_CUSTOMER_UUID).uuid
        elif case == 'unknown':
            secondary_uuid = uuid.uuid4()
        else:
            self.secondary.delete()
        self._assert_forbidden(self._post(self._body(_set_leg(1, subsidy_uuid=str(secondary_uuid)))))

    def test_superuser_is_still_denied_mixed_customer_legs(self):
        """
        Django grants superusers every permission whatever the context, so mixed customers must be denied explicitly.
        """
        superuser = UserFactory(is_staff=True, is_superuser=True)
        self.client.login(username=superuser.username, password=USER_PASSWORD)
        other_subsidy = SubsidyFactory(enterprise_customer_uuid=OTHER_CUSTOMER_UUID)

        self._assert_forbidden(self._post(self._body(_set_leg(1, subsidy_uuid=str(other_subsidy.uuid)))))
        self._assert_validated(self._post(self._body()))

    # Request body (AC 2, 6): 422 invalid_split_request.

    @ddt.data(
        {'change': _set(lms_user_id=None), 'message': 'lms_user_id: This field is required.'},
        {'change': _set(lms_user_id=0), 'message': 'lms_user_id: Ensure this value is greater than or equal to 1.'},
        {'change': _set(lms_user_id='abc'), 'message': 'lms_user_id: A valid integer is required.'},
        {'change': _set(lms_user_id=2 ** 31), 'message': 'lms_user_id: Ensure this value is less than or equal to'},
        {'change': _set(content_key=None), 'message': 'content_key: This field is required.'},
        {'change': _set(content_key=''), 'message': 'content_key: This field may not be blank.'},
        {'change': _set(content_key='x' * 256), 'message': 'content_key: Ensure this field has no more than 255'},
        {'change': _set(legs=None), 'message': 'legs: This field is required.'},
        {'change': _set(legs='leg'), 'message': 'legs: Expected a list of items'},
        {'change': _set(legs=[]), 'message': 'legs: Expected exactly 2 legs, got 0.'},
        {'change': lambda body: body['legs'].pop(), 'message': 'legs: Expected exactly 2 legs, got 1.'},
        {'change': lambda body: body['legs'].append(dict(body['legs'][1])), 'message': 'got 3.'},
        {
            'change': lambda body: body['legs'][1].update(subsidy_uuid=body['legs'][0]['subsidy_uuid']),
            'message': 'legs: Each leg must draw from a different subsidy.',
        },
        {
            'change': _set_leg(1, subsidy_access_policy_uuid=PRIMARY_POLICY_UUID),
            'message': 'legs: Each leg must be redeemed through a different subsidy access policy.',
        },
        {'change': _set_leg(0, quantity=0), 'message': 'legs[0].quantity: Ensure this value is greater than or'},
        {'change': _set_leg(1, quantity=-4000), 'message': 'legs[1].quantity: Ensure this value is greater than'},
        {'change': _set_leg(0, quantity=59.5), 'message': 'legs[0].quantity: A valid integer is required.'},
        {'change': _set_leg(0, quantity='6000 cents'), 'message': 'legs[0].quantity: A valid integer is required.'},
        {'change': _set_leg(0, quantity=True), 'message': 'legs[0].quantity: A valid integer is required.'},
        {'change': _set_leg(1, quantity=None), 'message': 'legs[1].quantity: This field is required.'},
        {'change': _set_leg(0, subsidy_uuid='not-a-uuid'), 'message': 'legs[0].subsidy_uuid: Must be a valid UUID.'},
        {'change': _set_leg(1, subsidy_uuid=None), 'message': 'legs[1].subsidy_uuid: This field is required.'},
        {
            'change': _set_leg(0, subsidy_access_policy_uuid=None),
            'message': 'legs[0].subsidy_access_policy_uuid: This field is required.',
        },
        {'change': _set(metadata=['a']), 'message': 'metadata: Expected a JSON object but got type "list".'},
        {'change': _set(metadata='a'), 'message': 'metadata: Expected a JSON object but got type "str".'},
        {'change': _set(metadata={'quantity': 1}), 'message': 'clash with ledger fields: quantity'},
        {'change': _set(metadata={'lms_user_id': 1, 'state': 'committed'}), 'message': 'lms_user_id, state'},
        {'change': _set(metadata={'split_record_uuid': 'x'}), 'message': 'split_record_uuid'},
    )
    @ddt.unpack
    def test_invalid_body_is_422_invalid_split_request(self, change, message):
        self.set_up_operator()
        response = self._post(self._body(change))
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST, detail_contains=message,
        )
        self.mock_get_course_price.assert_not_called()

    def test_body_that_is_not_a_json_object_is_422(self):
        self.set_up_operator()
        response = self._post([self._body()])
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST,
            detail_contains='Expected a dictionary',
        )

    def test_malformed_json_is_422(self):
        self.set_up_operator()
        response = self._post('{"lms_user_id": ', content_type='application/json', format=None)
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST,
            detail_contains='JSON parse error',
        )

    def test_body_is_checked_before_authorization(self):
        """
        The customer to authorize against comes from the legs, so an invalid body is a 422 even for a non-operator.
        """
        self.set_up_learner()
        response = self._post(self._body(_set(legs=[])))
        self._assert_error(response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST)

    def test_reserved_metadata_keys_cover_the_ledger_fields(self):
        assert {
            'idempotency_key', 'quantity', 'lms_user_id', 'lms_user_email', 'content_key', 'parent_content_key',
            'content_title', 'course_run_start_date', 'subsidy_access_policy_uuid', 'ledger', 'state',
            'split_record_uuid',
        } <= RESERVED_SPLIT_METADATA_KEYS

    @ddt.data(
        _set(metadata=None),
        lambda body: body.pop('metadata'),
        _set(metadata={}),
        _set(metadata={'allow_late_enrollment': True, 'geag_first_name': 'Ada'}),
        _set(lms_user_id=2 ** 31 - 1),  # the largest id the ledger can store
        _set(lms_user_id='42'),  # a numeric string is coerced, as on the single-budget endpoint
    )
    def test_other_valid_bodies(self, change):
        self.set_up_operator()
        self._assert_validated(self._post(self._body(change)))

    # Subsidies: units and activity.

    @ddt.data(0, 1)
    def test_non_usd_subsidy_is_invalid_split_request(self, leg_index):
        self.set_up_operator()
        seats_subsidy = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID, unit=UnitChoices.SEATS)
        response = self._post(self._body(_set_leg(leg_index, subsidy_uuid=str(seats_subsidy.uuid))))
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST,
            detail_contains=f'Subsidy {seats_subsidy.uuid} is in seats',
        )

    @ddt.data(
        {'leg_index': 0, 'starts_in_days': -10, 'ends_in_days': -1},  # expired
        {'leg_index': 1, 'starts_in_days': -10, 'ends_in_days': -1},
        {'leg_index': 1, 'starts_in_days': 1, 'ends_in_days': 10},  # not active yet
    )
    @ddt.unpack
    def test_inactive_subsidy_is_inactive_subsidy_creation_error(self, leg_index, starts_in_days, ends_in_days):
        self.set_up_operator()
        now = timezone.now()
        inactive = SubsidyFactory(
            enterprise_customer_uuid=STATIC_ENTERPRISE_UUID,
            active_datetime=now + timedelta(days=starts_in_days),
            expiration_datetime=now + timedelta(days=ends_in_days),
        )
        response = self._post(self._body(_set_leg(leg_index, subsidy_uuid=str(inactive.uuid))))
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INACTIVE_SUBSIDY_CREATION_ERROR,
            detail_contains=str(inactive.uuid),
        )

    def test_non_usd_is_reported_before_inactive(self):
        self.set_up_operator()
        now = timezone.now()
        inactive_seats = SubsidyFactory(
            enterprise_customer_uuid=STATIC_ENTERPRISE_UUID,
            unit=UnitChoices.SEATS,
            expiration_datetime=now - timedelta(days=1),
            active_datetime=now - timedelta(days=10),
        )
        response = self._post(self._body(_set_leg(1, subsidy_uuid=str(inactive_seats.uuid))))
        self._assert_error(response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST)

    # Content (AC 4).

    @ddt.data('mock_get_course_price', 'mock_get_product_source')
    def test_content_not_in_the_customers_catalog_is_content_not_found(self, catalog_call):
        self.set_up_operator()
        getattr(self, catalog_call).side_effect = HTTPError(response=MockResponse(None, status.HTTP_404_NOT_FOUND))
        response = self._post(self._body())
        self._assert_error(response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.CONTENT_NOT_FOUND)

    def test_catalog_outage_is_not_mistaken_for_a_validation_error(self):
        """
        A catalog error other than a 404 propagates (a 500), which enterprise-access treats as an unknown outcome.
        """
        self.set_up_operator()
        self.mock_get_product_source.side_effect = HTTPError(
            response=MockResponse(None, status.HTTP_503_SERVICE_UNAVAILABLE),
        )
        with self.assertRaises(HTTPError):
            self._post(self._body())

    def test_exec_ed_content_is_split_not_supported_for_content(self):
        self.set_up_operator()
        self.mock_get_product_source.return_value = ProductSources.TWOU.value
        response = self._post(self._body())
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT,
            detail_contains=CONTENT_KEY,
        )
        self.mock_get_product_source.assert_called_once_with(uuid.UUID(STATIC_ENTERPRISE_UUID), CONTENT_KEY)

    @ddt.data(
        {'code': ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT, 'exec_ed': True, 'mismatch': True},
        {'code': ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT, 'exec_ed': True, 'inactive': True},
        {'code': ErrorCodes.CONTENT_NOT_FOUND, 'not_in_catalog': True, 'inactive': True},
        {'code': ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT, 'unpriced': True, 'inactive': True},
        {'code': ErrorCodes.INACTIVE_SUBSIDY_CREATION_ERROR, 'inactive': True, 'mismatch': True},
    )
    @ddt.unpack
    def test_errors_not_to_retry_come_before_errors_that_re_plan(
        self, code, exec_ed=False, not_in_catalog=False, unpriced=False, inactive=False, mismatch=False,
    ):
        """
        enterprise-access re-plans once on inactive_subsidy_creation_error and split_price_mismatch. A request that
        can never succeed (Exec Ed, content outside the catalog) must say so first, so it doesn't cost a re-plan.
        """
        self.set_up_operator()
        if exec_ed:
            self.mock_get_product_source.return_value = ProductSources.TWOU.value
        if not_in_catalog:
            self.mock_get_course_price.side_effect = HTTPError(response=MockResponse(None, status.HTTP_404_NOT_FOUND))
        if unpriced:
            self.mock_get_course_price.return_value = 0
        if inactive:
            self.secondary.expiration_datetime = timezone.now() - timedelta(days=1)
            self.secondary.active_datetime = timezone.now() - timedelta(days=10)
            self.secondary.save()
        response = self._post(self._body(_set_leg(0, quantity=1) if mismatch else None))
        self._assert_error(response, status.HTTP_422_UNPROCESSABLE_ENTITY, code)

    # Price (AC 3).

    @ddt.data(
        {'quantities': (6000, 3999), 'total': 9999},
        {'quantities': (6000, 4001), 'total': 10001},
        {'quantities': (1, 1), 'total': 2},
    )
    @ddt.unpack
    def test_legs_not_summing_to_the_price_is_split_price_mismatch(self, quantities, total):
        self.set_up_operator()
        response = self._post(self._body(lambda body: [
            body['legs'][index].update(quantity=quantity) for index, quantity in enumerate(quantities)
        ]))
        body = self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.SPLIT_PRICE_MISMATCH,
            detail_contains=f'The legs sum to {total} cents, but the price of {CONTENT_KEY} is {PRICE} cents.',
        )
        assert body['canonical_price_cents'] == PRICE
        assert isinstance(body['canonical_price_cents'], int)
        self.mock_get_course_price.assert_called_once_with(uuid.UUID(STATIC_ENTERPRISE_UUID), CONTENT_KEY)

    @ddt.data(0, 1)
    def test_content_priced_below_two_cents_is_split_not_supported_for_content(self, price):
        """
        The catalog prices content it has no price for at 0 (``DEFAULT_CONTENT_PRICE``), and two legs of at least 1
        cent can't pay 0 or 1. Re-planning can't help, so this is final rather than a price mismatch.
        """
        self.set_up_operator()
        self.mock_get_course_price.return_value = price
        self._assert_error(
            self._post(self._body()), status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT,
            detail_contains=f'priced at {price} cents',
        )

    def test_content_priced_at_two_cents_can_be_split(self):
        self.set_up_operator()
        self.mock_get_course_price.return_value = 2
        self._assert_validated(self._post(self._body(lambda body: [leg.update(quantity=1) for leg in body['legs']])))

    def test_price_is_the_canonical_one_the_caller_cannot_override(self):
        """
        Extra fields, such as a single-budget redemption's ``requested_price_cents``, are ignored.
        """
        self.set_up_operator()
        response = self._post(self._body(_set(requested_price_cents=2)))
        self._assert_validated(response)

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

        request_ref = operation['requestBody']['content']['application/json']['schema']['$ref']
        request_schema = components[request_ref.split('/')[-1]]
        assert set(request_schema['required']) == {'lms_user_id', 'content_key', 'legs'}
        leg_schema = components[request_schema['properties']['legs']['items']['$ref'].split('/')[-1]]
        assert set(leg_schema['required']) == {'subsidy_uuid', 'subsidy_access_policy_uuid', 'quantity'}

        assert {'200', '201', '202', '403', '409', '422', '429', '501'} <= set(operation['responses'])
        created_ref = operation['responses']['201']['content']['application/json']['schema']['$ref']
        assert 'split_funding' in components[created_ref.split('/')[-1]]['properties']
        for error_status in ('403', '409', '422', '429', '501'):
            error_ref = operation['responses'][error_status]['content']['application/json']['schema']['$ref']
            error_schema = components[error_ref.split('/')[-1]]
            assert set(error_schema['required']) == {'detail', 'code'}
            assert error_schema['properties']['canonical_price_cents']['type'] == 'integer'
