"""
Hourly HR housekeeping without a scheduler.

`python manage.py run_hr_schedules` should run every hour (Azure WebJob / cron). Until the server has one, the first
HR request of each hour for a company starts the same work in a background thread, so attendance, new joiners and
leave credits never fall behind. Running it twice is harmless: every step only brings records up to date.
Switch it off with HR_AUTO_HOUSEKEEPING = False once a real schedule runs.
"""
import logging
import sys
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections

log = logging.getLogger(__name__)

EVERY_SECONDS = 3600
_last_run = {}            # tenant id -> time of the last start (per server process)
_lock = threading.Lock()
BACKGROUND = 'test' not in sys.argv[1:2]   # tests never start it


def housekeep(tenant):
    """The work of run_hr_schedules for one company."""
    from . import attendance, leave, people, performance
    from .common import today
    from .middleware import HR_TZ
    from .models import Employee
    from django.utils import timezone

    with timezone.override(HR_TZ):
        people.activate_joiners(tenant)
        emps = list(Employee.objects.filter(tenant=tenant, status__in=('ACTIVE', 'ON_NOTICE')).select_related('shift'))
        attendance.rebuild(tenant, emps, today() - timedelta(days=1), today())
        performance.refresh_auto_goals(tenant=tenant)
        if today().day <= 2:
            for e in emps:
                leave.ensure_credits(e)
        Employee.objects.filter(tenant=tenant, status='ON_NOTICE', date_of_exit__lt=today() - timedelta(days=45)).update(status='SEPARATED')


def maybe_housekeep(tenant, hr_settings):
    if not BACKGROUND or not getattr(settings, 'HR_AUTO_HOUSEKEEPING', True) or not hr_settings.setup_done:
        return
    now = time.monotonic()
    with _lock:
        last = _last_run.get(tenant.pk)
        if last is not None and now - last < EVERY_SECONDS:
            return
        _last_run[tenant.pk] = now

    def run():
        try:
            housekeep(tenant)
        except Exception:     # never let housekeeping break a page; the next hour tries again
            log.exception('HR housekeeping failed for %s', tenant)
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()
