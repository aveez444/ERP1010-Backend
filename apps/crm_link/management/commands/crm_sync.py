"""
Send what changed in the ERP (customers, items, orders, invoices, payments, deliveries) to the ApoCorp CRM,
for every company whose CRM link is switched on.

  python manage.py crm_sync

Safe to run as often as you like; schedule it every 10 minutes on the server (Windows Task Scheduler, cron or an
Azure WebJob). The ERP also syncs by itself while the CRM link page is open or the CRM sends messages.
"""
from django.core.management.base import BaseCommand

from apps.crm_link import outbound
from apps.crm_link.models import CrmLinkSettings


class Command(BaseCommand):
    help = 'Send ERP changes to the ApoCorp CRM'

    def handle(self, *args, **options):
        for s in CrmLinkSettings.objects.filter(enabled=True, tenant__is_active=True).select_related('tenant'):
            r = outbound.sync(s)
            sent = {k: v for k, v in r.items() if v and k not in ('error', 'more_to_send')}
            self.stdout.write(f'{s.tenant.company_name}: {sent or "nothing new"}'
                              + (' — more next run' if r.get('more_to_send') else '')
                              + (f' — ERROR: {r["error"]}' if r.get('error') else ''))
