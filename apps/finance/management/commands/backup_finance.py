"""
Back up the finance database and attachments to backend/backups/.

  python manage.py backup_finance            one backup now
  python manage.py backup_finance --if-due   only if the last automatic backup is over 24 hours old
"""
from django.core.management.base import BaseCommand

from apps.finance import backup


class Command(BaseCommand):
    help = 'Back up the finance database'

    def add_arguments(self, parser):
        parser.add_argument('--if-due', action='store_true')

    def handle(self, *args, **options):
        path = backup.backup_if_due() if options['if_due'] else backup.create_backup('manual')
        self.stdout.write(f'Backup saved: {path}' if path else 'Recent backup exists — nothing to do.')
