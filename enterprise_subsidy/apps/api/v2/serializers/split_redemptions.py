"""
Request serializers for the split redemption endpoint, ``POST /api/v2/split-redemptions/``.

They check only what the request body alone can show. Checks that need the subsidies or the catalog run in the view,
after the caller is authorized, see ``enterprise_subsidy.apps.api.v2.views.split_redemption``.
"""
import openedx_ledger.api
from openedx_ledger.models import Transaction
from rest_framework import serializers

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
