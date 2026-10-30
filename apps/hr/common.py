"""Small helpers used everywhere in HR: dates in India time, money rounding, numbering, audit log, notifications."""
import calendar
import zoneinfo
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import wraps

from django.conf import settings
from django.db import transaction
from django.utils import timezone

D0 = Decimal('0')
ONE = Decimal('1')

# HR works in India time (attendance days, leave dates, payroll months); the rest of the ERP stays in UTC.
# HR views switch to it themselves (viewbase.py), so the ERP needs no extra middleware for HR.
HR_TZ = zoneinfo.ZoneInfo(getattr(settings, 'HR_TIME_ZONE', 'Asia/Kolkata'))


def india_time(func):
    """Runs func in HR time — for management commands and jobs (views get it from viewbase.py)."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        with timezone.override(HR_TZ):
            return func(*args, **kwargs)
    return wrapper


def D(v):
    if v is None or v == '':
        return D0
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v))


def r2(v):
    return D(v).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def r0(v):
    return D(v).quantize(ONE, rounding=ROUND_HALF_UP)


def today():
    return timezone.localdate()


def now():
    return timezone.now()


def local(dt):
    return timezone.localtime(dt) if dt else None


def parse_date(v, default=None):
    if not v:
        return default
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return default


def month_bounds(year, month):
    last = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last)


def add_months(d, n):
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def daterange(start, end):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def fy_start_year(d):
    """Indian financial year (April–March): 2026 for any date from 1 Apr 2026 to 31 Mar 2027."""
    return d.year if d.month >= 4 else d.year - 1


def fy_label(start_year):
    return f'{start_year}-{str(start_year + 1)[-2:]}'


def years_between(start, end):
    if not start or not end or end < start:
        return 0.0
    return (end - start).days / 365.25


def settings_for(tenant):
    from .models import HrSettings
    s = HrSettings.objects.filter(tenant=tenant).first()
    if s:
        return s
    s = HrSettings(tenant=tenant, week_off_days=[6], increment_matrix={'5': 15, '4': 10, '3': 6, '2': 2, '1': 0},
                   lwf_months=[6, 12])
    s.save()
    return s


@transaction.atomic
def next_number(tenant, model, field, prefix, width=4):
    """PREFIX/0001, PREFIX/0002 … per company. Counts existing numbers with that prefix (safe under a lock)."""
    qs = model.objects.select_for_update().filter(tenant=tenant, **{f'{field}__startswith': prefix})
    best = 0
    for value in qs.values_list(field, flat=True):
        tail = str(value)[len(prefix):]
        if tail.isdigit():
            best = max(best, int(tail))
    return f'{prefix}{best + 1:0{width}d}'


def audit(ctx_or_user, tenant, action, obj, summary, changes=None):
    from .models import HrAuditLog
    user = getattr(ctx_or_user, 'user', ctx_or_user)
    HrAuditLog.objects.create(
        tenant=tenant, user=user if getattr(user, 'pk', None) else None, action=action,
        model=obj.__class__.__name__ if obj is not None else '', object_id=str(getattr(obj, 'pk', '') or ''),
        summary=str(summary)[:300], changes=changes or {})


def notify(tenant, users, title, body='', link='', kind=''):
    """In-app notification for one user or many (None / users without a login are skipped)."""
    from .models import HrNotification
    if users is None:
        return
    if not isinstance(users, (list, tuple, set)):
        users = [users]
    seen = set()
    rows = []
    for u in users:
        if u is None or not getattr(u, 'pk', None) or u.pk in seen:
            continue
        seen.add(u.pk)
        rows.append(HrNotification(tenant=tenant, user=u, title=title[:200], body=body, link=link, kind=kind))
    if rows:
        HrNotification.objects.bulk_create(rows)


def diff(instance, data, fields):
    """{field: [old, new]} for the fields that change — used in the audit log."""
    out = {}
    for f in fields:
        if f in data:
            old = getattr(instance, f, None)
            old = getattr(old, 'pk', old)
            new = data[f]
            new = getattr(new, 'pk', new)
            if str(old) != str(new):
                out[f] = [str(old) if old is not None else None, str(new) if new is not None else None]
    return out
