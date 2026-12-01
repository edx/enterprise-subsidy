"""
View for redeeming one enrollment from two subsidies at once: ``POST /api/v2/split-redemptions/`` (spec KD-2).

This module covers step 1 of the split redemption contract: route, authorization and validation. Nothing is written
until a request passes every check. The guard and claim (ENT-12426) and the legs, enrollment and commit (ENT-12423)
come later; until then a valid request gets 501.
"""
import logging
from dataclasses import dataclass
from uuid import UUID

import crum
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from openedx_ledger.models import UnitChoices
from requests.exceptions import HTTPError
from rest_framework import permissions, serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException, ParseError
from rest_framework.settings import api_settings
from rest_framework.views import APIView

from enterprise_subsidy.apps.api.exceptions import (
    ErrorCodes,
    SplitPriceMismatchAPIException,
    SplitRedemptionAPIException,
    SubsidyAPIException
)
from enterprise_subsidy.apps.api.v2.serializers.split_redemptions import (
    SPLIT_LEG_COUNT,
    SplitRedemptionRequestSerializer
)
from enterprise_subsidy.apps.api.v2.serializers.transactions import TransactionAdminSerializer
from enterprise_subsidy.apps.content_metadata.constants import ProductSources
from enterprise_subsidy.apps.subsidy.constants import PERMISSION_CAN_CREATE_TRANSACTIONS
from enterprise_subsidy.apps.subsidy.models import ContentNotFoundForCustomerException, Subsidy

logger = logging.getLogger(__name__)

LOG_PREFIX = '[split redemption]'

# The body of every error response from this endpoint (see ``SplitRedemptionCreate.handle_exception``).
SPLIT_REDEMPTION_ERROR = inline_serializer(
    name='SplitRedemptionError',
    fields={
        'detail': serializers.CharField(),
        'code': serializers.CharField(),
        'canonical_price_cents': serializers.IntegerField(
            required=False,
            help_text='Only with split_price_mismatch: the price, in USD cents, that the legs must sum to.',
        ),
    },
)


@dataclass(frozen=True)
class SplitLeg:
    """
    One validated leg: the amount, in positive USD cents, that ``subsidy`` pays through the given budget.
    """
    leg_order: int
    subsidy: Subsidy
    subsidy_access_policy_uuid: UUID
    quantity: int


@dataclass(frozen=True)
class ValidatedSplitRedemption:
    """
    A split redemption request that passed every check, ready for the guard, claim and execution steps.
    """
    enterprise_customer_uuid: UUID
    lms_user_id: int
    content_key: str
    metadata: dict
    legs: tuple  # SplitLeg, in draw order: leg 1 first
    canonical_price_cents: int


def _error_messages(errors, path=''):
    """
    Yields ``'<field path>: <message>'`` for every message in a DRF ``serializer.errors`` structure. A list item's
    errors are keyed by its index, shown as ``legs[0]``.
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


class SplitRedemptionCreate(APIView):
    """
    Operator-only: enroll a learner once, paid for by two subsidies of the same enterprise customer.
    """
    authentication_classes = [JwtAuthentication, SessionAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        tags=['split-redemptions'],
        request=SplitRedemptionRequestSerializer,
        responses={
            status.HTTP_201_CREATED: OpenApiResponse(
                TransactionAdminSerializer,
                description='Enrolled and charged: the leg-1 transaction, with split_funding.',
            ),
            status.HTTP_200_OK: OpenApiResponse(
                TransactionAdminSerializer,
                description='A live redemption of this enrollment already exists: its leg-1 transaction.',
            ),
            status.HTTP_202_ACCEPTED: OpenApiResponse(
                TransactionAdminSerializer,
                description='The enrollment outcome is not known yet: the leg-1 transaction, pending.',
            ),
            status.HTTP_403_FORBIDDEN: OpenApiResponse(
                SPLIT_REDEMPTION_ERROR,
                description=(
                    'permission_denied: the caller is not an operator for the legs\' enterprise customer, or the legs '
                    'are not on existing subsidies of one customer.'
                ),
            ),
            status.HTTP_409_CONFLICT: OpenApiResponse(
                SPLIT_REDEMPTION_ERROR,
                description='redemption_in_progress: another redemption of this content by this learner is pending.',
            ),
            status.HTTP_422_UNPROCESSABLE_ENTITY: OpenApiResponse(
                SPLIT_REDEMPTION_ERROR,
                description=(
                    'Rejected; nothing is charged. code is one of: invalid_split_request, content_not_found, '
                    'split_not_supported_for_content, inactive_subsidy_creation_error, split_price_mismatch (with '
                    'canonical_price_cents), split_leg_balance_exceeded, enrollment_error.'
                ),
            ),
            status.HTTP_429_TOO_MANY_REQUESTS: OpenApiResponse(
                SPLIT_REDEMPTION_ERROR,
                description='ledger_lock_error: another redemption holds a leg\'s ledger lock; retry.',
            ),
            status.HTTP_501_NOT_IMPLEMENTED: OpenApiResponse(
                SPLIT_REDEMPTION_ERROR,
                description='not_implemented: the request is valid, but split redemptions are not executed yet.',
            ),
        },
    )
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
        request that can never succeed doesn't cost a re-plan. Until the guard, claim and execution steps ship, a valid
        request gets 501.
        """
        data = self._parse(request)
        legs = self._resolve_legs(data['legs'])
        enterprise_customer_uuid = self._authorize(request, legs)
        redemption = self._validate(data, legs, enterprise_customer_uuid)
        return self._redeem(redemption)

    def handle_exception(self, exc):
        """
        Gives every error from this endpoint the ``{"detail", "code"}`` envelope, including those DRF raises itself
        (401, 403, 405, 415, 429), so the caller can always branch on ``code``.
        """
        response = super().handle_exception(exc)
        if isinstance(exc, APIException) and isinstance(response.data, dict) and 'code' not in response.data:
            response.data['code'] = exc.get_codes()
        return response

    def _parse(self, request):
        """
        Returns the validated request body, or raises a 422 ``invalid_split_request``.
        """
        try:
            serializer = SplitRedemptionRequestSerializer(data=request.data)
        except ParseError as exc:
            raise SplitRedemptionAPIException(detail=f'Invalid split redemption request: {exc.detail}') from exc
        if not serializer.is_valid():
            raise SplitRedemptionAPIException(
                detail='Invalid split redemption request: ' + '; '.join(_error_messages(serializer.errors)),
            )
        return serializer.validated_data

    @staticmethod
    def _resolve_legs(requested_legs):
        """
        Returns the requested legs as ``SplitLeg`` tuples, in draw order, or None if a subsidy doesn't exist (or is
        soft-deleted).
        """
        subsidy_uuids = [leg['subsidy_uuid'] for leg in requested_legs]
        subsidies = {subsidy.uuid: subsidy for subsidy in Subsidy.objects.filter(uuid__in=subsidy_uuids)}
        if len(subsidies) != len(subsidy_uuids):
            return None
        return tuple(
            SplitLeg(
                leg_order=leg_order,
                subsidy=subsidies[leg['subsidy_uuid']],
                subsidy_access_policy_uuid=leg['subsidy_access_policy_uuid'],
                quantity=leg['quantity'],
            )
            for leg_order, leg in enumerate(requested_legs, start=1)
        )

    def _authorize(self, request, legs):
        """
        Returns the one enterprise customer the legs' subsidies belong to, after checking the caller is an operator
        for it. Raises a 403 if a subsidy doesn't exist, the subsidies belong to different customers, or the caller
        lacks the permission.

        A missing customer is denied here, not left to edx-rbac: Django grants every permission to superusers,
        whatever the context, so passing None on would let a superuser through with mixed-customer legs.
        """
        customer_uuids = {leg.subsidy.enterprise_customer_uuid for leg in legs} if legs else set()
        if len(customer_uuids) != 1:
            logger.info(
                '%s Denied: the legs %s.', LOG_PREFIX,
                'name a subsidy that does not exist' if legs is None else 'belong to different enterprise customers',
            )
            self.permission_denied(request, message=f'Missing: {PERMISSION_CAN_CREATE_TRANSACTIONS}')
        enterprise_customer_uuid = customer_uuids.pop()
        # The edx-rbac rules read the JWT from the current request, as its permission_required decorator ensures.
        crum.set_current_request(request)
        if not request.user.has_perm(PERMISSION_CAN_CREATE_TRANSACTIONS, str(enterprise_customer_uuid)):
            self.permission_denied(request, message=f'Missing: {PERMISSION_CAN_CREATE_TRANSACTIONS}')
        return enterprise_customer_uuid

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
        except ContentNotFoundForCustomerException as exc:
            raise SplitRedemptionAPIException(detail=str(exc), code=ErrorCodes.CONTENT_NOT_FOUND) from exc
        except HTTPError as exc:
            # get_product_source() doesn't map the catalog's 404 itself. Any other catalog error is a 500: the caller
            # treats it as an unknown outcome and replays once.
            if getattr(exc.response, 'status_code', None) != status.HTTP_404_NOT_FOUND:
                raise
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
        Runs the guard, claim and execution steps of the split redemption contract (steps 2 to 7).

        Not implemented yet: ENT-12426 (guard and claim) and ENT-12423 (legs, enrollment and commit) replace this.
        """
        logger.info(
            '%s Validated, but not executed yet: customer %s, learner %s, content %s, subsidies %s.',
            LOG_PREFIX,
            redemption.enterprise_customer_uuid,
            redemption.lms_user_id,
            redemption.content_key,
            [str(leg.subsidy.uuid) for leg in redemption.legs],
        )
        raise SubsidyAPIException(
            detail='Split redemptions are not available yet.',
            code='not_implemented',
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
        )
