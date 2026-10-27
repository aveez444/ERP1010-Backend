"""
Hourly HR housekeeping (schedule it hourly on the server; until then apps/hr/autorun.py starts it from HR requests):
  * people whose joining date has come become Active
  * attendance for yesterday and today is worked out (absent marks for no-shows)
  * automatic goals (attendance, team roll-ups) are refreshed
  * leave credits are topped up (monthly accrual)

  python manage.py run_hr_schedules
"""
from django.core.management.base import BaseCommand

from apps.hr.autorun import housekeep
from apps.hr.models import HrSettings


class Command(BaseCommand):
    help = 'HR housekeeping: joiners, attendance, automatic goals, leave credits'

    def handle(self, *args, **opts):
        for s in HrSettings.objects.filter(setup_done=True).select_related('tenant'):
            housekeep(s.tenant)
            self.stdout.write(f'{s.tenant.company_name}: done')
