"""
Constants for the transaction app.
"""

# Keys in ``Transaction.metadata`` where enterprise-access records who approved a spend, and when. ``metadata`` never
# shows them, because learners read it (their own transactions, and enterprise-access's redeem and can-redeem
# responses). Only the v2 admin list returns them, as fields, when asked. See transaction_approval_details.md.
APPROVED_BY_METADATA_KEY = 'approved_by'
APPROVED_ON_METADATA_KEY = 'approved_on'
APPROVAL_METADATA_KEYS = frozenset({APPROVED_BY_METADATA_KEY, APPROVED_ON_METADATA_KEY})
