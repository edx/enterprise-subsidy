"""
Module to define API Exceptions that we return.
"""
from rest_framework import status
from rest_framework.exceptions import APIException

# The 422 message for a RedemptionIdempotencyKeyError. Fixed, so it doesn't identify the key's existing transaction,
# which may be another learner's. The subsidy logs which transaction it was and why it was refused.
IDEMPOTENCY_KEY_NOT_USABLE_MESSAGE = "This idempotency_key can't be used. Retry with a new one."


class ErrorCodes:
    """
    Defines a few standard API error codes.
    """
    ENROLLMENT_ERROR = 'enrollment_error'
    CONTENT_NOT_FOUND = 'content_not_found'
    INVALID_REQUESTED_PRICE = 'invalid_requested_price'
    TRANSACTION_CREATION_ERROR = 'transaction_creation_error'
    DEPOSIT_CREATION_ERROR = 'deposit_creation_error'
    LEDGER_LOCK_ERROR = 'ledger_lock_error'
    INACTIVE_SUBSIDY_CREATION_ERROR = 'inactive_subsidy_creation_error'
    FULFILLMENT_ERROR = 'fulfillment_error'
    DEPOSIT_ON_EXPIRED_SUBSIDY_ERROR = 'deposit_on_expired_subsidy'
    DEPOSIT_IDEMPOTENCY_CONFLICT = 'deposit_idempotency_conflict'
    # Split redemption (POST /api/v2/split-redemptions/). See docs/references/split_redemptions.md.
    INVALID_SPLIT_REQUEST = 'invalid_split_request'
    SPLIT_NOT_SUPPORTED_FOR_CONTENT = 'split_not_supported_for_content'
    SPLIT_PRICE_MISMATCH = 'split_price_mismatch'
    SPLIT_LEG_BALANCE_EXCEEDED = 'split_leg_balance_exceeded'
    REDEMPTION_IN_PROGRESS = 'redemption_in_progress'


class SubsidyAPIException(APIException):
    """
    Custom API exception class allowing for overriding the status code and exposing the error code.
    """
    status_code = None
    default_detail = None
    default_code = None

    def __init__(self, detail=None, code=None, status_code=None):
        """
        This exception can override the default status_code
        and also ensures that the error code makes its way
        into the detail of the response.  `detail` will
        always be returns as a dict.
        """
        super().__init__(detail=detail, code=code)
        if status_code:
            self.status_code = status_code
        if not isinstance(self.detail, dict):
            self.detail = {'detail': self.detail}
        self.detail['code'] = code or self.default_code


class TransactionCreationAPIException(SubsidyAPIException):
    """
    Custom exception raised when transactions cannot be created.
    """
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = 'Error creating transaction.'
    default_code = ErrorCodes.TRANSACTION_CREATION_ERROR


class DepositCreationAPIException(SubsidyAPIException):
    """
    Custom exception raised when Deposits cannot be created.
    """
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = 'Error creating deposit.'
    default_code = ErrorCodes.DEPOSIT_CREATION_ERROR


class SplitRedemptionAPIException(SubsidyAPIException):
    """
    Raised when a split redemption is rejected. Defaults to 422 ``invalid_split_request``: a malformed request, which
    the caller should not retry.
    """
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = 'Invalid split redemption request.'
    default_code = ErrorCodes.INVALID_SPLIT_REQUEST


class SplitPriceMismatchAPIException(SplitRedemptionAPIException):
    """
    Raised when a split's legs don't sum to the content's canonical price. The body carries ``canonical_price_cents``,
    an integer, so the caller can re-plan once with it.
    """
    default_code = ErrorCodes.SPLIT_PRICE_MISMATCH

    def __init__(self, canonical_price_cents, detail=None):
        super().__init__(detail=detail)
        # Set after __init__: APIException turns every value in a dict ``detail`` into a string.
        self.detail['canonical_price_cents'] = canonical_price_cents


class RedemptionInProgressAPIException(SubsidyAPIException):
    """
    Raised when a redemption of the requested enrollment is in progress: 409 ``redemption_in_progress``. The body
    carries that redemption's serialized transaction as ``transaction`` (None if it has none yet), so the caller can
    poll it.
    """
    status_code = status.HTTP_409_CONFLICT
    default_detail = 'A redemption of this content by this learner is in progress.'
    default_code = ErrorCodes.REDEMPTION_IN_PROGRESS

    def __init__(self, transaction_data, detail=None):
        super().__init__(detail=detail)
        # Set after __init__: APIException turns every value in a dict ``detail`` into a string.
        self.detail['transaction'] = transaction_data
