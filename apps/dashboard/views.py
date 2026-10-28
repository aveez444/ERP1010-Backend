
"""
Sales & Marketing Dashboard API views.

The views intentionally contain minimal business logic.

All dashboard calculations are delegated to:

    services.employee.EmployeeDashboardService
    services.manager.ManagerDashboardService
"""

from __future__ import annotations

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .serializers import (
    EmployeeDashboardSerializer,
    ManagerDashboardSerializer,
)
from .services.date_ranges import parse_query_date_context
from .services.employee import EmployeeDashboardService
from .services.manager import ManagerDashboardService
from .services.permissions import (
    get_dashboard_user_context,
    require_employee_or_manager,
    require_team_access,
)


class DashboardBaseView(APIView):
    """
    Shared dashboard API behavior.

    Authentication is handled here.

    Tenant and role validation are delegated to the permission
    service so that the same rules are not duplicated.
    """

    permission_classes = [
        IsAuthenticated,
    ]

    def get_user_context(self, request):
        context = get_dashboard_user_context(request)

        require_employee_or_manager(
            context
        )

        return context

    def get_date_context(self, request):
        return parse_query_date_context(
            request
        )

    def validation_error_response(self, message):
        return Response(
            {
                "success": False,
                "error": message,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )


class EmployeeDashboardView(DashboardBaseView):
    """
    Employee Sales & Marketing Dashboard.

    Endpoint:

        GET /api/dashboard/

    Supported parameters:

        ?period=today
        ?period=this_week
        ?period=this_month
        ?period=this_quarter
        ?period=this_year

    Custom:

        ?period=custom
        &start_date=2026-08-01
        &end_date=2026-08-04
    """

    def get(self, request, *args, **kwargs):
        try:
            context = self.get_user_context(
                request
            )

            if not context.is_employee:
                return Response(
                    {
                        "success": False,
                        "error": (
                            "This endpoint is for the employee "
                            "dashboard."
                        ),
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

            date_context = self.get_date_context(
                request
            )

        except ValueError as exc:
            return self.validation_error_response(
                str(exc)
            )

        service = EmployeeDashboardService(
            user=context.user,
            tenant=context.tenant,
            date_context=date_context,
        )

        data = service.build()

        serializer = EmployeeDashboardSerializer(
            data
        )

        return Response(
            {
                "success": True,
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class ManagerDashboardView(DashboardBaseView):
    """
    Manager/team Sales & Marketing Dashboard.

    Endpoint:

        GET /api/dashboard/manager/
    """

    def get(self, request, *args, **kwargs):
        try:
            context = self.get_user_context(
                request
            )

            require_team_access(
                context
            )

            date_context = self.get_date_context(
                request
            )

        except ValueError as exc:
            return self.validation_error_response(
                str(exc)
            )

        service = ManagerDashboardService(
            user=context.user,
            tenant=context.tenant,
            date_context=date_context,
        )

        data = service.build()

        serializer = ManagerDashboardSerializer(
            data
        )

        return Response(
            {
                "success": True,
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )

# ── Append these to the existing apps/dashboard/views.py ──
# Reuses DashboardBaseView exactly as EmployeeDashboardView / ManagerDashboardView do.

from rest_framework import status
from rest_framework.response import Response

from .serializers import (
    EmployeeProductAnalyticsSerializer,
    ManagerProductAnalyticsSerializer,
)
from .services.product_analytics import ProductAnalyticsService


class EmployeeProductAnalyticsView(DashboardBaseView):
    """
    GET /api/dashboard/products/
    Same ?period=... query params as the main employee dashboard.
    """

    def get(self, request, *args, **kwargs):
        try:
            context = self.get_user_context(request)

            if not context.is_employee:
                return Response(
                    {"success": False, "error": "This endpoint is for the employee dashboard."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            date_context = self.get_date_context(request)
        except ValueError as exc:
            return self.validation_error_response(str(exc))

        service = ProductAnalyticsService(
            user=context.user,
            tenant=context.tenant,
            date_context=date_context,
            scope="employee",
        )

        data = service.build()
        serializer = EmployeeProductAnalyticsSerializer(data)

        return Response({"success": True, "data": serializer.data}, status=status.HTTP_200_OK)


class ManagerProductAnalyticsView(DashboardBaseView):
    """
    GET /api/dashboard/manager/products/
    Same ?period=... query params as the main manager dashboard.
    """

    def get(self, request, *args, **kwargs):
        try:
            context = self.get_user_context(request)
            require_team_access(context)
            date_context = self.get_date_context(request)
        except ValueError as exc:
            return self.validation_error_response(str(exc))

        service = ProductAnalyticsService(
            user=context.user,
            tenant=context.tenant,
            date_context=date_context,
            scope="manager",
        )

        data = service.build()
        serializer = ManagerProductAnalyticsSerializer(data)

        return Response({"success": True, "data": serializer.data}, status=status.HTTP_200_OK)


# ======================================================================
# MODULE DASHBOARDS (Purchase, Inventory, Vendors, Engineering, Projects, MRP)
# ======================================================================

from .services.modules import BUILDERS as MODULE_BUILDERS  # noqa: E402

# Projects and MRP are manager modules in the sidebar; their dashboards follow the same rule.
MANAGER_ONLY_MODULES = {"projects", "mrp"}


class ModuleDashboardView(DashboardBaseView):
    """
    GET /api/dashboard/module/<module>/      module = purchase | inventory | vendors | engineering | projects | mrp
    Company-wide operational dashboard for one ERP module (tenant-scoped).
    """

    def get(self, request, module, *args, **kwargs):
        builder = MODULE_BUILDERS.get(module)
        if not builder:
            return self.validation_error_response(f"Unknown dashboard '{module}'.")
        context = self.get_user_context(request)
        if module in MANAGER_ONLY_MODULES:
            require_team_access(context)
        return Response(
            {"success": True, "data": builder(context.tenant)},
            status=status.HTTP_200_OK,
        )

