"""
Company membership on every API request:  python manage.py test apps.accounts

Every login belongs to one company (TenantUser). The browser says which company it works in with the X-Tenant-ID
header; the server must refuse a header that names any other company, or one login could read and change another
company's customers, enquiries, quotations … just by changing that header.
"""
from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase

from apps.accounts.models import TenantUser
from apps.customers.models import Customer
from apps.tenants.models import Tenant

PW = 'Pass@12345'


class CompanyMembershipTests(TestCase):
    def setUp(self):
        self.a = Tenant.objects.create(company_name='Company A', subdomain='company-a')
        self.b = Tenant.objects.create(company_name='Company B', subdomain='company-b')
        self.alice = self._user('alice', self.a)
        self.bob = self._user('bob', self.b)
        self.b_customer = Customer.objects.create(tenant=self.b, company_name='B Secret Customer')

    def _user(self, name, tenant, role='manager'):
        u = User.objects.create_user(name, password=PW)
        u.user_permissions.set(Permission.objects.filter(content_type__app_label__in=('customers', 'enquiries', 'quotations')))
        TenantUser.objects.create(user=u, tenant=tenant, role=role)
        return u

    def _login(self, name, company):
        c = Client()
        r = c.post('/api/accounts/login/', {'company_code': company, 'username': name, 'password': PW}, content_type='application/json')
        self.assertEqual(r.status_code, 200, r.content)
        tok = r.json()
        c.defaults['HTTP_AUTHORIZATION'] = f"Bearer {tok['access']}"
        c.defaults['HTTP_X_TENANT_ID'] = tok['tenant_id']
        return c

    def test_member_uses_own_company(self):
        c = self._login('alice', 'company-a')
        self.assertEqual(c.get('/api/customers/').status_code, 200)
        r = c.post('/api/customers/', {'company_name': 'A New Customer'}, content_type='application/json')
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(Customer.objects.filter(tenant=self.a, company_name='A New Customer').exists())

    def test_other_company_header_is_refused(self):
        c = self._login('alice', 'company-a')
        c.defaults['HTTP_X_TENANT_ID'] = str(self.b.id)          # Alice tries Company B
        for url in ('/api/customers/', f'/api/customers/{self.b_customer.id}/', '/api/enquiries/', '/api/quotations/',
                    '/api/accounts/users/', '/api/hr/me/'):
            r = c.get(url)
            self.assertEqual(r.status_code, 403, url)
            self.assertNotIn(b'B Secret Customer', r.content, url)
        r = c.post('/api/customers/', {'company_name': 'Planted by Alice'}, content_type='application/json')
        self.assertEqual(r.status_code, 403)
        self.assertFalse(Customer.objects.filter(company_name='Planted by Alice').exists())
        r = c.patch(f'/api/customers/{self.b_customer.id}/', {'company_name': 'Renamed'}, content_type='application/json')
        self.assertEqual(r.status_code, 403)
        self.b_customer.refresh_from_db()
        self.assertEqual(self.b_customer.company_name, 'B Secret Customer')

    def test_switched_off_login_is_signed_out(self):
        c = self._login('alice', 'company-a')
        TenantUser.objects.filter(user=self.alice).update(is_active=False)
        self.assertEqual(c.get('/api/customers/').status_code, 401)    # 401: the website signs them out

    def test_login_and_public_pages_still_work(self):
        self._login('bob', 'company-b')
        self.assertEqual(Client().post('/api/accounts/login/', {'company_code': 'company-b', 'username': 'alice', 'password': PW},
                                       content_type='application/json').status_code, 403)   # wrong company, as before
        r = Client().post('/api/accounts/forgot-password/', {'email': 'nobody@example.com'}, content_type='application/json')
        self.assertNotIn(r.status_code, (401, 403))

    def test_finance_api_key_still_works_without_a_company_header(self):
        from apps.finance import access, apikeys
        from apps.finance.models_ext import FinanceRole
        access.ensure_roles(self.a)
        role = FinanceRole.objects.get(tenant=self.a, name='Administrator')
        _, raw = apikeys.create(self.a, self.alice, 'Test program', role)
        r = Client().get('/api/finance/dashboard/', HTTP_AUTHORIZATION=f'ApiKey {raw}')
        self.assertEqual(r.status_code, 200, r.content[:300])
        r = Client().get('/api/finance/dashboard/', HTTP_AUTHORIZATION=f'ApiKey {raw}', HTTP_X_TENANT_ID=str(self.b.id))
        self.assertIn(r.status_code, (401, 403))
