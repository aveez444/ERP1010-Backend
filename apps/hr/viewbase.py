"""Shared view plumbing: India time and HrContext on every HR request, friendly errors, a CRUD base with permission + audit."""
from django.db.models import ProtectedError
from django.http import Http404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler as drf_handler

from .access import ctx_for
from .attendance import PunchError
from .common import HR_TZ, audit
from .leave import LeaveError
from .payroll import PayrollError
from .people import PeopleError
from .performance import PerformanceError

SAFE = ('GET', 'HEAD', 'OPTIONS')


def exception_handler(exc, context):
    if isinstance(exc, (LeaveError, PunchError, PayrollError, PerformanceError, PeopleError, RangeError)):
        return Response({'detail': str(exc)}, status=400)
    if isinstance(exc, ProtectedError):
        return Response({'detail': 'This is still in use elsewhere, so it cannot be deleted. Switch it off instead.'}, status=400)
    return drf_handler(exc, context)


def bad(msg, code=400):
    return Response({'detail': msg}, status=code)


class RangeError(Exception):
    """A date range or number in a request that HR will not work on (shown to the user as a 400 message)."""


def check_span(start, end, max_days):
    """Keeps one request from recalculating months or years of data at once."""
    if start and end and end < start:
        raise RangeError('The end date is before the start date.')
    if start and end and (end - start).days >= max_days:
        raise RangeError(f'Choose at most {max_days} days at a time.')


def year_month(params, default):
    try:
        y, mo = int(params.get('year') or default.year), int(params.get('month') or default.month)
    except (TypeError, ValueError):
        raise RangeError('Choose a valid month.')
    if not (2000 <= y <= 2100 and 1 <= mo <= 12):
        raise RangeError('Choose a valid month.')
    return y, mo


class HrTime:
    """Every HR request runs in India time — set here, per view, so nothing outside /api/hr/ is touched."""

    def dispatch(self, request, *args, **kwargs):
        with timezone.override(HR_TZ):
            return super().dispatch(request, *args, **kwargs)


class HrView(HrTime, APIView):
    # HR's friendly error messages apply to HR views only — no global EXCEPTION_HANDLER needed in the ERP's settings.
    def get_exception_handler(self):
        return exception_handler

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.ctx = ctx_for(request)


def get_employee(ctx, pk, cap='employee.view_all'):
    from .models import Employee
    try:
        emp = Employee.objects.select_related('department', 'designation', 'location', 'reporting_manager', 'shift', 'grade', 'user').get(
            tenant=ctx.tenant, pk=pk)
    except (Employee.DoesNotExist, ValueError):
        raise Http404
    if not ctx.can_see(emp.id, cap):
        raise PermissionDenied('You cannot see this employee.')
    return emp


def target_employee(ctx, request, cap):
    """The employee a request is about: ?employee= / body employee (if allowed), otherwise me."""
    eid = request.query_params.get('employee') or (request.data.get('employee') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
    if eid:
        return get_employee(ctx, eid, cap)
    return ctx.require_employee()


class HrCrud(HrTime, viewsets.ModelViewSet):
    """Company-scoped CRUD. view_cap / edit_cap = capabilities (None = any member may)."""

    def get_exception_handler(self):
        return exception_handler

    pagination_class = None   # HR screens expect plain lists, whatever the ERP's global pagination is
    view_cap = None
    edit_cap = None
    scope_cap = None
    scope_field = 'employee_id'
    model = None
    audit_label = None

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.ctx = ctx_for(request)
        if self.view_cap and request.method in SAFE:
            self.ctx.require(self.view_cap)
        if self.edit_cap and request.method not in SAFE:
            self.ctx.require(self.edit_cap)

    def get_queryset(self):
        qs = self.serializer_class.Meta.model.objects.filter(tenant=self.request.tenant)
        if self.scope_cap:
            qs = self.ctx.scope(qs, self.scope_cap, self.scope_field)
        return self.filter_queryset_extra(qs)

    def filter_queryset_extra(self, qs):
        return qs

    def get_serializer_context(self):
        c = super().get_serializer_context()
        c['ctx'] = getattr(self, 'ctx', None)
        return c

    def _label(self, obj):
        return self.audit_label or obj.__class__._meta.verbose_name

    def perform_create(self, serializer):
        obj = serializer.save(tenant=self.request.tenant, **self.extra_save())
        audit(self.ctx, self.request.tenant, 'create', obj, f'Added {self._label(obj)}: {obj}')

    def extra_save(self):
        return {}

    def perform_update(self, serializer):
        obj = serializer.save()
        audit(self.ctx, self.request.tenant, 'update', obj, f'Changed {self._label(obj)}: {obj}',
              {k: str(v) for k, v in serializer.validated_data.items() if not hasattr(v, 'read')})

    def perform_destroy(self, instance):
        audit(self.ctx, self.request.tenant, 'delete', instance, f'Deleted {self._label(instance)}: {instance}')
        instance.delete()

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return bad('This is still in use elsewhere, so it cannot be deleted. Switch it off instead.')


def ok(data=None, code=status.HTTP_200_OK):
    return Response(data if data is not None else {'detail': 'Done.'}, status=code)
