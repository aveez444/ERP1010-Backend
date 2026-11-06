"""HR V1 — employee lifecycle: resignations / exits (Separation), joining & exit checklists."""
from collections import defaultdict

from django.db.models import Q
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied

from . import people
from . import models as m
from . import serializers as S
from .access import may_manage_login
from .common import notify, parse_date, today
from .viewbase import HrCrud, HrView, bad, get_employee, ok



class SeparationViewSet(HrCrud):
    serializer_class = S.SeparationSer
    scope_cap = 'employee.manage'
    http_method_names = ['get', 'post']

    def filter_queryset_extra(self, qs):
        if self.request.query_params.get('status'):
            qs = qs.filter(status=self.request.query_params['status'])
        if self.request.query_params.get('scope') == 'mine':
            qs = qs.filter(employee=self.ctx.employee)
        return qs.select_related('employee', 'employee__designation')

    def create(self, request, *args, **kwargs):
        d = request.data
        if d.get('employee') and not self.ctx.is_self(int(d['employee'])):
            self.ctx.require('employee.manage')
            emp = get_employee(self.ctx, d['employee'])
        else:
            emp = self.ctx.require_employee()
        sep = people.resign(emp, {'kind': d.get('kind', 'RESIGNATION'), 'reason_category': d.get('reason_category', 'OTHER'),
                                  'reason': d.get('reason', ''), 'submitted_on': parse_date(d.get('submitted_on')),
                                  'requested_lwd': parse_date(d.get('requested_lwd'))}, request.user)
        return ok(S.SeparationSer(sep).data, 201)

    @action(detail=True, methods=['post'])
    def decide(self, request, pk=None):
        sep = self.get_object()
        emp = sep.employee
        approve = bool(request.data.get('approve', True))
        is_hr = self.ctx.can('employee.manage')
        if not is_hr and emp.id not in self.ctx.team_ids:
            raise PermissionDenied
        if sep.status not in ('SUBMITTED', 'MANAGER_APPROVED'):
            return bad('This exit is already decided.')
        if not is_hr and sep.status != 'SUBMITTED':
            return bad('You have already accepted this. It is waiting for HR.')
        if not approve:
            sep.status = 'REJECTED'
            sep.hr_note = request.data.get('note', '')[:300]
            sep.save()
            notify(request.tenant, emp.user, 'Your resignation was not accepted', 'Please speak to your manager / HR. ' + sep.hr_note, 'me/profile', 'exit')
            return ok(S.SeparationSer(sep).data)
        people.approve_separation(sep, request.user, last_working_day=parse_date(request.data.get('last_working_day')),
                                  notice_waived=request.data.get('notice_waived'), note=request.data.get('note', ''), final=is_hr)
        return ok(S.SeparationSer(sep).data)

    @action(detail=True, methods=['post'])
    def withdraw(self, request, pk=None):
        sep = self.get_object()
        if not (self.ctx.is_self(sep.employee_id) or self.ctx.can('employee.manage')):
            raise PermissionDenied
        if sep.status in ('COMPLETED',):
            return bad('The exit is already completed.')
        sep.status = 'WITHDRAWN'
        sep.save(update_fields=['status'])
        emp = sep.employee
        if emp.status == 'ON_NOTICE':
            emp.status, emp.date_of_exit = 'ACTIVE', None
            emp.save(update_fields=['status', 'date_of_exit'])
        m.ChecklistTask.objects.filter(employee=emp, kind='OFFBOARDING', done=False).delete()
        return ok(S.SeparationSer(sep).data)

    @action(detail=True, methods=['post'])
    def complete(self, request, pk=None):
        self.ctx.require('employee.manage')
        sep = self.get_object()
        login = sep.employee.user
        switch_off = bool(login) and may_manage_login(self.ctx, login)
        people.complete_exit(sep, request.user, request.data.get('exit_interview'), request.data.get('rehire_eligible'),
                             switch_off_login=switch_off)
        data = S.SeparationSer(sep).data
        if login and not switch_off and login.is_active:
            data['login_note'] = f'The login "{login.username}" is still on — an ERP manager must switch it off.'
        return ok(data)


class ChecklistView(HrView):
    def get(self, request):
        qs = m.ChecklistTask.objects.filter(tenant=request.tenant).select_related('employee', 'done_by')
        p = request.query_params
        if p.get('employee'):
            emp = get_employee(self.ctx, p['employee'])
            qs = qs.filter(employee=emp)
        elif not self.ctx.can('employee.manage'):
            qs = qs.filter(Q(employee=self.ctx.employee) | Q(employee_id__in=self.ctx.team_ids))
        if p.get('kind'):
            qs = qs.filter(kind=p['kind'])
        if p.get('open'):
            qs = qs.filter(done=False)
        return ok(S.ChecklistSer(qs[:500], many=True).data)

    def post(self, request):
        """Tick / untick a task, or add one."""
        if request.data.get('id'):
            t = m.ChecklistTask.objects.filter(tenant=request.tenant, id=request.data['id']).select_related('employee').first()
            if not t:
                return bad('Task not found.', 404)
            if not (self.ctx.can('employee.manage') or t.employee_id in self.ctx.team_ids or self.ctx.is_self(t.employee_id)):
                raise PermissionDenied
            t.done = bool(request.data.get('done'))
            t.done_by = request.user if t.done else None
            t.done_at = timezone.now() if t.done else None
            if 'note' in request.data:
                t.note = request.data['note'][:200]
            t.save()
            return ok(S.ChecklistSer(t).data)
        self.ctx.require('employee.manage')
        emp = get_employee(self.ctx, request.data.get('employee'))
        t = m.ChecklistTask.objects.create(tenant=request.tenant, employee=emp, kind=request.data.get('kind', 'ONBOARDING'),
                                           title=request.data.get('title', 'Task')[:200], owner=request.data.get('owner', 'HR'),
                                           due_date=parse_date(request.data.get('due_date')), order=99)
        return ok(S.ChecklistSer(t).data, 201)


class OnboardingView(HrView):
    """Joiners (next 30 days + last 60) and leavers with their checklist progress."""

    def get(self, request):
        self.ctx.require_any('employee.manage', 'employee.view_all')
        t = today()
        from datetime import timedelta
        joiners = m.Employee.objects.filter(tenant=request.tenant, date_of_joining__gte=t - timedelta(days=60),
                                            date_of_joining__lte=t + timedelta(days=60)).select_related('designation', 'department')
        leavers = m.Employee.objects.filter(tenant=request.tenant, status='ON_NOTICE').select_related('designation', 'department')
        tasks = defaultdict(lambda: {'done': 0, 'total': 0, 'overdue': 0})
        for tk in m.ChecklistTask.objects.filter(tenant=request.tenant, employee__in=list(joiners) + list(leavers)):
            k = (tk.employee_id, tk.kind)
            tasks[k]['total'] += 1
            tasks[k]['done'] += int(tk.done)
            tasks[k]['overdue'] += int(not tk.done and tk.due_date is not None and tk.due_date < t)

        def row(e, kind, d):
            return {'employee': e.id, 'name': e.full_name, 'designation': e.designation.name if e.designation_id else '',
                    'department': e.department.name if e.department_id else '', 'date': str(d) if d else None, 'status': e.status,
                    **tasks[(e.id, kind)]}
        return ok({'joiners': [row(e, 'ONBOARDING', e.date_of_joining) for e in joiners.order_by('-date_of_joining')],
                   'leavers': [row(e, 'OFFBOARDING', e.date_of_exit) for e in leavers.order_by('date_of_exit')]})
