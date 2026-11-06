"""Performance API: cycles, goals & check-ins, appraisals, calibration, increments, feedback, 1:1s, improvement plans."""
from django.db.models import Q
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied

from . import performance
from . import models as m
from . import serializers as S
from .common import audit, notify, parse_date, today
from .viewbase import HrCrud, HrView, bad, get_employee, ok


class CycleViewSet(HrCrud):
    serializer_class = S.CycleSer
    edit_cap = 'performance.manage'

    @action(detail=True, methods=['post'])
    def launch(self, request, pk=None):
        self.ctx.require('performance.manage')
        cycle = self.get_object()
        n = performance.launch_cycle(cycle, request.user)
        users = [e.user for e in m.Employee.objects.filter(tenant=request.tenant, status__in=('ACTIVE', 'ON_NOTICE'), user__isnull=False).select_related('user')]
        notify(request.tenant, users, f'{cycle.name} has started', 'Set or review your goals for this cycle under Performance.', 'performance/my', 'cycle')
        return ok({'detail': f'{n} review(s) created.'})

    @action(detail=True, methods=['post'])
    def stage(self, request, pk=None):
        self.ctx.require('performance.manage')
        cycle = self.get_object()
        st = request.data.get('status')
        if st not in dict(m.ReviewCycle.STATUSES):
            return bad('Unknown stage.')
        cycle.status = st
        cycle.save(update_fields=['status'])
        if st == 'SELF_REVIEW':
            m.Appraisal.objects.filter(cycle=cycle, status='NOT_STARTED').update(status='SELF_REVIEW')
            users = [a.employee.user for a in m.Appraisal.objects.filter(cycle=cycle, employee__user__isnull=False).select_related('employee__user')]
            notify(request.tenant, users, f'Self review is open — {cycle.name}', 'Rate your goals and competencies under Performance → My review.',
                   'performance/my', 'cycle')
        return ok(S.CycleSer(cycle).data)

    @action(detail=True, methods=['get'])
    def calibration(self, request, pk=None):
        cycle = self.get_object()
        if not (self.ctx.can('performance.view_all') or self.ctx.is_line_manager):
            raise PermissionDenied
        ids = self.ctx.visible_ids('performance.view_all')
        data = performance.calibration_view(cycle, ids)
        qs = m.Appraisal.objects.filter(cycle=cycle).select_related('employee', 'employee__department', 'employee__designation', 'reviewer', 'cycle')
        if ids is not None:
            qs = qs.filter(employee_id__in=ids)
        data['appraisals'] = S.AppraisalSer(qs, many=True).data
        data['rating_labels'] = performance.RATING_LABELS
        return ok(data)

    @action(detail=True, methods=['post'])
    def increments(self, request, pk=None):
        self.ctx.require('payroll.run')
        self.ctx.require('performance.manage')
        cycle = self.get_object()
        eff = parse_date(request.data.get('effective_from'))
        if not eff:
            return bad('Choose the date the new salaries start.')
        res = performance.apply_increments(cycle, eff, request.user, request.data.get('appraisals'))
        audit(self.ctx, request.tenant, 'increments', cycle, f'Applied {len(res["applied"])} increment(s) from {cycle.name}')
        return ok(res)


def _can_manage_goal(ctx, goal):
    if ctx.can('performance.manage'):
        return True
    if goal.employee_id is None:
        return False
    return goal.employee_id in ctx.team_ids


class GoalViewSet(HrCrud):
    serializer_class = S.GoalSer

    def get_queryset(self):
        ctx = self.ctx
        qs = m.Goal.objects.filter(tenant=self.request.tenant).select_related('employee', 'department', 'parent', 'cycle')
        ids = ctx.visible_ids('performance.view_all')
        if ids is not None:
            qs = qs.filter(Q(employee_id__in=ids) | Q(employee__isnull=True, is_private=False) | Q(is_private=False, employee__isnull=False, kind='OBJECTIVE'))
        p = self.request.query_params
        scope = p.get('scope')
        if scope == 'mine':
            qs = qs.filter(employee=ctx.employee)
        elif scope == 'team':
            qs = qs.filter(employee_id__in=ctx.team_ids) if not ctx.can('performance.view_all') else qs.filter(employee__isnull=False).exclude(employee=ctx.employee)
        elif scope == 'company':
            qs = qs.filter(employee__isnull=True)
        if p.get('employee'):
            qs = qs.filter(employee_id=p['employee'])
        if p.get('cycle'):
            qs = qs.filter(cycle_id=p['cycle'])
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        else:
            qs = qs.exclude(status='CANCELLED')
        if p.get('health'):
            qs = qs.filter(health=p['health'])
        return qs

    def create(self, request, *args, **kwargs):
        ctx = self.ctx
        ser = S.GoalSer(data=request.data, context={'request': request})
        ser.is_valid(raise_exception=True)
        emp = ser.validated_data.get('employee')
        status = 'ACTIVE'
        if emp is None:
            ctx.require('performance.manage')
        elif ctx.is_self(emp.id):
            status = 'PENDING' if emp.reporting_manager_id else 'ACTIVE'
        elif not (ctx.can('performance.manage') or emp.id in ctx.team_ids):
            raise PermissionDenied('You can set goals for yourself and your team.')
        if request.data.get('status') == 'DRAFT':
            status = 'DRAFT'
        g = ser.save(tenant=request.tenant, created_by=request.user, status=status,
                     approved_by=request.user if status == 'ACTIVE' else None)
        performance.refresh_goal(g)
        if status == 'PENDING' and emp.reporting_manager and emp.reporting_manager.user_id:
            notify(request.tenant, emp.reporting_manager.user, f'{emp.full_name} proposed a goal', g.title, 'performance/team', 'goal')
        elif emp and not ctx.is_self(emp.id):
            notify(request.tenant, emp.user, 'A new goal was set for you', g.title, 'performance/my', 'goal')
        return ok(S.GoalSer(g, context={'request': request}).data, 201)

    def update(self, request, *args, **kwargs):
        g = self.get_object()
        own = self.ctx.is_self(g.employee_id) if g.employee_id else False
        if not (_can_manage_goal(self.ctx, g) or (own and g.status in ('DRAFT', 'PENDING'))):
            raise PermissionDenied('Ask your manager to change an approved goal.')
        resp = super().update(request, *args, **kwargs)
        goal = self.get_object()
        if own and g.status == 'DRAFT' and request.data.get('status') in ('PENDING', 'ACTIVE'):     # status is read-only: the owner can only send a draft on
            goal.status = 'PENDING' if goal.employee.reporting_manager_id else 'ACTIVE'
            goal.save(update_fields=['status'])
        performance.refresh_goal(goal)
        return ok(S.GoalSer(goal, context={'request': request}).data) if own else resp

    def destroy(self, request, *args, **kwargs):
        g = self.get_object()
        own = self.ctx.is_self(g.employee_id) if g.employee_id else False
        if not (_can_manage_goal(self.ctx, g) or (own and g.status in ('DRAFT', 'PENDING'))):
            raise PermissionDenied
        if g.checkins.exists():
            g.status = 'CANCELLED'
            g.save(update_fields=['status'])
            return ok({'detail': 'Goal cancelled (it has check-ins, so it is kept in history).'})
        return super().destroy(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        g = self.get_object()
        data = S.GoalSer(g, context={'request': request}).data
        data['checkins'] = S.CheckInSer(g.checkins.select_related('created_by')[:50], many=True).data
        data['children'] = S.GoalSer(g.children.exclude(status='CANCELLED').select_related('employee'), many=True, context={'request': request}).data
        data['can_manage'] = _can_manage_goal(self.ctx, g)
        data['can_checkin'] = (self.ctx.is_self(g.employee_id) if g.employee_id else False) or data['can_manage']
        return ok(data)

    @action(detail=True, methods=['post'])
    def checkin(self, request, pk=None):
        g = self.get_object()
        own = self.ctx.is_self(g.employee_id) if g.employee_id else False
        if not (own or _can_manage_goal(self.ctx, g)):
            raise PermissionDenied
        ci = performance.check_in(g, value=request.data.get('value', g.current_value), confidence=request.data.get('confidence', 'ON_TRACK'),
                                  comment=request.data.get('comment', ''), by_user=request.user)
        return ok({'checkin': S.CheckInSer(ci).data, 'goal': S.GoalSer(g, context={'request': request}).data})

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        g = self.get_object()
        if not _can_manage_goal(self.ctx, g) or self.ctx.is_self(g.employee_id or 0):
            raise PermissionDenied
        if request.data.get('approve', True):
            g.status, g.approved_by = 'ACTIVE', request.user
            for f in ('target_value', 'weight', 'due_date'):
                if f in request.data:
                    setattr(g, f, request.data[f])
            g.save()
            performance.refresh_goal(g)
            notify(request.tenant, g.employee.user if g.employee_id else None, 'Goal approved', g.title, 'performance/my', 'goal')
        else:
            g.status = 'DRAFT'
            g.manager_comment = request.data.get('note', '')
            g.save()
            notify(request.tenant, g.employee.user if g.employee_id else None, 'Goal sent back for changes', f'{g.title}: {g.manager_comment}', 'performance/my', 'goal')
        return ok(S.GoalSer(g, context={'request': request}).data)

    @action(detail=False, methods=['post'])
    def refresh(self, request):
        n = performance.refresh_auto_goals(tenant=request.tenant) if self.ctx.can('performance.manage') else performance.refresh_auto_goals(self.ctx.employee)
        return ok({'detail': f'{n} automatic goal(s) updated.'})

    @action(detail=False, methods=['get'])
    def tree(self, request):
        cycle = m.ReviewCycle.objects.filter(tenant=request.tenant, id=request.query_params.get('cycle')).first() if request.query_params.get('cycle') else None
        return ok(performance.goal_tree(request.tenant, cycle))

    @action(detail=False, methods=['get'])
    def leaderboard(self, request):
        if not (self.ctx.can('performance.view_all') or self.ctx.is_line_manager):
            raise PermissionDenied
        cycle = m.ReviewCycle.objects.filter(tenant=request.tenant, id=request.query_params.get('cycle')).first() if request.query_params.get('cycle') else None
        ids = self.ctx.visible_ids('performance.view_all')
        if ids is not None and self.ctx.employee:
            ids = set(ids) - {self.ctx.employee.id} if not request.query_params.get('include_me') else ids
        return ok(performance.leaderboard(request.tenant, cycle, ids))


class CompetencyViewSet(HrCrud):
    serializer_class = S.CompetencySer
    edit_cap = 'performance.manage'


class AppraisalViewSet(HrCrud):
    serializer_class = S.AppraisalSer
    http_method_names = ['get', 'post']

    def create(self, request, *args, **kwargs):
        return bad('Reviews are created by launching the review cycle.', 405)

    def get_queryset(self):
        ctx = self.ctx
        qs = m.Appraisal.objects.filter(tenant=self.request.tenant).select_related('employee', 'employee__designation', 'employee__department', 'reviewer', 'cycle')
        ids = ctx.visible_ids('performance.view_all')
        if ids is not None:
            qs = qs.filter(Q(employee_id__in=ids) | Q(reviewer=ctx.employee))
        p = self.request.query_params
        if p.get('scope') == 'mine':
            qs = qs.filter(employee=ctx.employee)
        elif p.get('scope') == 'review':
            qs = qs.filter(Q(reviewer=ctx.employee) | Q(employee_id__in=ctx.team_ids)).exclude(employee=ctx.employee)
        if p.get('cycle'):
            qs = qs.filter(cycle_id=p['cycle'])
        if p.get('status'):
            qs = qs.filter(status=p['status'])
        return qs

    def retrieve(self, request, *args, **kwargs):
        a = self.get_object()
        ctx = self.ctx
        own = ctx.is_self(a.employee_id)
        reviewer = (a.reviewer_id and ctx.is_self(a.reviewer_id)) or a.employee_id in ctx.team_ids or ctx.can('performance.manage')
        performance.refresh_appraisal_scores(a)
        a.save()
        data = S.AppraisalSer(a).data
        goals = performance.appraisal_goals(a)
        data['goals'] = S.GoalSer(goals, many=True, context={'request': request}).data
        data['competencies'] = S.CompetencySer(m.Competency.objects.filter(tenant=request.tenant, is_active=True), many=True).data
        fb = m.Feedback.objects.filter(receiver=a.employee, kind='REVIEW_360', cycle=a.cycle, status='SUBMITTED').select_related('giver')
        if reviewer:
            data['feedback_360'] = S.FeedbackSer(fb, many=True).data
        else:
            data['feedback_360'] = [{'relation': f.relation, 'ratings': f.ratings, 'message': f.message} for f in fb.filter(is_private=False)]
        data['kudos'] = S.FeedbackSer(m.Feedback.objects.filter(receiver=a.employee, kind='KUDOS', created_at__date__gte=a.cycle.start_date,
                                                                created_at__date__lte=a.cycle.end_date), many=True).data
        data['one_on_ones'] = S.OneOnOneSer(m.OneOnOne.objects.filter(employee=a.employee, date__gte=a.cycle.start_date, date__lte=a.cycle.end_date), many=True,
                                            context={'request': request, 'ctx': ctx}).data if reviewer else []
        data['rating_labels'] = performance.RATING_LABELS
        data['is_self'] = own
        data['is_reviewer'] = bool(reviewer) and not own
        if own and a.status in ('MANAGER_REVIEW', 'CALIBRATION'):
            for k in ('manager_summary', 'manager_rating', 'final_rating', 'strengths', 'improvements', 'potential', 'increment_pct',
                      'calibration_note', 'overall_score'):
                data[k] = None
            for c in (data.get('competency_ratings') or {}).values():
                c.pop('manager', None)
                c.pop('comment', None)
        if own and not ctx.can('performance.manage'):
            data['potential'] = None
            data['calibration_note'] = ''
        return ok(data)

    @action(detail=True, methods=['post'], url_path='self')
    def self_review(self, request, pk=None):
        a = self.get_object()
        if not self.ctx.is_self(a.employee_id):
            raise PermissionDenied
        performance.submit_self(a, request.data, request.user)
        return self.retrieve(request, pk=pk)

    @action(detail=True, methods=['post'])
    def manager(self, request, pk=None):
        a = self.get_object()
        if self.ctx.is_self(a.employee_id) or not ((a.reviewer_id and self.ctx.is_self(a.reviewer_id)) or a.employee_id in self.ctx.team_ids
                                                    or self.ctx.can('performance.manage')):
            raise PermissionDenied
        performance.submit_manager(a, request.data, request.user)
        return self.retrieve(request, pk=pk)

    @action(detail=True, methods=['post'])
    def calibrate(self, request, pk=None):
        self.ctx.require('performance.manage')
        a = self.get_object()
        performance.calibrate(a, final_rating=request.data.get('final_rating'), potential=request.data.get('potential'),
                              note=request.data.get('note', ''), increment_pct=request.data.get('increment_pct'))
        return ok(S.AppraisalSer(a).data)

    @action(detail=True, methods=['post'])
    def share(self, request, pk=None):
        a = self.get_object()
        if not (self.ctx.can('performance.manage') or (a.reviewer_id and self.ctx.is_self(a.reviewer_id))):
            raise PermissionDenied
        performance.share(a, request.user)
        return ok(S.AppraisalSer(a).data)

    @action(detail=True, methods=['post'])
    def acknowledge(self, request, pk=None):
        a = self.get_object()
        if not self.ctx.is_self(a.employee_id) or a.status != 'SHARED':
            return bad('Nothing to acknowledge.')
        a.status, a.acknowledged_at, a.employee_comment = 'ACKNOWLEDGED', timezone.now(), request.data.get('comment', '')
        a.save()
        return ok(S.AppraisalSer(a).data)


class FeedbackViewSet(HrCrud):
    serializer_class = S.FeedbackSer
    http_method_names = ['get', 'post']

    def get_queryset(self):
        ctx = self.ctx
        qs = m.Feedback.objects.filter(tenant=self.request.tenant).select_related('giver', 'receiver')
        p = self.request.query_params
        box = p.get('box', 'wall')
        if box == 'wall':
            return qs.filter(kind='KUDOS', is_private=False)[:100]
        if box == 'received':
            return qs.filter(receiver=ctx.employee, status='SUBMITTED', is_private=False)
        if box == 'given':
            return qs.filter(giver=ctx.employee)
        if box == 'requests':
            return qs.filter(giver=ctx.employee, status='REQUESTED')
        if box == 'team':
            ids = ctx.visible_ids('performance.view_all')
            qs = qs.filter(receiver_id__in=ids) if ids is not None else qs
            return qs.exclude(receiver=ctx.employee) if ctx.employee else qs   # my own private feedback stays hidden from me
        return qs.none()

    def create(self, request, *args, **kwargs):
        giver = self.ctx.require_employee()
        ser = S.FeedbackSer(data=request.data, context={'request': request})
        ser.is_valid(raise_exception=True)
        if ser.validated_data['receiver'].id == giver.id:
            return bad('Pick a colleague, not yourself.')
        fb = ser.save(tenant=request.tenant, giver=giver, status='SUBMITTED', submitted_at=timezone.now())
        r = fb.receiver
        notify(request.tenant, r.user, f'{giver.full_name} sent you {"kudos" if fb.kind == "KUDOS" else "feedback"}',
               (f'[{fb.get_badge_display()}] ' if fb.badge else '') + fb.message[:150], 'performance/feedback', 'feedback')
        if fb.kind == 'KUDOS' and r.reporting_manager_id and r.reporting_manager.user_id and r.reporting_manager_id != giver.id:
            notify(request.tenant, r.reporting_manager.user, f'{r.full_name} received kudos', f'From {giver.full_name}: {fb.message[:120]}', 'performance/feedback', 'feedback')
        return ok(S.FeedbackSer(fb).data, 201)

    @action(detail=False, methods=['post'], url_path='request-360')
    def request_360(self, request):
        receiver = get_employee(self.ctx, request.data.get('receiver'), 'performance.view_all')
        if not (self.ctx.is_self(receiver.id) or receiver.id in self.ctx.team_ids or self.ctx.can('performance.manage')):
            raise PermissionDenied
        cycle = m.ReviewCycle.objects.filter(tenant=request.tenant, id=request.data.get('cycle')).first()
        made = 0
        for gid, rel in (request.data.get('givers') or {}).items():
            giver = m.Employee.objects.filter(tenant=request.tenant, id=gid).first()
            if not giver or giver.id == receiver.id:
                continue
            fb, created = m.Feedback.objects.get_or_create(tenant=request.tenant, kind='REVIEW_360', giver=giver, receiver=receiver, cycle=cycle,
                                                           defaults={'relation': rel or 'PEER', 'status': 'REQUESTED', 'requested_by': request.user})
            if created:
                made += 1
                notify(request.tenant, giver.user, f'360° feedback requested for {receiver.full_name}',
                       'Please rate and comment under Performance → Feedback → Requests.', 'performance/feedback', 'feedback')
        return ok({'detail': f'Asked {made} colleague(s) for feedback.'})

    @action(detail=True, methods=['post'])
    def respond(self, request, pk=None):
        fb = m.Feedback.objects.filter(tenant=request.tenant, pk=pk, giver=self.ctx.employee, status='REQUESTED').first()
        if not fb:
            return bad('Request not found.', 404)
        if request.data.get('decline'):
            fb.status = 'DECLINED'
        else:
            fb.ratings = request.data.get('ratings') or {}
            fb.message = request.data.get('message', '')
            fb.is_private = bool(request.data.get('is_private', True))
            fb.status = 'SUBMITTED'
            fb.submitted_at = timezone.now()
        fb.save()
        return ok(S.FeedbackSer(fb).data)


class OneOnOneViewSet(HrCrud):
    serializer_class = S.OneOnOneSer

    def get_queryset(self):
        ctx = self.ctx
        qs = m.OneOnOne.objects.filter(tenant=self.request.tenant).select_related('manager', 'employee')
        if not ctx.can('performance.view_all'):
            qs = qs.filter(Q(manager=ctx.employee) | Q(employee=ctx.employee) | Q(employee_id__in=ctx.team_ids))
        if self.request.query_params.get('employee'):
            qs = qs.filter(employee_id=self.request.query_params['employee'])
        return qs

    def perform_create(self, serializer):
        emp = serializer.validated_data['employee']
        if not (emp.id in self.ctx.team_ids or self.ctx.can('performance.manage')):
            raise PermissionDenied('1:1s are created by the manager.')
        serializer.save(tenant=self.request.tenant, manager=serializer.validated_data.get('manager') or self.ctx.require_employee())
        notify(self.request.tenant, emp.user, f'1:1 with {self.ctx.employee.full_name if self.ctx.employee else "your manager"}',
               f'{serializer.instance.date:%d %b}: {serializer.instance.agenda[:120]}', 'performance/one-on-ones', 'one_on_one')

    def list(self, request, *args, **kwargs):
        return ok(S.OneOnOneSer(self.get_queryset(), many=True, context=self.get_serializer_context()).data)

    def perform_update(self, serializer):
        o = serializer.instance
        me = self.ctx.employee
        if me and o.employee_id == me.id and o.manager_id != me.id:
            allowed = {'mood', 'action_items', 'agenda'}
            if set(serializer.validated_data) - allowed:
                raise PermissionDenied('You can update the agenda, your mood and the action items.')
        serializer.save()


class PipViewSet(HrCrud):
    serializer_class = S.PipSer

    def get_queryset(self):
        ctx = self.ctx
        qs = m.ImprovementPlan.objects.filter(tenant=self.request.tenant).select_related('employee', 'reviewer')
        if not ctx.can('performance.manage'):
            qs = qs.filter(Q(employee_id__in=ctx.team_ids) | Q(employee=ctx.employee))
        return qs

    def perform_create(self, serializer):
        emp = serializer.validated_data['employee']
        if not (self.ctx.can('performance.manage') or emp.id in self.ctx.team_ids):
            raise PermissionDenied
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)
        notify(self.request.tenant, emp.user, 'A performance improvement plan was shared with you',
               f'{serializer.instance.start_date:%d %b} – {serializer.instance.end_date:%d %b}', 'performance/my', 'pip')

    def perform_update(self, serializer):
        o = serializer.instance
        if not (self.ctx.can('performance.manage') or o.employee_id in self.ctx.team_ids):
            raise PermissionDenied
        serializer.save()

    def perform_destroy(self, instance):
        if not (self.ctx.can('performance.manage') or instance.employee_id in self.ctx.team_ids):
            raise PermissionDenied
        super().perform_destroy(instance)
