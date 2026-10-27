"""HR works in India time (attendance days, leave dates, payroll months) while the ERP database stays in UTC."""
import zoneinfo

from django.conf import settings
from django.utils import timezone

HR_TZ = zoneinfo.ZoneInfo(getattr(settings, 'HR_TIME_ZONE', 'Asia/Kolkata'))


class IndiaTimeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith('/api/hr/'):
            with timezone.override(HR_TZ):
                return self.get_response(request)
        return self.get_response(request)


def india_time(func):
    """Decorator for management commands / background jobs so dates follow India time there too."""
    from functools import wraps

    @wraps(func)
    def wrapper(*args, **kwargs):
        with timezone.override(HR_TZ):
            return func(*args, **kwargs)
    return wrapper
