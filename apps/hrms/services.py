"""HR business rules: day status, leave balances, checklists, audit. No background work."""
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Sum

from .access import IST, today
from .models import (
    AttendanceRecord, ChecklistItem, Employee, HRAuditLog, HRSettings, Holiday, LeaveAdjustment,
    LeaveRequest, LeaveType,
)

ONBOARDING_STEPS = [
    'Offer letter signed', 'ID and address proof collected', 'PAN and bank details collected',
    'ERP login created', 'Laptop / assets handed over', 'Introduced to the team',
]
EXIT_STEPS = [
    'Resignation accepted', 'Handover completed', 'Company assets returned',
    'ERP login disabled', 'Full & final settled', 'Relieving letter issued',
]
DEFAULT_LEAVE_TYPES = [
    ('Casual Leave', 'CL', 8, 0), ('Sick Leave', 'SL', 8, 0), ('Earned Leave', 'EL', 12, 30),
]


# ── settings & audit ────────────────────────────────────────────────────────

def hr_settings(tenant):
    obj, created = HRSettings.objects.get_or_create(tenant=tenant)
    if created and not LeaveType.objects.filter(tenant=tenant).exists():
        LeaveType.objects.bulk_create([
            LeaveType(tenant=tenant, name=n, code=c, annual_quota=q, carry_forward_max=cf)
            for n, c, q, cf in DEFAULT_LEAVE_TYPES
        ])
    return obj


def audit(request, action, target='', detail=''):
    HRAuditLog.objects.create(tenant=request.tenant, actor=request.user, action=action,
                              target=str(target)[:150], detail=detail)


# ── people ──────────────────────────────────────────────────────────────────

def next_employee_code(tenant):
    n = Employee.objects.filter(tenant=tenant).count() + 1
    taken = set(Employee.objects.filter(tenant=tenant).values_list('employee_code', flat=True))
    while f"EMP-{n:04d}" in taken:
        n += 1
    return f"EMP-{n:04d}"


def add_checklist(employee, kind):
    if employee.checklist.filter(kind=kind).exists():
        return
    steps = ONBOARDING_STEPS if kind == 'ONBOARDING' else EXIT_STEPS
    ChecklistItem.objects.bulk_create([
        ChecklistItem(tenant=employee.tenant, employee=employee, kind=kind, title=t, sort_order=i)
        for i, t in enumerate(steps)
    ])


def distance_m(lat1, lng1, lat2, lng2):
    lat1, lng1, lat2, lng2 = map(lambda v: math.radians(float(v)), (lat1, lng1, lat2, lng2))
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return int(6371000 * 2 * math.asin(math.sqrt(a)))


# ── calendar ────────────────────────────────────────────────────────────────

def daterange(start, end):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def month_bounds(value=None):
    """'2026-10' -> (2026-10-01, 2026-10-31). Defaults to the current month."""
    if value:
        y, m = (int(x) for x in str(value).split('-')[:2])
    else:
        t = today()
        y, m = t.year, t.month
    first = date(y, m, 1)
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    return first, last


def working_days(tenant, start, end, settings=None):
    settings = settings or hr_settings(tenant)
    holidays = set(Holiday.objects.filter(tenant=tenant, date__range=(start, end), is_optional=False)
                   .values_list('date', flat=True))
    return [d for d in daterange(start, end) if d.weekday() in settings.work_days and d not in holidays]


def combine_ist(d, t):
    return datetime.combine(d, t).replace(tzinfo=IST)


# ── day status ──────────────────────────────────────────────────────────────

STATUS_CODES = {
    'PRESENT': 'P', 'HALF_DAY': 'HD', 'ABSENT': 'A', 'LEAVE': 'L', 'HALF_LEAVE': 'HL', 'HOLIDAY': 'H',
    'WEEKLY_OFF': 'WO', 'MISSED_PUNCH': 'MP', 'NOT_IN': '-', 'WORKING': 'W',
}


class DayBook:
    """
    Loads everything needed to tell each employee's status for each day in a date range, in 3 queries.
    Use one DayBook per page/report instead of querying per employee per day.
    """

    def __init__(self, tenant, employees, start, end):
        self.settings = hr_settings(tenant)
        self.start, self.end, self.today = start, end, today()
        ids = [e.pk for e in employees]
        self.records = {(r.employee_id, r.date): r for r in
                        AttendanceRecord.objects.filter(employee_id__in=ids, date__range=(start, end))}
        self.holidays = {h.date: h.name for h in
                         Holiday.objects.filter(tenant=tenant, date__range=(start, end), is_optional=False)}
        self.leaves = {}
        for lr in (LeaveRequest.objects.filter(employee_id__in=ids, status='APPROVED',
                                               start_date__lte=end, end_date__gte=start)
                   .select_related('leave_type')):
            for d in daterange(max(lr.start_date, start), min(lr.end_date, end)):
                self.leaves[(lr.employee_id, d)] = lr

    def minutes(self, rec):
        if rec and rec.punch_in and rec.punch_out:
            return max(0, int((rec.punch_out - rec.punch_in).total_seconds() // 60))
        return 0

    def is_late(self, rec):
        if not rec or not rec.punch_in:
            return False
        s = self.settings
        limit = combine_ist(rec.date, s.shift_start) + timedelta(minutes=s.grace_minutes)
        return rec.punch_in > limit

    def status(self, emp, d):
        """Returns a STATUS_CODES key, or None when the day is outside the employee's service / in the future."""
        if d < emp.date_of_joining or (emp.date_of_exit and d > emp.date_of_exit) or d > self.today:
            return None
        lr = self.leaves.get((emp.pk, d))
        if lr:
            return 'HALF_LEAVE' if lr.half_day else 'LEAVE'
        if d in self.holidays:
            return 'HOLIDAY'
        if d.weekday() not in self.settings.work_days:
            return 'WEEKLY_OFF'
        rec = self.records.get((emp.pk, d))
        if rec and rec.punch_in:
            if not rec.punch_out:
                return 'WORKING' if d == self.today else 'MISSED_PUNCH'
            mins = self.minutes(rec)
            if mins >= self.settings.full_day_minutes:
                return 'PRESENT'
            return 'HALF_DAY' if mins >= self.settings.half_day_minutes else 'ABSENT'
        if emp.punch_rule == 'NONE':
            return 'PRESENT'
        return 'NOT_IN' if d == self.today else 'ABSENT'

    def summary(self, emp):
        counts = defaultdict(int)
        late = 0
        for d in daterange(self.start, min(self.end, self.today)):
            st = self.status(emp, d)
            if st:
                counts[st] += 1
            if self.is_late(self.records.get((emp.pk, d))):
                late += 1
        counts['LATE'] = late
        return dict(counts)


# ── leave ───────────────────────────────────────────────────────────────────

def _half(v):
    return (Decimal(v) * 2).quantize(Decimal('1'), rounding=ROUND_HALF_UP) / 2


def leave_days(employee, start, end, half_day=False):
    if half_day:
        return Decimal('0.5')
    return Decimal(len(working_days(employee.tenant, start, end)))


def entitlement(employee, leave_type, year):
    """Yearly quota, pro-rated by the month of joining in the joining year."""
    joined = employee.date_of_joining
    if joined.year > year:
        return Decimal('0')
    if joined.year < year:
        return leave_type.annual_quota
    return _half(leave_type.annual_quota * Decimal(12 - joined.month + 1) / Decimal(12))


def balances(employee, year=None, leave_types=None):
    year = year or today().year
    leave_types = leave_types if leave_types is not None else list(
        LeaveType.objects.filter(tenant=employee.tenant, is_active=True))
    used = defaultdict(Decimal)
    pending = defaultdict(Decimal)
    for lt_id, st, days in (LeaveRequest.objects
                            .filter(employee=employee, start_date__year=year, status__in=('APPROVED', 'PENDING'))
                            .values_list('leave_type_id', 'status', 'days')):
        (used if st == 'APPROVED' else pending)[lt_id] += days
    adj = dict(LeaveAdjustment.objects.filter(employee=employee, year=year)
               .values('leave_type_id').annotate(t=Sum('days')).values_list('leave_type_id', 't'))
    out = []
    for lt in leave_types:
        quota = entitlement(employee, lt, year) + (adj.get(lt.pk) or 0)
        out.append({
            'leave_type': lt.pk, 'name': lt.name, 'code': lt.code, 'is_paid': lt.is_paid,
            'entitled': float(quota), 'used': float(used[lt.pk]), 'pending': float(pending[lt.pk]),
            'available': float(quota - used[lt.pk] - pending[lt.pk]),
        })
    return out


def carry_forward(tenant, to_year, user):
    """Moves unused leave (up to each type's carry_forward_max) from last year. Safe to run twice."""
    note = f"Carry forward from {to_year - 1}"
    types = [lt for lt in LeaveType.objects.filter(tenant=tenant, is_active=True) if lt.carry_forward_max > 0]
    created = 0
    for emp in Employee.objects.filter(tenant=tenant).exclude(status='EXITED'):
        for b in balances(emp, to_year - 1, types):
            lt = next(t for t in types if t.pk == b['leave_type'])
            days = _half(min(Decimal(str(max(b['available'], 0))), lt.carry_forward_max))
            if days <= 0:
                continue
            _, made = LeaveAdjustment.objects.get_or_create(
                tenant=tenant, employee=emp, leave_type=lt, year=to_year, note=note,
                defaults={'days': days, 'created_by': user})
            created += made
    return created
