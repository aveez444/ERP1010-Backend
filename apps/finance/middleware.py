# apps/finance/middleware.py
"""
Finance works in Indian time: voucher dates, "today", month ends and financial years must not slip a day
between midnight and 5:30 am. The rest of the ERP keeps settings.TIME_ZONE; only /api/finance/ requests switch.
"""
from django.conf import settings
from django.utils import timezone

from .reqcache import request_cache

FINANCE_TIME_ZONE = getattr(settings, 'FINANCE_TIME_ZONE', 'Asia/Kolkata')


class FinanceTimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith('/api/finance/'):
            return self.get_response(request)
        timezone.activate(FINANCE_TIME_ZONE)
        try:
            if request.method in ('GET', 'HEAD'):
                # Reports ask the same questions many times; answer each once per request (see reqcache)
                with request_cache():
                    return self.get_response(request)
            return self.get_response(request)
        finally:
            timezone.deactivate()
