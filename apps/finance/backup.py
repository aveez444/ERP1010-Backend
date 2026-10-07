# apps/finance/backup.py
"""
Backups.

  SQLite      a consistent copy made with SQLite's own online-backup API (safe while the app runs)
  PostgreSQL  pg_dump when it is installed, otherwise a full Django JSON dump
  Attachments the media folder (voucher bills, imports) is zipped alongside

Backups go to backend/backups/ (or FINANCE_BACKUP_DIR). The newest 30 are kept.
start.py takes one automatically every 24 hours while the app is running.
Restoring is deliberately manual — see the Finance Settings → Backups screen.
"""

import os
import shutil
import sqlite3
import subprocess
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.db import connection

KEEP = int(os.environ.get('FINANCE_BACKUP_KEEP', '30'))


def backup_dir():
    d = Path(os.environ.get('FINANCE_BACKUP_DIR') or getattr(settings, 'FINANCE_BACKUP_DIR', '') or (Path(settings.BASE_DIR) / 'backups'))
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_backups():
    out = []
    for p in sorted(backup_dir().glob('finance-*'), key=lambda p: p.stat().st_mtime, reverse=True):
        out.append({'name': p.name, 'size': p.stat().st_size, 'created_at': datetime.fromtimestamp(p.stat().st_mtime),
                    'kind': 'auto' if '-auto' in p.name else 'manual'})
    return out


def _stamp(label):
    return f'{datetime.now():%Y%m%d-%H%M%S}-{label}'


def create_backup(label='manual'):
    """Returns the path of the new backup file (.zip containing the database and attachments)."""
    target = backup_dir() / f'finance-{_stamp(label)}.zip'
    work = backup_dir() / f'.tmp-{os.getpid()}'
    work.mkdir(exist_ok=True)
    try:
        engine = connection.vendor
        if engine == 'sqlite':
            copy = work / 'finance.sqlite3'
            name = str(connection.settings_dict['NAME'])
            dst = sqlite3.connect(str(copy))
            if os.path.exists(name):
                src = sqlite3.connect(name, timeout=30)
                src.backup(dst)                        # SQLite online backup: consistent even while the app runs
                src.close()
            else:                                      # in-memory database (tests): copy via SQL dump
                connection.ensure_connection()
                dst.executescript(chr(10).join(connection.connection.iterdump()))
            dst.close()
            db_file = copy
        elif engine == 'postgresql' and shutil.which('pg_dump'):
            cfg = connection.settings_dict          # the live connection (tests use their own database)
            db_file = work / 'finance.pgdump'
            env = {**os.environ, 'PGPASSWORD': cfg.get('PASSWORD', '')}
            subprocess.run(['pg_dump', '-Fc', '-h', cfg.get('HOST') or 'localhost', '-p', str(cfg.get('PORT') or 5432),
                            '-U', cfg.get('USER') or 'postgres', '-f', str(db_file), cfg['NAME']], check=True, env=env)
        else:
            db_file = work / 'finance-data.json'
            with open(db_file, 'w', encoding='utf-8') as fh:
                call_command('dumpdata', '--natural-foreign', '--exclude', 'contenttypes', '--exclude', 'auth.permission',
                             '--exclude', 'sessions', '--exclude', 'admin.logentry', stdout=fh)
        with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            z.write(db_file, db_file.name)
            media = Path(settings.MEDIA_ROOT)
            if media.exists():
                for f in media.rglob('*'):
                    if f.is_file():
                        z.write(f, Path('media') / f.relative_to(media))
            z.writestr('README.txt', RESTORE_HELP)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    prune()
    return target


def prune(keep=KEEP):
    files = sorted(backup_dir().glob('finance-*.zip'), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        old.unlink(missing_ok=True)


def backup_if_due(hours=24):
    latest = next((b for b in list_backups() if b['kind'] == 'auto'), None)
    if latest and datetime.now() - latest['created_at'] < timedelta(hours=hours):
        return None
    return create_backup('auto')


def path_for(name):
    p = (backup_dir() / name).resolve()
    if p.parent != backup_dir().resolve() or not p.name.startswith('finance-') or not p.exists():
        return None
    return p


RESTORE_HELP = """ApoCorp Finance backup

To restore (SQLite):
  1. Stop the app (close the start.bat window).
  2. Rename backend\\finance.sqlite3 to finance-old.sqlite3.
  3. Copy finance.sqlite3 from this zip into the backend folder.
  4. Copy the media folder from this zip over backend\\media.
  5. Start the app again with start.bat.

PostgreSQL backups (finance.pgdump) are restored with:
  pg_restore -c -d <database> finance.pgdump
"""
