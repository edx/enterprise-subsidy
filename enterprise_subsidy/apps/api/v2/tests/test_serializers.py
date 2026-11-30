"""
Tests for the serializers in the API.
"""
from unittest import mock
from uuid import uuid4

import ddt
import pytest
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from openedx_ledger.models import LedgerLockAttemptFailed, Transaction, TransactionStateChoices
from openedx_ledger.test_utils.factories import (
    DepositFactory,
    ReversalFactory,
    SalesContractReferenceProviderFactory,
    TransactionFactory
)

from enterprise_subsidy.apps.api.v1.serializers import TransactionSerializer
from enterprise_subsidy.apps.api.v2.serializers.deposits import (
    RESERVED_DEPOSIT_METADATA_KEYS,
    DepositCreationRequestSerializer,
    DepositSerializer
)
from enterprise_subsidy.apps.api.v2.serializers.transactions import (
    SplitFundingLegSerializer,
    TransactionAdminSerializer
)
from enterprise_subsidy.apps.subsidy.tests.factories import SubsidyFactory
from enterprise_subsidy.apps.transaction.models import SplitEnrollmentStates
from enterprise_subsidy.apps.transaction.tests.factories import SplitEnrollmentLegFactory, SplitEnrollmentRecordFactory


@ddt.ddt
class TestDepositSerializer(TestCase):
    """
    Tests for the DepositSerializer.
    """
    @ddt.data(
        {
            "desired_deposit_quantity": 100,
            "sales_contract_reference_id": str(uuid4()),
            "set_sales_contract_reference_provider": True,
        },
        {
            "desired_deposit_quantity": 100,
            "sales_contract_reference_id": None,
            "set_sales_contract_reference_provider": False,
        },
    )
    @ddt.unpack
    def test_deposit_serializer(
        self,
        desired_deposit_quantity,
        sales_contract_reference_id,
        set_sales_contract_reference_provider,
    ):
        """
        Test that the DepositRequest serializer returns the correct values.
        """
        # Set up the deposit to serialize.
        subsidy = SubsidyFactory()
        sales_contract_reference_provider = None
        if set_sales_contract_reference_provider:
            sales_contract_reference_provider = SalesContractReferenceProviderFactory(slug="good-provider-slug")
        deposit = DepositFactory(
            ledger=subsidy.ledger,
            desired_deposit_quantity=desired_deposit_quantity,
            sales_contract_reference_id=sales_contract_reference_id,
            sales_contract_reference_provider=sales_contract_reference_provider,
        )

        # Serialize the deposit.
        serializer = DepositSerializer(deposit)
        data = serializer.data

        assert data["uuid"] == str(deposit.uuid)
        assert data["ledger"] == subsidy.ledger.uuid
        assert data["desired_deposit_quantity"] == desired_deposit_quantity
        assert data["transaction"] == deposit.transaction.uuid
        assert data["sales_contract_reference_id"] == sales_contract_reference_id
        assert data["sales_contract_reference_provider"] == (
            "good-provider-slug"
            if set_sales_contract_reference_provider
            else None
        )


class TestDepositCreationRequestSerializerCreate(TestCase):
    """
    Tests for DepositCreationRequestSerializer.create().
    """
    def test_locked_ledger_raises_lock_error(self):
        """
        A locked ledger surfaces as LedgerLockAttemptFailed, not the ledger's wrapping DepositCreationError.
        """
        subsidy = SubsidyFactory()
        provider = SalesContractReferenceProviderFactory()
        serializer = DepositCreationRequestSerializer(context={'view': mock.Mock(subsidy=subsidy)})
        validated_data = {
            'desired_deposit_quantity': 100,
            'sales_contract_reference_id': str(uuid4()),
            'sales_contract_reference_provider': provider,
        }

        assert subsidy.ledger.acquire_lock()
        try:
            with pytest.raises(LedgerLockAttemptFailed):
                serializer.create(validated_data)
        finally:
            subsidy.ledger.release_lock()


class TestReservedDepositMetadataKeys(TestCase):
    """
    Tests for RESERVED_DEPOSIT_METADATA_KEYS.
    """
    def test_reserved_keys_include_known_ledger_parameters(self):
        """
        Every named parameter of ``create_deposit()`` and ``create_transaction()`` is reserved. Fails if the set ever
        comes out empty or partial, e.g. if openedx-ledger wraps these functions in a decorator that hides their
        parameters. This is a floor, so new ledger parameters don't break it.
        """
        expected_minimum_reserved_keys = {
            'content_key',
            'content_title',
            'course_run_start_date',
            'deposit_uuid',
            'idempotency_key',
            'ledger',
            'lms_user_email',
            'lms_user_id',
            'parent_content_key',
            'quantity',
            'sales_contract_reference_id',
            'sales_contract_reference_provider',
            'state',
            'subsidy_access_policy_uuid',
        }
        assert RESERVED_DEPOSIT_METADATA_KEYS >= expected_minimum_reserved_keys


@ddt.ddt
class TestTransactionAdminSerializer(TestCase):
    """
    Tests for TransactionAdminSerializer, the admin-only serializer that adds ``split_funding``.
    """
    def test_only_the_admin_serializer_has_split_funding(self):
        """
        The admin serializer adds exactly one field, and the base (learner-readable) serializer is unchanged.
        """
        assert 'split_funding' not in TransactionSerializer().fields
        assert 'split_funding' not in TransactionSerializer.Meta.fields
        assert list(TransactionAdminSerializer().fields) == list(TransactionSerializer().fields) + ['split_funding']

    def test_single_budget_transaction_is_null(self):
        transaction = TransactionFactory(ledger=SubsidyFactory().ledger)

        data = TransactionAdminSerializer(transaction).data

        assert 'split_funding' in data
        assert data['split_funding'] is None
        assert {key: value for key, value in data.items() if key != 'split_funding'} == (
            TransactionSerializer(transaction).data
        )

    def test_unoptimized_instances_still_serialize_correctly(self):
        """
        Without optimize_queryset() the field costs queries, but its value, including leg order, is the same.  Also
        covers a transaction with no policy uuid, which serializes as null.
        """
        customer_uuid = uuid4()
        primary, secondary = SubsidyFactory(enterprise_customer_uuid=customer_uuid), SubsidyFactory(
            enterprise_customer_uuid=customer_uuid,
        )
        record = SplitEnrollmentRecordFactory(
            enterprise_customer_uuid=customer_uuid, total_quantity=-500, state=SplitEnrollmentStates.REVERSING,
        )
        leg_2 = SplitEnrollmentLegFactory(
            split_record=record, leg_order=2, transaction__quantity=-200, transaction__subsidy_access_policy_uuid=None,
            transaction__ledger=secondary.ledger,
        )
        policy_uuid = uuid4()
        leg_1 = SplitEnrollmentLegFactory(
            split_record=record, leg_order=1, transaction__quantity=-300,
            transaction__subsidy_access_policy_uuid=policy_uuid, transaction__ledger=primary.ledger,
        )
        ReversalFactory(transaction=leg_1.transaction, state=TransactionStateChoices.COMMITTED, quantity=300)

        with CaptureQueriesContext(connection) as queries:
            split_funding = TransactionAdminSerializer(Transaction.objects.get(uuid=leg_2.transaction.uuid)).data[
                'split_funding'
            ]

        assert split_funding == {
            'split_record_uuid': str(record.uuid),
            'state': SplitEnrollmentStates.REVERSING,
            'total_quantity': -500,
            'legs': [
                {
                    'leg_order': 1,
                    'transaction_uuid': str(leg_1.transaction.uuid),
                    'subsidy_uuid': str(primary.uuid),
                    'subsidy_access_policy_uuid': str(policy_uuid),
                    'quantity': -300,
                    'reversed': True,
                },
                {
                    'leg_order': 2,
                    'transaction_uuid': str(leg_2.transaction.uuid),
                    'subsidy_uuid': str(secondary.uuid),
                    'subsidy_access_policy_uuid': None,
                    'quantity': -200,
                    'reversed': False,
                },
            ],
        }
        # Serializing never writes (no refunds, no state changes).
        assert all(query['sql'].lstrip().upper().startswith('SELECT') for query in queries.captured_queries)

    def test_optimized_queryset_serializes_without_per_row_queries(self):
        """
        With optimize_queryset() (and the external_reference prefetch the list view already applies), the split
        details of every row cost one extra query in total.
        """
        subsidy = SubsidyFactory()
        for _ in range(3):
            record = SplitEnrollmentRecordFactory(
                enterprise_customer_uuid=subsidy.enterprise_customer_uuid, total_quantity=-300,
            )
            for leg_order in (1, 2):
                SplitEnrollmentLegFactory(
                    split_record=record, leg_order=leg_order, transaction__ledger=subsidy.ledger,
                    transaction__quantity=-150,
                )
        TransactionFactory(ledger=subsidy.ledger)
        queryset = TransactionAdminSerializer.optimize_queryset(
            Transaction.objects.filter(ledger=subsidy.ledger).select_related(
                'ledger', 'ledger__subsidy', 'reversal',
            ).prefetch_related('external_reference')
        )

        # The rows (joining split leg and record), external references, and every sibling leg.
        with self.assertNumQueries(3):
            data = TransactionAdminSerializer(queryset, many=True).data

        assert len(data) == 8  # the initial deposit, 6 legs, 1 single-budget spend
        assert sum(1 for row in data if row['split_funding']) == 6
        for row in data:
            if row['split_funding']:
                assert [leg['leg_order'] for leg in row['split_funding']['legs']] == [1, 2]
                assert all(leg['subsidy_uuid'] == str(subsidy.uuid) for leg in row['split_funding']['legs'])

    @ddt.data('other_customer', 'no_subsidy')
    @mock.patch('enterprise_subsidy.apps.api.v2.serializers.transactions.logger')
    def test_withholds_split_with_a_leg_outside_the_customer(self, bad_leg, mock_logger):
        """
        split_funding is None, with an error logged, unless every leg's subsidy belongs to the record's customer.  A
        leg whose ledger has no subsidy can't be shown to belong, so it is withheld too.
        """
        subsidy = SubsidyFactory()
        record = SplitEnrollmentRecordFactory(enterprise_customer_uuid=subsidy.enterprise_customer_uuid)
        leg_1 = SplitEnrollmentLegFactory(split_record=record, leg_order=1, transaction__ledger=subsidy.ledger)
        if bad_leg == 'other_customer':
            other_customer_subsidy = SubsidyFactory(enterprise_customer_uuid=uuid4())
            SplitEnrollmentLegFactory(
                split_record=record, leg_order=2, transaction__ledger=other_customer_subsidy.ledger,
            )
        else:
            SplitEnrollmentLegFactory(split_record=record, leg_order=2)  # LedgerFactory: a ledger with no subsidy

        data = TransactionAdminSerializer(leg_1.transaction).data

        assert data['split_funding'] is None
        assert data['uuid'] == str(leg_1.transaction.uuid)
        mock_logger.error.assert_called_once()

    def test_leg_serializer_handles_a_ledger_without_a_subsidy(self):
        leg = SplitEnrollmentLegFactory()  # LedgerFactory: a ledger with no subsidy

        assert SplitFundingLegSerializer(leg).data['subsidy_uuid'] is None
