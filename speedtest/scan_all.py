"""Hit every parameter-free GET list endpoint in the ERP and report time / queries / size, worst first."""
import os, sys, time, json, re
sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = ['*']
from django.urls import get_resolver, URLPattern, URLResolver
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from apps.accounts.models import TenantUser

tu = TenantUser.objects.filter(role='manager').select_related('user', 'tenant').first()
c = APIClient(); c.force_authenticate(tu.user)
SKIP = re.compile(r'export|pdf|download|print|backup|excel|csv|xlsx|logout|ai|assistant|ask|webhook|import|sync|send|email|test|render|preview|docx|zip')


def walk(patterns, prefix=''):
    for p in patterns:
        if isinstance(p, URLResolver):
            yield from walk(p.url_patterns, prefix + str(p.pattern))
        elif isinstance(p, URLPattern):
            yield prefix + str(p.pattern)


paths = set()
for raw in walk(get_resolver().url_patterns):
    s = raw.replace('^', '').replace('\\.(?P<format>[a-z0-9]+)/?$', '').replace('$', '')
    if '<' in s or '(?P' in s or '\\' in s or not s.startswith('api/') or SKIP.search(s):
        continue
    paths.add('/' + s)

rows = []
for p in sorted(paths):
    try:
        with CaptureQueriesContext(connection) as ctx:
            t = time.perf_counter(); r = c.get(p, HTTP_X_TENANT_ID=str(tu.tenant.id)); ms = (time.perf_counter() - t) * 1000
    except Exception as e:
        continue
    if r.status_code != 200 or 'json' not in r.get('Content-Type', ''):
        continue
    try:
        d = json.loads(r.content); n = len(d['results']) if isinstance(d, dict) and 'results' in d else (len(d) if isinstance(d, list) else 1)
    except Exception:
        n = 1
    rows.append((len(ctx.captured_queries), ms, len(r.content), n, p))

rows.sort(reverse=True)
print(f"scanned {len(rows)} endpoints (tenant {tu.tenant}, local DB)\n")
print(f"{'queries':>7} {'ms':>6} {'KB':>6} {'rows':>5}  endpoint")
for q, ms, size, n, p in rows[:40]:
    print(f"{q:7} {ms:6.0f} {size/1024:6.0f} {n:5}  {p}")
heavy = [r for r in rows if r[0] > 20]
print(f"\nendpoints with >20 queries: {len(heavy)} of {len(rows)}")
