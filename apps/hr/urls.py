from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views_core as core
from . import views_pay as pay
from . import views_perf as perf
from . import views_lifecycle as tal
from . import views_time as tm

router = DefaultRouter(trailing_slash=True)
router.register('departments', core.DepartmentViewSet, basename='hr-departments')
router.register('designations', core.DesignationViewSet, basename='hr-designations')
router.register('grades', core.GradeViewSet, basename='hr-grades')
router.register('locations', core.LocationViewSet, basename='hr-locations')
router.register('shifts', core.ShiftViewSet, basename='hr-shifts')
router.register('holidays', core.HolidayViewSet, basename='hr-holidays')
router.register('employees', core.EmployeeViewSet, basename='hr-employees')
router.register('documents', core.DocumentViewSet, basename='hr-documents')
router.register('assets', core.AssetViewSet, basename='hr-assets')
router.register('regularisations', tm.RegularisationViewSet, basename='hr-regularisations')
router.register('leave/types', tm.LeaveTypeViewSet, basename='hr-leave-types')
router.register('leave/requests', tm.LeaveRequestViewSet, basename='hr-leave-requests')
router.register('payroll/components', pay.ComponentViewSet, basename='hr-components')
router.register('payroll/structures', pay.StructureViewSet, basename='hr-structures')
router.register('payroll/runs', pay.RunViewSet, basename='hr-runs')
router.register('payroll/loans', pay.LoanViewSet, basename='hr-loans')
router.register('payroll/settlements', pay.SettlementViewSet, basename='hr-settlements')
router.register('performance/cycles', perf.CycleViewSet, basename='hr-cycles')
router.register('performance/goals', perf.GoalViewSet, basename='hr-goals')
router.register('performance/competencies', perf.CompetencyViewSet, basename='hr-competencies')
router.register('performance/appraisals', perf.AppraisalViewSet, basename='hr-appraisals')
router.register('performance/feedback', perf.FeedbackViewSet, basename='hr-feedback')
router.register('performance/one-on-ones', perf.OneOnOneViewSet, basename='hr-one-on-ones')
router.register('performance/pips', perf.PipViewSet, basename='hr-pips')
router.register('exits', tal.SeparationViewSet, basename='hr-exits')

urlpatterns = [
    path('me/', core.MeView.as_view()),
    path('me/setup/', core.MeSetupView.as_view()),
    path('logins/', core.LoginsView.as_view()),
    path('me/profile/', core.MyProfileView.as_view()),
    path('me/team/', core.MyTeamView.as_view()),
    path('me/payslips/', pay.MyPayslipsView.as_view()),
    path('settings/', core.SettingsView.as_view()),
    path('setup/', core.SetupView.as_view()),
    path('dashboard/', core.DashboardView.as_view()),
    path('home/', core.HomeView.as_view()),
    path('notifications/', core.NotificationsView.as_view()),
    path('search/', core.SearchView.as_view()),
    path('lookups/', core.LookupsView.as_view()),
    path('access/', core.AccessView.as_view()),
    path('audit/', core.AuditView.as_view()),
    path('org-chart/', core.OrgChartView.as_view()),
    path('salary/preview/', core.SalaryPreviewView.as_view()),
    path('reports/<str:name>/', core.ReportsView.as_view()),

    path('attendance/punch/', tm.PunchView.as_view()),
    path('attendance/', tm.AttendanceListView.as_view()),
    path('attendance/register/', tm.RegisterView.as_view()),
    path('attendance/daily/', tm.DailyView.as_view()),
    path('attendance/mark/', tm.MarkAttendanceView.as_view()),
    path('attendance/rebuild/', tm.RebuildView.as_view()),
    path('leave/balances/', tm.BalancesView.as_view()),
    path('leave/team-balances/', tm.TeamBalancesView.as_view()),
    path('leave/calendar/', tm.LeaveCalendarView.as_view()),
    path('leave/ledger/', tm.LeaveLedgerView.as_view()),
    path('leave/adjust/', tm.LeaveAdjustView.as_view()),

    path('payroll/payslips/<int:pk>/', pay.PayslipView.as_view()),
    path('payroll/declaration/', pay.DeclarationView.as_view()),

    path('checklist/', tal.ChecklistView.as_view()),
    path('onboarding/', tal.OnboardingView.as_view()),

    path('', include(router.urls)),
]
