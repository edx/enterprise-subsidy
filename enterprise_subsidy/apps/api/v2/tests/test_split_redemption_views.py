"""
Tests for the split redemption endpoint, ``POST /api/v2/split-redemptions/``: validation (ENT-12422) and the duplicate
guard (ENT-12426). Nothing may be written when a request is rejected or the guard returns an existing redemption.
"""
import uuid
from datetime import timedelta
from unittest import mock

import ddt
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.http import Http404
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from edx_rest_framework_extensions.auth.jwt.cookies import jwt_cookie_name
from openedx_ledger.models import Ledger, Transaction, TransactionStateChoices, UnitChoices
from openedx_ledger.test_utils.factories import ReversalFactory, TransactionFactory
from requests.exceptions import HTTPError
from rest_framework import status
from rest_framework.reverse import reverse

from enterprise_subsidy.apps.api.exceptions import ErrorCodes
from enterprise_subsidy.apps.api.v1.tests.mixins import STATIC_ENTERPRISE_UUID, APITestMixin
from enterprise_subsidy.apps.api.v2.serializers.split_redemptions import SPLIT_REDEMPTION_RESPONSES
from enterprise_subsidy.apps.api.v2.serializers.transactions import TransactionAdminSerializer
from enterprise_subsidy.apps.api.v2.views.split_redemption import SplitRedemptionCreate
from enterprise_subsidy.apps.content_metadata.constants import ProductSources
from enterprise_subsidy.apps.subsidy.constants import ENTERPRISE_SUBSIDY_OPERATOR_ROLE, SYSTEM_ENTERPRISE_OPERATOR_ROLE
from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentLeg, SplitEnrollmentRecord, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.split_redemption import ExistingRedemption
from enterprise_subsidy.apps.transaction.tests.factories import SplitEnrollmentRecordFactory
from test_utils.utils import MockResponse

CONTENT_METADATA_API = 'enterprise_subsidy.apps.content_metadata.api.ContentMetadataApi'
NOT_FOUND = HTTPError(response=MockResponse(None, status.HTTP_404_NOT_FOUND))
PRICE = 10000
LMS_USER_ID = 42
CONTENT_KEY = 'course-v1:edX+Demo+2026'
OTHER_CUSTOMER_UUID = str(uuid.uuid4())
# Tables a split redemption writes to, directly or through the ledger.
DOMAIN_TABLE_PREFIXES = ('openedx_ledger_', 'transaction_split', 'subsidy_')
VIEW_LOGGER = 'enterprise_subsidy.apps.api.v2.views.split_redemption'
# Why a 403 was logged, for each reason the view denies.
NOT_AN_OPERATOR = f'not an operator for enterprise customer {STATIC_ENTERPRISE_UUID}'
MIXED_CUSTOMERS = (
    f'they belong to different enterprise customers {sorted([STATIC_ENTERPRISE_UUID, OTHER_CUSTOMER_UUID])}'
)
MISSING_SUBSIDY = 'a subsidy does not exist'
CREATED = TransactionStateChoices.CREATED
PENDING = TransactionStateChoices.PENDING
COMMITTED = TransactionStateChoices.COMMITTED
FAILED = TransactionStateChoices.FAILED
REVERSED = 'reversed'  # A committed transaction with a committed reversal.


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
        self.mock_get_course_price = self._patch('get_course_price', return_value=PRICE)
        self.mock_get_product_source = self._patch('get_product_source', return_value=ProductSources.EDX.value)

    def _patch(self, method, **kwargs):
        patcher = mock.patch(f'{CONTENT_METADATA_API}.{method}', **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _set_secondary_inactive(self):
        self.secondary.active_datetime = timezone.now() - timedelta(days=10)
        self.secondary.expiration_datetime = timezone.now() - timedelta(days=1)
        self.secondary.save()

    def _body(self, change=None):
        """A valid request body for the two subsidies, with ``change`` applied to it if given."""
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

    def _assert_error(self, response, status_code, code, detail_contains='', extra_keys=frozenset()):
        """Asserts the ``{"detail", "code"}`` error envelope, plus ``extra_keys``."""
        assert response.status_code == status_code, response.content
        body = response.json()
        price_key = {'canonical_price_cents'} if code == ErrorCodes.SPLIT_PRICE_MISMATCH else set()
        assert set(body) == {'detail', 'code'} | price_key | extra_keys, body
        assert body['code'] == code
        assert detail_contains in body['detail'], body['detail']
        return body

    def _assert_forbidden(self, response):
        """The 403 is the same whatever the reason, so a caller can't tell a missing subsidy from another customer's."""
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json() == {'detail': 'Missing: subsidy.can_create_transactions', 'code': 'permission_denied'}

    def _assert_denied_and_logged(self, body, reason):
        """POSTs ``body``, asserts the 403 and that the log names the caller, the subsidies requested and ``reason``."""
        with self.assertLogs(VIEW_LOGGER, level='INFO') as logs:
            self._assert_forbidden(self._post(body))
        subsidy_uuids = [leg['subsidy_uuid'] for leg in body['legs']]
        assert f'Denied user {self.user.id} for subsidies {subsidy_uuids}: {reason}.' in logs.output[-1], logs.output

    def _assert_validated(self, response):
        """A request that passed every check: until ENT-12426 and ENT-12423 ship, it gets 501."""
        self._assert_error(response, status.HTTP_501_NOT_IMPLEMENTED, 'not_implemented')

    # Route and the error envelope (AC 6).

    def test_get_is_405_with_the_error_envelope(self):
        self.set_up_operator()
        self._assert_error(self.client.get(self.url), status.HTTP_405_METHOD_NOT_ALLOWED, 'method_not_allowed')

    def test_unauthenticated_is_401_with_the_error_envelope(self):
        self._assert_error(self._post(self._body()), status.HTTP_401_UNAUTHORIZED, 'not_authenticated')

    def test_unsupported_content_type_is_415_with_the_error_envelope(self):
        self.set_up_operator()
        response = self._post('lms_user_id=42', content_type='text/plain', format=None)
        self._assert_error(response, status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, 'unsupported_media_type')

    @ddt.data(
        (Http404, status.HTTP_404_NOT_FOUND, 'not_found'),
        (PermissionDenied, status.HTTP_403_FORBIDDEN, 'permission_denied'),
    )
    @ddt.unpack
    def test_django_errors_get_the_error_envelope(self, django_exception, status_code, code):
        """DRF turns Django's Http404 and PermissionDenied into its own errors, without changing the view's ``exc``."""
        self.set_up_operator()
        with mock.patch.object(SplitRedemptionCreate, '_parse', side_effect=django_exception):
            self._assert_error(self._post(self._body()), status_code, code)

    # Authorization (AC 1).

    @ddt.data(
        lambda test: test.set_up_learner(),
        lambda test: test.set_up_admin(),
        lambda test: test._set_up_operator_for(OTHER_CUSTOMER_UUID),  # pylint: disable=protected-access
    )
    def test_non_operator_of_the_customer_is_403(self, set_up):
        set_up(self)
        self._assert_denied_and_logged(self._body(), NOT_AN_OPERATOR)

    @ddt.data(
        {'jwt': True, 'database': True},
        {'jwt': True, 'database': False},
        {'jwt': False, 'database': True},
    )
    @ddt.unpack
    def test_operator_of_the_customer_is_authorized(self, jwt, database):
        self._set_up_operator_for(STATIC_ENTERPRISE_UUID, jwt=jwt, database=database)
        self._assert_validated(self._post(self._body()))

    @ddt.data(('other_customer', MIXED_CUSTOMERS), ('unknown', MISSING_SUBSIDY), ('soft_deleted', MISSING_SUBSIDY))
    @ddt.unpack
    def test_legs_without_one_existing_customer_are_403_even_for_a_global_operator(self, case, reason):
        """Mixed-customer legs, and legs naming a subsidy that doesn't exist, get the same 403 as a non-operator."""
        self.set_up_operator()
        secondary_uuid = self.secondary.uuid
        if case == 'other_customer':
            secondary_uuid = SubsidyFactory(enterprise_customer_uuid=OTHER_CUSTOMER_UUID).uuid
        elif case == 'unknown':
            secondary_uuid = uuid.uuid4()
        else:
            self.secondary.delete()
        self._assert_denied_and_logged(self._body(_leg(1, subsidy_uuid=str(secondary_uuid))), reason)

    @ddt.data(True, False)
    def test_jwt_in_the_authorization_header_is_read_for_authorization(self, is_operator_of_the_customer):
        """
        enterprise-access sends its JWT in the Authorization header, with no cookie or session, and the operator role
        must be read from it.
        """
        self._set_up_operator_for(
            STATIC_ENTERPRISE_UUID if is_operator_of_the_customer else OTHER_CUSTOMER_UUID, database=False,
        )
        jwt = self.client.cookies[jwt_cookie_name()].value
        self.client.logout()  # Also clears the cookies.

        response = self._post(self._body(), HTTP_AUTHORIZATION=f'JWT {jwt}')

        if is_operator_of_the_customer:
            self._assert_validated(response)
        else:
            self._assert_forbidden(response)

    def _log_in_as_superuser(self):
        """A superuser with no operator role, in the JWT or the database."""
        self.set_up_user(is_staff=True)
        self.user.is_superuser = True
        self.user.save()

    def test_superuser_is_still_denied_mixed_customer_legs(self):
        """
        Django grants superusers every permission whatever the context, so mixed customers must be denied explicitly.
        """
        self._log_in_as_superuser()
        other_subsidy = SubsidyFactory(enterprise_customer_uuid=OTHER_CUSTOMER_UUID)
        self._assert_denied_and_logged(self._body(_leg(1, subsidy_uuid=str(other_subsidy.uuid))), MIXED_CUSTOMERS)

    def test_superuser_is_authorized_for_legs_of_one_customer(self):
        """Deliberate, as on this service's other operator endpoints: a superuser needs no operator role."""
        self._log_in_as_superuser()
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

    # Subsidies: units and activity.

    @ddt.data(0, 1)
    def test_non_usd_subsidy_is_invalid_split_request(self, leg_index):
        self.set_up_operator()
        seats_subsidy = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID, unit=UnitChoices.SEATS)
        response = self._post(self._body(_leg(leg_index, subsidy_uuid=str(seats_subsidy.uuid))))
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INVALID_SPLIT_REQUEST,
            detail_contains=f'Subsidy {seats_subsidy.uuid} is in seats',
        )

    @ddt.data((0, -10, -1), (1, -10, -1), (1, 1, 10))  # (leg, starts in days, ends in days): expired, not yet active
    @ddt.unpack
    def test_inactive_subsidy_is_inactive_subsidy_creation_error(self, leg_index, starts_in_days, ends_in_days):
        self.set_up_operator()
        inactive = SubsidyFactory(
            enterprise_customer_uuid=STATIC_ENTERPRISE_UUID,
            active_datetime=timezone.now() + timedelta(days=starts_in_days),
            expiration_datetime=timezone.now() + timedelta(days=ends_in_days),
        )
        response = self._post(self._body(_leg(leg_index, subsidy_uuid=str(inactive.uuid))))
        self._assert_error(
            response, status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.INACTIVE_SUBSIDY_CREATION_ERROR,
            detail_contains=str(inactive.uuid),
        )

    # Content (AC 4).

    @ddt.data('mock_get_course_price', 'mock_get_product_source')
    def test_content_outside_the_customers_catalog_is_content_not_found(self, catalog_call):
        self.set_up_operator()
        getattr(self, catalog_call).side_effect = NOT_FOUND
        self._assert_error(
            self._post(self._body()), status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.CONTENT_NOT_FOUND,
            detail_contains=f'{CONTENT_KEY} is not in any catalog of this customer.',
        )

    def test_catalog_outage_is_not_mistaken_for_a_validation_error(self):
        """A catalog error other than a 404 propagates (a 500): enterprise-access treats it as an unknown outcome."""
        self.set_up_operator()
        self.mock_get_product_source.side_effect = HTTPError(response=MockResponse(None, status.HTTP_502_BAD_GATEWAY))
        with self.assertRaises(HTTPError):
            self._post(self._body())

    def test_exec_ed_content_is_split_not_supported_for_content(self):
        self.set_up_operator()
        self.mock_get_product_source.return_value = ProductSources.TWOU.value
        self._assert_error(
            self._post(self._body()), status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT,
            detail_contains=CONTENT_KEY,
        )
        self.mock_get_product_source.assert_called_once_with(uuid.UUID(STATIC_ENTERPRISE_UUID), CONTENT_KEY)

    @ddt.data(0, 1)
    def test_content_priced_below_two_cents_is_split_not_supported_for_content(self, price):
        """
        The catalog prices content it has no price for at 0, and two legs of at least 1 cent can't pay 0 or 1.
        Re-planning can't help, so this is final rather than a price mismatch.
        """
        self.set_up_operator()
        self.mock_get_course_price.return_value = price
        self._assert_error(
            self._post(self._body()), status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT,
            detail_contains=f'priced at {price} cents',
        )

    # Price (AC 3).

    @ddt.data(((6000, 3999), 9999), ((6000, 4001), 10001), ((1, 1), 2))
    @ddt.unpack
    def test_legs_not_summing_to_the_price_is_split_price_mismatch(self, quantities, total):
        self.set_up_operator()
        body = self._body(lambda body: [leg.update(quantity=q) for leg, q in zip(body['legs'], quantities)])
        response_body = self._assert_error(
            self._post(body), status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCodes.SPLIT_PRICE_MISMATCH,
            detail_contains=f'The legs sum to {total} cents, but the price of {CONTENT_KEY} is {PRICE} cents.',
        )
        assert response_body['canonical_price_cents'] == PRICE
        self.mock_get_course_price.assert_called_once_with(uuid.UUID(STATIC_ENTERPRISE_UUID), CONTENT_KEY)

    def test_content_priced_at_two_cents_can_be_split(self):
        self.set_up_operator()
        self.mock_get_course_price.return_value = 2
        self._assert_validated(self._post(self._body(lambda body: [leg.update(quantity=1) for leg in body['legs']])))

    # Order: errors not to retry come before errors that re-plan.

    @ddt.data(
        (ErrorCodes.INVALID_SPLIT_REQUEST, {'non_usd': True, 'inactive': True}),
        (ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT, {'exec_ed': True, 'mismatch': True}),
        (ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT, {'exec_ed': True, 'inactive': True}),
        (ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT, {'unpriced': True, 'inactive': True}),
        (ErrorCodes.CONTENT_NOT_FOUND, {'not_in_catalog': True, 'inactive': True}),
        (ErrorCodes.INACTIVE_SUBSIDY_CREATION_ERROR, {'inactive': True, 'mismatch': True}),
    )
    @ddt.unpack
    def test_errors_not_to_retry_come_before_errors_that_re_plan(self, code, problems):
        """
        enterprise-access re-plans once on inactive_subsidy_creation_error and split_price_mismatch. A request that
        can never succeed must say so first, so it doesn't cost a re-plan.
        """
        self.set_up_operator()
        if problems.get('non_usd'):
            self.secondary.unit = UnitChoices.SEATS
            self.secondary.save()
        if problems.get('exec_ed'):
            self.mock_get_product_source.return_value = ProductSources.TWOU.value
        if problems.get('unpriced'):
            self.mock_get_course_price.return_value = 0
        if problems.get('not_in_catalog'):
            self.mock_get_course_price.side_effect = NOT_FOUND
        if problems.get('inactive'):
            self._set_secondary_inactive()
        response = self._post(self._body(_leg(0, quantity=1) if problems.get('mismatch') else None))
        self._assert_error(response, status.HTTP_422_UNPROCESSABLE_ENTITY, code)

    # A valid request.

    def test_valid_request_is_501_until_execution_ships(self):
        self.set_up_operator()
        with self.assertLogs('enterprise_subsidy.apps.api.v2.views.split_redemption', level='INFO') as logs:
            self._assert_validated(self._post(self._body()))
        assert 'Validated, but not executed yet' in logs.output[-1]

    # The duplicate guard (ENT-12426): an existing redemption of the enrollment is returned, and nothing is written.

    def make_redemption(self, subsidy, state, lms_user_id=LMS_USER_ID):
        """A ledger transaction of the requested content in ``subsidy``. REVERSED adds a committed reversal."""
        ledger_transaction = TransactionFactory(
            ledger=subsidy.ledger, lms_user_id=lms_user_id, content_key=CONTENT_KEY,
            state=COMMITTED if state == REVERSED else state,
        )
        if state == REVERSED:
            ReversalFactory(transaction=ledger_transaction)
        return ledger_transaction

    def make_split(self, record_state, leg_states):
        """A split of the requested enrollment, funded by the two subsidies; returns its leg transactions."""
        record = SplitEnrollmentRecordFactory(
            enterprise_customer_uuid=STATIC_ENTERPRISE_UUID, lms_user_id=LMS_USER_ID, content_key=CONTENT_KEY,
            state=record_state, total_quantity=-PRICE,
        )
        legs = [
            self.make_redemption(subsidy, state) for subsidy, state in zip((self.primary, self.secondary), leg_states)
        ]
        for leg_order, ledger_transaction in enumerate(legs, start=1):
            record.legs.create(leg_order=leg_order, transaction=ledger_transaction)
        return legs

    def _assert_existing(self, response, status_code, ledger_transaction):
        """Asserts the transaction in the ``TransactionAdminSerializer`` shape, as the body or, for a 409, in it."""
        if status_code == status.HTTP_409_CONFLICT:
            body = self._assert_error(
                response, status_code, ErrorCodes.REDEMPTION_IN_PROGRESS, detail_contains=str(ledger_transaction.uuid),
                extra_keys={'transaction'},
            )
            transaction_data = body['transaction']
        else:
            assert response.status_code == status_code, response.content
            transaction_data = response.json()
        assert set(transaction_data) == set(TransactionAdminSerializer.Meta.fields)
        assert transaction_data['uuid'] == str(ledger_transaction.uuid)
        return transaction_data

    @ddt.data(
        # The other request has created its transaction, but not enrolled yet.
        {'state': CREATED},
        # The other request is enrolling.
        {'state': PENDING},
    )
    @ddt.unpack
    def test_redemption_in_progress_is_409_with_its_transaction(self, state):
        self.set_up_operator()
        third_subsidy = SubsidyFactory(enterprise_customer_uuid=STATIC_ENTERPRISE_UUID)  # Any of the customer's.
        in_progress = self.make_redemption(third_subsidy, state)

        transaction_data = self._assert_existing(self._post(self._body()), status.HTTP_409_CONFLICT, in_progress)

        assert transaction_data['state'] == state
        assert transaction_data['split_funding'] is None

    def test_committed_redemption_is_200_with_it(self):
        self.set_up_operator()
        committed = self.make_redemption(self.secondary, COMMITTED)

        transaction_data = self._assert_existing(self._post(self._body()), status.HTTP_200_OK, committed)

        assert transaction_data['split_funding'] is None

    def test_committed_split_is_200_with_its_leg_1_on_every_replay(self):
        """Replaying the request returns the same split, and writes nothing (``_post`` checks)."""
        self.set_up_operator()
        leg_1, leg_2 = self.make_split(SplitEnrollmentStates.COMMITTED, (COMMITTED, COMMITTED))

        responses = [self._post(self._body()) for _ in range(2)]

        transaction_data = self._assert_existing(responses[0], status.HTTP_200_OK, leg_1)
        assert responses[1].json() == transaction_data
        assert transaction_data['split_funding']['state'] == SplitEnrollmentStates.COMMITTED
        assert [leg['transaction_uuid'] for leg in transaction_data['split_funding']['legs']] == [
            str(leg_1.uuid), str(leg_2.uuid),
        ]

    @ddt.data(
        # Leg 1 committed, but leg 2's commit failed: leg 2 is in progress.
        {'record_state': SplitEnrollmentStates.PENDING, 'leg_states': (COMMITTED, PENDING)},
        # Being refunded: both legs are still committed, but the split is no longer a done redemption.
        {'record_state': SplitEnrollmentStates.REVERSING, 'leg_states': (COMMITTED, COMMITTED)},
    )
    @ddt.unpack
    def test_split_in_progress_is_409_with_its_leg_1(self, record_state, leg_states):
        """A split that isn't committed is in progress, and the split's leg 1 is returned."""
        self.set_up_operator()
        leg_1, _ = self.make_split(record_state, leg_states)

        transaction_data = self._assert_existing(self._post(self._body()), status.HTTP_409_CONFLICT, leg_1)

        assert transaction_data['split_funding']['state'] == record_state

    def test_split_in_progress_without_leg_1_is_409_with_a_null_transaction(self):
        """ENT-12423 returns a claim conflict with a split that has no legs yet the same way."""
        self.set_up_operator()
        with mock.patch(
            'enterprise_subsidy.apps.api.v2.views.split_redemption.find_existing_redemption',
            return_value=ExistingRedemption(None, in_progress=True),
        ):
            body = self._assert_error(
                self._post(self._body()), status.HTTP_409_CONFLICT, ErrorCodes.REDEMPTION_IN_PROGRESS,
                extra_keys={'transaction'},
            )
        assert body['transaction'] is None

    @ddt.data(
        # A redemption from one subsidy that failed.
        {'set_up': lambda test: test.make_redemption(test.primary, FAILED)},
        # A redemption from one subsidy that was refunded.
        {'set_up': lambda test: test.make_redemption(test.primary, REVERSED)},
        # A split that failed.
        {'set_up': lambda test: test.make_split(SplitEnrollmentStates.FAILED, (FAILED, FAILED))},
        # A split that was refunded.
        {'set_up': lambda test: test.make_split(SplitEnrollmentStates.REVERSED, (REVERSED, REVERSED))},
    )
    @ddt.unpack
    def test_failed_or_refunded_redemption_does_not_block_a_new_attempt(self, set_up):
        self.set_up_operator()
        set_up(self)

        self._assert_validated(self._post(self._body()))

    @ddt.data(
        # Another learner's, in one of this customer's ledgers.
        {'enterprise_customer_uuid': STATIC_ENTERPRISE_UUID, 'lms_user_id': LMS_USER_ID + 1},
        # This learner's, in another customer's ledger.
        {'enterprise_customer_uuid': OTHER_CUSTOMER_UUID, 'lms_user_id': LMS_USER_ID},
    )
    @ddt.unpack
    def test_only_the_requesting_learners_redemptions_in_the_customers_ledgers_count(
        self, enterprise_customer_uuid, lms_user_id,
    ):
        self.set_up_operator()
        subsidy = SubsidyFactory(enterprise_customer_uuid=enterprise_customer_uuid)
        self.make_redemption(subsidy, PENDING, lms_user_id=lms_user_id)

        self._assert_validated(self._post(self._body()))

    # API schema (AC 7).

    def test_endpoint_is_documented_in_the_api_schema(self):
        """The route publishes the request serializer and the documented responses of the contract."""
        schema = SchemaGenerator().get_schema(request=None, public=True)
        operation = schema['paths']['/api/v2/split-redemptions/']['post']
        components = schema['components']['schemas']

        def component(ref):
            return components[ref.split('/')[-1]]

        request_schema = component(operation['requestBody']['content']['application/json']['schema']['$ref'])
        assert set(request_schema['required']) == {'lms_user_id', 'content_key', 'legs'}
        leg_schema = component(request_schema['properties']['legs']['items']['$ref'])
        assert set(leg_schema['required']) == {'subsidy_uuid', 'subsidy_access_policy_uuid', 'quantity'}

        # Compared with the contract's response map, so this checks the route publishes it, whatever it holds.
        responses = operation['responses']
        assert set(responses) == {str(status_code) for status_code in SPLIT_REDEMPTION_RESPONSES}
        for status_code in SPLIT_REDEMPTION_RESPONSES:
            response_schema = component(responses[str(status_code)]['content']['application/json']['schema']['$ref'])
            if status.is_success(status_code):
                assert 'split_funding' in response_schema['properties']
                continue
            assert set(response_schema['required']) == {'detail', 'code'}
            # Only a 422 can be a split_price_mismatch.
            is_unprocessable = status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
            assert ('canonical_price_cents' in response_schema['properties']) == is_unprocessable

    def test_409_documents_the_in_progress_transaction(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        response_ref = schema['paths']['/api/v2/split-redemptions/']['post']['responses']['409']
        component = schema['components']['schemas'][
            response_ref['content']['application/json']['schema']['$ref'].split('/')[-1]
        ]
        assert set(component['required']) == {'detail', 'code'}
        assert 'transaction' in component['properties']
