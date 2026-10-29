"""Attendance & leave: requests, approvals, team views, monthly register (JSON + Excel)."""
from io import BytesIO

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .access import IsTenantMember, hr_context, ist_time, today
from .models import AttendanceCorrection, AttendanceRecord, Employee, Holiday, LeaveRequest
from .serializers import AttendanceCorrectionSerializer, AttendanceRecordSerializer, LeaveRequestSerializer
from .views import HRModelViewSet

MEMBER = [IsAuthenticated, IsTenantMember]


def visible_employee_ids(ctx):
    """None = everyone (HR manager). Otherwise self + direct reportees."""
    if ctx.is_manager:
        return None
    ids = list(ctx.reportee_ids())
    if ctx.employee:
        ids.append(ctx.employee.pk)
    return ids


def scoped_employees(request, include_exited=False):
    ctx = hr_context(request)
    qs = Employee.objects.filter(tenant=request.tenant).select_related('department', 'office')
    if not include_exited:
        qs = qs.exclude(status='EXITED')
    ids = visible_employee_ids(ctx)
    if ids is not None:
        qs = qs.filter(pk__in=ids)
    dept = request.query_params.get('department')
    return qs.filter(department_id=dept) if dept else qs


class _RequestViewSet(HRModelViewSet):
    """Shared scope + approve / reject / cancel for leave and attendance-correction requests."""
    permission_classes = MEMBER
    http_method_names = ['get', 'post']
    label = ''

    def get_queryset(self):
        qs = super().get_queryset().select_related('employee', 'decided_by')
        ids = visible_employee_ids(self.hr)
        if ids is not None:
            qs = qs.filter(employee_id__in=ids)
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        if p.get('employee'):
            qs = qs.filter(employee_id=p['employee'])
        if p.get('mine') and self.hr.employee:
            qs = qs.filter(employee=self.hr.employee)
        if p.get('to_decide'):
            qs = qs.filter(status='PENDING')
            if self.hr.employee:
                qs = qs.exclude(employee=self.hr.employee)
            if not self.hr.is_manager:
                qs = qs.filter(employee__reporting_manager=self.hr.employee)
        return qs

    def target_employee(self):
        """Whose request this is: managers may file for anyone; others only for themselves."""
        emp_id = self.request.data.get('employee')
        if emp_id and self.hr.is_manager:
            emp = Employee.objects.filter(tenant=self.request.tenant, pk=emp_id).first()
            if not emp:
                raise ValidationError({'employee': 'Not found.'})
            return emp
        if not self.hr.employee:
            raise ValidationError('Your HR profile is not set up yet. Please ask HR.')
        return self.hr.employee

    def _decide(self, new_status):
        obj = self.get_object()
        if obj.status != 'PENDING':
            raise ValidationError('This request is already decided.')
        if not self.hr.can_approve_for(obj.employee):
            raise PermissionDenied('You cannot decide this request.')
        obj.status, obj.decided_by, obj.decided_at = new_status, self.request.user, timezone.now()
        if hasattr(obj, 'decision_note'):
            obj.decision_note = (self.request.data.get('note') or '')[:255]
        return obj

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def approve(self, request, pk=None):
        obj = self._decide('APPROVED')
        obj.save()
        self.on_approved(obj)
        services.audit(request, f'{self.label} approved', obj.employee, self.describe(obj))
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        obj = self._decide('REJECTED')
        obj.save()
        services.audit(request, f'{self.label} rejected', obj.employee, self.describe(obj))
        return Response(self.get_serializer(obj).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        obj = self.get_object()
        own = self.hr.employee and obj.employee_id == self.hr.employee.pk
        if not (own or self.hr.is_manager):
            raise PermissionDenied('You cannot cancel this request.')
        if obj.status == 'PENDING' or (obj.status == 'APPROVED' and self.can_cancel_approved(obj)):
            obj.status = 'CANCELLED'
            obj.save(update_fields=['status'])
            services.audit(request, f'{self.label} cancelled', obj.employee, self.describe(obj))
            return Response(self.get_serializer(obj).data)
        raise ValidationError('This request can no longer be cancelled.')

    def on_approved(self, obj):
        pass

    def can_cancel_approved(self, obj):
        return False

    def describe(self, obj):
        return ''


class LeaveRequestViewSet(_RequestViewSet):
    queryset = LeaveRequest.objects.select_related('leave_type')
    serializer_class = LeaveRequestSerializer
    label = 'Leave'

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get('year'):
            qs = qs.filter(start_date__year=p['year'])
        return qs

    def perform_create(self, serializer):
        emp = self.target_employee()
        d = serializer.validated_data
        if emp.status == 'EXITED':
            raise ValidationError('This employee has exited.')
        days = services.leave_days(emp, d['start_date'], d['end_date'], d.get('half_day'))
        if days <= 0:
            raise ValidationError('There are no working days in the dates you chose.')
        clash = LeaveRequest.objects.filter(employee=emp, status__in=('PENDING', 'APPROVED'),
                                            start_date__lte=d['end_date'], end_date__gte=d['start_date'])
        if clash.exists():
            raise ValidationError('These dates overlap another leave request.')
        lt = d['leave_type']
        if lt.is_paid:
            bal = next((b for b in services.balances(emp, d['start_date'].year, [lt])), None)
            if bal and days > bal['available']:
                raise ValidationError(f"Not enough {lt.name} balance: {bal['available']:g} day(s) available.")
        obj = serializer.save(tenant=self.request.tenant, employee=emp, days=days)
        services.audit(self.request, 'Leave applied', emp, self.describe(obj))

    def can_cancel_approved(self, obj):
        return self.hr.is_manager or obj.start_date > today()

    def describe(self, obj):
        return f'{obj.leave_type.code} {obj.start_date} to {obj.end_date} ({obj.days:g} d)'


class AttendanceCorrectionViewSet(_RequestViewSet):
    queryset = AttendanceCorrection.objects.all()
    serializer_class = AttendanceCorrectionSerializer
    label = 'Attendance correction'

    @transaction.atomic
    def perform_create(self, serializer):
        emp = self.target_employee()
        d = serializer.validated_data
        if d['date'] < emp.date_of_joining:
            raise ValidationError({'date': 'This is before the joining date.'})
        if AttendanceCorrection.objects.filter(employee=emp, date=d['date'], status='PENDING').exists():
            raise ValidationError('A correction for this day is already waiting for approval.')
        obj = serializer.save(tenant=self.request.tenant, employee=emp)
        services.audit(self.request, 'Attendance correction requested', emp, self.describe(obj))
        # An HR manager fixing someone else's day needs no second approval.
        if self.hr.can_approve_for(emp) and self.hr.is_manager:
            obj.status, obj.decided_by, obj.decided_at = 'APPROVED', self.request.user, timezone.now()
            obj.save()
            self.on_approved(obj)

    def on_approved(self, obj):
        AttendanceRecord.objects.update_or_create(
            employee=obj.employee, date=obj.date,
            defaults={'tenant': obj.tenant, 'source': 'CORRECTION', 'note': obj.reason[:255],
                      'punch_in': services.combine_ist(obj.date, obj.punch_in),
                      'punch_out': services.combine_ist(obj.date, obj.punch_out)})

    def describe(self, obj):
        return f'{obj.date} {obj.punch_in:%H:%M}-{obj.punch_out:%H:%M}'


class AttendanceRecordViewSet(HRModelViewSet):
    """Raw punches (read-only). Changes go through corrections so there is always a trail."""
    permission_classes = MEMBER
    queryset = AttendanceRecord.objects.select_related('employee')
    serializer_class = AttendanceRecordSerializer
    http_method_names = ['get']

    def get_queryset(self):
        qs = super().get_queryset()
        ids = visible_employee_ids(self.hr)
        if ids is not None:
            qs = qs.filter(employee_id__in=ids)
        p = self.request.query_params
        if p.get('employee'):
            qs = qs.filter(employee_id=p['employee'])
        if p.get('month'):
            first, last = services.month_bounds(p['month'])
            qs = qs.filter(date__range=(first, last))
        if p.get('date'):
            qs = qs.filter(date=p['date'])
        return qs


class TeamTodayView(APIView):
    """Today's status for everyone I can see (HR manager: whole company; others: my reportees)."""
    permission_classes = MEMBER

    def get(self, request):
        ctx = hr_context(request)
        emps = list(scoped_employees(request))
        if not ctx.is_manager and ctx.employee:
            emps = [e for e in emps if e.pk != ctx.employee.pk]
        d = today()
        book = services.DayBook(request.tenant, emps, d, d)
        rows = []
        for e in emps:
            rec = book.records.get((e.pk, d))
            lr = book.leaves.get((e.pk, d))
            rows.append({
                'id': e.pk, 'name': e.full_name, 'code': e.employee_code, 'designation': e.designation,
                'department': e.department.name if e.department else '', 'work_mode': e.work_mode,
                'status': book.status(e, d), 'late': book.is_late(rec),
                'in_time': ist_time(rec.punch_in) if rec else None,
                'out_time': ist_time(rec.punch_out) if rec else None,
                'leave_type': lr.leave_type.name if lr else '',
            })
        counts = {}
        for r in rows:
            counts[r['status'] or 'NA'] = counts.get(r['status'] or 'NA', 0) + 1
        return Response({'date': d, 'counts': counts, 'rows': rows})


class AttendanceRegisterView(APIView):
    """Monthly register. ?month=YYYY-MM[&department=][&export=xlsx]"""
    permission_classes = MEMBER

    def get(self, request):
        first, last = services.month_bounds(request.query_params.get('month'))
        emps = [e for e in scoped_employees(request, include_exited=True)
                if e.date_of_joining <= last and not (e.date_of_exit and e.date_of_exit < first)]
        book = services.DayBook(request.tenant, emps, first, last)
        days = list(services.daterange(first, last))
        rows = []
        for e in emps:
            codes = [services.STATUS_CODES.get(book.status(e, d), '') for d in days]
            s = book.summary(e)
            rows.append({
                'id': e.pk, 'name': e.full_name, 'code': e.employee_code,
                'department': e.department.name if e.department else '', 'codes': codes,
                'present': s.get('PRESENT', 0) + s.get('WORKING', 0) + 0.5 * (s.get('HALF_DAY', 0) + s.get('HALF_LEAVE', 0)),
                'absent': s.get('ABSENT', 0) + s.get('MISSED_PUNCH', 0) + 0.5 * s.get('HALF_DAY', 0),
                'leave': s.get('LEAVE', 0) + 0.5 * s.get('HALF_LEAVE', 0),
                'late': s.get('LATE', 0),
            })
        if request.query_params.get('export') == 'xlsx':
            return self._xlsx(first, days, rows)
        return Response({'month': first.strftime('%Y-%m'), 'days': [d.isoformat() for d in days],
                         'holidays': {d.isoformat(): n for d, n in book.holidays.items()}, 'rows': rows,
                         'legend': services.STATUS_CODES})

    def _xlsx(self, first, days, rows):
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = first.strftime('%b %Y')
        head = ['Code', 'Name', 'Department'] + [d.strftime('%d %a') for d in days] + ['Present', 'Absent', 'Leave', 'Late']
        ws.append(head)
        for r in rows:
            ws.append([r['code'], r['name'], r['department']] + r['codes'] + [r['present'], r['absent'], r['leave'], r['late']])
        fills = {'A': 'FDE2E2', 'L': 'DBEAFE', 'HL': 'DBEAFE', 'H': 'FEF3C7', 'WO': 'F1F5F9', 'MP': 'FFEDD5', 'HD': 'FEF9C3'}
        for c in ws[1]:
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = PatternFill('solid', fgColor='122C41')
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        for row in ws.iter_rows(min_row=2, min_col=4, max_col=3 + len(days)):
            for c in row:
                c.alignment = Alignment(horizontal='center')
                if c.value in fills:
                    c.fill = PatternFill('solid', fgColor=fills[c.value])
        ws.column_dimensions['B'].width = 24
        ws.column_dimensions['C'].width = 16
        for i in range(4, 4 + len(days)):
            ws.column_dimensions[get_column_letter(i)].width = 6
        ws.freeze_panes = 'D2'
        ws2 = wb.create_sheet('Legend')
        for k, v in services.STATUS_CODES.items():
            ws2.append([v, k.replace('_', ' ').title()])
        buf = BytesIO()
        wb.save(buf)
        resp = HttpResponse(buf.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        resp['Content-Disposition'] = f'attachment; filename="attendance-{first:%Y-%m}.xlsx"'
        return resp


class LeaveCalendarView(APIView):
    """Who is away in a month. HR managers see everyone; others see themselves, their team and their peers."""
    permission_classes = MEMBER

    def get(self, request):
        ctx = hr_context(request)
        first, last = services.month_bounds(request.query_params.get('month'))
        qs = (LeaveRequest.objects.filter(tenant=request.tenant, status__in=('APPROVED', 'PENDING'),
                                          start_date__lte=last, end_date__gte=first)
              .select_related('employee', 'leave_type'))
        if not ctx.is_manager:
            me = ctx.employee
            if not me:
                qs = qs.none()
            else:
                cond = Q(employee=me) | Q(employee__reporting_manager=me)
                if me.reporting_manager_id:
                    cond |= Q(employee__reporting_manager_id=me.reporting_manager_id, status='APPROVED')
                qs = qs.filter(cond)
        return Response({
            'month': first.strftime('%Y-%m'),
            'leaves': [{'id': lr.pk, 'employee': lr.employee_id, 'name': lr.employee.full_name,
                        'leave_type': lr.leave_type.name, 'code': lr.leave_type.code, 'start_date': lr.start_date,
                        'end_date': lr.end_date, 'half_day': lr.half_day, 'status': lr.status} for lr in qs],
            'holidays': list(Holiday.objects.filter(tenant=request.tenant, date__range=(first, last))
                             .values('date', 'name', 'is_optional')),
        })
