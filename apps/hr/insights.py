"""
HR Command Centre (HR V1): headcount, attrition, attendance today, approvals waiting, payroll cost,
upcoming events, goal health, and an explainable attrition-risk score per employee.
"""
from collections import Counter, defaultdict
from datetime import date, timedelta


from .common import add_months, month_bounds, today, years_between


def _employed_on(e, d):
    return e.date_of_joining <= d and (e.date_of_exit is None or e.date_of_exit >= d) and e.status != 'ONBOARDING'


def attrition_risk(tenant, employees, limit=None):
    """0–100 score with the reasons, from signals HR already has. Not a prediction model — a checklist that adds up."""
    from .models import Appraisal, Attendance, EmployeeSalary, EmploymentEvent, Goal, LeaveRequest
    now_date = today()
    emps = [e for e in employees if e.status in ('ACTIVE',)]
    ids = [e.id for e in emps]
    last_rev = {}
    for eid, d in EmployeeSalary.objects.filter(employee_id__in=ids).values_list('employee_id', 'effective_from'):
        last_rev[eid] = max(last_rev.get(eid, d), d)
    ctc = {}
    for s in EmployeeSalary.objects.filter(employee_id__in=ids, effective_from__lte=now_date).order_by('effective_from'):
        ctc[s.employee_id] = s.ctc_annual
    rating = {}
    for a in Appraisal.objects.filter(employee_id__in=ids).exclude(final_rating__isnull=True).select_related('cycle').order_by('cycle__end_date'):
        rating[a.employee_id] = a.final_rating
    absences = Counter(Attendance.objects.filter(employee_id__in=ids, date__gte=now_date - timedelta(days=60), status='A')
                       .values_list('employee_id', flat=True))
    lates = Counter(Attendance.objects.filter(employee_id__in=ids, date__gte=now_date - timedelta(days=30), late_minutes__gt=0)
                    .values_list('employee_id', flat=True))
    short_leaves = Counter(LeaveRequest.objects.filter(employee_id__in=ids, status='APPROVED', start_date__gte=now_date - timedelta(days=60),
                                                       days__lte=1).values_list('employee_id', flat=True))
    mgr_change = set(EmploymentEvent.objects.filter(employee_id__in=ids, kind='MANAGER_CHANGE',
                                                    effective_date__gte=now_date - timedelta(days=180)).values_list('employee_id', flat=True))
    off_track = Counter(Goal.objects.filter(employee_id__in=ids, status='ACTIVE', health='OFF_TRACK').values_list('employee_id', flat=True))
    peers = defaultdict(list)
    for e in emps:
        if e.id in ctc and e.designation_id:
            peers[e.designation_id].append(float(ctc[e.id]))
    out = []
    for e in emps:
        score, why = 0, []
        tenure = years_between(e.date_of_joining, now_date)
        if 1 <= tenure <= 3:
            score += 12
            why.append(f'{tenure:.1f} years in the company (people most often leave in years 1–3)')
        rev = last_rev.get(e.id)
        if rev and (now_date - rev).days > 450 and tenure > 1.2:
            score += 20
            why.append(f'No salary revision for {(now_date - rev).days // 30} months')
        r = rating.get(e.id)
        if r is not None and r <= 2:
            score += 15
            why.append(f'Last rating {r}')
        elif r is not None and r >= 4 and rev and (now_date - rev).days > 365:
            score += 10
            why.append(f'High performer (rating {r}) without a recent raise')
        if absences[e.id] >= 3:
            score += 14
            why.append(f'{absences[e.id]} unplanned absences in 60 days')
        if short_leaves[e.id] >= 3:
            score += 8
            why.append(f'{short_leaves[e.id]} one-day leaves in 60 days (possible interviews)')
        if lates[e.id] >= 6:
            score += 6
            why.append(f'Late {lates[e.id]} times in 30 days')
        if e.id in mgr_change:
            score += 6
            why.append('Manager changed in the last 6 months')
        if off_track[e.id] >= 2:
            score += 8
            why.append(f'{off_track[e.id]} goals off track')
        p = peers.get(e.designation_id) or []
        if len(p) >= 3 and e.id in ctc:
            p_sorted = sorted(p)
            median = p_sorted[len(p_sorted) // 2]
            if float(ctc[e.id]) < median * 0.85:
                score += 12
                why.append(f'Paid {100 - float(ctc[e.id]) / median * 100:.0f}% below the median for the same designation')
        if score:
            out.append({'employee': e.id, 'name': e.full_name, 'designation': e.designation.name if e.designation_id else '',
                        'department': e.department.name if e.department_id else '', 'score': min(score, 100),
                        'level': 'HIGH' if score >= 45 else ('MEDIUM' if score >= 25 else 'LOW'), 'reasons': why})
    out.sort(key=lambda x: -x['score'])
    return out[:limit] if limit else out


def dashboard(ctx):
    from .models import (Attendance, Employee, EmployeeDocument, Goal, LeaveRequest, PayrollRun, Regularisation, ReviewCycle,
                         Separation)
    tenant = ctx.tenant
    ids = ctx.visible_ids('employee.view_all')
    now_date = today()
    m_start, m_end = month_bounds(now_date.year, now_date.month)
    base = Employee.objects.filter(tenant=tenant).select_related('department', 'designation')
    if ids is not None:
        base = base.filter(id__in=ids)
    all_emps = list(base)
    current = [e for e in all_emps if e.status in ('ACTIVE', 'ON_NOTICE')]
    joiners = [e for e in all_emps if m_start <= e.date_of_joining <= m_end]
    leavers = [e for e in all_emps if e.date_of_exit and m_start <= e.date_of_exit <= m_end and e.status in ('SEPARATED', 'ON_NOTICE')]

    # 12-month trend
    trend = {'labels': [], 'months': [], 'series': {'Headcount': [], 'Joined': [], 'Left': []}}
    exits_12 = 0
    hc_sum = 0
    for i in range(11, -1, -1):
        ms = add_months(m_start, -i)
        me = month_bounds(ms.year, ms.month)[1]
        hc = sum(1 for e in all_emps if e.date_of_joining <= me and (e.date_of_exit is None or e.date_of_exit > me) and e.status != 'ONBOARDING')
        j = sum(1 for e in all_emps if ms <= e.date_of_joining <= me)
        lft = sum(1 for e in all_emps if e.date_of_exit and ms <= e.date_of_exit <= me and e.status == 'SEPARATED')
        trend['labels'].append(ms.strftime('%b %y'))
        trend['months'].append(ms.strftime('%Y-%m'))
        trend['series']['Headcount'].append(hc)
        trend['series']['Joined'].append(j)
        trend['series']['Left'].append(lft)
        exits_12 += lft
        hc_sum += hc
    avg_hc = hc_sum / 12 if hc_sum else 0
    attrition = round(exits_12 / avg_hc * 100, 1) if avg_hc else 0

    # today
    cur_ids = [e.id for e in current]
    att_today = Counter(Attendance.objects.filter(employee_id__in=cur_ids, date=now_date).values_list('status', flat=True))
    on_leave = LeaveRequest.objects.filter(employee_id__in=cur_ids, status='APPROVED', start_date__lte=now_date, end_date__gte=now_date).count()
    present = att_today['P'] + att_today['OD'] + att_today['WFH'] + att_today['HD']
    late_today = Attendance.objects.filter(employee_id__in=cur_ids, date=now_date, late_minutes__gt=0).count()

    # 30-day attendance %
    att_trend = {'labels': [], 'series': {'Present %': []}}
    rows = defaultdict(lambda: [0, 0])
    for d, st in Attendance.objects.filter(employee_id__in=cur_ids, date__gte=now_date - timedelta(days=29), date__lte=now_date) \
            .exclude(status__in=('WO', 'H', 'NJ')).values_list('date', 'status'):
        rows[d][1] += 1
        if st in ('P', 'OD', 'WFH', 'L'):
            rows[d][0] += 1
        elif st == 'HD':
            rows[d][0] += 0.5
    for i in range(29, -1, -1):
        d = now_date - timedelta(days=i)
        if d in rows:
            att_trend['labels'].append(d.strftime('%d %b'))
            att_trend['series']['Present %'].append(round(rows[d][0] / rows[d][1] * 100, 1) if rows[d][1] else 0)

    # approvals waiting for me
    def approvals():
        def mine(qs, cap):
            if ctx.can(cap):
                return qs.count()
            return qs.filter(employee_id__in=ctx.team_ids).count()
        return {
            'leave': mine(LeaveRequest.objects.filter(tenant=tenant, status='PENDING'), 'leave.approve_all'),
            'regularisation': mine(Regularisation.objects.filter(tenant=tenant, status='PENDING'), 'attendance.manage'),
            'goals': mine(Goal.objects.filter(tenant=tenant, status='PENDING'), 'performance.manage'),
            'exits': mine(Separation.objects.filter(tenant=tenant, status__in=('SUBMITTED', 'MANAGER_APPROVED')), 'employee.manage'),
        }
    appr = approvals()

    # payroll
    payroll = None
    if ctx.can('payroll.view'):
        runs = list(PayrollRun.objects.filter(tenant=tenant, status__in=('APPROVED', 'PAID')).order_by('-year', '-month')[:6])
        runs.reverse()
        payroll = {
            'labels': [f'{date(r.year, r.month, 1):%b %y}' for r in runs],
            'series': {'Gross pay': [float(r.total_gross) for r in runs], 'Employer cost': [float(r.total_employer) for r in runs],
                       'Net pay': [float(r.total_net) for r in runs]},
            'last': {'period': runs[-1].period_label, 'gross': str(runs[-1].total_gross), 'net': str(runs[-1].total_net),
                     'cost': str(runs[-1].total_gross + runs[-1].total_employer), 'employees': runs[-1].employees} if runs else None,
        }

    # splits
    dept = Counter((e.department.name if e.department_id else 'No department') for e in current)
    gender = Counter({'M': 'Men', 'F': 'Women', 'O': 'Other'}.get(e.gender, 'Not given') for e in current)
    mode = Counter(dict(Employee.WORK_MODES).get(e.work_mode, e.work_mode) for e in current)
    etype = Counter(dict(Employee.TYPES).get(e.employment_type, e.employment_type) for e in current)
    tenure_avg = round(sum(years_between(e.date_of_joining, now_date) for e in current) / len(current), 1) if current else 0
    ages = [years_between(e.date_of_birth, now_date) for e in current if e.date_of_birth]
    age_bands = Counter(('Under 25' if a < 25 else '25–34' if a < 35 else '35–44' if a < 45 else '45–54' if a < 55 else '55+') for a in ages)

    # upcoming
    def upcoming(field_name, label, days=14):
        out = []
        for e in current:
            d = getattr(e, field_name)
            if not d:
                continue
            try:
                nxt = d.replace(year=now_date.year)
            except ValueError:
                nxt = date(now_date.year, 3, 1)
            if nxt < now_date:
                try:
                    nxt = d.replace(year=now_date.year + 1)
                except ValueError:
                    nxt = date(now_date.year + 1, 3, 1)
            if (nxt - now_date).days <= days and (field_name != 'date_of_joining' or nxt.year > d.year):
                out.append({'employee': e.id, 'name': e.full_name, 'date': str(nxt), 'kind': label,
                            'years': nxt.year - d.year if field_name == 'date_of_joining' else None,
                            'in_days': (nxt - now_date).days})
        return sorted(out, key=lambda x: x['in_days'])
    events = upcoming('date_of_birth', 'Birthday') + upcoming('date_of_joining', 'Work anniversary')
    events.sort(key=lambda x: x['in_days'])
    probation = [{'employee': e.id, 'name': e.full_name, 'date': str(e.probation_end_date), 'in_days': (e.probation_end_date - now_date).days}
                 for e in current if e.employment_type == 'PROBATION' and e.probation_end_date and (e.probation_end_date - now_date).days <= 30]
    expiring = list(EmployeeDocument.objects.filter(tenant=tenant, employee_id__in=cur_ids, expiry_date__isnull=False,
                                                    expiry_date__lte=now_date + timedelta(days=45))
                    .select_related('employee').order_by('expiry_date')[:10])
    contracts = [{'employee': e.id, 'name': e.full_name, 'date': str(e.contract_end_date)} for e in current
                 if e.contract_end_date and (e.contract_end_date - now_date).days <= 45]

    # goals
    cycle = ReviewCycle.objects.filter(tenant=tenant).exclude(status='CLOSED').order_by('-start_date').first()
    goals_q = Goal.objects.filter(tenant=tenant, status='ACTIVE', employee__isnull=False)
    if ids is not None:
        goals_q = goals_q.filter(employee_id__in=ids)
    if cycle:
        goals_q = goals_q.filter(cycle=cycle)
    gh = Counter(goals_q.values_list('health', flat=True))

    risk = attrition_risk(tenant, current, 8) if (ctx.can('employee.view_all') or ctx.is_line_manager) else []

    brief = []
    if current:
        brief.append(f'{len(current)} people on the rolls; {present} present today' + (f', {on_leave} on leave' if on_leave else '') + '.')
    if late_today:
        brief.append(f'{late_today} came in late today.')
    waiting = sum(appr.values())
    if waiting:
        brief.append(f'{waiting} approval(s) are waiting for you: ' + ', '.join(f'{v} {k}' for k, v in appr.items() if v) + '.')
    if attrition:
        brief.append(f'Attrition over the last 12 months is {attrition}%' + (' — above the 15% mark worth watching.' if attrition > 15 else '.'))
    high = [r for r in risk if r['level'] == 'HIGH']
    if high:
        brief.append(f'{len(high)} employee(s) show a high flight risk — top: {high[0]["name"]} ({high[0]["reasons"][0].lower()}).')
    if gh.get('OFF_TRACK'):
        brief.append(f'{gh["OFF_TRACK"]} goal(s) are off track in {cycle.name if cycle else "the current cycle"}.')
    if probation:
        brief.append(f'{len(probation)} probation(s) end within 30 days — confirm or extend them.')

    return {
        'kpis': {
            'headcount': len(current), 'joiners_month': len(joiners), 'leavers_month': len(leavers), 'attrition_12m': attrition,
            'present_today': present, 'on_leave_today': on_leave, 'late_today': late_today, 'absent_today': att_today['A'],
            'avg_tenure': tenure_avg, 'approvals_waiting': waiting, 'on_notice': sum(1 for e in current if e.status == 'ON_NOTICE'),
        },
        'approvals': appr, 'headcount_trend': trend, 'attendance_trend': att_trend, 'payroll': payroll,
        'departments': [{'label': k, 'count': v} for k, v in dept.most_common()],
        'gender': [{'label': k, 'count': v} for k, v in gender.most_common()],
        'work_mode': [{'label': k, 'count': v} for k, v in mode.most_common()],
        'employment_type': [{'label': k, 'count': v} for k, v in etype.most_common()],
        'age_bands': [{'label': k, 'count': age_bands.get(k, 0)} for k in ('Under 25', '25–34', '35–44', '45–54', '55+')],
        'events': events[:12], 'probation': probation, 'contracts': contracts,
        'documents_expiring': [{'employee': d.employee_id, 'name': d.employee.full_name, 'title': d.title, 'date': str(d.expiry_date)} for d in expiring],
        'goal_health': {k: gh.get(k, 0) for k in ('ON_TRACK', 'AT_RISK', 'OFF_TRACK', 'DONE', 'NOT_STARTED')},
        'cycle': {'id': cycle.id, 'name': cycle.name, 'status': cycle.get_status_display()} if cycle else None,
        'attrition_risk': risk,
        'briefing': brief,
    }


def headcount_report(tenant, ids=None, on=None):
    from .models import Employee
    on = on or today()
    qs = Employee.objects.filter(tenant=tenant).select_related('department', 'designation', 'location', 'grade')
    if ids is not None:
        qs = qs.filter(id__in=ids)
    rows = [e for e in qs if _employed_on(e, on)]
    by = defaultdict(lambda: Counter())
    for e in rows:
        by['Department'][e.department.name if e.department_id else '—'] += 1
        by['Location'][e.location.name if e.location_id else '—'] += 1
        by['Grade'][e.grade.code if e.grade_id else '—'] += 1
        by['Employment type'][e.get_employment_type_display()] += 1
        by['Work mode'][e.get_work_mode_display()] += 1
    return {'as_on': str(on), 'total': len(rows), 'groups': {k: [{'label': a, 'count': b} for a, b in v.most_common()] for k, v in by.items()}}


def attrition_report(tenant, start, end, ids=None):
    from .models import Employee, Separation
    qs = Separation.objects.filter(tenant=tenant, status='COMPLETED', last_working_day__gte=start, last_working_day__lte=end).select_related('employee', 'employee__department')
    if ids is not None:
        qs = qs.filter(employee_id__in=ids)
    seps = list(qs)
    emps = Employee.objects.filter(tenant=tenant)
    if ids is not None:
        emps = emps.filter(id__in=ids)
    emps = list(emps)
    hc_start = sum(1 for e in emps if _employed_on(e, start))
    hc_end = sum(1 for e in emps if _employed_on(e, end))
    avg = (hc_start + hc_end) / 2 or 1
    months = max(1, (end.year - start.year) * 12 + end.month - start.month + 1)
    rate = len(seps) / avg * 100
    return {
        'exits': len(seps), 'headcount_start': hc_start, 'headcount_end': hc_end,
        'attrition_pct': round(rate, 1), 'annualised_pct': round(rate * 12 / months, 1),
        'voluntary': sum(1 for s in seps if s.kind == 'RESIGNATION'),
        'reasons': [{'label': k, 'count': v} for k, v in Counter(s.get_reason_category_display() for s in seps).most_common()],
        'by_department': [{'label': k, 'count': v} for k, v in Counter((s.employee.department.name if s.employee.department_id else '—') for s in seps).most_common()],
        'tenure_at_exit': [{'label': k, 'count': v} for k, v in Counter(
            ('< 1 year' if t < 1 else '1–2 years' if t < 2 else '2–5 years' if t < 5 else '5+ years')
            for t in (years_between(s.employee.date_of_joining, s.last_working_day) for s in seps)).most_common()],
        'rows': [{'employee': s.employee_id, 'name': s.employee.full_name, 'lwd': str(s.last_working_day), 'kind': s.get_kind_display(),
                  'reason': s.get_reason_category_display(), 'rehire': s.rehire_eligible} for s in seps],
    }
