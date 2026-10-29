"""Attendance & leave API."""
from collections import defaultdict
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from . import attendance, leave
from . import models as m
from . import serializers as S
from .access import approver_users
from .common import D, audit, daterange, month_bounds, notify, parse_date, settings_for, today
from .viewbase import HrCrud, HrView, bad, check_span, get_employee, ok, target_employee, year_month
from .workcal import holiday_name, holidays_between, is_week_off


# ─────────────────────────────────────────────────────────────────────────────
# Attendance
# ─────────────────────────────────────────────────────────────────────────────

class PunchView(HrView):
    parser_classes = (JSONParser, MultiPartParser, FormParser)

    def post(self, request):
        emp = self.ctx.require_employee()
        d = request.data
        p = attendance.punch(emp, kind=d.get('kind') or None, lat=d.get('lat'), lng=d.get('lng'), accuracy=d.get('accuracy'),
                             source='MOBILE' if str(d.get('mobile')) in ('1', 'true', 'True') else 'WEB',
                             device=request.META.get('HTTP_USER_AGENT', ''), selfie=request.FILES.get('selfie'), note=d.get('note', ''))
        msg = f'Punched {p.kind.lower()} at {timezone.localtime(p.at):%I:%M %p}'
        if p.location_id and p.distance_m is not None:
            msg += f' — {attendance.fmt_distance(p.distance_m)} from {p.location.name}'
        return ok({'detail': msg, 'punch': S.PunchSer(p).data})


class AttendanceListView(HrView):
    def get(self, request):
        emp = target_employee(self.ctx, request, 'attendance.view_all')
        t = today()
        start = parse_date(request.query_params.get('from'), t.replace(day=1))
        end = parse_date(request.query_params.get('to'), t)
        check_span(start, end, 93)
        attendance.rebuild(request.tenant, [emp], start, min(end, t))
        rows = m.Attendance.objects.filter(employee=emp, date__gte=start, date__lte=end).select_related('leave_type').order_by('date')
        punches = m.AttendancePunch.objects.filter(employee=emp, at__date__gte=start, at__date__lte=end).select_related('location').order_by('at')
        return ok({'employee': {'id': emp.id, 'name': emp.full_name, 'shift': str(emp.shift) if emp.shift_id else ''},
                   'rows': S.AttendanceSer(rows, many=True).data, 'punches': S.PunchSer(punches, many=True).data})


class RegisterView(HrView):
    """Monthly muster roll: employees × days with status codes, plus totals."""

    def get(self, request):
        ctx = self.ctx
        if not (ctx.can('attendance.view_all') or ctx.is_line_manager):
            raise PermissionDenied
        y, mo = year_month(request.query_params, today())
        start, end = month_bounds(y, mo)
        emps = m.Employee.objects.filter(tenant=request.tenant, date_of_joining__lte=end).filter(
            Q(date_of_exit__isnull=True) | Q(date_of_exit__gte=start)).exclude(status='ONBOARDING').select_related('department', 'designation', 'shift', 'location')
        emps = ctx.scope(emps, 'attendance.view_all', 'id')
        if request.query_params.get('department'):
            emps = emps.filter(department_id=request.query_params['department'])
        emps = list(emps.order_by('first_name'))
        summary = attendance.month_summary(request.tenant, emps, y, mo)
        rows = defaultdict(dict)
        for a in m.Attendance.objects.filter(employee__in=emps, date__gte=start, date__lte=end):
            rows[a.employee_id][a.date.day] = {'s': a.status, 'late': a.late_minutes, 'manual': a.is_manual, 'locked': a.is_locked,
                                               'r': a.remarks[:60]}
        s = settings_for(request.tenant)
        hols = holidays_between(request.tenant, start, end)
        days = [{'day': d.day, 'dow': d.strftime('%a')[0:2], 'off': is_week_off(d, s), 'holiday': holiday_name(hols, d, None) or ''}
                for d in daterange(start, end)]
        return ok({'year': y, 'month': mo, 'days': days, 'employees': [{
            'id': e.id, 'name': e.full_name, 'code': e.employee_code, 'department': e.department.name if e.department_id else '',
            'cells': rows.get(e.id, {}), 'summary': {k: (str(v) if not isinstance(v, (int, dict)) else v) for k, v in summary[e.id].items()}}
            for e in emps]})


class DailyView(HrView):
    """Everyone on one day: in / out, late, where they punched."""

    def get(self, request):
        ctx = self.ctx
        if not (ctx.can('attendance.view_all') or ctx.is_line_manager):
            raise PermissionDenied
        d = parse_date(request.query_params.get('date'), today())
        emps = m.Employee.objects.filter(tenant=request.tenant, status__in=('ACTIVE', 'ON_NOTICE'), date_of_joining__lte=d).select_related(
            'department', 'designation', 'shift', 'location')
        emps = list(ctx.scope(emps, 'attendance.view_all', 'id'))
        attendance.rebuild(request.tenant, emps, d, d)
        att = {a.employee_id: a for a in m.Attendance.objects.filter(employee__in=emps, date=d).select_related('leave_type')}
        punches = defaultdict(list)
        for p in m.AttendancePunch.objects.filter(employee__in=emps, at__date=d).select_related('location').order_by('at'):
            punches[p.employee_id].append(p)
        out, counts = [], defaultdict(int)
        for e in emps:
            a = att.get(e.id)
            st = a.status if a else ('—' if d >= today() else 'A')
            counts[st] += 1
            ps = punches.get(e.id, [])
            out.append({'employee': e.id, 'name': e.full_name, 'code': e.employee_code, 'department': e.department.name if e.department_id else '',
                        'work_mode': e.work_mode, 'status': st, 'status_label': a.get_status_display() if a else 'Not in yet',
                        'first_in': a.first_in.isoformat() if a and a.first_in else None,
                        'last_out': a.last_out.isoformat() if a and a.last_out else None,
                        'worked_minutes': a.worked_minutes if a else 0, 'late_minutes': a.late_minutes if a else 0,
                        'remarks': a.remarks if a else '', 'manual': a.is_manual if a else False,
                        'punches': [{'kind': p.kind, 'at': p.at.isoformat(), 'ok': p.geofence_ok, 'distance': p.distance_m,
                                     'location': p.location.name if p.location_id else '', 'lat': float(p.latitude) if p.latitude is not None else None,
                                     'lng': float(p.longitude) if p.longitude is not None else None, 'source': p.source} for p in ps]})
        return ok({'date': str(d), 'rows': out, 'counts': counts})


class MarkAttendanceView(HrView):
    def post(self, request):
        self.ctx.require('attendance.manage')
        d = request.data
        emps = [get_employee(self.ctx, eid) for eid in (d.get('employees') or [d.get('employee')]) if eid]
        start = parse_date(d.get('from') or d.get('date'))
        end = parse_date(d.get('to') or d.get('date'), start)
        if not emps or not start:
            return bad('Choose employees and a date.')
        check_span(start, end, 62)
        status = d.get('status')
        n = 0
        for e in emps:
            for day in daterange(start, end):
                if status == 'CLEAR':
                    attendance.clear_manual(e, day)
                else:
                    attendance.set_manual(e, day, status, request.user, d.get('remarks', ''))
                n += 1
        audit(self.ctx, request.tenant, 'attendance', None, f'Set {n} attendance day(s) to {status}')
        return ok({'detail': f'Updated {n} day(s).'})


class RebuildView(HrView):
    def post(self, request):
        self.ctx.require('attendance.manage')
        t = today()
        start = parse_date(request.data.get('from'), t.replace(day=1))
        end = min(parse_date(request.data.get('to'), t), t)
        check_span(start, end, 93)
        emps = m.Employee.objects.filter(tenant=request.tenant).exclude(status='ONBOARDING').select_related('shift')
        n = attendance.rebuild(request.tenant, emps, start, end)
        return ok({'detail': f'Recalculated {n} day(s).'})


class RegularisationViewSet(HrCrud):
    serializer_class = S.RegularisationSer
    scope_cap = 'attendance.manage'
    http_method_names = ['get', 'post']

    def filter_queryset_extra(self, qs):
        p = self.request.query_params
        scope = p.get('scope', 'mine') if self.action == 'list' else 'all'
        if scope == 'mine':
            qs = qs.filter(employee=self.ctx.employee)
        elif scope == 'team':
            qs = qs.exclude(employee=self.ctx.employee) if self.ctx.employee else qs
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        return qs.select_related('employee', 'approver')

    def create(self, request, *args, **kwargs):
        emp = self.ctx.require_employee()
        ser = S.RegularisationSer(data=request.data, context={'request': request})
        ser.is_valid(raise_exception=True)
        d = ser.validated_data['date']
        if d > today():
            return bad('You can only regularise past days or today.')
        if m.Attendance.objects.filter(employee=emp, date=d, is_locked=True).exists():
            return bad('That day is already in an approved payroll.')
        if m.Regularisation.objects.filter(employee=emp, date=d, status='PENDING').exists():
            return bad('You already asked to regularise that day.')
        r = ser.save(tenant=request.tenant, employee=emp)
        notify(request.tenant, approver_users(emp, 'attendance.manage'), f'Attendance correction from {emp.full_name}',
               f'{d:%d %b}: {r.get_reason_kind_display()} — {r.reason[:100]}', 'attendance/regularisations', 'attendance')
        return ok(S.RegularisationSer(r).data, 201)

    @action(detail=True, methods=['post'])
    def decide(self, request, pk=None):
        r = self.get_object()
        if not self.ctx.can_approve_for(r.employee, 'attendance.manage'):
            raise PermissionDenied('Only the manager or HR can decide this.')
        if r.status != 'PENDING':
            return bad('Already decided.')
        approve = bool(request.data.get('approve'))
        r.status = 'APPROVED' if approve else 'REJECTED'
        r.approver, r.decided_at, r.decision_note = request.user, timezone.now(), (request.data.get('note') or '')[:300]
        r.save()
        if approve:
            from datetime import datetime
            tz = timezone.get_current_timezone()
            if r.requested_in:
                m.AttendancePunch.objects.create(tenant=r.tenant, employee=r.employee, kind='IN', source='REGULARISED',
                                                 at=timezone.make_aware(datetime.combine(r.date, r.requested_in), tz), note=f'Regularised: {r.reason[:150]}')
            if r.requested_out:
                m.AttendancePunch.objects.create(tenant=r.tenant, employee=r.employee, kind='OUT', source='REGULARISED',
                                                 at=timezone.make_aware(datetime.combine(r.date, r.requested_out), tz), note=f'Regularised: {r.reason[:150]}')
            if not r.requested_in and not r.requested_out:
                attendance.set_manual(r.employee, r.date, r.requested_status, request.user, f'Regularised: {r.get_reason_kind_display()}')
            else:
                attendance.rebuild(r.tenant, [r.employee], r.date, r.date)
        notify(r.tenant, r.employee.user, f'Attendance correction {"approved" if approve else "not approved"}', f'{r.date:%d %b} {r.decision_note}',
               'attendance', 'attendance')
        return ok(S.RegularisationSer(r).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        r = self.get_object()
        if not self.ctx.is_self(r.employee_id) or r.status != 'PENDING':
            return bad('Only your own waiting requests can be cancelled.')
        r.status = 'CANCELLED'
        r.save(update_fields=['status'])
        return ok()


# ─────────────────────────────────────────────────────────────────────────────
# Leave
# ─────────────────────────────────────────────────────────────────────────────

class LeaveTypeViewSet(HrCrud):
    serializer_class = S.LeaveTypeSer
    edit_cap = 'leave.manage'


class BalancesView(HrView):
    def get(self, request):
        emp = target_employee(self.ctx, request, 'leave.view_all')
        y = request.query_params.get('year')
        data = leave.balances(emp, int(y) if y else None)
        return ok({**data, 'employee': {'id': emp.id, 'name': emp.full_name}})


class TeamBalancesView(HrView):
    def get(self, request):
        ctx = self.ctx
        if not (ctx.can('leave.view_all') or ctx.is_line_manager):
            raise PermissionDenied
        emps = m.Employee.objects.filter(tenant=request.tenant, status__in=('ACTIVE', 'ON_NOTICE')).select_related('department')
        emps = ctx.scope(emps, 'leave.view_all', 'id')
        if request.query_params.get('department'):
            emps = emps.filter(department_id=request.query_params['department'])
        emps = list(emps[:400])
        rows = leave.balances_many(emps, request.tenant)
        out = [{'employee': e.id, 'name': e.full_name, 'department': e.department.name if e.department_id else '',
                'types': {x['code']: {'balance': str(x['balance']), 'taken': str(x['taken']), 'pending': str(x['pending'])}
                          for x in rows[e.id]}} for e in emps]
        return ok(out)


class LeaveRequestViewSet(HrCrud):
    serializer_class = S.LeaveRequestSer
    scope_cap = 'leave.view_all'
    http_method_names = ['get', 'post']
    parser_classes = (JSONParser, MultiPartParser, FormParser)

    def filter_queryset_extra(self, qs):
        p = self.request.query_params
        scope = p.get('scope', 'mine') if self.action == 'list' else 'all'
        if scope == 'mine':
            qs = qs.filter(employee=self.ctx.employee)
        elif scope == 'team':
            qs = qs.exclude(employee=self.ctx.employee) if self.ctx.employee else qs
            if not self.ctx.can('leave.approve_all') and not self.ctx.can('leave.view_all'):
                qs = qs.filter(employee_id__in=self.ctx.team_ids)
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        if p.get('employee'):
            qs = qs.filter(employee_id=p['employee'])
        if p.get('from'):
            qs = qs.filter(end_date__gte=p['from'])
        if p.get('to'):
            qs = qs.filter(start_date__lte=p['to'])
        return qs.select_related('employee', 'leave_type', 'approver', 'handover_to')

    def create(self, request, *args, **kwargs):
        d = request.data
        on_behalf = d.get('employee') and not (self.ctx.employee and str(self.ctx.employee.id) == str(d.get('employee')))
        if on_behalf:
            emp = get_employee(self.ctx, d['employee'], 'leave.view_all')
            if not (self.ctx.can('leave.manage') or emp.id in self.ctx.team_ids):
                raise PermissionDenied('Only HR or the manager can apply leave for someone else.')
        else:
            emp = self.ctx.require_employee()
        lt = m.LeaveType.objects.filter(tenant=request.tenant, id=d.get('leave_type')).first()
        if not lt:
            return bad('Choose a leave type.')
        start, end = parse_date(d.get('start_date')), parse_date(d.get('end_date') or d.get('start_date'))
        if not start:
            return bad('Choose the dates.')
        handover = m.Employee.objects.filter(tenant=request.tenant, id=d.get('handover_to')).first() if d.get('handover_to') else None
        req = leave.apply(emp, leave_type=lt, start=start, end=end, half=d.get('half') or '', reason=d.get('reason', ''),
                          attachment=request.FILES.get('attachment'), handover_to=handover, contact=d.get('contact_during_leave', ''),
                          by_user=request.user, by_hr=bool(on_behalf), auto_approve=bool(on_behalf and str(d.get('approve')) in ('1', 'true', 'True')))
        return ok(S.LeaveRequestSer(req).data, 201)

    @action(detail=True, methods=['post'])
    def decide(self, request, pk=None):
        req = self.get_object()
        if not self.ctx.can_approve_for(req.employee, 'leave.approve_all'):
            raise PermissionDenied('Only the manager or HR can approve this — and never your own leave.')
        leave.decide(req, bool(request.data.get('approve')), request.user, request.data.get('note', ''))
        return ok(S.LeaveRequestSer(req).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        req = self.get_object()
        if self.ctx.is_self(req.employee_id):
            if req.status == 'APPROVED' and req.start_date <= today():
                return bad('This leave has started — ask your manager or HR to cancel it.')
        elif not self.ctx.can_approve_for(req.employee, 'leave.approve_all'):
            raise PermissionDenied
        leave.cancel(req, request.user, request.data.get('note', ''))
        return ok(S.LeaveRequestSer(req).data)

    @action(detail=False, methods=['post'])
    def preview(self, request):
        """How many days a request would take (before submitting)."""
        emp = target_employee(self.ctx, request, 'leave.view_all')
        lt = m.LeaveType.objects.filter(tenant=request.tenant, id=request.data.get('leave_type')).first()
        start, end = parse_date(request.data.get('start_date')), parse_date(request.data.get('end_date') or request.data.get('start_date'))
        if not (lt and start and end) or end < start:
            return ok({'days': 0})
        days = leave.count_days(emp, lt, start, end, request.data.get('half') or '')
        s = settings_for(request.tenant)
        hols = holidays_between(request.tenant, start, end)
        skipped = [{'date': str(d), 'why': holiday_name(hols, d, emp.location_id) or 'Week off'} for d in daterange(start, end)
                   if not lt.sandwich and (is_week_off(d, s, emp.shift) or holiday_name(hols, d, emp.location_id))]
        team_away = []
        if emp.reporting_manager_id:
            peers = m.Employee.objects.filter(reporting_manager_id=emp.reporting_manager_id).exclude(id=emp.id)
            for lr in m.LeaveRequest.objects.filter(employee__in=peers, status__in=('APPROVED', 'PENDING'), start_date__lte=end, end_date__gte=start).select_related('employee'):
                team_away.append({'name': lr.employee.full_name, 'from': str(lr.start_date), 'to': str(lr.end_date), 'status': lr.status})
        return ok({'days': str(days), 'skipped': skipped[:20], 'team_away': team_away})


class LeaveCalendarView(HrView):
    def get(self, request):
        ctx = self.ctx
        t = today()
        start = parse_date(request.query_params.get('from'), t.replace(day=1))
        end = parse_date(request.query_params.get('to'), start + timedelta(days=41))
        check_span(start, end, 120)
        qs = m.LeaveRequest.objects.filter(tenant=request.tenant, status__in=('APPROVED', 'PENDING'), start_date__lte=end, end_date__gte=start).select_related('employee', 'leave_type')
        if request.query_params.get('scope') == 'company' and (ctx.can('leave.view_all') or ctx.can('employee.view_all')):
            pass
        else:
            ids = set(ctx.team_ids)
            if ctx.employee:
                ids.add(ctx.employee.id)
                if ctx.employee.reporting_manager_id:      # my peers too, so I can plan around them
                    ids |= set(m.Employee.objects.filter(reporting_manager_id=ctx.employee.reporting_manager_id).values_list('id', flat=True))
            if not ctx.can('leave.view_all'):
                qs = qs.filter(employee_id__in=ids)
        if request.query_params.get('department'):
            qs = qs.filter(employee__department_id=request.query_params['department'])
        hols = m.Holiday.objects.filter(tenant=request.tenant, date__gte=start, date__lte=end)
        return ok({'from': str(start), 'to': str(end),
                   'leaves': [{'id': r.id, 'employee': r.employee_id, 'name': r.employee.full_name, 'type': r.leave_type.name,
                               'code': r.leave_type.code, 'color': r.leave_type.color, 'start': str(r.start_date), 'end': str(r.end_date),
                               'half': r.half, 'status': r.status, 'days': str(r.days)} for r in qs],
                   'holidays': [{'date': str(h.date), 'name': h.name, 'optional': h.is_optional} for h in hols]})


class LeaveLedgerView(HrView):
    def get(self, request):
        emp = target_employee(self.ctx, request, 'leave.view_all')
        s = settings_for(request.tenant)
        y = int(request.query_params.get('year') or leave.leave_year(today(), s))
        leave.ensure_credits(emp, y)
        qs = m.LeaveLedger.objects.filter(employee=emp, year=y).select_related('leave_type')
        if request.query_params.get('leave_type'):
            qs = qs.filter(leave_type_id=request.query_params['leave_type'])
        return ok(S.LeaveLedgerSer(qs, many=True).data)


class LeaveAdjustView(HrView):
    def post(self, request):
        d = request.data
        emp = get_employee(self.ctx, d.get('employee'))
        lt = m.LeaveType.objects.filter(tenant=request.tenant, id=d.get('leave_type')).first()
        kind = d.get('kind', 'ADJUST')
        if kind == 'COMP_OFF':
            if not (self.ctx.can('leave.manage') or emp.id in self.ctx.team_ids):
                raise PermissionDenied
            lt = lt or m.LeaveType.objects.filter(tenant=request.tenant, code='CO').first()
        else:
            self.ctx.require('leave.manage')
        if not lt:
            return bad('Choose a leave type.')
        days = D(d.get('days') or 1)
        if kind == 'COMP_OFF' and not (D('0.5') <= days <= D('5')):
            return bad('A comp-off is between half a day and 5 days.')
        if not d.get('note'):
            return bad('Write a short reason — it is shown in the leave history.')
        row = leave.adjust(emp, lt, days, d['note'], request.user, kind if kind in ('ADJUST', 'OPENING', 'COMP_OFF', 'ENCASH') else 'ADJUST',
                           parse_date(d.get('date')))
        audit(self.ctx, request.tenant, 'leave_adjust', emp, f'{lt.name} {days:+} for {emp.full_name}: {d["note"]}')
        if kind == 'COMP_OFF':
            notify(request.tenant, emp.user, 'Comp-off credited', f'{days} day(s) of {lt.name}: {d["note"]}', 'leave', 'leave')
        return ok(S.LeaveLedgerSer(row).data, 201)
