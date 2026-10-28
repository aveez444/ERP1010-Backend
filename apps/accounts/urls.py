from django.urls import path
from .views import (
    TenantLoginView,
    PermissionListView,
    AssignPermissionView,
    RemovePermissionView,
    LogoutView,
    TenantEmployeeListView,
    UserPermissionListView,
    UsersListView,
    ForgotPasswordView,
    ValidateResetTokenView,
    ResetPasswordView,
    ChangePasswordView,
)
from . import views_2fa

urlpatterns = [
    path('login/', TenantLoginView.as_view()),
    # Two-step sign-in (optional per user) — see apps/accounts/twofactor.py
    path('login/2fa/', views_2fa.TwoFactorLoginView.as_view()),
    path('login/2fa/resend/', views_2fa.TwoFactorResendView.as_view()),
    path('2fa/', views_2fa.TwoFactorStatusView.as_view()),
    path('2fa/setup/', views_2fa.TwoFactorSetupView.as_view()),
    path('2fa/enable/', views_2fa.TwoFactorEnableView.as_view()),
    path('2fa/disable/', views_2fa.TwoFactorDisableView.as_view()),
    path('2fa/backup-codes/', views_2fa.TwoFactorBackupCodesView.as_view()),
    path('2fa/team/', views_2fa.TwoFactorTeamView.as_view()),
    path('2fa/team/<int:user_id>/reset/', views_2fa.TwoFactorTeamResetView.as_view()),
    path('permissions/', PermissionListView.as_view()),
    path('assign-permission/', AssignPermissionView.as_view()),
    path('remove-permission/', RemovePermissionView.as_view()),
    path("user-permissions/<int:user_id>/", UserPermissionListView.as_view()),
    path('logout/', LogoutView.as_view()),
    path("tenant/employees/", TenantEmployeeListView.as_view()),
    path("users/", UsersListView.as_view()),
    
    # Password reset endpoints
    path('forgot-password/', ForgotPasswordView.as_view(), name='forgot-password'),
    path('validate-reset-token/', ValidateResetTokenView.as_view(), name='validate-reset-token'),
    path('reset-password/', ResetPasswordView.as_view(), name='reset-password'),
    path('change-password/', ChangePasswordView.as_view(), name='change-password'),
]