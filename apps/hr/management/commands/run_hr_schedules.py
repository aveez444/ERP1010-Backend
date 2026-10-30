"""
Hourly HR housekeeping. Optional: HR pages already work out attendance, leave credits and goals when they are opened,
so this only keeps things fresh in the background. Schedule it hourly on the server if you like (Azure WebJob / cron):
  * people whose joining date has come become Active; finished notice periods become Separated
  * attendance for yesterday and today is worked out (absent marks for no-shows)
  * automatic goals (attendance, team roll-ups) are refreshed
  * leave credits are topped up (monthly accrual)

  python manage.py run_hr_schedules
"""
from datetime import timedelta

from django.core.management.base import BaseCommand

from apps.hr import attendance, leave, people, performance
from apps.hr.common import india_time, today
from apps.hr.models import Employee, HrSettings


class Command(BaseCommand):
    help = 'HR housekeeping: joiners, attendance, automatic goals, leave credits'

    @india_time
    def handle(self, *args, **opts):
        for s in HrSettings.objects.filter(setup_done=True).select_related('tenant'):
            t = s.tenant
            people.tidy_statuses(t)
            emps = list(Employee.objects.filter(tenant=t, status__in=('ACTIVE', 'ON_NOTICE')).select_related('shift'))
            attendance.rebuild(t, emps, today() - timedelta(days=1), today())
            performance.refresh_auto_goals(tenant=t)
            if today().day <= 2:
                for e in emps:
                    leave.ensure_credits(e)
            self.stdout.write(f'{t.company_name}: done')
