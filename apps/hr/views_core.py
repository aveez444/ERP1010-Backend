"""Core HR API: me, settings & setup, dashboard, self-service home, notifications, search, access, lookups,
organisation masters, employees (+documents, salary, login, job changes), org chart, assets. (HR V1)"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.db.models import Q
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from . import attendance, insights, leave, payroll, people, performance
from . import models as m
from . import serializers as S
from .access import CAPABILITIES, ROLE_CAPS, ROLE_LABELS, may_manage_login
from .common import D, audit, parse_date, settings_for, today
from .statutory import DECLARATION_FIELDS, PT_RULES, STATE_NAMES
from .viewbase import HrCrud, HrView, bad, get_employee, ok, year_month

PERSONAL_FIELDS = ('phone', 'alt_phone', 'personal_email', 'current_address', 'permanent_address', 'city', 'state', 'pincode',
                   'emergency_name', 'emergency_relation', 'emergency_phone', 'marital_status', 'blood_group', 'family',
                   'education', 'experience')


def emp_brief(e):
    if not e:
        return None
    return {'id': e.id, 'name': e.full_name, 'code': e.employee_code, 'first_name': e.first_name,
            'designation': e.designation.name if e.designation_id else '', 'department': e.department.name if e.department_id else '',
            'work_mode': e.work_mode, 'photo': e.photo.url if e.photo else None, 'gender': e.gender,
            'manager': e.reporting_manager.full_name if e.reporting_manager_id else '', 'location': e.location.name if e.location_id else ''}


class MeView(HrView):
    def get(self, request):
        s = settings_for(request.tenant)
        if s.setup_done:
            people.tidy_statuses(request.tenant)   # joiners whose day has come, finished notice periods (two quick updates)
        unread = m.HrNotification.objects.filter(tenant=request.tenant, user=request.user, is_read=False).count()
        return ok({**self.ctx.as_dict(), 'employee': emp_brief(self.ctx.employee), 'company': request.tenant.company_name,
                   'username': request.user.username, 'full_name': request.user.get_full_name() or request.user.username,
                   'setup_done': s.setup_done, 'is_demo': s.is_demo,
                   'unread': unread, 'today': str(today())})


class SettingsView(HrView):
    def get(self, request):
        s = settings_for(request.tenant)
        data = S.SettingsSer(s).data
        data['pt_states'] = [{'code': k, 'name': v['name']} for k, v in PT_RULES.items()]
        data['states'] = [{'code': k, 'name': v} for k, v in sorted(STATE_NAMES.items(), key=lambda x: x[1])]
        return ok(data)

    def patch(self, request):
        self.ctx.require('settings.manage')
        s = settings_for(request.tenant)
        ser = S.SettingsSer(s, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        audit(self.ctx, request.tenant, 'settings', s, 'Changed HR settings', {k: str(v) for k, v in ser.validated_data.items()})
        return self.get(request)


class SetupView(HrView):
    def post(self, request):
        self.ctx.require('settings.manage')
        from .setup import run_setup
        run_setup(request.tenant, departments=request.data.get('departments', True))
        audit(self.ctx, request.tenant, 'setup', None, 'Ran HR setup')
        return ok({'detail': 'HR is set up: leave policy, salary structures, shifts, holidays and competencies are ready.'})


class DashboardView(HrView):
    def get(self, request):
        if not (self.ctx.can('employee.view_all') or self.ctx.is_line_manager or self.ctx.can('reports.view')):
            raise PermissionDenied('The HR dashboard is for HR and managers. Open My HR instead.')
        return ok(insights.dashboard(self.ctx))


class HomeView(HrView):
    """Employee self-service home: today, punch, balances, goals, payslip, holidays, team & approvals."""

    def get(self, request):
        ctx = self.ctx
        emp = ctx.employee
        t = today()
        out = {'employee': emp_brief(emp), 'today': str(t)}
        if emp:
            attendance.rebuild(request.tenant, [emp], t, t)
            att = m.Attendance.objects.filter(employee=emp, date=t).first()
            punches = list(m.AttendancePunch.objects.filter(employee=emp, at__date=t).order_by('at'))
            out['attendance'] = {
                'status': att.status if att else None, 'status_label': att.get_status_display() if att else 'Not punched in',
                'first_in': att.first_in.isoformat() if att and att.first_in else None,
                'last_out': att.last_out.isoformat() if att and att.last_out else None,
                'worked_minutes': att.worked_minutes if att else 0, 'late_minutes': att.late_minutes if att else 0,
                'punched_in': bool(punches) and punches[-1].kind == 'IN' and (att is None or att.last_out is None or att.last_out != att.first_in),
                'punches': [{'kind': p.kind, 'at': p.at.isoformat(), 'ok': p.geofence_ok, 'distance': p.distance_m,
                             'location': p.location.name if p.location_id else ''} for p in punches],
                'office': {'name': emp.location.name, 'lat': float(emp.location.latitude) if emp.location and emp.location.latitude is not None else None,
                           'lng': float(emp.location.longitude) if emp.location and emp.location.longitude is not None else None,
                           'radius': emp.location.radius_m} if emp.location_id else None,
                'work_mode': emp.work_mode, 'shift': str(emp.shift) if emp.shift_id else '',
                'punch_rule': attendance.punch_policy(emp), 'punch_rule_text': attendance.POLICY_TEXT[attendance.punch_policy(emp)],
            }
            month_start = t.replace(day=1)
            rows = m.Attendance.objects.filter(employee=emp, date__gte=month_start, date__lte=t)
            out['month'] = {'present': rows.filter(status__in=('P', 'OD', 'WFH')).count(), 'half': rows.filter(status='HD').count(),
                            'absent': rows.filter(status='A').count(), 'leave': rows.filter(status='L').count(),
                            'late': rows.filter(late_minutes__gt=0).count()}
            out['balances'] = [b for b in leave.balances(emp)['types'] if b['applicable'] and (b['credited'] or b['balance'] or b['unlimited'])]
            out['leave_requests'] = S.LeaveRequestSer(m.LeaveRequest.objects.filter(employee=emp).order_by('-created_at')[:5], many=True).data
            goals = list(m.Goal.objects.filter(employee=emp, status='ACTIVE').order_by('due_date')[:6])
            for g in goals:
                if g.source != 'MANUAL':
                    performance.refresh_goal(g)
            out['goals'] = S.GoalSer(goals, many=True, context={'request': request}).data
            out['achievement'] = str(performance.weighted_achievement(goals) or 0)
            slip = m.Payslip.objects.filter(employee=emp, run__status__in=('APPROVED', 'PAID'), on_hold=False).select_related('run').order_by('-run__year', '-run__month').first()
            out['payslip'] = {'id': slip.id, 'period': slip.run.period_label, 'net': str(slip.net_pay), 'gross': str(slip.gross)} if slip else None
            appr = m.Appraisal.objects.filter(employee=emp).exclude(cycle__status='CLOSED').select_related('cycle').first()
            out['appraisal'] = {'id': appr.id, 'cycle': appr.cycle.name, 'status': appr.status, 'status_label': appr.get_status_display()} if appr else None
            out['kudos'] = S.FeedbackSer(m.Feedback.objects.filter(receiver=emp, kind='KUDOS').order_by('-created_at')[:3], many=True,
                                         context={'request': request}).data
        out['holidays'] = [{'date': str(h.date), 'name': h.name, 'optional': h.is_optional}
                           for h in m.Holiday.objects.filter(tenant=request.tenant, date__gte=t).order_by('date')[:5]]
        if ctx.is_line_manager:
            team = list(m.Employee.objects.filter(id__in=ctx.direct_ids, status__in=('ACTIVE', 'ON_NOTICE')).select_related('designation'))
            attendance.rebuild(request.tenant, team, t, t)
            att_map = {a.employee_id: a for a in m.Attendance.objects.filter(employee__in=team, date=t)}
            out['team'] = [{**emp_brief(e), 'status': att_map[e.id].status if e.id in att_map else None,
                            'status_label': att_map[e.id].get_status_display() if e.id in att_map else 'Not in yet',
                            'late': att_map[e.id].late_minutes if e.id in att_map else 0} for e in team]
        out['approvals'] = _my_approvals(ctx)
        return ok(out)


def _my_approvals(ctx):
    t = ctx.tenant

    def scope(qs, cap):
        if ctx.can(cap):
            return qs.exclude(employee=ctx.employee) if ctx.employee else qs
        return qs.filter(employee_id__in=ctx.team_ids)
    return {
        'leave': scope(m.LeaveRequest.objects.filter(tenant=t, status='PENDING'), 'leave.approve_all').count(),
        'regularisation': scope(m.Regularisation.objects.filter(tenant=t, status='PENDING'), 'attendance.manage').count(),
        'goals': scope(m.Goal.objects.filter(tenant=t, status='PENDING'), 'performance.manage').count(),
        'reviews': m.Appraisal.objects.filter(tenant=t, status='MANAGER_REVIEW', reviewer=ctx.employee).count() if ctx.employee else 0,
        'feedback_requests': m.Feedback.objects.filter(tenant=t, giver=ctx.employee, status='REQUESTED').count() if ctx.employee else 0,
        'loans': m.Loan.objects.filter(tenant=t, status='PENDING').count() if ctx.can('payroll.approve') else 0,
        'exits': scope(m.Separation.objects.filter(tenant=t, status__in=('SUBMITTED', 'MANAGER_APPROVED')), 'employee.manage').count(),
    }


class NotificationsView(HrView):
    def get(self, request):
        qs = m.HrNotification.objects.filter(tenant=request.tenant, user=request.user)[:60]
        return ok([{'id': n.id, 'title': n.title, 'body': n.body, 'link': n.link, 'kind': n.kind, 'is_read': n.is_read,
                    'created_at': n.created_at.isoformat()} for n in qs])

    def post(self, request):
        qs = m.HrNotification.objects.filter(tenant=request.tenant, user=request.user, is_read=False)
        if request.data.get('id'):
            qs = qs.filter(id=request.data['id'])
        qs.update(is_read=True)
        return ok()


class SearchView(HrView):
    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        if len(q) < 2:
            return ok([])
        qs = m.Employee.objects.filter(tenant=request.tenant).filter(
            Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(employee_code__icontains=q) | Q(work_email__icontains=q)
            | Q(phone__icontains=q)).select_related('designation', 'department')
        qs = self.ctx.scope(qs, 'employee.view_all', 'id')
        return ok([emp_brief(e) | {'status': e.status} for e in qs[:12]])


class LookupsView(HrView):
    """Everything a form needs in one call."""

    def get(self, request):
        t = request.tenant
        emps = m.Employee.objects.filter(tenant=t, status__in=('ACTIVE', 'ON_NOTICE', 'ONBOARDING')).select_related('designation').order_by('first_name')
        return ok({
            'departments': [{'id': d.id, 'name': d.name} for d in m.Department.objects.filter(tenant=t, is_active=True)],
            'designations': [{'id': d.id, 'name': d.name, 'level': d.level} for d in m.Designation.objects.filter(tenant=t, is_active=True)],
            'grades': [{'id': g.id, 'name': g.code + (f' — {g.name}' if g.name else ''), 'notice_days': g.notice_days} for g in m.Grade.objects.filter(tenant=t)],
            'locations': [{'id': x.id, 'name': x.name, 'state': x.state} for x in m.WorkLocation.objects.filter(tenant=t, is_active=True)],
            'shifts': [{'id': x.id, 'name': str(x)} for x in m.Shift.objects.filter(tenant=t)],
            'employees': [{'id': e.id, 'name': e.full_name, 'code': e.employee_code, 'designation': e.designation.name if e.designation_id else '',
                           'work_mode': e.work_mode, 'has_login': bool(e.user_id)} for e in emps],
            'leave_types': [{'id': x.id, 'name': x.name, 'code': x.code, 'color': x.color, 'allow_half_day': x.allow_half_day,
                             'is_paid': x.is_paid} for x in m.LeaveType.objects.filter(tenant=t, is_active=True)],
            'structures': [{'id': x.id, 'name': x.name, 'is_default': x.is_default} for x in m.SalaryStructure.objects.filter(tenant=t, is_active=True)],
            'components': [{'id': x.id, 'code': x.code, 'name': x.name, 'kind': x.kind, 'calc': x.calc}
                           for x in m.SalaryComponent.objects.filter(tenant=t, is_active=True)],
            'competencies': [{'id': x.id, 'name': x.name, 'description': x.description, 'category': x.category}
                             for x in m.Competency.objects.filter(tenant=t, is_active=True)],
            'cycles': [{'id': x.id, 'name': x.name, 'status': x.status, 'start_date': str(x.start_date), 'end_date': str(x.end_date)}
                       for x in m.ReviewCycle.objects.filter(tenant=t)],
            'states': [{'code': k, 'name': v} for k, v in sorted(STATE_NAMES.items(), key=lambda x: x[1])],
            'choices': {
                'gender': m.Employee.GENDERS, 'marital': m.Employee.MARITAL, 'employment_type': m.Employee.TYPES,
                'status': m.Employee.STATUSES, 'work_mode': m.Employee.WORK_MODES, 'punch_rule': m.Employee.PUNCH_RULES, 'payment_mode': m.Employee.PAY_MODES,
                'regime': m.HrSettings.REGIMES, 'document': m.EmployeeDocument.KINDS, 'event': m.EmploymentEvent.KINDS,
                'attendance': m.Attendance.STATUSES, 'regularisation': m.Regularisation.REASONS,
                'goal_kind': m.Goal.KINDS, 'goal_category': m.Goal.CATEGORIES, 'goal_metric': m.Goal.METRICS,
                # HR V1: automatic goal sources from field visits and training come with those modules
                'goal_source': [x for x in m.Goal.SOURCES if not (x[0].startswith('FIELD_') or x[0] == 'TRAINING')],
                'confidence': m.GoalCheckIn.CONFIDENCE,
                'badge': m.Feedback.BADGES, 'relation': m.Feedback.RELATIONS, 'potential': m.Appraisal.POTENTIAL,
                'cycle_kind': m.ReviewCycle.KINDS, 'cycle_status': m.ReviewCycle.STATUSES,
                'component_kind': m.SalaryComponent.KINDS, 'component_calc': m.SalaryComponent.CALCS,
                'salary_reason': m.EmployeeSalary.REASONS, 'separation_kind': m.Separation.KINDS,
                'separation_reason': m.Separation.REASONS, 'asset_kind': m.Asset.KINDS,
                'checklist_owner': m.ChecklistTask.OWNERS, 'loan': m.Loan.KINDS, 'hr_roles': m.HrAccess.ROLES,
                'declaration': DECLARATION_FIELDS,
            },
        })


class AccessView(HrView):
    def get(self, request):
        self.ctx.require('access.manage')
        from apps.accounts.models import TenantUser
        rows = []
        roles = {a.user_id: a.role for a in m.HrAccess.objects.filter(tenant=request.tenant)}
        emps = {e.user_id: e for e in m.Employee.objects.filter(tenant=request.tenant, user__isnull=False)}
        for tu in TenantUser.objects.filter(tenant=request.tenant).select_related('user'):
            u = tu.user
            e = emps.get(u.id)
            rows.append({'user': u.id, 'username': u.username, 'name': u.get_full_name() or u.username, 'erp_role': tu.role,
                         'active': u.is_active and tu.is_active, 'role': roles.get(u.id, 'EMPLOYEE'),
                         'employee': e.id if e else None, 'employee_name': e.full_name if e else '',
                         'last_login': u.last_login.isoformat() if u.last_login else None})
        return ok({'users': rows, 'roles': [{'code': k, 'label': ROLE_LABELS[k], 'capabilities': sorted(ROLE_CAPS[k])} for k in ROLE_CAPS],
                   'capabilities': CAPABILITIES})

    def post(self, request):
        self.ctx.require('access.manage')
        from apps.accounts.models import TenantUser
        uid, role = request.data.get('user'), request.data.get('role')
        if role not in ROLE_CAPS:
            return bad('Unknown role.')
        tu = TenantUser.objects.filter(tenant=request.tenant, user_id=uid).first()
        if not tu:
            return bad('That login is not in this company.')
        if tu.user_id == request.user.id and role != 'HR_ADMIN':
            if not m.HrAccess.objects.filter(tenant=request.tenant, role='HR_ADMIN').exclude(user=request.user).exists():
                return bad('You are the only HR Administrator — give someone else that role first.')
        m.HrAccess.objects.update_or_create(tenant=request.tenant, user_id=uid, defaults={'role': role})
        audit(self.ctx, request.tenant, 'access', tu.user, f'HR role of {tu.user.username} set to {ROLE_LABELS[role]}')
        return ok()


class AuditView(HrView):
    def get(self, request):
        self.ctx.require('settings.manage')
        qs = m.HrAuditLog.objects.filter(tenant=request.tenant).select_related('user')
        if request.query_params.get('q'):
            qs = qs.filter(summary__icontains=request.query_params['q'])
        return ok([{'id': a.id, 'at': a.at.isoformat(), 'user': (a.user.get_full_name() or a.user.username) if a.user_id else 'System',
                    'action': a.action, 'model': a.model, 'summary': a.summary, 'changes': a.changes} for a in qs[:300]])


# ─────────────────────────────────────────────────────────────────────────────
# Organisation masters
# ─────────────────────────────────────────────────────────────────────────────

class DepartmentViewSet(HrCrud):
    serializer_class = S.DepartmentSer
    edit_cap = 'org.manage'


class DesignationViewSet(HrCrud):
    serializer_class = S.DesignationSer
    edit_cap = 'org.manage'


class GradeViewSet(HrCrud):
    serializer_class = S.GradeSer
    edit_cap = 'org.manage'


class LocationViewSet(HrCrud):
    serializer_class = S.LocationSer
    edit_cap = 'org.manage'


class ShiftViewSet(HrCrud):
    serializer_class = S.ShiftSer
    edit_cap = 'attendance.manage'


class HolidayViewSet(HrCrud):
    serializer_class = S.HolidaySer
    edit_cap = 'leave.manage'

    def filter_queryset_extra(self, qs):
        y = self.request.query_params.get('year')
        return qs.filter(date__year=y) if y else qs

    @action(detail=False, methods=['post'])
    def defaults(self, request):
        from .setup import holidays_for_year
        n = holidays_for_year(request.tenant, int(request.data.get('year') or today().year))
        return ok({'detail': f'Added {n} holiday(s).' if n else 'That year already has holidays.'})


# ─────────────────────────────────────────────────────────────────────────────
# Employees
# ─────────────────────────────────────────────────────────────────────────────

class EmployeeViewSet(HrCrud):
    serializer_class = S.EmployeeSer
    parser_classes = (JSONParser, MultiPartParser, FormParser)

    def get_queryset(self):
        qs = m.Employee.objects.filter(tenant=self.request.tenant).select_related(
            'department', 'designation', 'location', 'reporting_manager', 'grade', 'shift', 'user')
        qs = self.ctx.scope(qs, 'employee.view_all', 'id')
        if self.action not in ('list', 'export'):
            return qs
        p = self.request.query_params
        if p.get('q'):
            q = p['q']
            qs = qs.filter(Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(employee_code__icontains=q)
                           | Q(work_email__icontains=q) | Q(phone__icontains=q) | Q(designation__name__icontains=q))
        for f in ('department', 'designation', 'location', 'grade', 'work_mode', 'employment_type', 'reporting_manager'):
            if p.get(f):
                qs = qs.filter(**{f: p[f]})
        st = p.get('status', 'current')
        if st == 'current':
            qs = qs.filter(status__in=('ACTIVE', 'ON_NOTICE', 'ONBOARDING'))
        elif st and st != 'all':
            qs = qs.filter(status=st)
        return qs

    def get_serializer_class(self):
        return S.EmployeeListSer if self.action == 'list' else S.EmployeeSer

    def get_serializer_context(self):
        c = super().get_serializer_context()
        pk = self.kwargs.get('pk')
        c['show_sensitive'] = self.ctx.can('employee.sensitive') or (pk and self.ctx.is_self(int(pk)) if str(pk).isdigit() else False)
        return c

    def create(self, request, *args, **kwargs):
        self.ctx.require('employee.manage')
        data = request.data
        ser = S.EmployeeSer(data=data, context=self.get_serializer_context())
        ser.is_valid(raise_exception=True)
        login = data.get('login') if isinstance(data.get('login'), dict) else None
        if login:
            login = {**login, 'erp_role': self._erp_role_for_new_login(login.get('erp_role'))}
        salary = None
        if data.get('ctc_annual'):
            st = m.SalaryStructure.objects.filter(tenant=request.tenant, id=data.get('structure')).first() if data.get('structure') else None
            salary = {'ctc_annual': D(data['ctc_annual']), 'structure': st}
            if not self.ctx.can('payroll.run'):
                salary = None
        emp = people.create_employee(request.tenant, ser.validated_data, request.user, login=login, salary=salary)
        return ok(S.EmployeeSer(emp, context=self.get_serializer_context()).data, 201)

    def update(self, request, *args, **kwargs):
        self.get_object()  # 404 if not visible
        if not self.ctx.can('employee.manage'):
            raise PermissionDenied('Only HR can change employee records. Use My profile to update your own contact details.')
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        emp = serializer.instance
        before = {f: getattr(emp, f) for f in people.JOB_FIELDS}
        super().perform_update(serializer)
        details = {}
        for f, old in before.items():
            new = getattr(emp, f)
            if getattr(old, 'pk', old) != getattr(new, 'pk', new):
                details[f] = {'from': str(old) if old is not None else '', 'to': str(new) if new is not None else ''}
        if details:
            kind = ('PROMOTED' if ('designation' in details or 'grade' in details) else
                    'TRANSFERRED' if ('location' in details or 'department' in details) else
                    'MANAGER_CHANGE' if 'reporting_manager' in details else 'STATUS_CHANGE')
            m.EmploymentEvent.objects.create(tenant=emp.tenant, employee=emp, kind=kind, effective_date=today(), details=details,
                                             note='Changed on the employee form', created_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        self.ctx.require('employee.manage')
        emp = self.get_object()
        if m.Payslip.objects.filter(employee=emp).exists():
            return bad('This employee has payslips, so the record cannot be deleted. Use Exit instead.')
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'], parser_classes=(MultiPartParser, FormParser))
    def photo(self, request, pk=None):
        emp = self.get_object()
        if not (self.ctx.can('employee.manage') or self.ctx.is_self(emp.id)):
            raise PermissionDenied
        f = request.FILES.get('photo')
        if not f:
            return bad('Choose a picture.')
        if f.size > 4 * 1024 * 1024:
            return bad('The picture must be smaller than 4 MB.')
        emp.photo = f
        emp.save(update_fields=['photo'])
        return ok({'photo_url': emp.photo.url})

    @action(detail=True, methods=['post'])
    def job(self, request, pk=None):
        self.ctx.require('employee.manage')
        emp = self.get_object()
        changes = {}
        rel = {'department': m.Department, 'designation': m.Designation, 'grade': m.Grade, 'location': m.WorkLocation,
               'reporting_manager': m.Employee, 'shift': m.Shift}
        for f in people.JOB_FIELDS:
            if f in request.data:
                v = request.data[f]
                if f in rel:
                    changes[f] = rel[f].objects.filter(tenant=request.tenant, id=v).first() if v else None
                else:
                    changes[f] = v
        ev = people.change_job(emp, changes, parse_date(request.data.get('effective_date'), today()), request.user,
                               request.data.get('kind') or None, request.data.get('note', ''))
        return ok(S.EventSer(ev).data)

    @action(detail=True, methods=['post'])
    def confirm(self, request, pk=None):
        self.ctx.require('employee.manage')
        emp = self.get_object()
        people.confirm(emp, parse_date(request.data.get('date'), today()), request.user, request.data.get('note', ''))
        return ok()

    def _erp_role_for_new_login(self, wanted):
        # HR staff create ERP employee logins; an ERP manager login can only be made by an ERP manager
        return 'manager' if wanted == 'manager' and self.ctx.erp_role == 'manager' else 'employee'

    @action(detail=True, methods=['post', 'delete'])
    def login(self, request, pk=None):
        self.ctx.require('employee.manage')
        emp = self.get_object()
        reset = request.method == 'POST' and bool(request.data.get('reset')) and bool(emp.user_id)
        if request.method == 'DELETE' and not emp.user_id:
            return bad('No login to switch off.')
        if (request.method == 'DELETE' or reset) and not may_manage_login(self.ctx, emp.user):
            raise PermissionDenied('This login can only be changed by an ERP manager (Permissions page).')
        if request.method == 'DELETE':
            emp.user.is_active = not emp.user.is_active
            emp.user.save(update_fields=['is_active'])
            audit(self.ctx, request.tenant, 'login', emp, f'Login of {emp.full_name} switched {"on" if emp.user.is_active else "off"}')
            return ok({'detail': 'Login switched ' + ('on.' if emp.user.is_active else 'off.')})
        if reset:
            pw = request.data.get('password') or ''
            people.check_new_password(pw, emp.user)
            emp.user.set_password(pw)
            emp.user.is_active = True
            emp.user.save()
            audit(self.ctx, request.tenant, 'password', emp, f'Reset login password for {emp.full_name}')
            return ok({'detail': 'Password reset.'})
        if request.data.get('link_user'):
            u = User.objects.filter(id=request.data['link_user']).first()
            if not u:
                return bad('Login not found.')
            people.link_login(emp, u)          # checks the login belongs to this company
            audit(self.ctx, request.tenant, 'login', emp, f'Linked {emp.full_name} to login {u.username}')
            return ok({'detail': f'Linked to login {u.username}.'})
        people.create_login(emp, request.data.get('username'), request.data.get('password'),
                            self._erp_role_for_new_login(request.data.get('erp_role')))
        audit(self.ctx, request.tenant, 'login', emp, f'Created login for {emp.full_name}')
        return ok({'detail': f'Login {emp.user.username} created.'})

    @action(detail=True, methods=['get'])
    def timeline(self, request, pk=None):
        emp = self.get_object()
        events = S.EventSer(emp.events.select_related('created_by')[:100], many=True).data
        return ok({'events': events})

    @action(detail=True, methods=['get'])
    def overview(self, request, pk=None):
        """Everything for the employee profile tabs in one call (respecting permissions)."""
        emp = self.get_object()
        ctx = self.ctx
        is_self = ctx.is_self(emp.id)
        t = today()
        out = {}
        out['balances'] = leave.balances(emp)['types'] if (is_self or ctx.can_see(emp.id, 'leave.view_all')) else None
        out['goals'] = S.GoalSer(m.Goal.objects.filter(employee=emp).exclude(status='CANCELLED').order_by('-due_date')[:20], many=True,
                                 context={'request': request}).data if (is_self or ctx.can_see(emp.id, 'performance.view_all')) else None
        out['appraisals'] = S.AppraisalSer(m.Appraisal.objects.filter(employee=emp).select_related('cycle', 'reviewer'), many=True).data \
            if (is_self or ctx.can_see(emp.id, 'performance.view_all')) else None
        if is_self or ctx.can('employee.sensitive'):
            out['salary'] = S.SalarySer(emp.salaries.select_related('structure', 'created_by'), many=True).data
        else:
            out['salary'] = None
        if is_self or ctx.can_see(emp.id, 'attendance.view_all'):
            att = m.Attendance.objects.filter(employee=emp, date__gte=t - timedelta(days=34), date__lte=t).order_by('date')
            out['attendance'] = S.AttendanceSer(att, many=True).data
        out['documents'] = S.DocumentSer(emp.documents.all(), many=True).data if (is_self or ctx.can('employee.manage') or ctx.can('employee.sensitive')) else None
        out['assets'] = S.AssetSer(emp.assets.all(), many=True).data
        out['checklist'] = S.ChecklistSer(emp.checklist.all(), many=True).data if (ctx.can('employee.manage') or is_self or emp.id in ctx.team_ids) else None
        out['kudos'] = S.FeedbackSer(m.Feedback.objects.filter(receiver=emp, kind='KUDOS', is_private=False)[:10], many=True).data
        out['events'] = S.EventSer(emp.events.select_related('created_by')[:50], many=True).data
        out['risk'] = None
        if ctx.can('employee.view_all') or emp.id in ctx.team_ids:
            r = insights.attrition_risk(request.tenant, [emp])
            out['risk'] = r[0] if r else {'score': 0, 'level': 'LOW', 'reasons': []}
        out['separation'] = S.SeparationSer(emp.separations.order_by('-created_at').first()).data if emp.separations.exists() and (is_self or ctx.can('employee.manage') or emp.id in ctx.team_ids) else None
        return ok(out)

    @action(detail=True, methods=['get', 'post'])
    def salary(self, request, pk=None):
        emp = self.get_object()
        if request.method == 'GET':
            if not (self.ctx.can('employee.sensitive') or self.ctx.is_self(emp.id)):
                raise PermissionDenied
            return ok(S.SalarySer(emp.salaries.select_related('structure', 'created_by'), many=True).data)
        self.ctx.require('payroll.run')
        st = m.SalaryStructure.objects.filter(tenant=request.tenant, id=request.data.get('structure')).first()
        if not st:
            return bad('Choose a salary structure.')
        ctc = D(request.data.get('ctc_annual'))
        if ctc <= 0:
            return bad('Enter the annual CTC.')
        sal = payroll.set_salary(emp, ctc_annual=ctc, structure=st, effective_from=parse_date(request.data.get('effective_from'), today()),
                                 reason=request.data.get('reason', 'INCREMENT'), by_user=request.user, note=request.data.get('note', ''))
        audit(self.ctx, request.tenant, 'salary', emp, f'Salary of {emp.full_name} set to ₹{ctc} from {sal.effective_from}')
        return ok(S.SalarySer(sal).data, 201)

    @action(detail=True, methods=['get', 'post'], parser_classes=(MultiPartParser, FormParser, JSONParser))
    def documents(self, request, pk=None):
        emp = self.get_object()
        allowed = self.ctx.can('employee.manage') or self.ctx.can('employee.sensitive') or self.ctx.is_self(emp.id)
        if not allowed:
            raise PermissionDenied
        if request.method == 'GET':
            return ok(S.DocumentSer(emp.documents.all(), many=True).data)
        f = request.FILES.get('file')
        if not f:
            return bad('Choose a file.')
        if f.size > 10 * 1024 * 1024:
            return bad('Files must be smaller than 10 MB.')
        doc = m.EmployeeDocument.objects.create(tenant=request.tenant, employee=emp, kind=request.data.get('kind', 'OTHER'),
                                                title=request.data.get('title') or f.name, file=f,
                                                expiry_date=parse_date(request.data.get('expiry_date')), uploaded_by=request.user)
        return ok(S.DocumentSer(doc).data, 201)

    @action(detail=False, methods=['post'], url_path='punch-rule')
    def punch_rule(self, request):
        """Set the punch rule for many employees at once: {employees: [ids], rule}."""
        if not (self.ctx.can('employee.manage') or self.ctx.can('attendance.manage')):
            raise PermissionDenied('Only HR can change punch rules.')
        rule = request.data.get('rule')
        rules = dict(m.Employee.PUNCH_RULES)
        if rule not in rules:
            return bad('Choose a punch rule.')
        ids = [int(i) for i in (request.data.get('employees') or []) if str(i).isdigit()]
        if not ids:
            return bad('Pick at least one employee.')
        qs = m.Employee.objects.filter(tenant=request.tenant, id__in=ids)
        visible = self.ctx.visible_ids('employee.view_all')
        if visible is not None:
            qs = qs.filter(id__in=visible)
        names = list(qs.values_list('id', flat=True))
        n = qs.update(punch_rule=rule)
        audit(self.ctx, request.tenant, 'punch_rule', None, f'Punch rule "{rules[rule]}" set for {n} employee(s)',
              {'employees': names, 'rule': rule})
        return ok({'updated': n, 'detail': f'{n} employee(s) updated: {rules[rule]}.'})

    @action(detail=False, methods=['get'])
    def export(self, request):
        from .exports import employees_xlsx
        self.ctx.require_any('employee.view_all', 'reports.view')
        return employees_xlsx(self.get_queryset(), self.ctx.can('employee.sensitive'))


class DocumentViewSet(HrCrud):
    serializer_class = S.DocumentSer
    http_method_names = ['get', 'patch', 'delete']

    def get_queryset(self):
        qs = m.EmployeeDocument.objects.filter(tenant=self.request.tenant)
        if not (self.ctx.can('employee.manage') or self.ctx.can('employee.sensitive')):
            qs = qs.filter(employee=self.ctx.employee)
        return qs

    def perform_update(self, serializer):
        if 'verified' in serializer.validated_data:
            self.ctx.require('employee.manage')
        super().perform_update(serializer)


class OrgChartView(HrView):
    def get(self, request):
        root = request.query_params.get('root')
        return ok(people.org_chart(request.tenant, int(root) if root and root.isdigit() else None))


class SalaryPreviewView(HrView):
    def post(self, request):
        self.ctx.require_any('payroll.run', 'employee.manage', 'recruit.manage')
        st = m.SalaryStructure.objects.filter(tenant=request.tenant, id=request.data.get('structure')).first() or \
            m.SalaryStructure.objects.filter(tenant=request.tenant, is_default=True).first()
        if not st:
            return bad('Set up a salary structure first.')
        emp = None
        if request.data.get('employee'):
            emp = get_employee(self.ctx, request.data['employee'])
        lines, gross, warns = payroll.build_breakup(st, D(request.data.get('ctc_annual')), settings_for(request.tenant), emp)
        return ok({'lines': lines, 'gross_monthly': str(gross), 'warnings': warns, 'structure': st.name})


class MyProfileView(HrView):
    def get(self, request):
        emp = self.ctx.require_employee()
        return ok(S.EmployeeSer(emp, context={'request': request, 'show_sensitive': True}).data)

    def patch(self, request):
        emp = self.ctx.require_employee()
        data = {k: v for k, v in request.data.items() if k in PERSONAL_FIELDS}
        if not data:
            return bad('Only contact, address, emergency, family and education details can be changed here. Ask HR for other changes.')
        ser = S.EmployeeSer(emp, data=data, partial=True, context={'request': request, 'show_sensitive': True})
        ser.is_valid(raise_exception=True)
        ser.save()
        audit(self.ctx, request.tenant, 'self_update', emp, f'{emp.full_name} updated own profile', {k: str(v)[:80] for k, v in data.items()})
        return ok(ser.data)


class MyTeamView(HrView):
    def get(self, request):
        ids = self.ctx.team_ids if request.query_params.get('all') else self.ctx.direct_ids
        emps = m.Employee.objects.filter(id__in=ids, status__in=('ACTIVE', 'ON_NOTICE', 'ONBOARDING')).select_related('designation', 'department', 'reporting_manager')
        return ok(S.EmployeeListSer(emps, many=True).data)


# ─────────────────────────────────────────────────────────────────────────────
# Assets
# ─────────────────────────────────────────────────────────────────────────────

class AssetViewSet(HrCrud):
    serializer_class = S.AssetSer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            self.ctx.require('assets.manage')

    def filter_queryset_extra(self, qs):
        if not self.ctx.can('assets.manage'):
            qs = qs.filter(assigned_to=self.ctx.employee)
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        if p.get('employee'):
            qs = qs.filter(assigned_to_id=p['employee'])
        return qs.select_related('assigned_to')

    @action(detail=True, methods=['post'])
    def assign(self, request, pk=None):
        a = self.get_object()
        emp = get_employee(self.ctx, request.data.get('employee'))
        a.assigned_to, a.assigned_on, a.status = emp, parse_date(request.data.get('date'), today()), 'ASSIGNED'
        a.history = (a.history or []) + [{'action': 'assigned', 'employee': emp.full_name, 'date': str(a.assigned_on),
                                          'by': request.user.get_full_name() or request.user.username}]
        a.save()
        return ok(S.AssetSer(a).data)

    @action(detail=True, methods=['post'])
    def unassign(self, request, pk=None):
        a = self.get_object()
        who = a.assigned_to.full_name if a.assigned_to_id else ''
        a.history = (a.history or []) + [{'action': 'returned', 'employee': who, 'date': str(today()), 'condition': request.data.get('condition', ''),
                                          'by': request.user.get_full_name() or request.user.username}]
        a.assigned_to, a.assigned_on = None, None
        a.status = request.data.get('status') or 'IN_STOCK'
        a.save()
        return ok(S.AssetSer(a).data)


class ReportsView(HrView):
    def get(self, request, name):
        self.ctx.require_any('reports.view', 'employee.view_all')
        ids = self.ctx.visible_ids('employee.view_all')
        p = request.query_params
        if name == 'headcount':
            return ok(insights.headcount_report(request.tenant, ids, parse_date(p.get('on'), today())))
        if name == 'attrition':
            t = today()
            return ok(insights.attrition_report(request.tenant, parse_date(p.get('from'), t.replace(month=1, day=1)), parse_date(p.get('to'), t), ids))
        if name == 'risk':
            emps = m.Employee.objects.filter(tenant=request.tenant, status='ACTIVE').select_related('designation', 'department')
            if ids is not None:
                emps = emps.filter(id__in=ids)
            return ok(insights.attrition_risk(request.tenant, list(emps)))
        if name == 'attendance':
            from .exports import attendance_xlsx
            return attendance_xlsx(self.ctx, *year_month(p, today()))
        if name == 'leave':
            from .exports import leave_xlsx
            return leave_xlsx(self.ctx)
        return bad('Unknown report.', 404)


# ── ERP logins <-> employees ────────────────────────────────────────────────
# Inside the ERP everybody already has a login before HR starts, so HR needs to connect each login to an employee
# record: link one by one (employee profile -> Login), create records for all logins at once, or set up my own record.

def _login_rows(tenant):
    from apps.accounts.models import TenantUser
    linked = {e.user_id: e for e in m.Employee.objects.filter(tenant=tenant, user__isnull=False)}
    rows = []
    for tu in TenantUser.objects.filter(tenant=tenant).select_related('user').order_by('user__first_name', 'user__username'):
        u = tu.user
        e = linked.get(u.id)
        rows.append({'user_id': u.id, 'username': u.username, 'name': u.get_full_name() or u.username, 'email': u.email,
                     'erp_role': tu.role, 'active': tu.is_active and u.is_active,
                     'employee': {'id': e.id, 'name': e.full_name, 'code': e.employee_code} if e else None})
    return rows


def _employee_for_login(tenant, user, by_user, extra=None):
    """A new employee record for an existing ERP login (name and e-mail from the login)."""
    first = (user.first_name or user.username).strip()
    data = {'first_name': first[:80], 'last_name': (user.last_name or '')[:80], 'work_email': user.email or '',
            'date_of_joining': min(user.date_joined.date(), today()) if user.date_joined else today()}
    data.update({k: v for k, v in (extra or {}).items() if v not in (None, '')})
    emp = people.create_employee(tenant, data, by_user, checklist=False)
    people.link_login(emp, user)
    return emp


class LoginsView(HrView):
    """GET: the company's ERP logins and the employee each is linked to.
    POST {user_ids: [...]}: create employee records for those logins (all unlinked ones when user_ids is missing)."""

    def get(self, request):
        self.ctx.require('employee.manage')
        return ok(_login_rows(request.tenant))

    def post(self, request):
        self.ctx.require('employee.manage')
        if not settings_for(request.tenant).setup_done:
            return bad('Set up HR first (HR settings → Set up HR now).')
        wanted = request.data.get('user_ids')
        rows = [r for r in _login_rows(request.tenant) if not r['employee'] and r['active']
                and (wanted is None or r['user_id'] in wanted)]
        users = {u.id: u for u in User.objects.filter(id__in=[r['user_id'] for r in rows])}
        made = [_employee_for_login(request.tenant, users[r['user_id']], request.user) for r in rows]
        audit(self.ctx, request.tenant, 'create', None, f'Created {len(made)} employee record(s) from ERP logins')
        return ok({'detail': f'{len(made)} employee record(s) created. Add their department, salary and manager in People.',
                   'created': len(made)})


class MeSetupView(HrView):
    """Connect my own login to HR: {employee: id} = "this employee is me", or {create: {...}} = make my record.
    HR staff only — everybody else asks HR (it decides salary, manager and so on)."""

    def post(self, request):
        ctx = self.ctx
        if ctx.employee:
            return bad('Your login is already linked to ' + ctx.employee.full_name + '.')
        if not ctx.can('employee.manage'):
            raise PermissionDenied('Ask HR to link your login to your employee record.')
        if not settings_for(request.tenant).setup_done:
            return bad('Set up HR first (HR settings → Set up HR now).')
        if request.data.get('employee'):
            emp = get_employee(ctx, request.data['employee'])
            if emp.user_id:
                return bad(f'{emp.full_name} is already linked to another login.')
            people.link_login(emp, request.user)
            audit(ctx, request.tenant, 'login', emp, f'{request.user.username} linked their login to {emp.full_name}')
        else:
            c = request.data.get('create') or {}
            extra = {'first_name': (c.get('first_name') or '').strip()[:80], 'last_name': (c.get('last_name') or '').strip()[:80],
                     'date_of_joining': parse_date(c.get('date_of_joining'), None),
                     'department': m.Department.objects.filter(tenant=request.tenant, id=c.get('department')).first() if c.get('department') else None,
                     'designation': m.Designation.objects.filter(tenant=request.tenant, id=c.get('designation')).first() if c.get('designation') else None}
            if extra['date_of_joining'] and extra['date_of_joining'] > today():
                return bad('The joining date cannot be in the future.')
            emp = _employee_for_login(request.tenant, request.user, request.user, extra)
        return ok({'detail': f'You are now linked to {emp.full_name}.', 'employee': emp.id})
