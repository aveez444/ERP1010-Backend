# apps/finance/urls.py

from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    AccountGroupViewSet, AccountingPeriodViewSet, ApprovalRuleViewSet, BalanceSheetView,
    CostCentreViewSet, FinanceAuditLogViewSet, FinanceDashboardView, FinanceExportView,
    FinanceSettingsView, FinanceSetupView, FinancialYearViewSet, LedgerViewSet, OutstandingView,
    ProfitLossView, TrialBalanceView, VoucherViewSet,
)

router = DefaultRouter()
router.register(r'financial-years', FinancialYearViewSet,   basename='finance-financial-year')
router.register(r'periods',         AccountingPeriodViewSet, basename='finance-period')
router.register(r'approval-rules',  ApprovalRuleViewSet,    basename='finance-approval-rule')
router.register(r'groups',          AccountGroupViewSet,    basename='finance-group')
router.register(r'ledgers',         LedgerViewSet,          basename='finance-ledger')
router.register(r'cost-centres',    CostCentreViewSet,      basename='finance-cost-centre')
router.register(r'vouchers',        VoucherViewSet,         basename='finance-voucher')
router.register(r'audit-log',       FinanceAuditLogViewSet, basename='finance-audit-log')

urlpatterns = [
    path('setup/',                      FinanceSetupView.as_view()),
    path('settings/',                   FinanceSettingsView.as_view()),
    path('dashboard/',                  FinanceDashboardView.as_view()),
    path('reports/trial-balance/',      TrialBalanceView.as_view()),
    path('reports/profit-loss/',        ProfitLossView.as_view()),
    path('reports/balance-sheet/',      BalanceSheetView.as_view()),
    path('reports/outstanding/',        OutstandingView.as_view()),
    path('reports/export/',             FinanceExportView.as_view()),
] + router.urls
