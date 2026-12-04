"""
``POST /api/v2/split-redemptions/``: redeem one enrollment from two subsidies at once (spec KD-2).

Step 1 of the split redemption contract: authorize and validate the request, writing nothing. A valid request gets
501 until the guard and claim (ENT-12426) and the legs, enrollment and commit (ENT-12423) ship.
"""
import logging
from dataclasses import dataclass
from uuid import UUID

import crum
from drf_spectacular.utils import extend_schema
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from rest_framework import permissions, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import ErrorDetail, ParseError
from rest_framework.views import APIView

from enterprise_subsidy.apps.api.exceptions import SplitRedemptionAPIException, SubsidyAPIException
from enterprise_subsidy.apps.api.v2.serializers.split_redemptions import (
    SPLIT_REDEMPTION_RESPONSES,
    SplitRedemptionRequestSerializer,
    format_validation_errors
)
from enterprise_subsidy.apps.subsidy.constants import PERMISSION_CAN_CREATE_TRANSACTIONS
from enterprise_subsidy.apps.subsidy.models import Subsidy

logger = logging.getLogger(__name__)

LOG_PREFIX = '[split redemption]'


@dataclass(frozen=True)
class SplitLeg:
    """
    One leg of a split redemption: the amount, in positive USD cents, that ``subsidy`` pays through the given budget.
    """
    leg_order: int
    subsidy: Subsidy
    subsidy_access_policy_uuid: UUID
    quantity: int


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

        Until the guard, claim and execution steps ship, a valid request gets 501.
        """
        data = self._parse(request)
        subsidy_uuids = [str(leg['subsidy_uuid']) for leg in data['legs']]
        legs = self._resolve_legs(data['legs'])
        enterprise_customer_uuid = self._authorize(request, subsidy_uuids, legs)
        return self._redeem(enterprise_customer_uuid, data, legs)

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

    def _redeem(self, enterprise_customer_uuid, data, legs):
        """
        Runs the guard, claim and execution steps of the split redemption contract (steps 2 to 7).

        Not implemented yet: ENT-12426 (guard and claim) and ENT-12423 (legs, enrollment and commit) replace this.
        """
        logger.info(
            '%s Validated, but not executed yet: customer %s, learner %s, content %s, subsidies %s.', LOG_PREFIX,
            enterprise_customer_uuid, data['lms_user_id'], data['content_key'], [str(leg.subsidy.uuid) for leg in legs],
        )
        raise SubsidyAPIException(
            detail='Split redemptions are not available yet.', code='not_implemented',
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
        )
