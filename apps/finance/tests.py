# apps/finance/tests.py
"""
End-to-end tests through the API, the way the frontend uses it.
Run: python manage.py test apps.finance
"""

from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant

from .models import AccountGroup, LedgerEntry, Voucher
from . import services


class FinanceTestBase(APITestCase):

    def setUp(self):
        self.tenant = Tenant.objects.create(company_name='Apocorp Test', subdomain='apotest')
        perms = list(Permission.objects.filter(content_type__app_label='finance'))
        self.manager = self._user('manager1', 'manager', perms)
        self.manager2 = self._user('manager2', 'manager', perms)
        self.employee = self._user('accounts1', 'employee', perms)
        self.today = timezone.localdate()
        self.as_user(self.manager)
        res = self.client.post('/api/finance/setup/', {'company_state': 'Maharashtra'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        # ERP: employees have no Finance access until given a role — this one is the company's accountant.
        from .access import ensure_roles
        from .models_ext import FinanceMember
        FinanceMember.objects.update_or_create(user=self.employee, defaults={
            'tenant': self.tenant, 'role': ensure_roles(self.tenant)['Accountant']})

        self.bank = self.ledger('HDFC Bank', 'Bank Accounts')
        self.cash = self.ledger_by_name('Cash')
        self.vendor = self.ledger('Shree Krishna Fabricators', 'Sundry Creditors', is_bill_wise=True, credit_days=30)
        self.customer = self.ledger('Deccan Petrochem', 'Sundry Debtors', is_bill_wise=True)
        self.purchase = self.ledger_by_name('Purchase Account')
        self.sales = self.ledger_by_name('Sales Account')
        self.rent = self.ledger_by_name('Rent')
        self.capital = self.ledger('Owner Capital', 'Capital Account')

    # ── helpers ──
    def _user(self, username, role, perms):
        user = User.objects.create_user(username=username, password='x')
        user.user_permissions.set(perms)
        TenantUser.objects.create(user=user, tenant=self.tenant, role=role)
        return user

    def as_user(self, user):
        self.client.force_authenticate(user)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def group_id(self, name):
        return str(AccountGroup.objects.get(tenant=self.tenant, name=name).id)

    def ledger(self, name, group, **extra):
        res = self.client.post('/api/finance/ledgers/', {'name': name, 'group': self.group_id(group), **extra}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        return res.data['id']

    def ledger_by_name(self, name):
        from .models import Ledger
        return str(Ledger.objects.get(tenant=self.tenant, name=name).id)

    def draft(self, vtype, lines, **extra):
        payload = {'voucher_type': vtype, 'voucher_date': str(self.today), 'lines': lines, **extra}
        res = self.client.post('/api/finance/vouchers/', payload, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        return res.data['id']

    def submit(self, voucher_id, expect=200):
        res = self.client.post(f'/api/finance/vouchers/{voucher_id}/submit/', format='json')
        self.assertEqual(res.status_code, expect, res.data)
        return res.data

    def line(self, ledger, side, amount, **extra):
        return {'ledger': ledger, 'side': side, 'amount': str(amount), **extra}

    def fund_bank(self, amount=500000):
        vid = self.draft('RECEIPT', [self.line(self.bank, 'DR', amount), self.line(self.capital, 'CR', amount)])
        return self.submit(vid)

    def book_purchase(self, ref='SK/0931', taxable=100000):
        tax = Decimal(taxable) * Decimal('0.09')
        total = Decimal(taxable) + tax * 2
        settings = services.get_settings(self.tenant)
        vid = self.draft('PURCHASE', [
            self.line(self.purchase, 'DR', taxable),
            self.line(str(settings.input_cgst_ledger_id), 'DR', tax),
            self.line(str(settings.input_sgst_ledger_id), 'DR', tax),
            self.line(self.vendor, 'CR', total, bill_type='NEW_REF', bill_reference=ref),
        ], reference_number=ref)
        return self.submit(vid)


class SetupTests(FinanceTestBase):

    def test_setup_seeds_chart_of_accounts_and_is_idempotent(self):
        self.assertEqual(AccountGroup.objects.filter(tenant=self.tenant, is_reserved=True).count(), 28)
        settings = services.get_settings(self.tenant)
        self.assertTrue(settings.is_initialized)
        self.assertIsNotNone(settings.input_cgst_ledger)
        res = self.client.post('/api/finance/setup/', {}, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(AccountGroup.objects.filter(tenant=self.tenant).count(), 28)

    def test_employee_cannot_run_setup(self):
        self.as_user(self.employee)
        self.assertEqual(self.client.post('/api/finance/setup/', {}, format='json').status_code, 403)

    def test_ledger_kind_follows_group(self):
        res = self.client.get(f'/api/finance/ledgers/{self.bank}/')
        self.assertEqual(res.data['kind'], 'BANK')
        self.assertEqual(self.client.get(f'/api/finance/ledgers/{self.vendor}/').data['kind'], 'VENDOR')

    def test_other_company_cannot_read_finance_data(self):
        outsider_tenant = Tenant.objects.create(company_name='Other Co', subdomain='other')
        outsider = User.objects.create_user(username='outsider', password='x')
        outsider.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
        TenantUser.objects.create(user=outsider, tenant=outsider_tenant, role='manager')
        self.client.force_authenticate(outsider)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        self.assertEqual(self.client.get('/api/finance/ledgers/').status_code, 403)


class PostingTests(FinanceTestBase):

    def test_purchase_posts_numbered_balanced_entries_and_opens_bill(self):
        data = self.book_purchase()
        self.assertEqual(data['status'], 'POSTED')
        self.assertTrue(data['voucher_number'].startswith('PUR/'))
        self.assertTrue(data['voucher_number'].endswith('/00001'))
        entries = LedgerEntry.objects.filter(voucher_id=data['id'])
        self.assertEqual(sum(e.debit for e in entries), sum(e.credit for e in entries))
        bills = self.client.get(f'/api/finance/ledgers/{self.vendor}/bills/').data
        self.assertEqual(len(bills), 1)
        self.assertEqual(Decimal(str(bills[0]['pending_abs'])), Decimal('118000.00'))

    def test_payment_needs_approval_and_creator_cannot_approve(self):
        self.book_purchase()
        self.fund_bank()
        vid = self.draft('PAYMENT', [
            self.line(self.vendor, 'DR', 118000, bill_type='AGST_REF', bill_reference='SK/0931'),
            self.line(self.bank, 'CR', 118000),
        ], payment_mode='NEFT', instrument_number='UTR123')
        self.assertEqual(self.submit(vid)['status'], 'PENDING_APPROVAL')
        self.assertEqual(self.client.post(f'/api/finance/vouchers/{vid}/approve/').status_code, 403)

        self.as_user(self.manager2)
        res = self.client.post(f'/api/finance/vouchers/{vid}/approve/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'POSTED')
        self.assertEqual(self.client.get(f'/api/finance/ledgers/{self.vendor}/bills/').data, [])

    def test_employee_cannot_approve(self):
        self.book_purchase()
        self.fund_bank()
        vid = self.draft('PAYMENT', [
            self.line(self.vendor, 'DR', 60000, bill_type='AGST_REF', bill_reference='SK/0931'),
            self.line(self.bank, 'CR', 60000),
        ])
        self.submit(vid)
        self.as_user(self.employee)
        self.assertEqual(self.client.post(f'/api/finance/vouchers/{vid}/approve/').status_code, 403)

    def test_settling_more_than_pending_is_rejected(self):
        self.book_purchase()
        self.fund_bank()
        vid = self.draft('PAYMENT', [
            self.line(self.vendor, 'DR', 120000, bill_type='AGST_REF', bill_reference='SK/0931'),
            self.line(self.bank, 'CR', 120000),
        ])
        data = self.submit(vid, expect=400)
        self.assertIn('pending', data['detail'])

    def test_duplicate_supplier_bill_is_blocked(self):
        self.book_purchase('SK/0931')
        vid = self.draft('PURCHASE', [
            self.line(self.purchase, 'DR', 1000),
            self.line(self.vendor, 'CR', 1000, bill_type='NEW_REF', bill_reference='SK/0931'),
        ])
        self.assertIn('already exists', self.submit(vid, expect=400)['detail'])

    def test_unbalanced_voucher_is_rejected(self):
        vid = self.draft('JOURNAL', [self.line(self.rent, 'DR', 1000), self.line(self.capital, 'CR', 900)])
        self.assertIn('does not equal', self.submit(vid, expect=400)['detail'])

    def test_voucher_type_rules(self):
        contra = self.draft('CONTRA', [self.line(self.bank, 'DR', 100), self.line(self.capital, 'CR', 100)])
        self.assertIn('Cash and Bank', self.submit(contra, expect=400)['detail'])
        journal = self.draft('JOURNAL', [self.line(self.rent, 'DR', 100), self.line(self.bank, 'CR', 100)])
        self.assertIn('cannot use Cash or Bank', self.submit(journal, expect=400)['detail'])
        payment = self.draft('PAYMENT', [self.line(self.rent, 'DR', 100), self.line(self.capital, 'CR', 100)])
        self.assertIn('Cash or Bank', self.submit(payment, expect=400)['detail'])

    def test_expense_needs_bill_number(self):
        self.fund_bank()
        vid = self.draft('EXPENSE', [self.line(self.rent, 'DR', 4000), self.line(self.bank, 'CR', 4000)])
        self.assertIn('bill', self.submit(vid, expect=400)['detail'])

    def test_cash_limit_and_negative_cash(self):
        receipt = self.draft('RECEIPT', [self.line(self.cash, 'DR', 50000), self.line(self.capital, 'CR', 50000)])
        self.submit(receipt)
        big_cash = self.draft('PAYMENT', [self.line(self.vendor, 'DR', 15000), self.line(self.cash, 'CR', 15000)])
        self.assertIn('cash limit', self.submit(big_cash, expect=400)['detail'])
        overdraw = self.draft('PAYMENT', [self.line(self.rent, 'DR', 60000), self.line(self.cash, 'CR', 60000)])
        self.assertTrue(any('go negative' in e for e in self.submit(overdraw, expect=400)['errors']))

    def test_numbers_have_no_gaps_when_drafts_are_deleted(self):
        self.fund_bank()
        draft = self.draft('CONTRA', [self.line(self.cash, 'DR', 100), self.line(self.bank, 'CR', 100)])
        self.assertEqual(self.client.delete(f'/api/finance/vouchers/{draft}/').status_code, 204)
        second = self.draft('CONTRA', [self.line(self.cash, 'DR', 200), self.line(self.bank, 'CR', 200)])
        self.assertTrue(self.submit(second)['voucher_number'].endswith('/00001'))

    def test_posted_voucher_cannot_be_edited_or_deleted(self):
        data = self.fund_bank()
        vid = data['id']
        res = self.client.patch(f'/api/finance/vouchers/{vid}/', {'narration': 'changed'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.client.delete(f'/api/finance/vouchers/{vid}/').status_code, 400)
        with self.assertRaises(PermissionError):
            LedgerEntry.objects.filter(voucher_id=vid).first().delete()
        with self.assertRaises(PermissionError):
            LedgerEntry.objects.filter(voucher_id=vid).update(debit=1)

    def test_cancel_posts_reversal_and_restores_balances(self):
        data = self.fund_bank(1000)
        res = self.client.post(f'/api/finance/vouchers/{data["id"]}/cancel/', {'reason': 'Entered twice'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'CANCELLED')
        self.assertEqual(len(res.data['reversals']), 1)
        from .models import Ledger
        self.assertEqual(services.ledger_balance(Ledger.objects.get(id=self.bank)), Decimal('0.00'))

    def test_bill_with_payment_cannot_be_cancelled(self):
        purchase = self.book_purchase()
        self.fund_bank()
        pay = self.draft('PAYMENT', [
            self.line(self.vendor, 'DR', 10000, bill_type='AGST_REF', bill_reference='SK/0931'),
            self.line(self.bank, 'CR', 10000),
        ])
        self.submit(pay)
        res = self.client.post(f'/api/finance/vouchers/{purchase["id"]}/cancel/', {'reason': 'x'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Cancel that voucher first', res.data['detail'])

    def test_closed_period_blocks_posting(self):
        fy = services.get_financial_year(self.tenant, self.today)
        period = fy.periods.get(start_date__lte=self.today, end_date__gte=self.today)
        self.assertEqual(self.client.post(f'/api/finance/periods/{period.id}/close/').status_code, 200)
        vid = self.draft('JOURNAL', [self.line(self.rent, 'DR', 100), self.line(self.capital, 'CR', 100)])
        self.assertIn('closed', self.submit(vid, expect=400)['detail'])


class ReportTests(FinanceTestBase):

    def test_reports_balance(self):
        self.fund_bank(500000)
        self.book_purchase()
        sale = self.draft('SALES', [
            self.line(self.customer, 'DR', 236000, bill_type='NEW_REF', bill_reference='INV/001'),
            self.line(self.sales, 'CR', 200000),
            self.line(str(services.get_settings(self.tenant).output_igst_ledger_id), 'CR', 36000),
        ])
        self.submit(sale)
        self.as_user(self.manager2)
        rent = self.draft('JOURNAL', [self.line(self.rent, 'DR', 25000), self.line(self.capital, 'CR', 25000)])
        self.submit(rent)
        self.as_user(self.manager)
        self.client.post(f'/api/finance/vouchers/{rent}/approve/')

        tb = self.client.get('/api/finance/reports/trial-balance/').data
        self.assertEqual(tb['totals']['closing_dr'], tb['totals']['closing_cr'])
        self.assertEqual(tb['totals']['debit'], tb['totals']['credit'])

        pl = self.client.get('/api/finance/reports/profit-loss/').data
        self.assertEqual(Decimal(pl['gross_profit']), Decimal('100000.00'))
        self.assertEqual(Decimal(pl['net_profit']), Decimal('75000.00'))

        bs = self.client.get('/api/finance/reports/balance-sheet/').data
        self.assertEqual(bs['total_assets'], bs['total_liabilities'])
        self.assertEqual(Decimal(bs['current_period_profit']), Decimal('75000.00'))

        recv = self.client.get('/api/finance/reports/outstanding/?kind=receivable').data
        self.assertEqual(Decimal(recv['summary']['total']), Decimal('236000.00'))
        pay = self.client.get('/api/finance/reports/outstanding/?kind=payable').data
        self.assertEqual(Decimal(pay['summary']['total']), Decimal('118000.00'))

        stmt = self.client.get(f'/api/finance/ledgers/{self.bank}/statement/').data
        self.assertEqual(Decimal(stmt['closing']), Decimal('500000.00'))

        dash = self.client.get('/api/finance/dashboard/').data
        self.assertEqual(Decimal(dash['net_profit']), Decimal('75000.00'))
        # Command-centre extras
        self.assertEqual(len(dash['forecast']['weeks']), 13)
        self.assertTrue(0 <= dash['health']['score'] <= 100)
        self.assertEqual(next(c for c in dash['health']['checks'] if c['key'] == 'tb')['ok'], True)
        self.assertEqual(Decimal(dash['ageing']['receivable']['summary']['total']), Decimal('236000.00'))
        self.assertTrue(dash['briefing'])
        self.assertIn('findings', dash['guardian'])
        self.assertTrue(all(i['days_left'] >= -5 for i in dash['compliance']))

    def test_opening_balances_flow_into_balance_sheet(self):
        from .models import Ledger
        Ledger.objects.filter(id=self.bank).update(opening_balance=Decimal('100000'), opening_side='DR')
        Ledger.objects.filter(id=self.capital).update(opening_balance=Decimal('100000'), opening_side='CR')
        bs = self.client.get('/api/finance/reports/balance-sheet/').data
        self.assertEqual(Decimal(bs['total_assets']), Decimal('100000.00'))
        self.assertEqual(Decimal(bs['opening_difference']), Decimal('0.00'))

    def test_excel_export(self):
        res = self.client.post('/api/finance/reports/export/', {
            'title': 'Trial Balance', 'columns': [{'key': 'name', 'label': 'Ledger'}, {'key': 'amt', 'label': 'Amount', 'type': 'amount'}],
            'rows': [{'name': 'Cash', 'amt': '100.00'}],
        }, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertIn('spreadsheetml', res['Content-Type'])
