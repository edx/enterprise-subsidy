"""
V2 transaction serializers for the enterprise-subsidy API.
"""
import logging

from django.db.models import Prefetch
from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from enterprise_subsidy.apps.api.v1.serializers import TransactionSerializer
from enterprise_subsidy.apps.transaction.constants import APPROVED_BY_METADATA_KEY, APPROVED_ON_METADATA_KEY
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentLeg, SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.utils import is_transaction_reversed

logger = logging.getLogger(__name__)


def _leg_subsidy(leg):
    """
    Return the subsidy whose ledger holds ``leg``'s transaction, or None if the ledger has no subsidy.
    """
    ledger = leg.transaction.ledger
    return getattr(ledger, 'subsidy', None) if ledger else None


class SplitFundingLegSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Read-only representation of one leg of a split-funded enrollment. Every value but ``leg_order`` is read from the
    leg's ledger Transaction.
    """
    leg_order = serializers.IntegerField(read_only=True, help_text="1 = the primary leg, drawn first.")
    transaction_uuid = serializers.UUIDField(
        source='transaction.uuid',
        read_only=True,
        help_text="The ledger transaction that pays this leg.",
    )
    subsidy_uuid = serializers.SerializerMethodField(help_text="The subsidy this leg draws from.")
    subsidy_access_policy_uuid = serializers.UUIDField(
        source='transaction.subsidy_access_policy_uuid',
        read_only=True,
        allow_null=True,
        help_text="The subsidy access policy (budget) this leg was redeemed through.",
    )
    quantity = serializers.IntegerField(
        source='transaction.quantity',
        read_only=True,
        help_text="This leg's ledger quantity, with its ledger sign (spend is negative USD cents).",
    )
    reversed = serializers.SerializerMethodField(help_text="Whether this leg's transaction has a committed reversal.")

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_subsidy_uuid(self, leg) -> str | None:
        subsidy = _leg_subsidy(leg)
        return str(subsidy.uuid) if subsidy else None

    @extend_schema_field(serializers.BooleanField)
    def get_reversed(self, leg) -> bool:
        return is_transaction_reversed(leg.transaction)


class SplitFundingSerializer(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Read-only representation of a SplitEnrollmentRecord: one enrollment funded by more than one subsidy.
    """
    split_record_uuid = serializers.UUIDField(source='uuid', read_only=True)
    # A CharField, not a ChoiceField: a second ``state`` enum would make drf-spectacular rename the ledger's
    # ``StateEnum`` in the published schema.
    state = serializers.CharField(
        read_only=True,
        help_text=f"The split record's stored state: one of {', '.join(SplitEnrollmentStates.values)}.",
    )
    total_quantity = serializers.IntegerField(
        read_only=True,
        help_text=(
            "The split's total price in negative USD cents, as stored on the split record. A pending or failed split "
            "may have fewer legs than planned, so don't assume this equals the sum of the legs' quantities."
        ),
    )
    legs = serializers.SerializerMethodField(help_text="Every leg of the split, in leg order.")

    @extend_schema_field(SplitFundingLegSerializer(many=True))
    def get_legs(self, record) -> list:
        """
        Sorted in Python: ``legs.all()`` reads the prefetch cache, where ``order_by()`` would query again.
        """
        legs = sorted(record.legs.all(), key=lambda leg: leg.leg_order)
        return SplitFundingLegSerializer(legs, many=True, context=self.context).data


class TransactionAdminSerializer(TransactionSerializer):
    """
    Admin-only Transaction serializer, used by the v2 admin transaction list when a request opts in with
    ``?include_split_funding=true``.  Adds ``split_funding``.

    Never use this from a learner-readable endpoint, or by default on an endpoint whose results reach learners (the
    admin list's do, through enterprise-access's can-redeem): ``split_funding`` exposes the other subsidies, budgets
    and transactions that fund the enrollment (spec KD-13, KD-14).  Serialize a queryset optimized with
    ``optimize_queryset()``, or each row costs extra queries.
    """
    split_funding = serializers.SerializerMethodField(
        help_text=(
            "For a split-funded enrollment, the split record and every leg that funds it, in leg order. "
            "Null for a transaction funded by one subsidy."
        ),
    )

    class Meta(TransactionSerializer.Meta):
        """
        Meta class for TransactionAdminSerializer.
        """
        fields = TransactionSerializer.Meta.fields + ['split_funding']

    @staticmethod
    def optimize_queryset(queryset):
        """
        Load everything ``split_funding`` reads in a constant number of queries: the row's split leg and record
        (joined), and one query for all sibling legs with their transactions, subsidies and reversals.
        """
        return queryset.select_related(
            'split_leg__split_record',
        ).prefetch_related(
            Prefetch(
                'split_leg__split_record__legs',
                queryset=SplitEnrollmentLeg.objects.select_related(
                    'transaction__ledger__subsidy',
                    'transaction__reversal',
                ),
            ),
        )

    @extend_schema_field(SplitFundingSerializer(allow_null=True))
    def get_split_funding(self, obj) -> dict | None:
        """
        The split this transaction is a leg of, or None. A missing reverse one-to-one raises
        ``RelatedObjectDoesNotExist`` (an AttributeError), which ``getattr`` turns into None. Also None, with an error
        logged, if any leg's subsidy belongs to a different customer than the split record.
        """
        split_leg = getattr(obj, 'split_leg', None)
        if split_leg is None:
            return None
        record = split_leg.split_record
        # Every leg must belong to the record's customer, or this would show another customer's subsidies, budgets
        # and amounts. Nothing in the database enforces it, so check here. The subsidies are prefetched: no queries.
        leg_customer_uuids = {
            getattr(_leg_subsidy(leg), 'enterprise_customer_uuid', None) for leg in record.legs.all()
        }
        if leg_customer_uuids != {record.enterprise_customer_uuid}:
            logger.error(
                'Split enrollment %s has a leg outside its enterprise customer %s; withholding split_funding from '
                'transaction %s.',
                record.uuid,
                record.enterprise_customer_uuid,
                obj.uuid,
            )
            return None
        return SplitFundingSerializer(record, context=self.context).data


class ApprovalDetailsSerializerMixin(serializers.Serializer):  # pylint: disable=abstract-method
    """
    Adds ``approved_by`` and ``approved_on``, which the redeeming caller records in ``Transaction.metadata`` when the
    spend came from an approved request. Metadata is free-form, so a missing or wrongly typed value is returned as null
    instead of failing the row. Reads only the row itself: no extra queries.
    """
    approved_by = serializers.SerializerMethodField(
        help_text="Email of the admin who approved the request this spend came from. Null if it wasn't request-based.",
    )
    approved_on = serializers.SerializerMethodField(
        help_text="When the request this spend came from was approved. Null if it wasn't request-based.",
    )

    @staticmethod
    def _metadata_value(obj, key):
        metadata = obj.metadata
        return metadata.get(key) if isinstance(metadata, dict) else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_approved_by(self, obj) -> str | None:
        """
        The stored approver email, or None if it is missing or not a non-empty string.
        """
        value = self._metadata_value(obj, APPROVED_BY_METADATA_KEY)
        return value if isinstance(value, str) and value else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_approved_on(self, obj) -> str | None:
        """
        The stored ISO 8601 string, normalized like ``created`` and ``modified`` (UTC, ``Z`` suffix; a timestamp with
        no offset is read as UTC). Anything that isn't a valid timestamp is null.
        """
        value = self._metadata_value(obj, APPROVED_ON_METADATA_KEY)
        if not isinstance(value, str):
            return None
        try:  # parse_datetime() returns None for a malformed value, and to_representation() maps that to None
            return serializers.DateTimeField().to_representation(parse_datetime(value))
        except (ValueError, serializers.ValidationError):
            # Not a real date (e.g. month 13), or one DRF rejects as out of range once converted to UTC
            # (e.g. 0001-01-01T00:00:00+05:00). Either way, don't fail the whole page.
            return None


class TransactionApprovalSerializer(ApprovalDetailsSerializerMixin, TransactionSerializer):
    """
    Admin-only Transaction serializer, used by the v2 admin transaction list when a request opts in with
    ``?include_approval_details=true``.  Adds ``approved_by`` and ``approved_on``.

    Opt-in for the same reason as ``split_funding``: enterprise-access's can-redeem reads this list and returns the
    transactions to learners, who must not see an admin's email.
    """
    class Meta(TransactionSerializer.Meta):
        """
        Meta class for TransactionApprovalSerializer.
        """
        fields = TransactionSerializer.Meta.fields + ['approved_by', 'approved_on']


class TransactionAdminApprovalSerializer(ApprovalDetailsSerializerMixin, TransactionAdminSerializer):
    """
    For a request that opts in to both ``split_funding`` and the approval details.
    """
    class Meta(TransactionAdminSerializer.Meta):
        """
        Meta class for TransactionAdminApprovalSerializer.
        """
        fields = TransactionAdminSerializer.Meta.fields + ['approved_by', 'approved_on']


class TransactionAdminListItemSerializer(TransactionSerializer):
    """
    Documents one row of the v2 admin transaction list in the OpenAPI schema. It never serializes data.

    Rows have the base ``TransactionSerializer`` fields, plus ``split_funding`` only when the request passes
    ``include_split_funding=true``, and ``approved_by`` and ``approved_on`` only when it passes
    ``include_approval_details=true``. drf-spectacular marks read-only fields as required, so documenting the list with
    ``TransactionAdminSerializer`` would make them required although default rows omit them. Here they are declared as
    optional, nullable fields instead.
    """
    split_funding = SplitFundingSerializer(
        required=False,
        allow_null=True,
        help_text=(
            "Only present when the request passes include_split_funding=true. For a split-funded enrollment, the split "
            "record and every leg that funds it, in leg order; null for a transaction funded by one subsidy."
        ),
    )

    approved_by = serializers.CharField(
        required=False,
        allow_null=True,
        help_text=(
            "Only present when the request passes include_approval_details=true. Email of the admin who approved the "
            "request this spend came from; null if it wasn't request-based."
        ),
    )
    approved_on = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "Only present when the request passes include_approval_details=true. When the request this spend came "
            "from was approved; null if it wasn't request-based."
        ),
    )

    class Meta(TransactionSerializer.Meta):
        """
        Meta class for TransactionAdminListItemSerializer.
        """
        fields = TransactionSerializer.Meta.fields + ['split_funding', 'approved_by', 'approved_on']
