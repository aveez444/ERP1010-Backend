"""Work calendar: week offs (incl. 2nd/4th Saturday rules), holidays per location, working days."""
from .common import daterange


def week_off_days(settings, shift=None):
    if shift is not None and shift.week_off_days:
        return set(int(x) for x in shift.week_off_days)
    return set(int(x) for x in (settings.week_off_days or [6]))


def is_week_off(d, settings, shift=None):
    days = week_off_days(settings, shift)
    if d.weekday() in days:
        return True
    if d.weekday() == 5 and not (shift is not None and shift.week_off_days):
        n = (d.day - 1) // 7 + 1
        rule = settings.saturday_rule
        return (rule == 'ALL' or (rule == '2ND_4TH' and n in (2, 4)) or (rule == '1ST_3RD' and n in (1, 3))
                or (rule == 'ALTERNATE' and n in (2, 4, 5)))
    return False


def holidays_between(tenant, start, end):
    """{location_id or None: {date: name}} — only compulsory holidays."""
    from .models import Holiday
    out = {}
    for h in Holiday.objects.filter(tenant=tenant, date__gte=start, date__lte=end, is_optional=False):
        out.setdefault(h.location_id, {})[h.date] = h.name
    return out


def holiday_name(holidays, d, location_id):
    return (holidays.get(None, {}).get(d)) or (holidays.get(location_id, {}).get(d) if location_id else None)


def working_days(tenant, settings, start, end, employee=None, holidays=None):
    holidays = holidays if holidays is not None else holidays_between(tenant, start, end)
    shift = getattr(employee, 'shift', None) if employee else None
    loc = employee.location_id if employee else None
    return [d for d in daterange(start, end) if not is_week_off(d, settings, shift) and not holiday_name(holidays, d, loc)]
