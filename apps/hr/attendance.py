"""
Attendance engine.

  punch()            phone / web punch with GPS: finds the nearest office, checks its geofence
  rebuild()          works out the daily Attendance rows from punches, leave, holidays, week offs and field days
  month_summary()    paid days / loss-of-pay days per employee for payroll

Day rules (in this order):
  not employed yet / already left → NJ (not paid)
  approved full-day leave        → L (paid if the leave type is paid)
  holiday / week off             → H / WO (paid; working on it is noted for comp-off)
  punches                        → P (or OD for field staff outside the office, WFH for hybrid/remote),
                                    HD when fewer hours than a full day or the out-punch is missing
  field duty day without punches → OD
  nothing on a past working day  → A (loss of pay)
"""
import math
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .common import D, daterange, local, settings_for, today
from .workcal import holiday_name, holidays_between, is_week_off

FULL, HALF, NONE = Decimal('1'), Decimal('0.5'), Decimal('0')


def haversine_m(lat1, lng1, lat2, lng2):
    lat1, lng1, lat2, lng2 = (float(x) for x in (lat1, lng1, lat2, lng2))
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


class PunchError(Exception):
    pass


def nearest_location(employee, lat, lng):
    """(location, distance_m) — the employee's own office first, else the nearest office with a position."""
    from .models import WorkLocation
    if lat is None or lng is None:
        return employee.location, None
    best = None
    for loc in WorkLocation.objects.filter(tenant=employee.tenant, is_active=True, latitude__isnull=False, longitude__isnull=False):
        dist = haversine_m(lat, lng, loc.latitude, loc.longitude)
        if loc.id == employee.location_id and dist <= loc.radius_m + 100:
            return loc, dist
        if best is None or dist < best[1]:
            best = (loc, dist)
    return best if best else (employee.location, None)


@transaction.atomic
def punch_policy(employee, s=None):
    """Effective punch rule: 'OFFICE' (inside the office geofence), 'ANYWHERE' (location recorded) or 'DISABLED'.
    'Follow work mode' = office staff inside the office when the company geofence is on; field / hybrid / remote anywhere."""
    rule = getattr(employee, 'punch_rule', 'AUTO') or 'AUTO'
    if rule != 'AUTO':
        return rule
    s = s or settings_for(employee.tenant)
    return 'OFFICE' if (s.attendance_geofence and employee.work_mode == 'OFFICE') else 'ANYWHERE'


POLICY_TEXT = {'OFFICE': 'Punch from inside the office', 'ANYWHERE': 'You can punch from anywhere — your location is recorded',
               'DISABLED': 'Your attendance is recorded by HR / the biometric machine'}


def punch(employee, *, kind=None, lat=None, lng=None, accuracy=None, source='WEB', device='', selfie=None, note='', at=None):
    from .models import AttendancePunch
    s = settings_for(employee.tenant)
    at = at or timezone.now()
    day = local(at).date()
    todays = list(AttendancePunch.objects.filter(employee=employee, at__date=day).order_by('at'))
    if kind not in ('IN', 'OUT'):
        kind = 'OUT' if todays and todays[-1].kind == 'IN' else 'IN'
    if kind == 'OUT' and not any(p.kind == 'IN' for p in todays):
        raise PunchError('You have not punched in today.')
    if todays and (at - todays[-1].at).total_seconds() < 60:
        raise PunchError('You punched less than a minute ago.')

    lat = D(lat) if lat not in (None, '') else None
    lng = D(lng) if lng not in (None, '') else None
    acc = int(float(accuracy)) if accuracy not in (None, '') else None
    loc, dist = nearest_location(employee, lat, lng)
    ok = None
    if dist is not None and loc is not None:
        ok = dist <= loc.radius_m + min(acc or 0, 100)

    policy = punch_policy(employee, s)
    if policy == 'DISABLED' and source != 'MANUAL':
        raise PunchError('Punching in the app is switched off for you — HR or the biometric machine records your attendance. '
                         'Ask HR if this is not right.')
    must_be_inside = policy == 'OFFICE'
    if must_be_inside and source != 'MANUAL':
        if lat is None:
            raise PunchError('Turn on location (GPS) on this device so we can confirm you are at the office.')
        if loc is not None and loc.latitude is not None and ok is False:
            raise PunchError(f'You are {fmt_distance(dist)} away from {loc.name}. Punch from inside the office, '
                             f'or ask for a regularisation if you were working elsewhere.')
    p = AttendancePunch.objects.create(
        tenant=employee.tenant, employee=employee, at=at, kind=kind, latitude=lat, longitude=lng, accuracy_m=acc,
        distance_m=int(dist) if dist is not None else None, location=loc, geofence_ok=ok, source=source,
        device=(device or '')[:200], selfie=selfie, note=note[:200])
    rebuild(employee.tenant, [employee], day, day)
    return p


def fmt_distance(m):
    if m is None:
        return '?'
    return f'{m / 1000:.1f} km' if m >= 1000 else f'{int(m)} m'


def _day_status(emp, d, s, holidays, leaves, punches, field_day, now_date):
    """Returns the Attendance fields for one day (None = leave the day without a row, e.g. future days)."""
    out = {'first_in': None, 'last_out': None, 'worked_minutes': 0, 'late_minutes': 0, 'early_out_minutes': 0,
           'overtime_minutes': 0, 'in_geofence_ok': None, 'leave_type': None, 'remarks': '', 'source': 'SYSTEM'}
    if d < emp.date_of_joining or (emp.date_of_exit and d > emp.date_of_exit):
        return {**out, 'status': 'NJ', 'paid_fraction': NONE}

    leave = leaves.get(d)        # (LeaveRequest, 'FULL' | 'FIRST' | 'SECOND')
    hol = holiday_name(holidays, d, emp.location_id)
    off = is_week_off(d, s, emp.shift)

    if punches:
        ins = [p for p in punches if p.kind == 'IN']
        outs = [p for p in punches if p.kind == 'OUT']
        first_in = min(p.at for p in ins) if ins else min(p.at for p in punches)
        last_punch = punches[-1]
        is_currently_in = (last_punch.kind == 'IN')
        now_dt = local(timezone.now())
        is_past_cutoff = (d < now_date) or (d == now_date and (now_dt.hour == 23 and now_dt.minute >= 59))
        if is_currently_in and not is_past_cutoff:
            last_out = None
        else:
            last_out = max(p.at for p in outs) if outs else None
        out['first_in'], out['last_out'] = first_in, last_out
        out['source'] = punches[0].source if punches[0].source in ('WEB', 'MOBILE', 'BIOMETRIC', 'MANUAL', 'FIELD') else 'WEB'
        geo = [p.geofence_ok for p in ins if p.geofence_ok is not None]
        out['in_geofence_ok'] = any(geo) if geo else None
        worked = int((last_out - first_in).total_seconds() // 60) if last_out and last_out > first_in else 0
        out['worked_minutes'] = worked
        shift = emp.shift
        if shift and emp.work_mode != 'FIELD':      # field staff start at their first client — no late marks
            fi = local(first_in)
            start = timezone.make_aware(datetime.combine(d, shift.start_time), fi.tzinfo)
            late = int((fi - start).total_seconds() // 60)
            out['late_minutes'] = late if late > shift.grace_minutes else 0
            if last_out:
                end_dt = datetime.combine(d + timedelta(days=1 if shift.is_night else 0), shift.end_time)
                end = timezone.make_aware(end_dt, fi.tzinfo)
                early = int((end - local(last_out)).total_seconds() // 60)
                out['early_out_minutes'] = early if early > 15 else 0
                span = int((end - start).total_seconds() // 60)
                ot = worked - span
                out['overtime_minutes'] = ot if ot >= 30 else 0

        if hol or off:
            label = 'Holiday' if hol else 'Week off'
            return {**out, 'status': 'H' if hol else 'WO', 'paid_fraction': FULL,
                    'remarks': f'Worked on {label.lower()} ({worked // 60}h {worked % 60}m) — eligible for comp-off'}

        present = 'P'
        if out['in_geofence_ok'] is False or (out['in_geofence_ok'] is None and emp.work_mode in ('FIELD', 'REMOTE')):
            present = {'FIELD': 'OD', 'HYBRID': 'WFH', 'REMOTE': 'WFH'}.get(emp.work_mode, 'P')
        full_min = float(s.full_day_hours) * 60 - 30
        half_min = float(s.half_day_hours) * 60
        if last_out is None:
            if not is_past_cutoff:
                status, paid, remark = present, FULL, 'Still at work'
            else:
                last_out = first_in
                out['last_out'] = first_in
                worked = 0
                out['worked_minutes'] = 0
                out['early_out_minutes'] = 0
                out['overtime_minutes'] = 0
                status, paid, remark = 'A', NONE, 'Out-punch missing (punched out at in-time) — regularise with manager'
        elif worked >= full_min:
            status, paid, remark = present, FULL, ''
        elif worked >= half_min:
            status, paid, remark = 'HD', HALF, f'Worked {worked // 60}h {worked % 60}m (less than a full day)'
        else:
            status, paid, remark = 'A', NONE, f'Worked only {worked // 60}h {worked % 60}m'
        if leave and leave[1] in ('FIRST', 'SECOND'):
            lt = leave[0].leave_type
            out['leave_type'] = lt
            leave_paid = HALF if lt.is_paid else NONE
            work_paid = HALF if (worked >= half_min or (last_out is None and not is_past_cutoff)) else NONE
            return {**out, 'status': 'HD', 'paid_fraction': leave_paid + work_paid,
                    'remarks': f'Half-day {lt.name}'}
        if leave and leave[1] == 'FULL':
            lt = leave[0].leave_type
            return {**out, 'status': 'L', 'leave_type': lt, 'paid_fraction': FULL if lt.is_paid else NONE,
                    'remarks': f'{lt.name} (also punched)'}
        if out['late_minutes'] and not remark:
            remark = f'Late by {out["late_minutes"]} min'
        return {**out, 'status': status, 'paid_fraction': paid, 'remarks': remark}

    if leave:
        lt = leave[0].leave_type
        if leave[1] == 'FULL':
            return {**out, 'status': 'L', 'leave_type': lt, 'paid_fraction': FULL if lt.is_paid else NONE, 'remarks': lt.name}
        leave_paid = HALF if lt.is_paid else NONE
        if d >= now_date:
            return {**out, 'status': 'HD', 'leave_type': lt, 'paid_fraction': leave_paid + HALF, 'remarks': f'Half-day {lt.name}'}
        return {**out, 'status': 'HD', 'leave_type': lt, 'paid_fraction': leave_paid,
                'remarks': f'Half-day {lt.name}; no punch for the other half'}
    if hol:
        return {**out, 'status': 'H', 'paid_fraction': FULL, 'remarks': hol}
    if off:
        return {**out, 'status': 'WO', 'paid_fraction': FULL}
    if field_day is not None:
        return {**out, 'status': 'OD', 'paid_fraction': FULL, 'source': 'FIELD', 'first_in': field_day.started_at,
                'last_out': field_day.ended_at, 'remarks': 'Field duty'}
    if d >= now_date:
        return None
    return {**out, 'status': 'A', 'paid_fraction': NONE, 'remarks': 'No punch, no leave'}


def rebuild(tenant, employees, start, end):
    """Re-works out Attendance rows for these employees and dates. HR-entered and payroll-locked days stay as they are."""
    from .models import Attendance, AttendancePunch, FieldDay, LeaveRequest
    employees = list(employees)
    if not employees:
        return 0
    ids = [e.id for e in employees]
    s = settings_for(tenant)
    holidays = holidays_between(tenant, start, end)
    now_date = today()

    punches = defaultdict(list)
    for p in AttendancePunch.objects.filter(employee_id__in=ids, at__date__gte=start - timedelta(days=1),
                                            at__date__lte=end + timedelta(days=1)).order_by('at'):
        punches[(p.employee_id, local(p.at).date())].append(p)

    leaves = defaultdict(dict)
    for lr in LeaveRequest.objects.filter(employee_id__in=ids, status='APPROVED', start_date__lte=end,
                                          end_date__gte=start).select_related('leave_type'):
        for d in daterange(max(lr.start_date, start), min(lr.end_date, end)):
            leaves[lr.employee_id][d] = (lr, lr.half if (lr.half and lr.start_date == lr.end_date) else 'FULL')

    field_days = {(f.employee_id, f.date): f for f in FieldDay.objects.filter(employee_id__in=ids, date__gte=start, date__lte=end)}
    existing = {(a.employee_id, a.date): a for a in Attendance.objects.filter(employee_id__in=ids, date__gte=start, date__lte=end)}

    creates, updates, deletes = [], [], []
    fields = ['status', 'paid_fraction', 'first_in', 'last_out', 'worked_minutes', 'late_minutes', 'early_out_minutes',
              'overtime_minutes', 'in_geofence_ok', 'leave_type', 'source', 'remarks']
    for emp in employees:
        emp_leaves = leaves.get(emp.id, {})
        for d in daterange(start, end):
            row = existing.get((emp.id, d))
            if row and (row.is_manual or row.is_locked):
                continue
            vals = _day_status(emp, d, s, holidays, emp_leaves, punches.get((emp.id, d), []), field_days.get((emp.id, d)), now_date)
            if vals is None:
                if row:
                    deletes.append(row.id)
                continue
            if row:
                # Only rows that really changed: re-saving every unchanged day made the monthly register take seconds
                changed = [f for f in fields if getattr(row, 'leave_type_id' if f == 'leave_type' else f) != (
                    getattr(vals[f], 'pk', vals[f]) if f == 'leave_type' else vals[f])]
                if changed:
                    for f in fields:
                        setattr(row, f, vals[f])
                    updates.append(row)
            else:
                creates.append(Attendance(tenant=tenant, employee=emp, date=d, **vals))
    with transaction.atomic():
        if deletes:
            Attendance.objects.filter(id__in=deletes).delete()
        if creates:
            Attendance.objects.bulk_create(creates, batch_size=500)
        if updates:
            Attendance.objects.bulk_update(updates, fields, batch_size=500)
    return len(creates) + len(updates)


def set_manual(employee, d, status, by_user, remarks=''):
    """HR overrides a day (e.g. biometric was down). It stays until HR clears it."""
    from .models import Attendance
    paid = {'P': FULL, 'OD': FULL, 'WFH': FULL, 'H': FULL, 'WO': FULL, 'HD': HALF, 'L': FULL, 'A': NONE, 'NJ': NONE}[status]
    row, _ = Attendance.objects.get_or_create(tenant=employee.tenant, employee=employee, date=d, defaults={'status': status})
    if row.is_locked:
        raise PunchError(f'{d:%d %b %Y} is locked by an approved payroll.')
    row.status, row.paid_fraction, row.is_manual, row.source = status, paid, True, 'MANUAL'
    row.remarks = (remarks or f'Set by {by_user.get_full_name() or by_user.username}')[:200]
    row.save()
    return row


def clear_manual(employee, d):
    from .models import Attendance
    Attendance.objects.filter(employee=employee, date=d, is_locked=False).update(is_manual=False)
    rebuild(employee.tenant, [employee], d, d)


def month_summary(tenant, employees, year, month):
    """{employee_id: {days, paid_days, lop_days, present, absent, half, leave, late, ot_minutes, counts{status: n}}}
    Days still to come in the month count as paid unless unpaid leave is already approved for them."""
    from .models import Attendance, LeaveRequest
    from .common import month_bounds
    start, end = month_bounds(year, month)
    employees = list(employees)
    rebuild(tenant, employees, start, min(end, today()))
    rows = defaultdict(dict)
    for a in Attendance.objects.filter(employee__in=employees, date__gte=start, date__lte=end):
        rows[a.employee_id][a.date] = a
    unpaid_future = defaultdict(set)
    for lr in LeaveRequest.objects.filter(employee__in=employees, status='APPROVED', leave_type__is_paid=False,
                                          start_date__lte=end, end_date__gte=start).select_related('leave_type'):
        for d in daterange(max(lr.start_date, start), min(lr.end_date, end)):
            unpaid_future[lr.employee_id].add(d)
    now_date = today()
    out = {}
    for emp in employees:
        counts = defaultdict(int)
        paid = Decimal('0')
        employed_days = 0
        late = ot = worked = 0
        for d in daterange(start, end):
            if d < emp.date_of_joining or (emp.date_of_exit and d > emp.date_of_exit):
                counts['NJ'] += 1
                continue
            employed_days += 1
            a = rows[emp.id].get(d)
            if a is not None:
                counts[a.status] += 1
                paid += a.paid_fraction
                late += 1 if a.late_minutes else 0
                ot += a.overtime_minutes
                worked += a.worked_minutes
            elif d >= now_date:
                paid += NONE if d in unpaid_future[emp.id] else FULL
                counts['FUTURE'] += 1
            else:
                counts['A'] += 1
        total_days = (end - start).days + 1
        out[emp.id] = {
            'days': total_days, 'employed_days': employed_days, 'paid_days': paid,
            'lop_days': Decimal(employed_days) - paid, 'not_employed_days': counts['NJ'],
            'present': counts['P'] + counts['OD'] + counts['WFH'], 'absent': counts['A'], 'half': counts['HD'],
            'leave': counts['L'], 'late': late, 'ot_minutes': ot, 'worked_minutes': worked,
            'worked_days': sum(1 for a in rows[emp.id].values() if a.worked_minutes), 'counts': dict(counts),
        }
    return out
