"""
URL definitions for enterprise-subsidy API version 2.

Listing transactions for admins and operators:

  GET  /api/v2/subsidies/<subsidy_uuid>/admin/transactions/

Exporting learner spend as CSV for admins and operators:

  GET  /api/v2/subsidies/<subsidy_uuid>/admin/transactions/export/

Creating transactions for operators:

  POST  /api/v2/subsidies/<subsidy_uuid>/admin/transactions/

User-scoped transactions list:

  GET  /api/v2/subsidies/<subsidy_uuid>/transactions/

Redeeming one enrollment from two subsidies, for operators:

  POST  /api/v2/split-redemptions/
"""
from django.urls import path

from enterprise_subsidy.apps.api.v2.views.deposit import DepositAdminCreate
from enterprise_subsidy.apps.api.v2.views.split_redemption import SplitRedemptionCreate
from enterprise_subsidy.apps.api.v2.views.transaction import (
    TransactionAdminExport,
    TransactionAdminListCreate,
    TransactionUserList
)

app_name = 'v2'

# Add additional patterns for individual views here.
urlpatterns = [
    path(
        'subsidies/<subsidy_uuid>/admin/transactions/',
        TransactionAdminListCreate.as_view(),
        name='transaction-admin-list-create',
    ),
    path(
        'subsidies/<uuid:subsidy_uuid>/admin/transactions/export/',
        TransactionAdminExport.as_view(),
        name='transaction-admin-export',
    ),
    path(
        'subsidies/<subsidy_uuid>/transactions/',
        TransactionUserList.as_view(),
        name='transaction-user-list',
    ),
    path(
        'subsidies/<subsidy_uuid>/admin/deposits/',
        DepositAdminCreate.as_view(),
        name='deposit-admin-create',
    ),
    path(
        'split-redemptions/',
        SplitRedemptionCreate.as_view(),
        name='split-redemption-create',
    ),
]
