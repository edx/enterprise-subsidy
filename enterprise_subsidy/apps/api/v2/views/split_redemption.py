"""
``POST /api/v2/split-redemptions/``: redeem one enrollment from two subsidies at once (spec KD-2).

Steps 1 and 2 of the split redemption contract, writing nothing: authorize and validate the request (ENT-12422), then
the duplicate guard (ENT-12426), which returns a redemption that already holds the enrollment with 200 or 409. A valid
request with no such redemption gets 501 until ENT-12423 ships the claim, the legs, the enrollment and the commit.

The claim (step 3, the live ``SplitEnrollmentRecord``) is deliberately not done here yet: on its own it would leave a
pending live record that answers the learner's every retry with 409 until reconciliation fails it. ENT-12423 claims
together with the steps that follow it.
"""
import logging

import crum
from drf_spectacular.utils import extend_schema
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from openedx_ledger.models import Transaction, UnitChoices
from requests.exceptions import HTTPError
from rest_framework import permissions, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ErrorDetail, ParseError
from rest_framework.response import Response
from rest_framework.views import APIView

from enterprise_subsidy.apps.api.exceptions import (
    ErrorCodes,
    RedemptionInProgressAPIException,
    SplitPriceMismatchAPIException,
    SplitRedemptionAPIException,
    SubsidyAPIException
)
from enterprise_subsidy.apps.api.v2.serializers.split_redemptions import (
    SPLIT_LEG_COUNT,
    SPLIT_REDEMPTION_RESPONSES,
    SplitRedemptionRequestSerializer,
    format_validation_errors
)
from enterprise_subsidy.apps.api.v2.serializers.transactions import TransactionAdminSerializer
from enterprise_subsidy.apps.content_metadata.constants import ProductSources
from enterprise_subsidy.apps.subsidy.constants import PERMISSION_CAN_CREATE_TRANSACTIONS
from enterprise_subsidy.apps.subsidy.models import ContentNotFoundForCustomerException, Subsidy
from enterprise_subsidy.apps.transaction.split_redemption import (
    SplitLeg,
    ValidatedSplitRedemption,
    find_existing_redemption
)

logger = logging.getLogger(__name__)

LOG_PREFIX = '[split redemption]'


class SplitRedemptionCreate(APIView):
    """
    Operator-only: enroll a learner once, paid for by two subsidies of the same enterprise customer.
    """
    authentication_classes = [JwtAuthentication, SessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(tags=['split-redemptions'], request=SplitRedemptionRequestSerializer,
                   responses=SPLIT_REDEMPTION_RESPONSES)
    def post(self, request):
        """
        Redeem one enrollment from two subsidies: enterprise-access sends the learner, the content and the legs it
        planned, and this service charges both legs and enrolls the learner once.

        Checks run in this order, and nothing is written when one fails. Errors are ``{"detail", "code"}``.

        1. **Body:** ``lms_user_id``, ``content_key``, optional ``metadata`` (a JSON object without ledger-field keys)
           and exactly two ``legs`` on different subsidies, each with a positive integer ``quantity``. Otherwise 422
           ``invalid_split_request``. The body is checked first because the customer to authorize against comes from
           the legs.
        2. **Authorization:** both subsidies exist and belong to one enterprise customer, and the caller is an
           operator for it (``subsidy.can_create_transactions``). Otherwise 403, with the same message whatever the
           reason, so a caller can't probe other customers' subsidies.
        3. **Units:** both subsidies are in ``usd_cents``. Otherwise 422 ``invalid_split_request``.
        4. **Content:** in the customer's catalog (else 422 ``content_not_found``), not Executive Education, and
           priced at 2 cents or more, so each leg can pay at least 1 cent (else 422
           ``split_not_supported_for_content``). Content with no price in the catalog is priced at 0.
        5. **Activity:** both subsidies are active. Otherwise 422 ``inactive_subsidy_creation_error``.
        6. **Price:** the legs sum to the canonical price; the caller can't override it. Otherwise 422
           ``split_price_mismatch`` with ``canonical_price_cents``.

        Errors the caller must not retry (3 and 4) come before the ones that make it re-plan once (5 and 6), so a
        request that can never succeed doesn't cost a re-plan.

        Then the **guard**: if this learner already has a redemption of this content in any of the customer's ledgers,
        it is returned and nothing is written. A ``created`` or ``pending`` one is 409 ``redemption_in_progress``, with
        it as ``transaction``. So is a committed leg of a split that is still ``pending`` or is being refunded
        (``reversing``). Otherwise a committed one without a reversal is 200, with it as the body. For a split, the
        transaction is its leg 1, with ``split_funding``. Until the claim and execution steps ship, a valid request
        with no such redemption gets 501.
        """
        data = self._parse(request)
        subsidy_uuids = [str(leg['subsidy_uuid']) for leg in data['legs']]
        legs = self._resolve_legs(data['legs'])
        enterprise_customer_uuid = self._authorize(request, subsidy_uuids, legs)
        redemption = self._validate(data, legs, enterprise_customer_uuid)
        return self._redeem(redemption)

    def handle_exception(self, exc):
        """
        Gives every error from this endpoint the ``{"detail", "code"}`` envelope, including those DRF raises itself
        (401, 403, 405, 415), so the caller can always branch on ``code``.
        """
        response = super().handle_exception(exc)
        detail = response.data.get('detail') if isinstance(response.data, dict) else None
        if isinstance(detail, ErrorDetail) and 'code' not in response.data:
            # Read from the response, not ``exc``: DRF turns Django's Http404 and PermissionDenied into its own errors
            # without changing ``exc``. A single ``detail`` message also always has a single string code.
            response.data['code'] = detail.code
        return response

    def _parse(self, request):
        """
        Returns the validated request body, or raises a 422 ``invalid_split_request``.
        """
        try:
            serializer = SplitRedemptionRequestSerializer(data=request.data)
        except ParseError as exc:
            # A fixed message: the parser's own message describes the internals of the failure.
            raise SplitRedemptionAPIException(
                detail='Invalid split redemption request: the body is not valid JSON.',
            ) from exc
        if not serializer.is_valid():
            raise SplitRedemptionAPIException(
                detail=f'Invalid split redemption request: {format_validation_errors(serializer.errors)}',
            )
        return serializer.validated_data

    @staticmethod
    def _resolve_legs(requested_legs) -> tuple[SplitLeg, ...] | None:
        """
        Returns the requested legs as ``SplitLeg`` tuples, in draw order, or None if a subsidy doesn't exist (or is
        soft-deleted).
        """
        subsidy_uuids = [leg['subsidy_uuid'] for leg in requested_legs]
        subsidies = {subsidy.uuid: subsidy for subsidy in Subsidy.objects.filter(uuid__in=subsidy_uuids)}
        if len(subsidies) != len(subsidy_uuids):
            return None
        return tuple(
            SplitLeg(leg_order, subsidies[leg['subsidy_uuid']], leg['subsidy_access_policy_uuid'], leg['quantity'])
            for leg_order, leg in enumerate(requested_legs, start=1)
        )

    def _authorize(self, request, subsidy_uuids, legs):
        """
        Returns the one enterprise customer that owns both subsidies, if the caller is an operator for it; else 403.

        A missing or mixed customer is denied here, not left to edx-rbac: Django grants a superuser every permission
        whatever the context, so passing None on would let a superuser through. Once the legs name one customer, a
        superuser passes whether or not they are an operator for it, as on this service's other operator endpoints:
        that is deliberate.
        """
        if legs is None:
            self._deny(request, subsidy_uuids, 'a subsidy does not exist')
        customer_uuids = {leg.subsidy.enterprise_customer_uuid for leg in legs}
        if len(customer_uuids) != 1:
            customers = sorted(str(customer_uuid) for customer_uuid in customer_uuids)
            self._deny(request, subsidy_uuids, f'they belong to different enterprise customers {customers}')
        enterprise_customer_uuid = customer_uuids.pop()
        # The edx-rbac rules read the JWT from the current request: from its cookie, or, when the caller sends it in
        # the Authorization header as enterprise-access does, from the DRF request's auth. Django's request, which crum
        # holds otherwise, has no DRF auth. edx-rbac's permission_required decorator does the same.
        crum.set_current_request(request)
        if not request.user.has_perm(PERMISSION_CAN_CREATE_TRANSACTIONS, str(enterprise_customer_uuid)):
            self._deny(request, subsidy_uuids, f'not an operator for enterprise customer {enterprise_customer_uuid}')
        return enterprise_customer_uuid

    def _deny(self, request, subsidy_uuids, reason):
        """
        Logs who was denied and why, then raises the 403. Its message is the same whatever the reason, so a caller
        can't probe other customers' subsidies; the log has the reason, for tracing a 403 the caller reports.
        """
        logger.info(
            '%s Denied user %s for subsidies %s: %s.', LOG_PREFIX, request.user.id, subsidy_uuids, reason,
        )
        self.permission_denied(request, message=f'Missing: {PERMISSION_CAN_CREATE_TRANSACTIONS}')

    @staticmethod
    def _validate(data, legs, enterprise_customer_uuid):
        """
        Checks the subsidies, the content and the price, and returns the ``ValidatedSplitRedemption``. Reads only.
        """
        for leg in legs:
            if leg.subsidy.unit != UnitChoices.USD_CENTS:
                raise SplitRedemptionAPIException(
                    detail=(
                        f'Subsidy {leg.subsidy.uuid} is in {leg.subsidy.unit}; split redemptions support only '
                        f'{UnitChoices.USD_CENTS}.'
                    ),
                )

        content_key = data['content_key']
        primary_subsidy = legs[0].subsidy
        try:
            canonical_price_cents = primary_subsidy.price_for_content(content_key)
            product_source = primary_subsidy.content_metadata_api().get_product_source(
                enterprise_customer_uuid, content_key,
            )
        except (ContentNotFoundForCustomerException, HTTPError) as exc:
            # get_product_source() doesn't map the catalog's 404 itself. Any other catalog error is a 500: the caller
            # treats it as an unknown outcome and replays once.
            if isinstance(exc, HTTPError) and getattr(exc.response, 'status_code', None) != status.HTTP_404_NOT_FOUND:
                raise
            # A fixed message: the exception's own message isn't for the caller.
            raise SplitRedemptionAPIException(
                detail=f'{content_key} is not in any catalog of this customer.', code=ErrorCodes.CONTENT_NOT_FOUND,
            ) from exc
        if product_source == ProductSources.TWOU.value:
            raise SplitRedemptionAPIException(
                detail=f'{content_key} is Executive Education content, which split redemptions do not support.',
                code=ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT,
            )
        if canonical_price_cents < SPLIT_LEG_COUNT:
            # The catalog prices content it has no price for at 0. Each leg must pay at least 1 cent.
            raise SplitRedemptionAPIException(
                detail=(
                    f'{content_key} is priced at {canonical_price_cents} cents, which two legs of at least 1 cent '
                    'each cannot pay.'
                ),
                code=ErrorCodes.SPLIT_NOT_SUPPORTED_FOR_CONTENT,
            )

        for leg in legs:
            if not leg.subsidy.is_active:
                raise SplitRedemptionAPIException(
                    detail=f'Cannot redeem from inactive subsidy {leg.subsidy.uuid}.',
                    code=ErrorCodes.INACTIVE_SUBSIDY_CREATION_ERROR,
                )

        legs_total = sum(leg.quantity for leg in legs)
        if legs_total != canonical_price_cents:
            raise SplitPriceMismatchAPIException(
                canonical_price_cents,
                detail=(
                    f'The legs sum to {legs_total} cents, but the price of {content_key} is {canonical_price_cents} '
                    'cents.'
                ),
            )
        return ValidatedSplitRedemption(
            enterprise_customer_uuid=enterprise_customer_uuid,
            lms_user_id=data['lms_user_id'],
            content_key=content_key,
            metadata=data.get('metadata') or {},
            legs=legs,
            canonical_price_cents=canonical_price_cents,
        )

    def _redeem(self, redemption):
        """
        Runs the split redemption contract from step 2, the guard. A redemption that already holds the enrollment is
        returned. Otherwise, 501: ENT-12423 adds the claim (whose conflict it returns through
        ``_existing_redemption_response()``), the legs, the enrollment and the commit.
        """
        existing = find_existing_redemption(
            redemption.enterprise_customer_uuid, redemption.lms_user_id, redemption.content_key,
        )
        if existing is not None:
            return self._existing_redemption_response(redemption, existing)
        logger.info(
            '%s Validated, but not executed yet: customer %s, learner %s, content %s, subsidies %s.', LOG_PREFIX,
            redemption.enterprise_customer_uuid, redemption.lms_user_id, redemption.content_key,
            [str(leg.subsidy.uuid) for leg in redemption.legs],
        )
        raise SubsidyAPIException(
            detail='Split redemptions are not available yet.', code='not_implemented',
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
        )

    @staticmethod
    def _existing_redemption_response(redemption, existing):
        """
        Responds with an ``ExistingRedemption``: 200 with its transaction as the body when it is done; else raises 409
        ``redemption_in_progress`` with the transaction, or None, as ``transaction``. The transaction carries
        ``split_funding``. This is an operator endpoint: enterprise-access must not pass ``split_funding`` on to the
        learner (KD-14).
        """
        transaction_data = None
        if existing.transaction is not None:
            ledger_transaction = TransactionAdminSerializer.optimize_queryset(
                Transaction.objects.select_related('ledger', 'reversal').prefetch_related('external_reference'),
            ).get(uuid=existing.transaction.uuid)
            transaction_data = TransactionAdminSerializer(ledger_transaction).data
        transaction_uuid = existing.transaction.uuid if existing.transaction is not None else None
        logger.info(
            '%s Learner %s already has a redemption of %s for customer %s, %s: transaction %s.', LOG_PREFIX,
            redemption.lms_user_id, redemption.content_key, redemption.enterprise_customer_uuid,
            'in progress' if existing.in_progress else 'committed', transaction_uuid,
        )
        if existing.in_progress:
            raise RedemptionInProgressAPIException(
                transaction_data,
                detail=(
                    f'A redemption of {redemption.content_key} by learner {redemption.lms_user_id} is in progress: '
                    f'transaction {transaction_uuid}.'
                ),
            )
        return Response(transaction_data, status=status.HTTP_200_OK)
