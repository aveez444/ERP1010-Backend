"""The client's answer on an external quotation (mark_negotiating / mark_accepted / mark_rejected), which the
external quotation pages call and which had gone missing from the API."""
from django.contrib.auth.models import User
from rest_framework.test import APITestCase

from apps.accounts.models import TenantUser
from apps.customers.models import Customer
from apps.enquiries.models import Enquiry
from apps.tenants.models import Tenant

from .models import Quotation


class ClientStatusTests(APITestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(company_name='Test Co', subdomain='qtest')
        self.manager = User.objects.create_superuser('qmgr', 'q@example.com', 'x')
        TenantUser.objects.create(user=self.manager, tenant=self.tenant, role='manager')
        customer = Customer.objects.create(tenant=self.tenant, company_name='Deccan Valves')
        enquiry = Enquiry.objects.create(tenant=self.tenant, customer=customer, subject='Valves')
        self.q = Quotation.objects.create(tenant=self.tenant, enquiry=enquiry, quotation_number='QT-T-1', currency='INR',
                                          review_status='APPROVED', visibility='EXTERNAL', client_status='SENT')
        self.client.force_authenticate(self.manager)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def post(self, action, body=None):
        return self.client.post(f'/api/quotations/{self.q.id}/{action}/', body or {}, format='json')

    def test_negotiating_then_accepted(self):
        self.assertEqual(self.post('mark_negotiating').status_code, 200)
        self.q.refresh_from_db()
        self.assertEqual(self.q.client_status, 'UNDER_NEGOTIATION')
        self.assertEqual(self.post('mark_accepted').status_code, 200)
        self.q.refresh_from_db()
        self.assertEqual(self.q.client_status, 'ACCEPTED')

    def test_rejected_keeps_the_reason(self):
        self.assertEqual(self.post('mark_rejected', {'remark': 'Price too high'}).status_code, 200)
        self.q.refresh_from_db()
        self.assertEqual(self.q.client_status, 'REJECTED_BY_CLIENT')
        self.assertEqual(self.q.manager_remark, 'Price too high')
