"""
Daily job-work ageing reminders for every company (or one with --tenant).
Schedule it once a day, e.g. Windows Task Scheduler:  python manage.py jobwork_alerts
"""
from django.core.management.base import BaseCommand

from apps.jobwork.services import send_ageing_alerts
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = "Send job-work challan ageing reminders to managers."

    def add_arguments(self, parser):
        parser.add_argument('--tenant', help="Tenant subdomain / code (default: all companies)")

    def handle(self, *args, **opts):
        qs = Tenant.objects.all()
        if opts.get('tenant'):
            qs = qs.filter(subdomain=opts['tenant'])
        total = 0
        for t in qs:
            n = send_ageing_alerts(t)
            total += n
            if n:
                self.stdout.write(f"{t.company_name}: {n} reminder(s)")
        self.stdout.write(self.style.SUCCESS(f"Done, {total} reminder(s) sent."))
