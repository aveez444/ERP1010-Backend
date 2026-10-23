"""
Speed helper for one or more API endpoints.

  whyslow.py profile /api/orders/oa/        -> which SQL statements repeat (the N+1 culprits)
  whyslow.py snap before /api/a/ /api/b/    -> save the JSON responses to speedtest/snapshots/before/
  whyslow.py diff before /api/a/ /api/b/    -> compare today's responses with a saved snapshot

Run from the backend folder (Git Bash: prefix with MSYS_NO_PATHCONV=1).
"""
import os, sys, re, json, time, hashlib
from collections import Counter
sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = ['*']
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from apps.accounts.models import TenantUser

tu = TenantUser.objects.filter(role='manager').select_related('user', 'tenant').first()
client = APIClient()
client.force_authenticate(tu.user)
SNAP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'snapshots')
VOLATILE = re.compile(r'(generated_at|as_of|now|timestamp|server_time|elapsed|took_ms)$')


def get(path):
    import logging
    logging.getLogger('django.request').setLevel(logging.CRITICAL)   # keep crash dumps short
    with CaptureQueriesContext(connection) as ctx:
        t = time.perf_counter()
        try:
            r = client.get(path, HTTP_X_TENANT_ID=str(tu.tenant.id))
        except Exception as e:
            print(f"CRASH {path}: {type(e).__name__}: {e}")
            raise SystemExit(1)
        ms = (time.perf_counter() - t) * 1000
    return r, ctx.captured_queries, ms


def normalise(sql):
    sql = re.sub(r"'[^']*'", '?', sql)
    sql = re.sub(r'\b\d+(\.\d+)?\b', '?', sql)
    sql = re.sub(r'IN \([^)]*\)', 'IN (...)', sql)
    return sql


def strip_volatile(x):
    if isinstance(x, dict):
        return {k: strip_volatile(v) for k, v in x.items() if not VOLATILE.search(str(k))}
    if isinstance(x, list):
        return [strip_volatile(v) for v in x]
    return x


def fname(path):
    return re.sub(r'[^A-Za-z0-9]+', '_', path).strip('_') + '.json'


def profile(paths):
    for p in paths:
        r, qs, ms = get(p)
        print(f"\n{p}  [{r.status_code}]  {ms:.0f} ms  {len(qs)} queries")
        counts = Counter(normalise(q['sql']) for q in qs)
        for sql, n in counts.most_common(8):
            if n < 2:
                break
            print(f"  x{n:<4} {sql[:230]}")


def snap(tag, paths):
    os.makedirs(os.path.join(SNAP_DIR, tag), exist_ok=True)
    for p in paths:
        r, qs, ms = get(p)
        body = strip_volatile(json.loads(r.content)) if r.status_code == 200 else {'status': r.status_code}
        with open(os.path.join(SNAP_DIR, tag, fname(p)), 'w', encoding='utf-8') as f:
            json.dump(body, f, indent=1, sort_keys=True, default=str)
        print(f"saved {p}  [{r.status_code}] {len(qs)} queries {ms:.0f} ms")


def diff(tag, paths):
    for p in paths:
        r, qs, ms = get(p)
        now = json.loads(json.dumps(strip_volatile(json.loads(r.content)), sort_keys=True, default=str))
        with open(os.path.join(SNAP_DIR, tag, fname(p)), encoding='utf-8') as f:
            old = json.load(f)
        same = now == old
        print(f"{'SAME ' if same else 'DIFF '} {p}  {len(qs)} queries {ms:.0f} ms")
        if not same:
            a = json.dumps(old, indent=1, sort_keys=True).splitlines()
            b = json.dumps(now, indent=1, sort_keys=True).splitlines()
            import difflib
            for line in list(difflib.unified_diff(a, b, lineterm='', n=1))[:40]:
                print('   ', line)


if __name__ == '__main__':
    cmd, rest = sys.argv[1], sys.argv[2:]
    if cmd == 'profile':
        profile(rest)
    elif cmd == 'snap':
        snap(rest[0], rest[1:])
    elif cmd == 'diff':
        diff(rest[0], rest[1:])
