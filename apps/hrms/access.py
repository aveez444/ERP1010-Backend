"""
Who may do what in HR, plus India-time helpers.

Roles come from the ERP's own TenantUser.role:
  - 'manager'  -> HR manager: sees and manages everyone in the company.
  - 'employee' -> self-service; also approves leave / corrections of their direct reportees.
HR dates follow India time. This is done inside HR code only (no middleware), so other modules are untouched.
"""
import zoneinfo
from dataclasses import dataclass
from typing import Optional

from django.utils import timezone
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission

from apps.accounts.models import TenantUser

IST = zoneinfo.ZoneInfo('Asia/Kolkata')


def now_ist():
    return timezone.localtime(timezone.now(), IST)


def today():
    return now_ist().date()


def ist_time(dt):
    return dt.astimezone(IST).strftime('%H:%M') if dt else None


@dataclass
class HRContext:
    tenant_user: Optional[TenantUser]
    employee: Optional[object]

    @property
    def is_member(self):
        return self.tenant_user is not None

    @property
    def is_manager(self):
        return self.tenant_user is not None and self.tenant_user.role == 'manager'

    def reportee_ids(self):
        if not self.employee:
            return []
        if not hasattr(self, '_reportees'):
            self._reportees = list(self.employee.reportees.exclude(status='EXITED').values_list('id', flat=True))
        return self._reportees

    def can_approve_for(self, employee):
        """Managers approve anyone except themselves; reporting managers approve their direct reportees."""
        if self.employee and employee.pk == self.employee.pk:
            return False
        return self.is_manager or employee.reporting_manager_id == getattr(self.employee, 'pk', None)


def hr_context(request):
    """Cached once per request."""
    ctx = getattr(request, '_hrms_ctx', None)
    if ctx is None:
        from .models import Employee
        tenant = getattr(request, 'tenant', None)
        tu = emp = None
        if tenant is not None and request.user.is_authenticated:
            tu = TenantUser.objects.filter(user=request.user, tenant=tenant, is_active=True).first()
            emp = (Employee.objects.filter(tenant=tenant, user=request.user)
                   .select_related('department', 'office', 'reporting_manager').first())
        ctx = HRContext(tenant_user=tu, employee=emp)
        request._hrms_ctx = ctx
    return ctx


class IsTenantMember(BasePermission):
    message = 'You are not part of this company.'

    def has_permission(self, request, view):
        return request.user.is_authenticated and hr_context(request).is_member


class IsHRManager(BasePermission):
    message = 'Only HR managers can do this.'

    def has_permission(self, request, view):
        return request.user.is_authenticated and hr_context(request).is_manager


class ManagerWritesOnly(BasePermission):
    """Everyone in the company can read; only managers can change."""
    message = 'Only HR managers can change this.'

    def has_permission(self, request, view):
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            return True
        return hr_context(request).is_manager


class HRPagination(PageNumberPagination):
    """Pages only when ?page= is sent; otherwise returns the full list (HR lists are small)."""
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 500

    def paginate_queryset(self, queryset, request, view=None):
        if 'page' not in request.query_params:
            return None
        return super().paginate_queryset(queryset, request, view)
