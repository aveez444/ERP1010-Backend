# apps/finance/management/commands/finance_setup.py
"""
python manage.py finance_setup --tenant <subdomain> [--state Maharashtra] [--gstin 27AAACA1234A1Z5]
Seeds groups, system ledgers, the current financial year and approval rules for one company.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.finance.services import initialize_finance
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = 'Initialise the Finance module for a tenant'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', required=True, help='Tenant subdomain (company code)')
        parser.add_argument('--state', default='')
        parser.add_argument('--gstin', default='')

    def handle(self, *args, **opts):
        try:
            tenant = Tenant.objects.get(subdomain=opts['tenant'])
        except Tenant.DoesNotExist:
            raise CommandError(f'No tenant with subdomain "{opts["tenant"]}"')
        initialize_finance(tenant, None, company_state=opts['state'], company_gstin=opts['gstin'])
        from apps.finance.erp_link import after_setup
        r = after_setup(tenant)
        self.stdout.write(self.style.SUCCESS(f'Finance initialised for {tenant.company_name}: '
                                             f'{r["customers"]} customers and {r["vendors"]} vendors linked, '
                                             f'{r["posted"]} waiting ERP documents posted'))
