"""
Performance management.

Goals (OKRs / KRAs) can cascade (company → department → person). Progress is either typed in at check-ins or
worked out automatically from what people actually do in the system:
  FIELD_VISITS       completed visits in the goal period (optionally only one purpose, e.g. COMMISSIONING)
  FIELD_ORDERS       order value booked on visits
  FIELD_COLLECTIONS  payments collected on visits
  ATTENDANCE         attendance % in the period
  TRAINING           courses completed
  ROLLUP             average progress of the goals linked under it
  ERP_*              filled in once HR is linked to the ERP (sales orders, enquiries)

Health compares progress with the time gone: behind by >10 points = at risk, >25 = off track.
The appraisal score = goal achievement (weighted) and competency ratings → final rating → calibration (bell curve,
9-box) → suggested increment from the company's matrix → one click creates the salary revisions.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .common import D, D0, notify, r2, settings_for, today


class PerformanceError(Exception):
    pass


def progress_of(goal, value=None):
    v = D(goal.current_value if value is None else value)
    if goal.metric == 'BOOLEAN':
        return D(100) if v >= 1 else D0
    if goal.metric == 'MILESTONE':
        return max(min(v, D(100)), D0)
    start, target = D(goal.start_value), D(goal.target_value)
    if goal.direction == 'DOWN':
        span = start - target
        pct = (start - v) / span * 100 if span else (D(100) if v <= target else D0)
    else:
        span = target - start
        pct = (v - start) / span * 100 if span else (D(100) if v >= target else D0)
    return r2(max(min(pct, D(200)), D0))


def expected_pct(goal, on=None):
    on = on or today()
    if on <= goal.start_date:
        return D0
    total = (goal.due_date - goal.start_date).days or 1
    return r2(min(D((on - goal.start_date).days) / total * 100, D(100)))


def health_of(goal, on=None):
    if goal.status == 'COMPLETED' or goal.progress >= 100:
        return 'DONE'
    exp = expected_pct(goal, on)
    if exp <= 5 and goal.progress == 0:
        return 'NOT_STARTED'
    gap = exp - goal.progress
    if gap > 25:
        return 'OFF_TRACK'
    if gap > 10:
        return 'AT_RISK'
    return 'ON_TRACK'


def auto_value(goal):
    from .models import Attendance, Enrollment, FieldVisit
    emp = goal.employee
    start, end = goal.start_date, min(goal.due_date, today())
    f = goal.source_filter or {}
    if goal.source in ('FIELD_VISITS', 'FIELD_ORDERS', 'FIELD_COLLECTIONS'):
        qs = FieldVisit.objects.filter(tenant=goal.tenant, status='COMPLETED', planned_date__gte=start, planned_date__lte=end)
        if emp:
            qs = qs.filter(employee=emp)
        elif goal.department_id:
            qs = qs.filter(employee__department_id=goal.department_id)
        if f.get('purpose'):
            qs = qs.filter(purpose__in=[f['purpose']] if isinstance(f['purpose'], str) else f['purpose'])
        if goal.source == 'FIELD_VISITS':
            return D(qs.count())
        field = 'order_value' if goal.source == 'FIELD_ORDERS' else 'collection_amount'
        return D(qs.aggregate(t=Sum(field))['t'] or 0)
    if goal.source == 'ATTENDANCE' and emp:
        rows = Attendance.objects.filter(employee=emp, date__gte=start, date__lte=end).exclude(status__in=('WO', 'H', 'NJ'))
        total = rows.count()
        if not total:
            return D0
        paid = rows.aggregate(t=Sum('paid_fraction'))['t'] or 0
        return r2(D(paid) / total * 100)
    if goal.source == 'TRAINING' and emp:
        return D(Enrollment.objects.filter(employee=emp, status='COMPLETED', completed_on__gte=start, completed_on__lte=goal.due_date).count())
    if goal.source == 'ROLLUP':
        kids = [k for k in goal.children.exclude(status='CANCELLED')]
        if not kids:
            return D(goal.current_value)
        w = sum((D(k.weight) or D(1) for k in kids), D0)
        return r2(sum((min(k.progress, D(120)) * (D(k.weight) or D(1)) for k in kids), D0) / w) if w else D0
    return D(goal.current_value)


def refresh_goal(goal, save=True, _depth=0):
    if goal.source != 'MANUAL' and not goal.source.startswith('ERP_'):
        goal.current_value = auto_value(goal)
        if goal.source == 'ROLLUP':
            goal.metric, goal.start_value, goal.target_value = 'PERCENT', D0, D(100)
    goal.progress = progress_of(goal)
    goal.health = health_of(goal)
    if save:
        goal.save(update_fields=['current_value', 'progress', 'health', 'metric', 'start_value', 'target_value', 'updated_at'])
    if goal.parent_id and goal.parent.source == 'ROLLUP' and _depth < 6:
        refresh_goal(goal.parent, True, _depth + 1)
    return goal


def refresh_auto_goals(employee=None, tenant=None):
    from .models import Goal
    qs = Goal.objects.filter(status='ACTIVE').exclude(source='MANUAL')
    if employee is not None:
        qs = qs.filter(employee=employee)
    if tenant is not None:
        qs = qs.filter(tenant=tenant)
    n = 0
    for g in qs.select_related('parent', 'employee'):
        refresh_goal(g)
        n += 1
    return n


@transaction.atomic
def check_in(goal, *, value, confidence='ON_TRACK', comment='', by_user=None):
    from .models import GoalCheckIn
    if goal.status not in ('ACTIVE',):
        raise PerformanceError('Only active goals can be updated.')
    if goal.source != 'MANUAL' and not goal.source.startswith('ERP_'):
        value = auto_value(goal)
    goal.current_value = D(value)
    refresh_goal(goal)
    goal.last_checkin_at = timezone.now()
    if goal.progress >= 100 and goal.metric in ('MILESTONE', 'BOOLEAN'):
        goal.status = 'COMPLETED'
    goal.save()
    ci = GoalCheckIn.objects.create(tenant=goal.tenant, goal=goal, value=goal.current_value, progress=goal.progress,
                                    confidence=confidence, comment=comment, created_by=by_user)
    emp = goal.employee
    if emp and emp.reporting_manager_id and emp.reporting_manager.user_id and by_user and by_user.id == getattr(emp.user, 'id', None):
        notify(goal.tenant, emp.reporting_manager.user, f'{emp.full_name} updated a goal',
               f'{goal.title}: {goal.progress.normalize():f}% ({dict(GoalCheckIn.CONFIDENCE).get(confidence)}). {comment[:100]}',
               'performance/team', 'goal')
    return ci


def weighted_achievement(goals):
    goals = [g for g in goals if g.status not in ('CANCELLED', 'DRAFT', 'PENDING')]
    if not goals:
        return None
    w = sum((D(g.weight) for g in goals), D0)
    if not w:
        return r2(sum((min(g.progress, D(120)) for g in goals), D0) / len(goals))
    return r2(sum((min(g.progress, D(120)) * D(g.weight) for g in goals), D0) / w)


RATING_BANDS = [(110, 5), (95, 4), (75, 3), (50, 2), (0, 1)]
RATING_LABELS = {5: 'Outstanding', 4: 'Exceeds expectations', 3: 'Meets expectations', 2: 'Needs improvement', 1: 'Unsatisfactory'}


def score_to_rating(score, scale=5):
    if score is None:
        return None
    for limit, rating in RATING_BANDS:
        if score >= limit:
            return D(round(rating * scale / 5, 1))
    return D(1)


# ─────────────────────────────────────────────────────────────────────────────
# Review cycle & appraisals
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def launch_cycle(cycle, by_user):
    """Creates an appraisal for every current employee who joined before the cycle ended."""
    from .models import Appraisal, Employee
    made = 0
    for e in Employee.objects.filter(tenant=cycle.tenant, status__in=('ACTIVE', 'ON_NOTICE'), date_of_joining__lte=cycle.end_date):
        _, created = Appraisal.objects.get_or_create(tenant=cycle.tenant, cycle=cycle, employee=e,
                                                     defaults={'reviewer': e.reporting_manager})
        made += int(created)
    if cycle.status == 'PLANNING':
        cycle.status = 'GOAL_SETTING'
        cycle.save(update_fields=['status'])
    return made


def appraisal_goals(appraisal):
    from .models import Goal
    return Goal.objects.filter(employee=appraisal.employee, cycle=appraisal.cycle).exclude(status__in=('CANCELLED',))


def refresh_appraisal_scores(appraisal):
    goals = list(appraisal_goals(appraisal))
    for g in goals:
        refresh_goal(g)
    score = weighted_achievement(goals)
    appraisal.goal_score = score or D0
    appraisal.goal_rating = score_to_rating(score, appraisal.cycle.rating_scale) if score is not None else None
    ratings = [D(v.get('manager')) for v in (appraisal.competency_ratings or {}).values() if v.get('manager') not in (None, '')]
    appraisal.competency_rating = r2(sum(ratings, D0) / len(ratings)) if ratings else None
    cyc = appraisal.cycle
    parts = []
    if appraisal.goal_rating is not None:
        parts.append((D(appraisal.goal_rating), D(cyc.goal_weight)))
    if appraisal.competency_rating is not None:
        parts.append((D(appraisal.competency_rating), D(cyc.competency_weight)))
    if parts:
        w = sum((p[1] for p in parts), D0)
        appraisal.overall_score = r2(sum((p[0] * p[1] for p in parts), D0) / w) if w else None
    return appraisal


@transaction.atomic
def submit_self(appraisal, data, by_user):
    if appraisal.status not in ('NOT_STARTED', 'SELF_REVIEW'):
        raise PerformanceError('Your self review is already submitted.')
    for gid, r in (data.get('goal_ratings') or {}).items():
        appraisal_goals(appraisal).filter(id=gid).update(self_rating=D(r) if r not in (None, '') else None)
    comp = appraisal.competency_ratings or {}
    for cid, r in (data.get('competencies') or {}).items():
        comp.setdefault(str(cid), {})['self'] = r
    appraisal.competency_ratings = comp
    appraisal.self_summary = data.get('summary', appraisal.self_summary)
    appraisal.self_rating = D(data['rating']) if data.get('rating') not in (None, '') else appraisal.self_rating
    final = data.get('submit', True)
    if final:
        appraisal.status = 'MANAGER_REVIEW'
        appraisal.self_submitted_at = timezone.now()
        reviewer = appraisal.reviewer
        if reviewer and reviewer.user_id:
            notify(appraisal.tenant, reviewer.user, f'{appraisal.employee.full_name} finished the self review',
                   f'{appraisal.cycle.name}: please add your review.', 'performance/reviews', 'appraisal')
    else:
        appraisal.status = 'SELF_REVIEW'
    refresh_appraisal_scores(appraisal)
    appraisal.save()
    return appraisal


@transaction.atomic
def submit_manager(appraisal, data, by_user):
    if appraisal.status not in ('MANAGER_REVIEW', 'SELF_REVIEW', 'NOT_STARTED', 'CALIBRATION'):
        raise PerformanceError('This review is already shared with the employee.')
    for gid, r in (data.get('goal_ratings') or {}).items():
        appraisal_goals(appraisal).filter(id=gid).update(manager_rating=D(r) if r not in (None, '') else None)
    comp = appraisal.competency_ratings or {}
    for cid, val in (data.get('competencies') or {}).items():
        row = comp.setdefault(str(cid), {})
        if isinstance(val, dict):
            row.update({k: v for k, v in val.items() if k in ('manager', 'comment')})
        else:
            row['manager'] = val
    appraisal.competency_ratings = comp
    for f in ('manager_summary', 'strengths', 'improvements', 'potential'):
        if f in data:
            setattr(appraisal, f, data[f] or '')
    if 'promotion_recommended' in data:
        appraisal.promotion_recommended = bool(data['promotion_recommended'])
    refresh_appraisal_scores(appraisal)
    if data.get('rating') not in (None, ''):
        appraisal.manager_rating = D(data['rating'])
    elif appraisal.overall_score is not None:
        appraisal.manager_rating = D(round(float(appraisal.overall_score) * 2) / 2)
    if data.get('submit', True):
        appraisal.status = 'CALIBRATION'
        appraisal.manager_submitted_at = timezone.now()
        appraisal.final_rating = appraisal.final_rating or appraisal.manager_rating
        appraisal.increment_pct = suggested_increment(appraisal)
    appraisal.save()
    return appraisal


def suggested_increment(appraisal):
    s = settings_for(appraisal.tenant)
    m = s.increment_matrix or {'5': 15, '4': 10, '3': 6, '2': 2, '1': 0}
    r = appraisal.final_rating or appraisal.manager_rating
    if r is None:
        return None
    key = str(int(round(float(r))))
    return D(m.get(key, 0))


def calibrate(appraisal, *, final_rating=None, potential=None, note='', increment_pct=None):
    if final_rating not in (None, ''):
        appraisal.final_rating = D(final_rating)
        appraisal.increment_pct = suggested_increment(appraisal) if increment_pct in (None, '') else D(increment_pct)
    elif increment_pct not in (None, ''):
        appraisal.increment_pct = D(increment_pct)
    if potential is not None:
        appraisal.potential = potential
    if note:
        appraisal.calibration_note = note[:300]
    appraisal.save()
    return appraisal


def share(appraisal, by_user):
    if appraisal.final_rating is None:
        raise PerformanceError('Give a final rating before sharing.')
    appraisal.status = 'SHARED'
    appraisal.shared_at = timezone.now()
    appraisal.save()
    notify(appraisal.tenant, appraisal.employee.user, f'Your {appraisal.cycle.name} review is ready',
           'Open Performance → My review to read it and acknowledge.', 'performance/my', 'appraisal')
    return appraisal


def calibration_view(cycle, employee_ids=None):
    from .models import Appraisal
    qs = Appraisal.objects.filter(cycle=cycle).select_related('employee', 'employee__department', 'employee__designation', 'reviewer')
    if employee_ids is not None:
        qs = qs.filter(employee_id__in=employee_ids)
    rows = list(qs)
    dist = defaultdict(int)
    for a in rows:
        r = a.final_rating or a.manager_rating
        if r is not None:
            dist[str(int(round(float(r))))] += 1
    rated = sum(dist.values())
    guide = cycle.bell_curve or {'5': 10, '4': 20, '3': 40, '2': 20, '1': 10}
    curve = [{'rating': k, 'label': RATING_LABELS.get(int(k), k), 'count': dist.get(k, 0),
              'actual_pct': round(dist.get(k, 0) / rated * 100) if rated else 0, 'guide_pct': guide.get(k, 0)}
             for k in ['5', '4', '3', '2', '1']]
    box = defaultdict(list)
    for a in rows:
        r = a.final_rating or a.manager_rating
        if r is None:
            continue
        perf = 'HIGH' if r >= 4 else ('MEDIUM' if r >= 3 else 'LOW')
        pot = a.potential or 'MEDIUM'
        box[f'{perf}:{pot}'].append({'id': a.id, 'employee': a.employee_id, 'name': a.employee.full_name, 'rating': str(r)})
    return {'curve': curve, 'rated': rated, 'total': len(rows), 'nine_box': box}


@transaction.atomic
def apply_increments(cycle, effective_from, by_user, appraisal_ids=None):
    """Creates salary revisions for calibrated appraisals that have an increment % (the performance → pay link)."""
    from . import payroll
    from .models import Appraisal
    qs = Appraisal.objects.filter(cycle=cycle, increment_applied=False, increment_pct__isnull=False).select_related('employee')
    if appraisal_ids:
        qs = qs.filter(id__in=appraisal_ids)
    done, skipped = [], []
    for a in qs:
        cur = payroll.current_salary(a.employee, effective_from)
        if not cur:
            skipped.append({'name': a.employee.full_name, 'reason': 'No salary on record'})
            continue
        if D(a.increment_pct) <= 0:
            a.increment_applied = True
            a.save(update_fields=['increment_applied'])
            skipped.append({'name': a.employee.full_name, 'reason': 'No increment (0%)'})
            continue
        new_ctc = (cur.ctc_annual * (1 + D(a.increment_pct) / 100)).quantize(Decimal('100'))
        payroll.set_salary(a.employee, ctc_annual=new_ctc, structure=cur.structure, effective_from=effective_from,
                           reason='PROMOTION' if a.promotion_recommended else 'INCREMENT', by_user=by_user,
                           note=f'{cycle.name}: rating {a.final_rating}, {a.increment_pct}%')
        a.increment_applied = True
        a.save(update_fields=['increment_applied'])
        done.append({'name': a.employee.full_name, 'from': str(cur.ctc_annual), 'to': str(new_ctc), 'pct': str(a.increment_pct)})
    return {'applied': done, 'skipped': skipped}


def leaderboard(tenant, cycle=None, employee_ids=None, limit=50):
    from .models import Goal
    qs = Goal.objects.filter(tenant=tenant, employee__isnull=False).exclude(status__in=('CANCELLED', 'DRAFT', 'PENDING')).select_related('employee', 'employee__designation', 'employee__department')
    if cycle:
        qs = qs.filter(cycle=cycle)
    if employee_ids is not None:
        qs = qs.filter(employee_id__in=employee_ids)
    by = defaultdict(list)
    for g in qs:
        by[g.employee_id].append(g)
    rows = []
    for eid, goals in by.items():
        e = goals[0].employee
        score = weighted_achievement(goals)
        health = defaultdict(int)
        for g in goals:
            health[g.health] += 1
        rows.append({'employee': eid, 'name': e.full_name, 'designation': e.designation.name if e.designation_id else '',
                     'department': e.department.name if e.department_id else '', 'goals': len(goals),
                     'achievement': str(score) if score is not None else None, 'health': dict(health)})
    rows.sort(key=lambda r: -float(r['achievement'] or 0))
    return rows[:limit]


def goal_tree(tenant, cycle=None):
    from .models import Goal
    qs = Goal.objects.filter(tenant=tenant).exclude(status='CANCELLED').select_related('employee', 'department')
    if cycle:
        qs = qs.filter(cycle=cycle)
    nodes = {g.id: {'id': g.id, 'title': g.title, 'owner': g.employee.full_name if g.employee_id else (g.department.name if g.department_id else 'Company'),
                    'progress': str(g.progress), 'health': g.health, 'kind': g.kind, 'parent': g.parent_id, 'children': []} for g in qs}
    roots = []
    for n in nodes.values():
        if n['parent'] and n['parent'] in nodes:
            nodes[n['parent']]['children'].append(n)
        else:
            roots.append(n)
    return roots
