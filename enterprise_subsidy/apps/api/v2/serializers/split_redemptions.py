"""
The contract of the split redemption endpoint, ``POST /api/v2/split-redemptions/``: its request and error
serializers and its documented responses.

The request serializers check only what the request body alone can show. Checks that need the subsidies or the
catalog run in the view, after the caller is authorized.
"""
import openedx_ledger.api
from drf_spectacular.utils import OpenApiResponse
from openedx_ledger.models import Transaction
from rest_framework import serializers, status
from rest_framework.settings import api_settings

from enterprise_subsidy.apps.api.v2.serializers.transactions import TransactionAdminSerializer
from enterprise_subsidy.apps.subsidy.models import Subsidy
from enterprise_subsidy.apps.transaction.utils import reserved_metadata_keys

# V1 funds an enrollment from exactly two subsidies (spec KD-2).
SPLIT_LEG_COUNT = 2

# The ledger ``Transaction`` and the ``SplitEnrollmentRecord`` store ``lms_user_id`` in a 32-bit IntegerField, so a
# larger id must be rejected here rather than fail when the split is written.
MAX_LMS_USER_ID = 2 ** 31 - 1

# Each leg's ledger transaction is created with the request's metadata, forwarded as ``**metadata`` through
# ``Subsidy.create_transaction()`` to ``openedx_ledger.api.create_transaction()``, and the split adds
# ``split_record_uuid`` to it. Keys that would collide with any of these are rejected.
RESERVED_SPLIT_METADATA_KEYS = reserved_metadata_keys(
    Subsidy.create_transaction,
    openedx_ledger.api.create_transaction,
) | {'split_record_uuid'}


class SplitRedemptionLegRequestSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    One leg of a split redemption: the amount one subsidy pays.
    """
    subsidy_uuid = serializers.UUIDField(help_text="The subsidy this leg draws from.")
    subsidy_access_policy_uuid = serializers.UUIDField(
        help_text="The subsidy access policy (budget) this leg is redeemed through.",
    )
    quantity = serializers.IntegerField(
        min_value=1,
        help_text="The amount this leg pays, in positive USD cents.",
    )


class SplitRedemptionRequestSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Request body of ``POST /api/v2/split-redemptions/``. There is no idempotency key: the enrollment (customer,
    learner, content) identifies a split (spec KD-15).
    """
    lms_user_id = serializers.IntegerField(
        min_value=1,
        max_value=MAX_LMS_USER_ID,
        help_text="The LMS user id of the learner to enroll.",
    )
    content_key = serializers.CharField(
        max_length=Transaction._meta.get_field('content_key').max_length,
        help_text="The course run to enroll the learner in.",
    )
    metadata = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Optional JSON object, copied to each leg's ledger transaction. Keys that clash with ledger fields are "
            "rejected: " + ", ".join(sorted(RESERVED_SPLIT_METADATA_KEYS)) + "."
        ),
    )
    legs = SplitRedemptionLegRequestSerializer(
        many=True,
        help_text=(
            f"Exactly {SPLIT_LEG_COUNT} legs, in draw order (the first is leg 1), each on a different subsidy of the "
            "same enterprise customer and through a different budget. Together they must equal the content's price."
        ),
    )

    def validate_metadata(self, value):
        """
        Ensures metadata is a JSON object whose keys don't clash with ledger fields.
        """
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError(f'Expected a JSON object but got type "{type(value).__name__}".')
        clashing_keys = sorted(set(value) & RESERVED_SPLIT_METADATA_KEYS)
        if clashing_keys:
            raise serializers.ValidationError(
                'metadata contains reserved key(s) that clash with ledger fields: ' + ', '.join(clashing_keys)
            )
        return value

    def validate_legs(self, legs):
        """
        Ensures there are exactly two legs, on different subsidies and through different budgets.

        A budget belongs to one subsidy, so two legs on different subsidies through the same budget is a caller bug.
        Accepting it would record one leg's spend against a budget whose subsidy doesn't hold it, where
        enterprise-access's spend limits wouldn't count it.
        """
        if len(legs) != SPLIT_LEG_COUNT:
            raise serializers.ValidationError(f'Expected exactly {SPLIT_LEG_COUNT} legs, got {len(legs)}.')
        if len({leg['subsidy_uuid'] for leg in legs}) != len(legs):
            raise serializers.ValidationError('Each leg must draw from a different subsidy.')
        if len({leg['subsidy_access_policy_uuid'] for leg in legs}) != len(legs):
            raise serializers.ValidationError('Each leg must be redeemed through a different subsidy access policy.')
        return legs


class SplitRedemptionErrorSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Documents the body of every error response from the split redemption endpoint in the API schema. It never
    serializes data.
    """
    detail = serializers.CharField(help_text="What was wrong with the request.")
    code = serializers.CharField(help_text="A stable code to branch on, such as invalid_split_request.")


class SplitRedemptionInProgressSerializer(SplitRedemptionErrorSerializer):  # pylint: disable=abstract-method
    """Documents the body of a 409: the error envelope, plus the in-progress redemption's ``transaction``."""
    transaction = TransactionAdminSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "The in-progress redemption's transaction (for a split, its leg 1), with split_funding, to poll until it "
            "settles. Null when a split's leg 1 doesn't exist yet."
        ),
    )


class SplitRedemptionValidationErrorSerializer(SplitRedemptionErrorSerializer):  # pylint: disable=abstract-method
    """Documents the body of a 422: the error envelope, plus ``canonical_price_cents`` with ``split_price_mismatch``."""
    canonical_price_cents = serializers.IntegerField(
        required=False,
        help_text="Only with split_price_mismatch: the price, in USD cents, that the legs must sum to.",
    )


# The endpoint's responses, for its API schema. Success returns the leg-1 transaction with ``split_funding``.
SPLIT_REDEMPTION_RESPONSES = {
    status.HTTP_201_CREATED: OpenApiResponse(
        TransactionAdminSerializer, description='Enrolled and charged: the leg-1 transaction.',
    ),
    status.HTTP_200_OK: OpenApiResponse(
        TransactionAdminSerializer,
        description=(
            'A committed redemption of this enrollment exists: its transaction (for a split, its leg 1). split_funding '
            'is null for a redemption from one subsidy.'
        ),
    ),
    status.HTTP_202_ACCEPTED: OpenApiResponse(
        TransactionAdminSerializer, description='The enrollment outcome is not known yet: the leg-1 transaction.',
    ),
    status.HTTP_403_FORBIDDEN: OpenApiResponse(
        SplitRedemptionErrorSerializer,
        description='permission_denied: not an operator for the one customer that owns both subsidies.',
    ),
    status.HTTP_409_CONFLICT: OpenApiResponse(
        SplitRedemptionInProgressSerializer,
        description=(
            'redemption_in_progress: a redemption of this content by this learner is in progress; poll its '
            'transaction.'
        ),
    ),
    status.HTTP_422_UNPROCESSABLE_ENTITY: OpenApiResponse(
        SplitRedemptionValidationErrorSerializer,
        description=(
            'Nothing is charged. code: invalid_split_request, content_not_found, split_not_supported_for_content, '
            'inactive_subsidy_creation_error, split_price_mismatch, split_leg_balance_exceeded or enrollment_error.'
        ),
    ),
    status.HTTP_429_TOO_MANY_REQUESTS: OpenApiResponse(
        SplitRedemptionErrorSerializer, description='ledger_lock_error: a leg\'s ledger is locked; retry.',
    ),
    status.HTTP_501_NOT_IMPLEMENTED: OpenApiResponse(
        SplitRedemptionErrorSerializer,
        description=(
            'not_implemented: valid, and no redemption of this enrollment exists, but not executed yet (until '
            'ENT-12423).'
        ),
    ),
}


def format_validation_errors(errors):
    """
    Returns a DRF ``serializer.errors`` structure as one line: ``'<field path>: <message>; ...'``. A list item's
    errors are keyed by its index, shown as ``legs[0]``.
    """
    return '; '.join(_error_messages(errors))


def _error_messages(errors, path=''):
    """
    Yields ``'<field path>: <message>'`` for every message in ``errors``.
    """
    if isinstance(errors, dict):
        for key, value in errors.items():
            if isinstance(key, int):
                child_path = f'{path}[{key}]'
            elif key == api_settings.NON_FIELD_ERRORS_KEY:
                child_path = path
            else:
                child_path = f'{path}.{key}' if path else str(key)
            yield from _error_messages(value, child_path)
    elif isinstance(errors, list):
        for index, value in enumerate(errors):
            if isinstance(value, (dict, list)):
                yield from _error_messages(value, f'{path}[{index}]')
            else:
                yield f'{path}: {value}' if path else str(value)
    else:
        yield f'{path}: {errors}' if path else str(errors)
