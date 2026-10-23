"""
What each EMPLOYEE sees on the list APIs: save it, then compare after a change (and show timings).

  python speedtest/check_employee_lists.py snap before
  python speedtest/check_employee_lists.py diff before
Run from the backend folder (Git Bash: prefix with MSYS_NO_PATHCONV=1).
"""
import os, sys, json, time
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

PATHS = [
    '/api/enquiries/', '/api/enquiries/?page=1&page_size=15', '/api/enquiries/?status=NEW,NEGOTIATION&page=2&page_size=15',
    '/api/enquiries/stats/', '/api/quotations/', '/api/quotations/?visibility=INTERNAL&page=1&page_size=25',
    '/api/orders/oa/?page_size=500', '/api/orders/orders/?page_size=500',
]
SNAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'snapshots')


def run():
    out, timing = {}, []
    for tu in TenantUser.objects.filter(role='employee').select_related('user', 'tenant').order_by('user__username'):
        c = APIClient(); c.force_authenticate(tu.user)
        for p in PATHS:
            c.get(p, HTTP_X_TENANT_ID=str(tu.tenant.id))            # warm up
            best = None
            for _ in range(3):
                with CaptureQueriesContext(connection) as ctx:
                    t = time.perf_counter(); r = c.get(p, HTTP_X_TENANT_ID=str(tu.tenant.id)); ms = (time.perf_counter() - t) * 1000
                best = ms if best is None else min(best, ms)
            out[f'{tu.user.username} {p}'] = json.loads(r.content) if r.status_code == 200 else {'status': r.status_code}
            timing.append((tu.user.username, p, best, len(ctx.captured_queries)))
    return out, timing


cmd, tag = sys.argv[1], sys.argv[2]
data, timing = run()
os.makedirs(SNAP, exist_ok=True)
fname = os.path.join(SNAP, f'employee_lists_{tag}.json')
if cmd == 'snap':
    json.dump({'data': data, 'timing': timing}, open(fname, 'w', encoding='utf-8'), sort_keys=True, default=str)
    print(f'saved {len(data)} responses')
    old_t = None
else:
    old = json.load(open(fname, encoding='utf-8'))
    now = json.loads(json.dumps(data, sort_keys=True, default=str))
    diffs = [k for k in old['data'] if old['data'][k] != now.get(k)]
    print('ALL IDENTICAL' if not diffs else f'{len(diffs)} DIFFERENT: {diffs[:5]}')
    old_t = {(u, p): ms for u, p, ms, q in old['timing']}
print(f"\n{'user':11} {'endpoint':52} {'ms':>6} {'before':>7} {'queries':>8}")
for u, p, ms, q in timing:
    before = f'{old_t[(u, p)]:.0f}' if old_t else ''
    print(f'{u:11} {p:52} {ms:6.0f} {before:>7} {q:8}')
