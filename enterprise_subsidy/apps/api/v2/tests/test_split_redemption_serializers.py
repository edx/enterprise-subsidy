"""
Tests for the split redemption request contract (ENT-12422): the request serializer, its error formatting, and the
split redemption exceptions.
"""
import json
import uuid

import ddt
from django.test import SimpleTestCase
from rest_framework import status
from rest_framework.renderers import JSONRenderer

from enterprise_subsidy.apps.api.exceptions import (
    ErrorCodes,
    SplitPriceMismatchAPIException,
    SplitRedemptionAPIException
)
from enterprise_subsidy.apps.api.v2.serializers.split_redemptions import (
    RESERVED_SPLIT_METADATA_KEYS,
    SplitRedemptionRequestSerializer,
    format_validation_errors
)

PRIMARY_POLICY_UUID = str(uuid.uuid4())


def _body(change=None):
    body = {
        'lms_user_id': 42,
        'content_key': 'course-v1:edX+Demo+2026',
        'metadata': {'allow_late_enrollment': True},
        'legs': [
            {'subsidy_uuid': str(uuid.uuid4()), 'subsidy_access_policy_uuid': PRIMARY_POLICY_UUID, 'quantity': 6000},
            {'subsidy_uuid': str(uuid.uuid4()), 'subsidy_access_policy_uuid': str(uuid.uuid4()), 'quantity': 4000},
        ],
    }
    if change:
        change(body)
    return body


def _set(**changes):
    """
    Returns a body change that sets top-level fields, or removes those set to None.
    """
    def change(body):
        for key, value in changes.items():
            if value is None:
                body.pop(key)
            else:
                body[key] = value
    return change


def _set_leg(index, **changes):
    """
    Returns a body change that sets fields of one leg, or removes those set to None.
    """
    def change(body):
        _set(**changes)(body['legs'][index])
    return change


def _errors(body):
    serializer = SplitRedemptionRequestSerializer(data=body)
    assert not serializer.is_valid()
    return format_validation_errors(serializer.errors)


@ddt.ddt
class SplitRedemptionRequestSerializerTests(SimpleTestCase):
    """
    Tests for ``SplitRedemptionRequestSerializer`` and ``format_validation_errors``.
    """

    @ddt.data(
        (_set(lms_user_id=None), 'lms_user_id: This field is required.'),
        (_set(lms_user_id=0), 'lms_user_id: Ensure this value is greater than or equal to 1.'),
        (_set(lms_user_id='abc'), 'lms_user_id: A valid integer is required.'),
        (_set(lms_user_id=2 ** 31), 'lms_user_id: Ensure this value is less than or equal to 2147483647.'),
        (_set(content_key=None), 'content_key: This field is required.'),
        (_set(content_key=''), 'content_key: This field may not be blank.'),
        (_set(content_key='x' * 256), 'content_key: Ensure this field has no more than 255 characters.'),
        (_set(legs=None), 'legs: This field is required.'),
        (_set(legs='leg'), 'legs: Expected a list of items but got type "str".'),
        (_set(legs=[]), 'legs: Expected exactly 2 legs, got 0.'),
        (lambda body: body['legs'].pop(), 'legs: Expected exactly 2 legs, got 1.'),
        (lambda body: body['legs'].append(dict(body['legs'][1])), 'legs: Expected exactly 2 legs, got 3.'),
        (
            lambda body: body['legs'][1].update(subsidy_uuid=body['legs'][0]['subsidy_uuid']),
            'legs: Each leg must draw from a different subsidy.',
        ),
        (
            _set_leg(1, subsidy_access_policy_uuid=PRIMARY_POLICY_UUID),
            'legs: Each leg must be redeemed through a different subsidy access policy.',
        ),
        (_set_leg(0, quantity=0), 'legs[0].quantity: Ensure this value is greater than or equal to 1.'),
        (_set_leg(1, quantity=-4000), 'legs[1].quantity: Ensure this value is greater than or equal to 1.'),
        (_set_leg(0, quantity=59.5), 'legs[0].quantity: A valid integer is required.'),
        (_set_leg(0, quantity='6000 cents'), 'legs[0].quantity: A valid integer is required.'),
        (_set_leg(0, quantity=True), 'legs[0].quantity: A valid integer is required.'),
        (_set_leg(1, quantity=None), 'legs[1].quantity: This field is required.'),
        (_set_leg(0, subsidy_uuid='not-a-uuid'), 'legs[0].subsidy_uuid: Must be a valid UUID.'),
        (_set_leg(1, subsidy_uuid=None), 'legs[1].subsidy_uuid: This field is required.'),
        (_set_leg(0, subsidy_access_policy_uuid=None), 'legs[0].subsidy_access_policy_uuid: This field is required.'),
        (_set(metadata=['a']), 'metadata: Expected a JSON object but got type "list".'),
        (_set(metadata='a'), 'metadata: Expected a JSON object but got type "str".'),
        (_set(metadata={'quantity': 1}), 'metadata contains reserved key(s) that clash with ledger fields: quantity'),
        (_set(metadata={'lms_user_id': 1, 'state': 'x'}), 'clash with ledger fields: lms_user_id, state'),
        (_set(metadata={'split_record_uuid': 'x'}), 'clash with ledger fields: split_record_uuid'),
    )
    @ddt.unpack
    def test_invalid_body_names_each_field(self, change, message):
        assert message in _errors(_body(change))

    def test_errors_of_several_fields_are_joined(self):
        body = _body(lambda body: [body.pop('content_key'), body['legs'][1].update(quantity=0)])
        assert _errors(body) == (
            'content_key: This field is required.; legs[1].quantity: Ensure this value is greater than or equal to 1.'
        )

    @ddt.data(
        ({'legs': [{}, {'quantity': ['Bad.']}]}, 'legs[1].quantity: Bad.'),  # DRF's list-based ListSerializer errors
        ({'legs': [['Bad.']]}, 'legs[0]: Bad.'),
        ('Bad.', 'Bad.'),
        ({'legs': 'Bad.'}, 'legs: Bad.'),
    )
    @ddt.unpack
    def test_format_validation_errors_shapes(self, errors, expected):
        assert format_validation_errors(errors) == expected

    def test_a_body_that_is_not_a_json_object_is_invalid(self):
        assert _errors([_body()]) == 'Invalid data. Expected a dictionary, but got list.'

    @ddt.data(
        lambda body: body.update(metadata=None),  # explicit null (_set() would remove the key)
        lambda body: body.pop('metadata'),
        _set(metadata={}),
        _set(metadata={'allow_late_enrollment': True, 'geag_first_name': 'Ada'}),
        _set(lms_user_id=2 ** 31 - 1),  # the largest id the ledger can store
        _set(lms_user_id='42'),  # a numeric string is coerced, as on the single-budget endpoint
        _set(requested_price_cents=2),  # ignored: the caller can't override the price
    )
    def test_valid_body(self, change):
        serializer = SplitRedemptionRequestSerializer(data=_body(change))
        assert serializer.is_valid(), serializer.errors
        assert 'requested_price_cents' not in serializer.validated_data
        assert [leg['quantity'] for leg in serializer.validated_data['legs']] == [6000, 4000]
        assert isinstance(serializer.validated_data['legs'][0]['subsidy_uuid'], uuid.UUID)

    def test_reserved_metadata_keys_cover_the_ledger_fields(self):
        assert {
            'idempotency_key', 'quantity', 'lms_user_id', 'lms_user_email', 'content_key', 'parent_content_key',
            'content_title', 'course_run_start_date', 'subsidy_access_policy_uuid', 'ledger', 'state',
            'split_record_uuid',
        } <= RESERVED_SPLIT_METADATA_KEYS


class SplitRedemptionExceptionTests(SimpleTestCase):
    """
    Tests for the split redemption API exceptions.
    """

    def test_split_redemption_exception_defaults_to_invalid_split_request(self):
        exc = SplitRedemptionAPIException(detail='Bad legs.')
        assert exc.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert exc.detail == {'detail': 'Bad legs.', 'code': ErrorCodes.INVALID_SPLIT_REQUEST}

    def test_split_price_mismatch_renders_the_canonical_price_as_an_integer(self):
        """
        APIException turns every value of a dict detail into a string, so the price is set after it.
        """
        exc = SplitPriceMismatchAPIException(10000, detail='The legs sum to 9999 cents.')
        assert exc.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert json.loads(JSONRenderer().render(exc.detail)) == {
            'detail': 'The legs sum to 9999 cents.',
            'code': ErrorCodes.SPLIT_PRICE_MISMATCH,
            'canonical_price_cents': 10000,
        }
