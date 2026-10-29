from django.urls import path
from rest_framework.routers import DefaultRouter

from . import views, views_me, views_time

router = DefaultRouter()
router.register(r'employees', views.EmployeeViewSet, basename='hrms-employees')
router.register(r'departments', views.DepartmentViewSet, basename='hrms-departments')
router.register(r'offices', views.OfficeLocationViewSet, basename='hrms-offices')
router.register(r'checklist-items', views.ChecklistItemViewSet, basename='hrms-checklist-items')
router.register(r'resignations', views.ResignationViewSet, basename='hrms-resignations')
router.register(r'assets', views.AssetViewSet, basename='hrms-assets')
router.register(r'holidays', views.HolidayViewSet, basename='hrms-holidays')
router.register(r'leave-types', views.LeaveTypeViewSet, basename='hrms-leave-types')
router.register(r'leave-adjustments', views.LeaveAdjustmentViewSet, basename='hrms-leave-adjustments')
router.register(r'audit-log', views.AuditLogViewSet, basename='hrms-audit-log')
router.register(r'leave-requests', views_time.LeaveRequestViewSet, basename='hrms-leave-requests')
router.register(r'corrections', views_time.AttendanceCorrectionViewSet, basename='hrms-corrections')
router.register(r'attendance', views_time.AttendanceRecordViewSet, basename='hrms-attendance')

urlpatterns = [
    path('settings/', views.HRSettingsView.as_view()),
    path('roles/', views.HRRolesView.as_view()),
    path('me/', views_me.MeView.as_view()),
    path('me/home/', views_me.MyHomeView.as_view()),
    path('me/punch/', views_me.PunchView.as_view()),
    path('me/attendance/', views_me.MyAttendanceView.as_view()),
    path('me/leave/', views_me.MyLeaveView.as_view()),
    path('command-centre/', views_me.CommandCentreView.as_view()),
    path('team/today/', views_time.TeamTodayView.as_view()),
    path('register/', views_time.AttendanceRegisterView.as_view()),
    path('leave-calendar/', views_time.LeaveCalendarView.as_view()),
] + router.urls
