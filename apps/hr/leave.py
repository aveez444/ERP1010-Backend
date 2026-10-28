"""
Leave engine — balances live in LeaveLedger (credits +, debits −), so every number can be traced.

  ensure_credits()   credits the year's quota (upfront or month by month), carries forward last year's balance
  balances()         balance / taken / pending / available for every leave type
  count_days()       working days in a request (week offs & holidays skipped unless the type uses the sandwich rule)
  apply() / decide() / cancel()
"""
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from . import attendance
from .access import approver_users
from .common import D, D0, add_months, daterange, notify, settings_for, today
from .workcal import holiday_name, holidays_between, is_week_off


class LeaveError(Exception):
    pass


def leave_year(d, s):
    return d.year if d.month >= s.leave_year_start_month else d.year - 1


def year_bounds(year, s):
    start = date(year, s.leave_year_start_month, 1)
    end = add_months(start, 12)
    return start, date.fromordinal(end.toordinal() - 1)


def applicable(lt, emp, on=None):
    on = on or today()
    if lt.applicable_gender != 'ALL' and emp.gender != lt.applicable_gender:
        return False
    if lt.applicable_after_days and (on - emp.date_of_joining).days < lt.applicable_after_days:
        return False
    return True


def _half(x):
    """Round to the nearest half day."""
    return (D(x) * 2).quantize(Decimal('1'), rounding=ROUND_HALF_UP) / 2


@transaction.atomic
def ensure_credits(emp, year=None, _depth=0):
    """Idempotent: adds any missing credits up to today (or the whole year for past years)."""
    from .models import LeaveLedger, LeaveType
    s = settings_for(emp.tenant)
    now_date = today()
    year = year if year is not None else leave_year(now_date, s)
    ystart, yend = year_bounds(year, s)
    if emp.date_of_joining > yend or (emp.date_of_exit and emp.date_of_exit < ystart) or ystart > now_date:
        return
    # Finish last year's credits first (if HR was already in use then), so the carry-forward is right.
    if _depth == 0 and emp.date_of_joining < ystart and LeaveLedger.objects.filter(employee=emp, year=year - 1).exists():
        ensure_credits(emp, year - 1, _depth=1)
    have = set(LeaveLedger.objects.filter(employee=emp, year=year, kind__in=('ACCRUAL', 'CARRY'))
               .values_list('leave_type_id', 'kind', 'reference'))
    rows = []
    for lt in LeaveType.objects.filter(tenant=emp.tenant, is_active=True, unlimited=False):
        if lt.applicable_gender != 'ALL' and emp.gender != lt.applicable_gender:
            continue
        if lt.accrual == 'UPFRONT' and lt.annual_quota > 0:
            ref = f'{year}-Y'
            if (lt.id, 'ACCRUAL', ref) not in have:
                start = max(ystart, emp.date_of_joining)
                months_left = 12 - ((start.year - ystart.year) * 12 + start.month - ystart.month)
                days = _half(lt.annual_quota * months_left / 12)
                if days > 0:
                    rows.append(LeaveLedger(tenant=emp.tenant, employee=emp, leave_type=lt, year=year, date=start,
                                            days=days, kind='ACCRUAL', reference=ref,
                                            note='Yearly credit' + ('' if months_left == 12 else f' ({months_left} months)')))
        elif lt.accrual == 'MONTHLY' and lt.annual_quota > 0:
            per_month = (lt.annual_quota / 12).quantize(Decimal('0.01'))
            m = ystart
            while m <= min(yend, now_date):
                ref = f'{m.year}-{m.month:02d}'
                joined_late = emp.date_of_joining > date(m.year, m.month, 15) and emp.date_of_joining.replace(day=1) == m
                if (emp.date_of_joining <= m or emp.date_of_joining.replace(day=1) == m) and not joined_late \
                        and (lt.id, 'ACCRUAL', ref) not in have:
                    rows.append(LeaveLedger(tenant=emp.tenant, employee=emp, leave_type=lt, year=year, date=m,
                                            days=per_month, kind='ACCRUAL', reference=ref, note=f'Monthly credit {m:%b %Y}'))
                m = add_months(m, 1)
        # Carry forward from last year
        if lt.carry_forward_max > 0 and emp.date_of_joining < ystart and (lt.id, 'CARRY', f'{year}') not in have:
            prev = LeaveLedger.objects.filter(employee=emp, leave_type=lt, year=year - 1).aggregate(t=Sum('days'))['t'] or D0
            if prev > 0:
                carry = min(prev, lt.carry_forward_max)
                rows.append(LeaveLedger(tenant=emp.tenant, employee=emp, leave_type=lt, year=year, date=ystart, days=carry,
                                        kind='CARRY', reference=f'{year}', note=f'Carried forward from {year - 1}'))
                if prev > carry:
                    rows.append(LeaveLedger(tenant=emp.tenant, employee=emp, leave_type=lt, year=year - 1, date=year_bounds(year - 1, s)[1],
                                            days=-(prev - carry), kind='LAPSE', reference=f'{year}', note='Above the carry-forward limit'))
            elif (lt.id, 'CARRY', f'{year}') not in have:
                rows.append(LeaveLedger(tenant=emp.tenant, employee=emp, leave_type=lt, year=year, date=ystart, days=D0,
                                        kind='CARRY', reference=f'{year}', note='Nothing to carry forward'))
    if rows:
        LeaveLedger.objects.bulk_create(rows)


def balances(emp, year=None):
    from .models import LeaveLedger, LeaveRequest, LeaveType
    s = settings_for(emp.tenant)
    year = year if year is not None else leave_year(today(), s)
    ensure_credits(emp, year)
    ystart, yend = year_bounds(year, s)
    sums = defaultdict(lambda: defaultdict(lambda: D0))
    for lt_id, kind, days in LeaveLedger.objects.filter(employee=emp, year=year).values_list('leave_type_id', 'kind', 'days'):
        sums[lt_id][kind] += days
    pending = defaultdict(lambda: D0)
    for lt_id, days in LeaveRequest.objects.filter(employee=emp, status='PENDING', start_date__gte=ystart,
                                                   start_date__lte=yend).values_list('leave_type_id', 'days'):
        pending[lt_id] += days
    types = _balance_rows(LeaveType.objects.filter(tenant=emp.tenant, is_active=True), emp, sums, pending)
    return {'year': year, 'year_start': ystart, 'year_end': yend, 'types': types}


def _balance_rows(leave_types, emp, sums, pending):
    out = []
    for lt in leave_types:
        if lt.applicable_gender != 'ALL' and emp.gender != lt.applicable_gender:
            continue
        k = sums[lt.id]
        balance = sum(k.values(), D0)
        taken = -(k['AVAILED'] + k['CANCEL'])
        credited = k['ACCRUAL'] + k['OPENING'] + k['CARRY'] + k['COMP_OFF'] + max(k['ADJUST'], D0)
        out.append({
            'leave_type': lt.id, 'code': lt.code, 'name': lt.name, 'color': lt.color, 'is_paid': lt.is_paid,
            'unlimited': lt.unlimited, 'allow_half_day': lt.allow_half_day, 'annual_quota': lt.annual_quota,
            'credited': credited, 'taken': taken, 'pending': pending[lt.id], 'balance': balance,
            'available': None if lt.unlimited else balance - pending[lt.id],
            'carried': k['CARRY'], 'encashable': lt.encashable, 'applicable': applicable(lt, emp),
        })
    return out


def balances_many(emps, tenant, year=None):
    """
    balances()['types'] for many employees at once -> {employee_id: [rows]} in a handful of queries
    (the team balances page did ~11 queries per person). Credits are still brought up to date, but only for
    people missing this period's credit.
    """
    from .models import LeaveLedger, LeaveRequest, LeaveType
    emps = list(emps)
    if not emps:
        return {}
    s = settings_for(tenant)
    now_date = today()
    year = year if year is not None else leave_year(now_date, s)
    ystart, yend = year_bounds(year, s)
    current_refs = (f'{now_date.year}-{now_date.month:02d}', f'{year}-Y')
    up_to_date = set(LeaveLedger.objects.filter(tenant=tenant, year=year, kind='ACCRUAL', reference__in=current_refs,
                                                employee__in=emps).values_list('employee_id', flat=True))
    for e in emps:
        if e.id not in up_to_date:
            ensure_credits(e, year)
    sums = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: D0)))
    for emp_id, lt_id, kind, days in LeaveLedger.objects.filter(employee__in=emps, year=year).values_list(
            'employee_id', 'leave_type_id', 'kind', 'days'):
        sums[emp_id][lt_id][kind] += days
    pending = defaultdict(lambda: defaultdict(lambda: D0))
    for emp_id, lt_id, days in LeaveRequest.objects.filter(employee__in=emps, status='PENDING', start_date__gte=ystart,
                                                           start_date__lte=yend).values_list('employee_id', 'leave_type_id', 'days'):
        pending[emp_id][lt_id] += days
    leave_types = list(LeaveType.objects.filter(tenant=tenant, is_active=True))
    return {e.id: _balance_rows(leave_types, e, sums[e.id], pending[e.id]) for e in emps}


def count_days(emp, lt, start, end, half=''):
    s = settings_for(emp.tenant)
    hols = holidays_between(emp.tenant, start, end)
    if half:
        if start != end:
            raise LeaveError('A half day can only be taken on a single date.')
        if is_week_off(start, s, emp.shift) or holiday_name(hols, start, emp.location_id):
            return D0
        return Decimal('0.5')
    if lt.sandwich:
        return Decimal((end - start).days + 1)
    return Decimal(sum(1 for d in daterange(start, end)
                       if not is_week_off(d, s, emp.shift) and not holiday_name(hols, d, emp.location_id)))


@transaction.atomic
def apply(emp, *, leave_type, start, end, half='', reason='', attachment=None, handover_to=None, contact='', by_user=None,
          by_hr=False, auto_approve=False):
    from .models import LeaveRequest
    if end < start:
        raise LeaveError('The end date is before the start date.')
    if (end - start).days > 366:
        raise LeaveError('A leave request cannot be longer than a year.')
    lt = leave_type
    if not lt.is_active:
        raise LeaveError(f'{lt.name} is switched off.')
    if not applicable(lt, emp, start):
        raise LeaveError(f'{lt.name} is not available to you yet.' if lt.applicable_after_days else f'{lt.name} does not apply to you.')
    if half and not lt.allow_half_day:
        raise LeaveError(f'{lt.name} cannot be taken for half a day.')
    if emp.date_of_exit and end > emp.date_of_exit:
        raise LeaveError('These dates are after your last working day.')
    days = count_days(emp, lt, start, end, half)
    if days <= 0:
        raise LeaveError('Those dates are all week offs or holidays — no leave needed.')
    if not by_hr and lt.min_notice_days and (start - today()).days < lt.min_notice_days:
        raise LeaveError(f'{lt.name} needs {lt.min_notice_days} day(s) notice.')
    if lt.max_consecutive_days and days > lt.max_consecutive_days:
        raise LeaveError(f'{lt.name} can be taken for at most {lt.max_consecutive_days} days at a time.')
    if lt.document_after_days and days > lt.document_after_days and not attachment:
        raise LeaveError(f'Attach a supporting document (needed for {lt.name} longer than {lt.document_after_days} days).')
    overlap = LeaveRequest.objects.filter(employee=emp, status__in=('PENDING', 'APPROVED'), start_date__lte=end, end_date__gte=start)
    for o in overlap:
        if half and o.half and o.start_date == o.end_date == start and o.half != half:
            continue
        raise LeaveError(f'You already have {o.leave_type.name} from {o.start_date:%d %b} to {o.end_date:%d %b} ({o.get_status_display().lower()}).')
    if not lt.unlimited and not lt.allow_negative:
        s = settings_for(emp.tenant)
        bal = next((b for b in balances(emp, leave_year(start, s))['types'] if b['leave_type'] == lt.id), None)
        available = bal['available'] if bal else D0
        if days > available:
            raise LeaveError(f'Not enough {lt.name}: you have {available.normalize():f} day(s) available and asked for {days.normalize():f}.')
    req = LeaveRequest.objects.create(
        tenant=emp.tenant, employee=emp, leave_type=lt, start_date=start, end_date=end, half=half or '', days=days,
        reason=reason, attachment=attachment, handover_to=handover_to, contact_during_leave=contact, applied_by=by_user)
    if auto_approve and by_user is not None:
        decide(req, True, by_user, 'Entered and approved by HR')
    else:
        notify(emp.tenant, approver_users(emp, 'leave.approve_all'), f'Leave request from {emp.full_name}',
               f'{lt.name}: {start:%d %b}' + ('' if start == end else f' – {end:%d %b}') + f' ({days.normalize():f} day(s)). {reason[:120]}',
               'leave/approvals', 'leave')
    return req


@transaction.atomic
def decide(req, approve, by_user, note=''):
    from .models import LeaveLedger
    if req.status != 'PENDING':
        raise LeaveError(f'This request is already {req.get_status_display().lower()}.')
    s = settings_for(req.tenant)
    req.status = 'APPROVED' if approve else 'REJECTED'
    req.approver, req.decided_at, req.decision_note = by_user, timezone.now(), note[:300]
    req.save()
    if approve:
        LeaveLedger.objects.create(tenant=req.tenant, employee=req.employee, leave_type=req.leave_type,
                                   year=leave_year(req.start_date, s), date=req.start_date, days=-req.days, kind='AVAILED',
                                   reference=f'LR{req.id}', note=f'{req.start_date:%d %b} – {req.end_date:%d %b}', created_by=by_user)
        attendance.rebuild(req.tenant, [req.employee], req.start_date, req.end_date)
    who = by_user.get_full_name() or by_user.username
    notify(req.tenant, req.employee.user, f'Leave {"approved" if approve else "not approved"}',
           f'{req.leave_type.name} {req.start_date:%d %b}' + ('' if req.start_date == req.end_date else f' – {req.end_date:%d %b}')
           + f' — {who}' + (f': {note}' if note else ''), 'leave', 'leave')
    return req


@transaction.atomic
def cancel(req, by_user, note=''):
    from .models import LeaveLedger
    if req.status not in ('PENDING', 'APPROVED'):
        raise LeaveError('Only waiting or approved requests can be cancelled.')
    was_approved = req.status == 'APPROVED'
    if was_approved and req.start_date <= today():
        from .models import Attendance
        if Attendance.objects.filter(employee=req.employee, date__gte=req.start_date, date__lte=req.end_date, is_locked=True).exists():
            raise LeaveError('Some of these days are already in an approved payroll and cannot be changed.')
    req.status = 'CANCELLED'
    req.decision_note = (note or 'Cancelled')[:300]
    req.decided_at = timezone.now()
    req.save()
    if was_approved:
        s = settings_for(req.tenant)
        LeaveLedger.objects.create(tenant=req.tenant, employee=req.employee, leave_type=req.leave_type,
                                   year=leave_year(req.start_date, s), date=today(), days=req.days, kind='CANCEL',
                                   reference=f'LR{req.id}', note='Leave cancelled — days returned', created_by=by_user)
        attendance.rebuild(req.tenant, [req.employee], req.start_date, req.end_date)
    return req


def adjust(emp, lt, days, note, by_user, kind='ADJUST', d=None):
    from .models import LeaveLedger
    s = settings_for(emp.tenant)
    d = d or today()
    return LeaveLedger.objects.create(tenant=emp.tenant, employee=emp, leave_type=lt, year=leave_year(d, s), date=d,
                                      days=D(days), kind=kind, note=note[:200], created_by=by_user)


def on_leave_today(tenant, d=None):
    from .models import LeaveRequest
    d = d or today()
    return LeaveRequest.objects.filter(tenant=tenant, status='APPROVED', start_date__lte=d, end_date__gte=d).select_related('employee', 'leave_type')
