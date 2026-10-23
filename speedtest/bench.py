"""Benchmark ERP list endpoints: wall time, DB query count, DB time, payload size.
Run from the backend folder:  ..\venv\Scripts\python.exe <this file> [path ...]"""
import os, sys, time, json
sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = ['*']
from django.db import connection, reset_queries
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from apps.accounts.models import TenantUser

tu = TenantUser.objects.filter(role='manager').select_related('user', 'tenant').first()
role = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in ('manager', 'employee') else 'manager'
if role == 'employee':
    tu = TenantUser.objects.filter(role='employee', tenant=tu.tenant).select_related('user', 'tenant').first()
paths = [a for a in sys.argv[1:] if a.startswith('/')] or ['/api/enquiries/', '/api/enquiries/stats/']

c = APIClient()
c.force_authenticate(tu.user)
print(f"user={tu.user.username} role={tu.role} tenant={tu.tenant}")
print(f"{'endpoint':45} {'ms':>7} {'queries':>8} {'db ms':>7} {'KB':>8} {'rows':>6}")
for p in paths:
    c.get(p, HTTP_X_TENANT_ID=str(tu.tenant.id))  # warm up
    runs = []
    for _ in range(3):
        with CaptureQueriesContext(connection) as ctx:
            t = time.perf_counter()
            r = c.get(p, HTTP_X_TENANT_ID=str(tu.tenant.id))
            ms = (time.perf_counter() - t) * 1000
        runs.append((ms, len(ctx.captured_queries), sum(float(q['time']) for q in ctx.captured_queries) * 1000, len(r.content)))
    ms, nq, dbms, size = min(runs)
    try:
        d = json.loads(r.content); rows = len(d['results'] if isinstance(d, dict) and 'results' in d else d) if isinstance(d, (list, dict)) else '-'
    except Exception:
        rows = '-'
    print(f"{p:45} {ms:7.0f} {nq:8} {dbms:7.0f} {size/1024:8.0f} {rows:>6}  [{r.status_code}]")
