
"""
Dashboard access and tenant-scope utilities.

IMPORTANT:
    Dashboard data is tenant-specific.

Employees must only see records assigned to them.

Managers/admin-level users may see team-level information according
to the existing TenantUser role system.

This module should contain ACCESS/SCOPE logic only.
Business calculations belong in metrics.py / employee.py / manager.py.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from django.core.exceptions import PermissionDenied

from apps.accounts.models import TenantUser


@dataclass(frozen=True)
class DashboardUserContext:
    """
    Normalized information about the currently authenticated user.
    """

    user: object
    tenant: object
    tenant_user: TenantUser
    role: str

    @property
    def is_employee(self) -> bool:
        return self.role == "employee"

    @property
    def is_manager(self) -> bool:
        return self.role == "manager"

    @property
    def is_admin(self) -> bool:
        return self.role in {
            "admin",
            "owner",
            "superadmin",
        }

    @property
    def can_view_team(self) -> bool:
        return self.role in {
            "manager",
            "admin",
            "owner",
            "superadmin",
        }


def get_dashboard_user_context(request) -> DashboardUserContext:
    """
    Resolve the authenticated user inside the current tenant.

    We intentionally query TenantUser using BOTH:

        user=request.user
        tenant=request.tenant

    so a user's role in another tenant cannot accidentally affect
    dashboard permissions here.
    """

    if not request.user or not request.user.is_authenticated:
        raise PermissionDenied("Authentication is required.")

    tenant = getattr(request, "tenant", None)

    if tenant is None:
        raise PermissionDenied(
            "Tenant context is required for dashboard access."
        )

    tenant_user = (
        TenantUser.objects
        .select_related("user", "tenant")
        .filter(
            user=request.user,
            tenant=tenant,
        )
        .first()
    )

    if tenant_user is None:
        raise PermissionDenied(
            "You are not a member of this tenant."
        )

    role = (tenant_user.role or "").strip().lower()

    return DashboardUserContext(
        user=request.user,
        tenant=tenant,
        tenant_user=tenant_user,
        role=role,
    )


def require_employee_or_manager(context: DashboardUserContext) -> None:
    """
    Dashboard is intended for employee/manager-level users.

    Admin/owner roles are also allowed because they normally need
    access to management reporting.
    """

    allowed_roles = {
        "employee",
        "manager",
        "admin",
        "owner",
        "superadmin",
    }

    if context.role not in allowed_roles:
        raise PermissionDenied(
            "You do not have permission to access the sales dashboard."
        )


def require_team_access(context: DashboardUserContext) -> None:
    """
    Ensure the caller is allowed to view team-wide information.

    Employee users must never reach the manager dashboard.
    """

    if not context.can_view_team:
        raise PermissionDenied(
            "Team dashboard access is restricted to managers and administrators."
        )


def get_employee_user(context: DashboardUserContext):
    """
    Return the Django user represented by the dashboard context.

    This exists mainly to keep employee scoping code readable.
    """

    if not context.is_employee:
        raise PermissionDenied(
            "This operation is intended for an employee dashboard."
        )

    return context.user


def normalize_role(role: Optional[str]) -> str:
    """
    Small helper used by other dashboard modules when they need to
    normalize a role value.
    """

    return (role or "").strip().lower()

