# apps/finance/urls.py

from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    AccountGroupViewSet, AccountingPeriodViewSet, ApprovalRuleViewSet, BalanceSheetView,
    CostCentreViewSet, FinanceAuditLogViewSet, FinanceDashboardView, FinanceExportView,
    FinanceSettingsView, FinanceSetupView, FinancialYearViewSet, LedgerViewSet, OutstandingView,
    ProfitLossView, TrialBalanceView, VoucherViewSet,
)
from .views_ext import (
    ApprovalLevelsView, AssetCategoryViewSet, BackupView, BankAutoMatchView, BankDateView, BankImportView,
    BankLineActionView, BankRuleViewSet, BankStatementDeleteView, BankSummaryView, BankWorkspaceView, BrsView,
    BudgetViewSet, CashFlowView, CurrencyViewSet, EDocView, FinanceRoleViewSet, FixedAssetViewSet, ForexView,
    GstInvoicesView, GstReturnListView, GstReturnView, Gstr2bView, ImportView, MembersView, MyAccessView,
    RecurringViewSet, ScheduleIIIView, SodView, TdsSectionViewSet, TdsView,
)
from .views_p2 import (
    AiStatusView, AssistantView, CaptureActionView, CaptureDetailView, CaptureView, CloseChecklistView, CloseOverviewView,
    CloseTaskViewSet, CollectionPartyView, CollectionsView, CreditCheckView, EngagementActionView, EngagementDetailView,
    EngagementsView, ForecastView, GuardianReviewView, GuardianView, IntegrityView, InterestView, ItcView, QueryView,
    SampleItemView, SampleView, SearchView, VarianceView, WorkingCapitalView,
)
from .views_p3 import (
    ApiKeyRevokeView, ApiKeysView, BankFeedViewSet, BankFileFormatView, BranchViewSet, ChequeActionView, ChequeBookView,
    ChequeLayoutView, ChequeRegisterView, ChequeSpoiltView, DeveloperInfoView, DimensionValueViewSet, DimensionViewSet,
    GodownViewSet, GroupLinkCodeView, GroupMemberView, GroupsView, GroupView, GspActionView, GspStatusView, GstinsView,
    IntercompanyDeleteView, MobileHomeView, MobileLinkView, PayableBillsView, PaymentBatchesView, PaymentBatchView,
    PositivePayView, ReportCenterView, ReportRunFileView, ReportSchedulesView, ReportSendNowView, SavedReportsView,
    SavedReportView, StockItemViewSet, StockJournalCancelView, StockJournalView, StockOnHandView,
    StockSummaryView, StockValuationView, TagPnlView, WebhookRetryView, WebhookViewSet,
)
from .views_erp import (
    ErpActionsView, ErpBankAccountsView, ErpDocumentRetryView, ErpDocumentsView, ErpLinkSettingsView, ErpStatusView,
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
# Phase 1
router.register(r'roles',            FinanceRoleViewSet,   basename='finance-role')
router.register(r'bank-rules',       BankRuleViewSet,      basename='finance-bank-rule')
router.register(r'recurring',        RecurringViewSet,     basename='finance-recurring')
router.register(r'budgets',          BudgetViewSet,        basename='finance-budget')
router.register(r'asset-categories', AssetCategoryViewSet, basename='finance-asset-category')
router.register(r'assets',           FixedAssetViewSet,    basename='finance-asset')
router.register(r'tds-sections',     TdsSectionViewSet,    basename='finance-tds-section')
router.register(r'currencies',       CurrencyViewSet,      basename='finance-currency')
# Phase 2
router.register(r'close-tasks',      CloseTaskViewSet,     basename='finance-close-task')
# Phase 3
router.register(r'branches',         BranchViewSet,        basename='finance-branch')
router.register(r'dimensions',       DimensionViewSet,     basename='finance-dimension')
router.register(r'dimension-values', DimensionValueViewSet, basename='finance-dimension-value')
router.register(r'godowns',          GodownViewSet,        basename='finance-godown')
router.register(r'stock-items',      StockItemViewSet,     basename='finance-stock-item')
router.register(r'bank-feeds',       BankFeedViewSet,      basename='finance-bank-feed')
router.register(r'webhooks',         WebhookViewSet,       basename='finance-webhook')

urlpatterns = [
    path('setup/',                      FinanceSetupView.as_view()),
    path('settings/',                   FinanceSettingsView.as_view()),
    path('dashboard/',                  FinanceDashboardView.as_view()),
    path('reports/trial-balance/',      TrialBalanceView.as_view()),
    path('reports/profit-loss/',        ProfitLossView.as_view()),
    path('reports/balance-sheet/',      BalanceSheetView.as_view()),
    path('reports/outstanding/',        OutstandingView.as_view()),
    path('reports/export/',             FinanceExportView.as_view()),
    path('reports/cash-flow/',          CashFlowView.as_view()),
    path('reports/schedule-iii/',       ScheduleIIIView.as_view()),

    path('access/me/',                  MyAccessView.as_view()),
    path('access/members/',             MembersView.as_view()),
    path('access/sod/',                 SodView.as_view()),
    path('approval-rules/<uuid:pk>/levels/', ApprovalLevelsView.as_view()),

    path('banking/summary/',            BankSummaryView.as_view()),
    path('banking/import/',             BankImportView.as_view()),
    path('banking/auto-match/',         BankAutoMatchView.as_view()),
    path('banking/brs/',                BrsView.as_view()),
    path('banking/<uuid:pk>/workspace/', BankWorkspaceView.as_view()),
    path('banking/lines/<uuid:pk>/<str:act>/', BankLineActionView.as_view()),
    path('banking/entries/<uuid:pk>/bank-date/', BankDateView.as_view()),
    path('banking/statements/<uuid:pk>/', BankStatementDeleteView.as_view()),

    path('tds/<str:what>/',             TdsView.as_view()),

    path('gst/returns/',                GstReturnListView.as_view()),
    path('gst/2b/',                     Gstr2bView.as_view()),
    path('gst/invoices/',               GstInvoicesView.as_view()),
    path('gst/gstins/',                 GstinsView.as_view()),   # before gst/<kind>/, which would otherwise catch it
    path('gst/<str:kind>/<uuid:pk>/',   EDocView.as_view()),
    path('gst/<str:kind>/',             GstReturnView.as_view()),

    path('forex/<str:what>/',           ForexView.as_view()),
    path('import/',                     ImportView.as_view()),
    path('backups/',                    BackupView.as_view()),

    # Phase 2
    path('ai/status/',                  AiStatusView.as_view()),
    path('capture/',                    CaptureView.as_view()),
    path('capture/<uuid:pk>/',          CaptureDetailView.as_view()),
    path('capture/<uuid:pk>/<str:act>/', CaptureActionView.as_view()),
    path('assistant/',                  AssistantView.as_view()),
    path('guardian/',                   GuardianView.as_view()),
    path('guardian/review/',            GuardianReviewView.as_view()),
    path('forecast/',                   ForecastView.as_view()),
    path('close/',                      CloseOverviewView.as_view()),
    path('close/<int:pk>/',             CloseChecklistView.as_view()),
    path('close/<int:pk>/<str:act>/',   CloseChecklistView.as_view()),
    path('integrity/',                  IntegrityView.as_view()),
    path('audit/engagements/',          EngagementsView.as_view()),
    path('audit/engagements/<uuid:pk>/', EngagementDetailView.as_view()),
    path('audit/engagements/<uuid:pk>/<str:act>/', EngagementActionView.as_view()),
    path('audit/samples/<uuid:pk>/',    SampleView.as_view()),
    path('audit/items/<int:pk>/',       SampleItemView.as_view()),
    path('audit/queries/<uuid:pk>/',    QueryView.as_view()),
    path('collections/',                CollectionsView.as_view()),
    path('collections/interest/',       InterestView.as_view()),
    path('collections/credit-check/',   CreditCheckView.as_view()),
    path('collections/<uuid:pk>/<str:act>/', CollectionPartyView.as_view()),
    path('itc/',                        ItcView.as_view()),
    path('variance/',                   VarianceView.as_view()),
    path('working-capital/',            WorkingCapitalView.as_view()),
    path('search/',                     SearchView.as_view()),

    # Phase 3
    path('tags/pnl/',                   TagPnlView.as_view()),
    path('inventory/summary/',          StockSummaryView.as_view()),
    path('inventory/on-hand/',          StockOnHandView.as_view()),
    path('inventory/journals/',         StockJournalView.as_view()),
    path('inventory/journals/<uuid:pk>/cancel/', StockJournalCancelView.as_view()),
    path('inventory/valuation/',        StockValuationView.as_view()),
    path('cheques/',                    ChequeRegisterView.as_view()),
    path('cheques/spoilt/',             ChequeSpoiltView.as_view()),
    path('cheques/books/',              ChequeBookView.as_view()),
    path('cheques/positive-pay/',       PositivePayView.as_view()),
    path('cheques/layout/<uuid:pk>/',   ChequeLayoutView.as_view()),
    path('cheques/<uuid:pk>/<str:act>/', ChequeActionView.as_view()),
    path('payments/bills/',             PayableBillsView.as_view()),
    path('payments/batches/',           PaymentBatchesView.as_view()),
    path('payments/batches/<uuid:pk>/', PaymentBatchView.as_view()),
    path('payments/batches/<uuid:pk>/<str:act>/', PaymentBatchView.as_view()),
    path('payments/format/<uuid:pk>/',  BankFileFormatView.as_view()),
    path('report-center/',              ReportCenterView.as_view()),
    path('report-center/saved/',        SavedReportsView.as_view()),
    path('report-center/saved/<uuid:pk>/', SavedReportView.as_view()),
    path('report-center/saved/<uuid:pk>/<str:act>/', SavedReportView.as_view()),
    path('report-center/schedules/',    ReportSchedulesView.as_view()),
    path('report-center/schedules/<uuid:pk>/', ReportSchedulesView.as_view()),
    path('report-center/schedules/<uuid:pk>/send-now/', ReportSendNowView.as_view()),
    path('report-center/runs/<uuid:pk>/file/', ReportRunFileView.as_view()),
    path('consolidation/groups/',       GroupsView.as_view()),
    path('consolidation/groups/<uuid:pk>/', GroupView.as_view()),
    path('consolidation/groups/<uuid:pk>/<str:act>/', GroupView.as_view()),
    path('consolidation/members/<int:pk>/', GroupMemberView.as_view()),
    path('consolidation/intercompany/<int:pk>/', IntercompanyDeleteView.as_view()),
    path('consolidation/link-code/',    GroupLinkCodeView.as_view()),
    path('developer/',                  DeveloperInfoView.as_view()),
    path('developer/keys/',             ApiKeysView.as_view()),
    path('developer/keys/<uuid:pk>/revoke/', ApiKeyRevokeView.as_view()),
    path('webhook-deliveries/<uuid:pk>/retry/', WebhookRetryView.as_view()),
    path('gsp/status/',                 GspStatusView.as_view()),
    path('gsp/<uuid:pk>/<str:act>/',    GspActionView.as_view()),
    path('mobile/home/',                MobileHomeView.as_view()),
    path('mobile/link/',                MobileLinkView.as_view()),
    # ERP link
    path('erp-link/settings/',          ErpLinkSettingsView.as_view()),
    path('erp-link/documents/',         ErpDocumentsView.as_view()),
    path('erp-link/documents/<uuid:pk>/retry/', ErpDocumentRetryView.as_view()),
    path('erp-link/actions/',           ErpActionsView.as_view()),
    path('erp-link/status/',            ErpStatusView.as_view()),
    path('erp-link/bank-accounts/',     ErpBankAccountsView.as_view()),
] + router.urls
