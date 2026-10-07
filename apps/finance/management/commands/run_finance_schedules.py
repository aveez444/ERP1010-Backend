"""
Create due recurring vouchers and post due automatic reversals for every company, seal any
ledger entries not yet in the tamper-evident chain, and save one chain fingerprint a day.
Phase 3: also reads new bank-feed statements, sends scheduled report e-mails and retries
webhook deliveries that failed earlier.

  python manage.py run_finance_schedules

Safe to run as often as you like. In the ERP, schedule it hourly on the server
(Windows Task Scheduler, cron or an Azure WebJob).
"""
from django.core.management.base import BaseCommand

from apps.finance import chain, feeds, report_center, schedules, webhooks
from apps.finance.services import get_settings
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = 'Run recurring vouchers and automatic reversals that are due'

    def handle(self, *args, **options):
        from django.conf import settings
        from django.utils import timezone
        timezone.activate(getattr(settings, 'FINANCE_TIME_ZONE', 'Asia/Kolkata'))   # ERP: Finance dates are Indian dates
        for tenant in Tenant.objects.filter(is_active=True):
            if not get_settings(tenant).is_initialized:
                continue
            r = schedules.run_due(tenant)
            sealed = chain.seal_pending(tenant)
            chain.maybe_anchor(tenant)
            extra = []
            for label, job in (('bank files', lambda: len(feeds.poll_all(tenant))),
                               ('reports sent', lambda: len(report_center.run_due(tenant))),
                               ('webhooks retried', lambda: webhooks.retry_due(tenant))):
                try:
                    extra.append(f'{job()} {label}')
                except Exception as exc:          # one failing job never stops the others
                    extra.append(f'{label} failed: {exc}')
            self.stdout.write(f'{tenant.company_name}: {len(r["generated"])} created, '
                              f'{len(r["reversed"])} reversed, {len(r["failed"])} need attention, {sealed} entries sealed, '
                              + ', '.join(extra))
