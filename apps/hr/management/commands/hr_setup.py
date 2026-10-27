"""Run the one-click HR setup for a company:  python manage.py hr_setup --tenant apocorp"""
from django.core.management.base import BaseCommand, CommandError

from apps.hr.setup import run_setup
from apps.tenants.models import Tenant


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument('--tenant', required=True, help='Company code')

    def handle(self, *args, **o):
        t = Tenant.objects.filter(subdomain__iexact=o['tenant']).first()
        if not t:
            raise CommandError('Company not found.')
        run_setup(t)
        self.stdout.write(self.style.SUCCESS(f'HR set up for {t.company_name}.'))
