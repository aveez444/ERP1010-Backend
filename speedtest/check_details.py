"""
Detail pages: compare the optimised API response with the same serializer run on a plain, un-prefetched
object (the old way). Any difference means a prefetch changed the output.
Run from the backend folder:  ..\venv\Scripts\python.exe speedtest\check_details.py
"""
import os, sys, json
sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = ['*']
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate
from rest_framework.request import Request
from apps.accounts.models import TenantUser
from apps.enquiries.models import Enquiry
from apps.enquiries.serializers import EnquirySerializer
from apps.quotations.models import Quotation
from apps.quotations.serializers import QuotationSerializer
from apps.orders.models import OrderAcknowledgement, Order
from apps.orders.serializers import OrderAcknowledgementSerializer, OrderDetailSerializer
from apps.logistics.models import BackOrder, SalesInvoice
from apps.logistics.serializers import BackOrderSerializer, SalesInvoiceSerializer

tu = TenantUser.objects.filter(role='manager').select_related('user', 'tenant').first()
client = APIClient()
client.force_authenticate(tu.user)
factory = APIRequestFactory()

CASES = [
    ('/api/enquiries/{}/', Enquiry.objects.filter(tenant=tu.tenant, is_latest_revision=True), EnquirySerializer),
    ('/api/quotations/{}/', Quotation.objects.filter(tenant=tu.tenant), QuotationSerializer),
    ('/api/orders/oa/{}/', OrderAcknowledgement.objects.filter(tenant=tu.tenant), OrderAcknowledgementSerializer),
    ('/api/orders/orders/{}/', Order.objects.filter(tenant=tu.tenant), OrderDetailSerializer),
    ('/api/logistics/back-orders/{}/', BackOrder.objects.filter(tenant=tu.tenant), BackOrderSerializer),
    ('/api/logistics/invoices/{}/', SalesInvoice.objects.filter(tenant=tu.tenant), SalesInvoiceSerializer),
]

bad = 0
for url, qs, ser in CASES:
    ids = list(qs.order_by('-created_at').values_list('id', flat=True)[:5])
    for pk in ids:
        path = url.format(pk)
        api = json.loads(client.get(path, HTTP_X_TENANT_ID=str(tu.tenant.id)).content)
        wsgi = factory.get(path, HTTP_X_TENANT_ID=str(tu.tenant.id))
        force_authenticate(wsgi, user=tu.user)
        req = Request(wsgi)
        req.tenant = tu.tenant
        plain = json.loads(json.dumps(ser(qs.model.objects.get(pk=pk), context={'request': req}).data, default=str))
        api_n = json.loads(json.dumps(api, default=str))
        same = api_n == plain
        bad += not same
        if not same:
            diff = [k for k in set(api_n) | set(plain) if api_n.get(k) != plain.get(k)]
            print(f'DIFF {path}: {diff[:6]}')
    print(f'checked {len(ids)} x {url}')
print('ALL SAME' if not bad else f'{bad} differences')
