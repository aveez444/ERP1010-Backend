# apps/finance/tests_phase3.py
"""
Phase 3 end to end: branches with their own GSTIN and voucher numbers, analysis tags, inventory with
weighted-average costing and the month-end stock journal, cheques and supplier payment runs with bank
files, MT940 / CAMT / folder bank feeds, saved & scheduled reports, group consolidation, API keys and
signed webhooks, two-step login and lock-out, single sign-on, direct e-invoice (sandbox and the NIC
encryption scheme against a fake server) and the mobile home screen.
Run: python manage.py test apps.finance
"""

import base64
import hashlib
import hmac
import json
import os
import tempfile
import threading
from datetime import date, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.core import mail
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant

from . import chain, cheques, feeds, gsp, inventory, report_center, webhooks
from .models import AccountGroup, Ledger, Voucher
from .models_ext import EInvoice
from .models_p3 import (
    ApiKey, Cheque, Dimension, DimensionValue, ReportRun, StockMovement, Webhook, WebhookDelivery,
)
from .services import get_settings
from .tests_phase1 import Phase1Base
from .tests_phase2 import valid_gstin

HO_GSTIN = valid_gstin('27AAACA1234A1Z')
KA_GSTIN = valid_gstin('29AAACA1234A1Z')
CUST_GSTIN = valid_gstin('27AAFCD5555K1Z')


class Phase3Base(Phase1Base):

    def setUp(self):
        super().setUp()
        s = get_settings(self.tenant)
        s.company_gstin = HO_GSTIN
        s.legal_name, s.address_line1, s.city, s.pincode = 'Apocorp Test Pvt Ltd', '1 MG Road', 'Pune', '411001'
        s.save()

    def branch(self, code='BLR', name='Bengaluru', gstin=KA_GSTIN, state='Karnataka', **extra):
        res = self.client.post('/api/finance/branches/', {'code': code, 'name': name, 'gstin': gstin, 'state': state,
                                                          'address_line1': '5 Residency Rd', 'city': 'Bengaluru', 'pincode': '560025', **extra},
                               format='json')
        self.assertEqual(res.status_code, 201, res.data)
        return res.data['id']

    def sale(self, amount, ref, **extra):
        gst = Decimal(amount) * Decimal('0.18')
        s = get_settings(self.tenant)
        vid = self.draft('SALES', [self.line(self.customer, 'DR', Decimal(amount) + gst, bill_type='NEW_REF', bill_reference=ref),
                                   self.line(self.sales, 'CR', amount), self.line(str(s.output_igst_ledger_id), 'CR', gst)],
                         reference_number=ref, **extra)
        return self.submit(vid)


# ─────────────────────────────────────────────────────────────────────────────
class BranchTests(Phase3Base):

    def test_branch_has_own_series_gstin_returns_and_report_scope(self):
        blr = self.branch()
        bad = self.client.post('/api/finance/branches/', {'code': 'MUMB', 'name': 'Mumbai'}, format='json')
        self.assertEqual(bad.status_code, 400)                                       # code longer than 3
        ho = self.sale(10000, 'HO-1')
        br = self.sale(20000, 'BR-1', branch=blr)
        self.assertEqual(ho['voucher_number'][:4], 'SAL/')
        self.assertTrue(br['voucher_number'].startswith('SALBLR/'), br['voucher_number'])
        self.assertLessEqual(len(br['voucher_number']), 16)
        self.assertEqual(br['branch_name'], 'Bengaluru')

        period = f'{self.today:%Y-%m}'
        r_ho = self.client.get(f'/api/finance/gst/GSTR1/?period={period}').data
        r_ka = self.client.get(f'/api/finance/gst/GSTR1/?period={period}&gstin={KA_GSTIN}').data
        self.assertEqual(r_ho['summary']['documents'], 1)
        self.assertEqual(r_ka['summary']['documents'], 1)
        self.assertEqual(r_ka['payload']['gstin'], KA_GSTIN)
        self.assertEqual(len(r_ka['gstins']), 2)
        self.assertEqual(Decimal(self.client.get(f'/api/finance/gst/GSTR3B/?period={period}&gstin={KA_GSTIN}').data['summary']['liability']['igst']),
                         Decimal('3600.00'))
        saved = self.client.post('/api/finance/gst/GSTR1/', {'period': period, 'gstin': KA_GSTIN}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)

        pl = self.client.get(f'/api/finance/reports/profit-loss/?branch={blr}').data
        self.assertEqual(Decimal(pl['net_profit']), Decimal('20000.00'))
        self.assertEqual(pl['scope'], 'Bengaluru')
        self.assertEqual(Decimal(self.client.get('/api/finance/reports/profit-loss/?branch=HO').data['net_profit']), Decimal('10000.00'))
        self.assertTrue(chain.verify(self.tenant)['ok'])

        payload, errors = __import__('apps.finance.gst', fromlist=['x']).einvoice_json(Voucher.objects.get(pk=br['id']))
        self.assertEqual(payload['SellerDtls']['Gstin'], KA_GSTIN)


# ─────────────────────────────────────────────────────────────────────────────
class TagTests(Phase3Base):

    def test_required_tag_and_pnl_by_tag(self):
        dim = Dimension.objects.create(tenant=self.tenant, name='Department', required_for=['EXPENSE'])
        sales_dept = DimensionValue.objects.create(tenant=self.tenant, dimension=dim, name='Sales')
        admin_dept = DimensionValue.objects.create(tenant=self.tenant, dimension=dim, name='Admin')
        self.fund_bank(100000)
        vid = self.draft('PAYMENT', [self.line(self.rent, 'DR', 5000), self.line(self.bank, 'CR', 5000)], entry_meta={'mode': 'account'})
        res = self.client.post(f'/api/finance/vouchers/{vid}/submit/', format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Department', res.data['detail'])

        self.post('PAYMENT', [self.line(self.rent, 'DR', 7000), self.line(self.bank, 'CR', 7000)],
                  tags={str(dim.id): str(admin_dept.id)}, entry_meta={'mode': 'account'})
        self.post('PAYMENT', [self.line(self.rent, 'DR', 3000, tags={str(dim.id): str(sales_dept.id)}), self.line(self.bank, 'CR', 3000)],
                  tags={str(dim.id): str(admin_dept.id)}, entry_meta={'mode': 'account'})
        t = self.client.get(f'/api/finance/tags/pnl/?dimension={dim.id}').data
        self.assertEqual(t['total_expense'][str(admin_dept.id)], Decimal('7000.00'))
        self.assertEqual(t['total_expense'][str(sales_dept.id)], Decimal('3000.00'))
        pl = self.client.get(f'/api/finance/reports/profit-loss/?dimension={dim.id}&value={sales_dept.id}').data
        self.assertEqual(Decimal(pl['net_profit']), Decimal('-3000.00'))
        bad = self.client.post('/api/finance/vouchers/', {'voucher_type': 'JOURNAL', 'voucher_date': str(self.today),
                                                          'tags': {str(dim.id): '00000000-0000-0000-0000-000000000000'},
                                                          'lines': [self.line(self.rent, 'DR', 1), self.line(self.capital, 'CR', 1)]}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertTrue(chain.verify(self.tenant)['ok'])


# ─────────────────────────────────────────────────────────────────────────────
class InventoryTests(Phase3Base):

    def setUp(self):
        super().setUp()
        s = get_settings(self.tenant)
        s.inventory_enabled = True
        s.save()
        self.main = self.client.post('/api/finance/godowns/', {'name': 'Main store'}, format='json').data['id']
        self.yard = self.client.post('/api/finance/godowns/', {'name': 'Yard'}, format='json').data['id']
        res = self.client.post('/api/finance/stock-items/', {'name': 'Steel pipe 2"', 'unit': 'MTR', 'hsn': '7306', 'gst_rate': '18',
                                                             'reorder_level': '50'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.item = res.data['id']

    def invoice(self, vtype, party, ledger, qty, amount, ref, when=None, godown=None):
        side_party, side_item = ('CR', 'DR') if vtype == 'PURCHASE' else ('DR', 'CR')
        meta = {'mode': 'invoice', 'items': [{'ledger': ledger, 'stock_item': self.item, 'godown': godown or self.main, 'qty': str(qty),
                                              'amount': str(amount), 'gst_rate': '0'}]}
        vid = self.draft(vtype, [self.line(ledger, side_item, amount), self.line(party, side_party, amount, bill_type='NEW_REF', bill_reference=ref)],
                         entry_meta=meta, entry_mode='invoice', reference_number=ref, voucher_date=when or str(self.today))
        return self.client.post(f'/api/finance/vouchers/{vid}/submit/', format='json')

    def test_weighted_average_margin_shortfall_block_and_month_end_journal(self):
        d0 = str(max(self.today - timedelta(days=3), self.fy_start))
        self.assertEqual(self.invoice('PURCHASE', self.vendor, self.purchase, 100, 10000, 'P1', d0).status_code, 200)
        self.assertEqual(self.invoice('PURCHASE', self.vendor, self.purchase, 100, 12000, 'P2', d0).status_code, 200)   # avg 110
        r = self.invoice('SALES', self.customer, self.sales, 150, 24000, 'S1')
        self.assertEqual(r.status_code, 200, r.data)
        summ = self.client.get('/api/finance/inventory/summary/').data
        row = summ['rows'][0]
        self.assertEqual((row['closing_qty'], row['closing_value']), (Decimal('50.000'), Decimal('5500.00')))
        self.assertEqual(row['gross_margin'], Decimal('7500.00'))                                  # 24,000 − 150 × 110
        self.assertTrue(row['below_reorder'])

        s = get_settings(self.tenant)
        s.negative_stock_mode = 'BLOCK'
        s.save()
        blocked = self.invoice('SALES', self.customer, self.sales, 60, 9000, 'S2')
        self.assertEqual(blocked.status_code, 400)
        self.assertIn('Only 50', blocked.data['detail'])

        tr = self.client.post('/api/finance/inventory/journals/', {'kind': 'TRANSFER', 'date': str(self.today),
                                                                   'lines': [{'item': self.item, 'godown': self.main, 'to_godown': self.yard, 'qty': '20'}]},
                              format='json')
        self.assertEqual(tr.status_code, 201, tr.data)
        yard = self.client.get(f'/api/finance/inventory/on-hand/?items={self.item}&godown={self.yard}').data
        self.assertEqual(yard[self.item], Decimal('20.000'))

        val = self.client.post('/api/finance/inventory/valuation/', {'as_of': str(self.today)}, format='json')
        self.assertEqual(val.status_code, 200, val.data)
        self.assertEqual((val.data['difference'], val.data['voucher_status']), (Decimal('5500.00'), 'POSTED'))
        again = self.client.get('/api/finance/inventory/valuation/').data
        self.assertEqual(again['difference'], Decimal('0.00'))
        bs = self.client.get('/api/finance/reports/profit-loss/').data
        self.assertEqual(Decimal(bs['gross_profit']), Decimal('7500.00'))                         # sales − (purchases − closing stock)

        sale = Voucher.objects.get(tenant=self.tenant, reference_number='S1', reversal_of__isnull=True)
        self.client.post(f'/api/finance/vouchers/{sale.id}/cancel/', {'reason': 'wrong customer'}, format='json')
        self.assertTrue(StockMovement.objects.filter(voucher=sale, is_cancelled=True).exists())
        self.assertEqual(inventory.on_hand(self.tenant, inventory.StockItem.objects.get(pk=self.item), self.today), Decimal('200'))


# ─────────────────────────────────────────────────────────────────────────────
class ChequeAndPaymentTests(Phase3Base):

    def test_amount_in_words(self):
        self.assertEqual(cheques.amount_in_words(Decimal('123456.70')),
                         'Rupees One Lakh Twenty Three Thousand Four Hundred Fifty Six and Seventy Paise Only')
        self.assertEqual(cheques.amount_in_words(25000000), 'Rupees Two Crore Fifty Lakh Only')

    def test_cheque_register_print_and_positive_pay(self):
        self.fund_bank(300000)
        self.assertEqual(self.client.post('/api/finance/cheques/books/', {'bank': self.bank, 'first_number': '000101', 'last_number': '000150'},
                                          format='json').status_code, 201)
        pay = self.post('PAYMENT', [self.line(self.rent, 'DR', 45000), self.line(self.bank, 'CR', 45000)])
        res = self.client.post('/api/finance/cheques/', {'voucher': pay['id']}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['number'], '000101')
        self.assertIn('Forty Five Thousand', res.data['words'])
        self.assertEqual(Voucher.objects.get(pk=pay['id']).instrument_number, '000101')
        cid = res.data['id']
        self.client.post(f'/api/finance/cheques/{cid}/printed/', format='json')
        self.assertEqual(Cheque.objects.get(pk=cid).status, 'PRINTED')
        dup = self.client.post('/api/finance/cheques/', {'voucher': pay['id']}, format='json')
        self.assertEqual(dup.status_code, 400)
        csv = self.client.get(f'/api/finance/cheques/positive-pay/?bank={self.bank}')
        self.assertIn('000101', csv.content.decode())
        self.client.post(f'/api/finance/vouchers/{pay["id"]}/cancel/', {'reason': 'duplicate'}, format='json')
        self.assertEqual(Cheque.objects.get(pk=cid).status, 'CANCELLED')

    def test_payment_run_makes_vouchers_and_bank_file(self):
        self.fund_bank(500000)
        self.client.patch(f'/api/finance/ledgers/{self.vendor}/', {'account_number': '50100123456789', 'ifsc': 'HDFC0001234'}, format='json')
        self.book_purchase('SK/1', 50000)
        self.book_purchase('SK/2', 20000)
        bills = self.client.get('/api/finance/payments/bills/').data
        self.assertEqual(len(bills['parties'][0]['bills']), 2)
        res = self.client.post('/api/finance/payments/batches/', {'bank': self.bank, 'mode': 'NEFT', 'items': [
            {'party': self.vendor, 'bill_reference': 'SK/1', 'amount': '59000'}, {'party': self.vendor, 'bill_reference': 'SK/2', 'amount': '23600'}]},
            format='json')
        self.assertEqual(res.status_code, 201, res.data)
        bid = res.data['id']
        made = self.client.post(f'/api/finance/payments/batches/{bid}/vouchers/', format='json').data
        self.assertEqual(made['posted'], 2)
        self.assertEqual(Voucher.objects.filter(tenant=self.tenant, voucher_type='PAYMENT', reference_number=made['number']).count(), 1)
        f = self.client.get(f'/api/finance/payments/batches/{bid}/file/')
        text = f.content.decode()
        self.assertIn('50100123456789', text)
        self.assertIn('82600.00', text)
        over = self.client.post('/api/finance/payments/batches/', {'bank': self.bank, 'mode': 'NEFT', 'items': [
            {'party': self.vendor, 'bill_reference': 'SK/1', 'amount': '1'}]}, format='json')
        self.assertEqual(over.status_code, 400)                                                    # bill already paid


# ─────────────────────────────────────────────────────────────────────────────
class BankFeedTests(Phase3Base):

    MT940 = (':20:STMT1\n:25:50100123456789\n:28C:1/1\n:60F:C{d}INR500000,00\n'
             ':61:{d}{md}D20000,00NCHK000123//HDFC1\n:86:CHQ PAID 000123 SHREE KRISHNA\n'
             ':61:{d}{md}C118000,00NTRFUTR998877\n:86:NEFT CR DECCAN PETROCHEM\n:62F:C{d}INR598000,00\n-')

    def test_mt940_camt_and_folder_feed(self):
        d = self.today
        text = self.MT940.format(d=d.strftime('%y%m%d'), md=d.strftime('%m%d'))
        lines, opening, closing = feeds.parse_mt940(text)
        self.assertEqual((len(lines), lines[0]['withdrawal'], lines[1]['deposit'], lines[0]['reference'], lines[1]['reference']),
                         (2, Decimal('20000.00'), Decimal('118000.00'), '000123', 'UTR998877'))
        self.assertEqual(lines[-1]['balance'], Decimal('598000.00'))
        camt = f'''<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt>
          <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="INR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd></Bal>
          <Ntry><Amt Ccy="INR">250.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><BookgDt><Dt>{d}</Dt></BookgDt><AcctSvcrRef>R1</AcctSvcrRef>
          <NtryDtls><TxDtls><RmtInf><Ustrd>BANK CHARGES</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry></Stmt></BkToCstmrStmt></Document>'''.encode()
        c_lines, c_open, _ = feeds.parse_camt053(camt)
        self.assertEqual((c_lines[0]['withdrawal'], c_lines[0]['description'], c_lines[0]['balance']), (Decimal('250.00'), 'BANK CHARGES', Decimal('750.00')))

        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, 'hdfc.sta'), 'w') as fh:
                fh.write(text)
            res = self.client.post('/api/finance/bank-feeds/', {'bank_ledger': self.bank, 'source': 'FOLDER', 'folder_path': folder}, format='json')
            self.assertEqual(res.status_code, 201, res.data)
            first = self.client.post(f'/api/finance/bank-feeds/{res.data["id"]}/check/', format='json').data
            self.assertEqual(first['files'][0]['status'], 'IMPORTED', first)
            second = self.client.post(f'/api/finance/bank-feeds/{res.data["id"]}/check/', format='json').data
            self.assertEqual(second['files'], [])                                               # same file is not read twice
            self.assertIn('No new', second['last_status'])


# ─────────────────────────────────────────────────────────────────────────────
class ReportCentreTests(Phase3Base):

    def test_every_report_runs_and_schedules_save_or_mail(self):
        self.fund_bank(100000)
        self.sale(10000, 'R1')
        dim = Dimension.objects.create(tenant=self.tenant, name='Project')
        for key in report_center.REPORTS:
            params = {'dimension': str(dim.id)} if key == 'tag_pnl' else {'period': 'this_fy'}
            title, subtitle, cols, rows = report_center.run_report(self.tenant, key, params)
            self.assertTrue(report_center.to_xlsx(title, subtitle, cols, rows).startswith(b'PK'), key)
        a, b = report_center.resolve_period({'period': 'last_month'}, date(2026, 10, 15))
        self.assertEqual((a, b), (date(2026, 9, 1), date(2026, 9, 30)))

        saved = self.client.post('/api/finance/report-center/saved/', {'name': 'Weekly TB', 'report': 'trial_balance',
                                                                        'params': {'period': 'this_month'}}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        sched = self.client.post('/api/finance/report-center/schedules/', {'saved_report': saved.data['id'], 'frequency': 'WEEKLY',
                                                                            'weekday': 0, 'hour': 9, 'recipients': 'cfo@example.com'}, format='json')
        self.assertEqual(sched.status_code, 201, sched.data)
        self.assertEqual(timezone.localtime(timezone.datetime.fromisoformat(str(sched.data['next_run_at']).replace('Z', '+00:00'))).weekday(), 0)
        now = self.client.post(f'/api/finance/report-center/schedules/{sched.data["id"]}/send-now/', format='json').data
        self.assertEqual(now['status'], 'SAVED')                                                  # no e-mail server in tests
        with override_settings(EMAIL_HOST='smtp.test', EMAIL_HOST_USER='x@test', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            self.client.post(f'/api/finance/report-center/schedules/{sched.data["id"]}/send-now/', format='json')
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].attachments[0][0].endswith('.xlsx'), True)
        self.assertEqual(ReportRun.objects.filter(tenant=self.tenant).count(), 2)
        dl = self.client.get(f'/api/finance/report-center/saved/{saved.data["id"]}/download/')
        self.assertEqual(dl.status_code, 200)


# ─────────────────────────────────────────────────────────────────────────────
class ConsolidationTests(Phase3Base):

    def test_group_accounts_eliminate_intercompany_and_compute_goodwill_and_nci(self):
        # Subsidiary company with its own login, set up and capitalised with 1,00,000
        sub = Tenant.objects.create(company_name='Apocorp Sub', subdomain='aposub')
        boss = User.objects.create_user('subadmin', password='x')
        boss.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
        TenantUser.objects.create(user=boss, tenant=sub, role='manager')
        self.client.force_authenticate(boss)
        self.client.credentials(HTTP_X_TENANT_ID=str(sub.id))
        self.client.post('/api/finance/setup/', {'company_state': 'Maharashtra'}, format='json')
        g = lambda name: str(AccountGroup.objects.get(tenant=sub, name=name).id)
        mk = lambda name, grp: self.client.post('/api/finance/ledgers/', {'name': name, 'group': g(grp)}, format='json').data['id']
        sbank, scap, sloan = mk('Sub Bank', 'Bank Accounts'), mk('Share Capital', 'Capital Account'), mk('Loan from Parent', 'Unsecured Loans')
        from .models import ApprovalRule
        ApprovalRule.objects.filter(tenant=sub).update(is_active=False)
        for lines in ([self.line(sbank, 'DR', 100000), self.line(scap, 'CR', 100000)],
                      [self.line(sbank, 'DR', 30000), self.line(sloan, 'CR', 30000)]):
            vid = self.client.post('/api/finance/vouchers/', {'voucher_type': 'RECEIPT', 'voucher_date': str(self.today), 'lines': lines},
                                   format='json').data['id']
            self.assertEqual(self.client.post(f'/api/finance/vouchers/{vid}/submit/', format='json').status_code, 200)
        code = self.client.post('/api/finance/consolidation/link-code/', format='json').data['code']

        # Parent invests 80,000 for 80% and lends 30,000
        self.as_user(self.manager)
        self.fund_bank(500000)
        inv = self.ledger('Investment in Apocorp Sub', 'Investments')
        loan = self.ledger('Loan to Apocorp Sub', 'Loans & Advances (Asset)')
        self.post('PAYMENT', [self.line(inv, 'DR', 80000), self.line(self.bank, 'CR', 80000)])
        self.post('PAYMENT', [self.line(loan, 'DR', 30000), self.line(self.bank, 'CR', 30000)])
        grp = self.client.post('/api/finance/consolidation/groups/', {'name': 'Apocorp Group'}, format='json').data
        bad = self.client.post(f'/api/finance/consolidation/groups/{grp["id"]}/members/', {'code': 'GRP-NOPE', 'ownership_pct': 80}, format='json')
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post(f'/api/finance/consolidation/groups/{grp["id"]}/members/',
                              {'code': code, 'ownership_pct': '80', 'acquired_on': str(self.today), 'investment_ledger': inv}, format='json')
        self.assertEqual(ok.status_code, 200, ok.data)
        for ledger, cp in ((loan, sub.id), (sloan, self.tenant.id)):
            r = self.client.post(f'/api/finance/consolidation/groups/{grp["id"]}/intercompany/', {'ledger': ledger, 'counterparty': str(cp)}, format='json')
            self.assertEqual(r.status_code, 200, r.data)
        data = self.client.get(f'/api/finance/consolidation/groups/{grp["id"]}/report/').data
        bs = data['balance_sheet']
        self.assertEqual(bs['total_assets'], bs['total_liabilities'])
        rows = {r['label']: r for r in bs['rows']}
        self.assertNotIn('Goodwill on consolidation', rows)                                   # 80,000 − 80% × 1,00,000 = 0
        self.assertEqual(rows['Non-controlling interest']['total'], Decimal('20000.00'))
        self.assertTrue(all(c['ok'] for c in data['checks']), data['checks'])
        # Group assets: parent bank 3,90,000 + sub bank 1,30,000 (loan and investment eliminated)
        self.assertEqual(bs['total_assets'], Decimal('520000.00'))
        xl = self.client.get(f'/api/finance/consolidation/groups/{grp["id"]}/report/?download=1')
        self.assertEqual(xl.status_code, 200)


# ─────────────────────────────────────────────────────────────────────────────
class _Hook(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        _Hook.received.append((self.headers, body))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'ok')

    def log_message(self, *a):
        pass


class ApiAndWebhookTests(Phase3Base):

    def test_api_key_works_without_tenant_header_and_can_be_revoked(self):
        from .models_ext import FinanceRole
        role = FinanceRole.objects.get(tenant=self.tenant, name='Accountant')
        res = self.client.post('/api/finance/developer/keys/', {'name': 'Website', 'role': str(role.id)}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        raw = res.data['key']
        self.assertFalse(ApiKey.objects.filter(key_hash=raw).exists())                       # only the hash is kept
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'ApiKey {raw}')
        led = self.client.get('/api/finance/ledgers/lookup/')
        self.assertEqual(led.status_code, 200, getattr(led, 'data', None))
        self.assertEqual(self.client.post('/api/finance/settings/', {}, format='json').status_code, 405)
        self.assertEqual(self.client.patch('/api/finance/settings/', {'cash_payment_limit': 1}, format='json').status_code, 403)
        self.assertNotIn('api-', str(self.client.get('/api/finance/access/members/').data))
        ApiKey.objects.filter(prefix=raw.split('_')[1]).update(is_active=False)
        self.assertEqual(self.client.get('/api/finance/ledgers/lookup/').status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION='ApiKey apf_nothere_xxx')
        self.assertEqual(self.client.get('/api/finance/ledgers/lookup/').status_code, 401)

    def test_webhook_is_signed_and_delivered(self):
        server = HTTPServer(('127.0.0.1', 0), _Hook)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            res = self.client.post('/api/finance/webhooks/', {'name': 'ERP', 'url': f'http://127.0.0.1:{server.server_port}/hook',
                                                              'events': ['voucher.posted']}, format='json')
            self.assertEqual(res.status_code, 201, res.data)
            secret = res.data['secret']
            self.assertEqual(self.client.post('/api/finance/webhooks/', {'name': 'x', 'url': 'http://example.com/h', 'events': ['test']},
                                              format='json').status_code, 400)            # plain http only for localhost
            with self.captureOnCommitCallbacks(execute=False):
                self.fund_bank(1000)
            d = WebhookDelivery.objects.get(webhook_id=res.data['id'])
            webhooks.deliver(d)
            self.assertEqual(d.status, 'SENT')
            headers, body = _Hook.received[-1]
            expected = 'sha256=' + hmac.new(secret.encode(), f'{headers["X-ApoCorp-Timestamp"]}.{body.decode()}'.encode(), hashlib.sha256).hexdigest()
            self.assertEqual(headers['X-ApoCorp-Signature'], expected)
            self.assertEqual(json.loads(body)['event'], 'voucher.posted')
            test = self.client.post(f'/api/finance/webhooks/{res.data["id"]}/test/', format='json').data
            self.assertEqual(test['status'], 'SENT')
        finally:
            server.shutdown()
        bad = Webhook.objects.create(tenant=self.tenant, name='down', url='http://127.0.0.1:9/x', events=['test'], secret='s')
        d = webhooks.send_test(bad)
        self.assertEqual((d.status, d.attempts), ('PENDING', 1))
        self.assertIsNotNone(d.next_attempt_at)


# ─────────────────────────────────────────────────────────────────────────────
# LoginSecurityTests (2-step login / SSO) belong to the standalone Finance login, not the ERP build.


class EInvoiceTests(Phase3Base):

    def setUp(self):
        super().setUp()
        Ledger.objects.filter(pk=self.customer).update(gstin=CUST_GSTIN, state='Maharashtra', address='Plot 4, MIDC', pincode='411019')
        self.sale_id = self.sale_with_items()

    def sale_with_items(self):
        s = get_settings(self.tenant)
        meta = {'mode': 'invoice', 'interState': False, 'items': [{'ledger': self.sales, 'description': 'Pipes', 'hsn': '7306', 'qty': '10',
                                                                   'unit': 'MTR', 'rate': '1000', 'amount': '10000', 'gst_rate': '18'}]}
        vid = self.draft('SALES', [self.line(self.customer, 'DR', 11800, bill_type='NEW_REF', bill_reference='INV-7'),
                                   self.line(self.sales, 'CR', 10000), self.line(str(s.output_cgst_ledger_id), 'CR', 900),
                                   self.line(str(s.output_sgst_ledger_id), 'CR', 900)], entry_meta=meta, reference_number='INV-7')
        return self.submit(vid)['id']

    def test_sandbox_irn_qr_eway_and_cancel(self):
        off = self.client.post(f'/api/finance/gsp/{self.sale_id}/irn/', format='json')
        self.assertEqual(off.status_code, 400)                                          # switched off by default
        s = get_settings(self.tenant)
        s.gsp_mode = 'SANDBOX'
        s.save()
        res = self.client.post(f'/api/finance/gsp/{self.sale_id}/irn/', format='json')
        self.assertEqual(res.status_code, 200, res.data)
        fy = f'{self.fy_start.year}-{str(self.fy_start.year + 1)[2:]}'
        self.assertEqual(res.data['irn'], gsp.irn_for(HO_GSTIN, fy, 'INV', 'INV-7'))
        self.assertTrue(res.data['qr'].startswith('data:image/png'))
        twice = self.client.post(f'/api/finance/gsp/{self.sale_id}/irn/', format='json')
        self.assertEqual(twice.status_code, 400)
        ewb = self.client.post(f'/api/finance/gsp/{self.sale_id}/eway/', {'distance_km': 450, 'vehicle_number': 'MH12 AB 1234'}, format='json')
        self.assertEqual(ewb.status_code, 200, ewb.data)
        self.assertEqual(len(ewb.data['ewb_number']), 12)
        cancel = self.client.post(f'/api/finance/gsp/{self.sale_id}/cancel/', {'reason': '2', 'remark': 'Wrong rate'}, format='json')
        self.assertEqual(cancel.status_code, 200, cancel.data)
        self.assertTrue(EInvoice.objects.get(voucher_id=self.sale_id).is_cancelled)

    def test_live_client_speaks_the_nic_encryption_scheme(self):
        """A fake e-invoice server with its own RSA key checks every encrypted step."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        sek = os.urandom(32)
        seen = {}

        def server(method, url, headers, body):
            if url.endswith('/auth'):
                login = json.loads(private.decrypt(base64.b64decode(body['Data']), padding.PKCS1v15()))
                seen['login'] = login
                app_key = base64.b64decode(login['AppKey'])
                return 200, {'Status': 1, 'Data': {'AuthToken': 'TOKEN1', 'Sek': base64.b64encode(gsp._aes_encrypt(app_key, sek)).decode(),
                                                   'TokenExpiry': (timezone.localtime() + timedelta(hours=6)).strftime('%Y-%m-%d %H:%M:%S')}}
            assert headers['AuthToken'] == 'TOKEN1' and headers['user_name'] == 'apiuser'
            invoice = json.loads(gsp._aes_decrypt(sek, base64.b64decode(body['Data'])))
            seen['invoice'] = invoice
            reply = {'AckNo': 112610000000123, 'AckDt': timezone.localtime().strftime('%Y-%m-%d %H:%M:%S'), 'Irn': 'a' * 64,
                     'SignedQRCode': 'eyJhbGciOi.signed.qr', 'Status': 'ACT'}
            return 200, {'Status': 1, 'Data': base64.b64encode(gsp._aes_encrypt(sek, json.dumps(reply).encode())).decode()}

        s = get_settings(self.tenant)
        s.gsp_mode = 'LIVE'
        s.save()
        env = {'GSP_BASE_URL': 'https://fake-nic', 'GSP_CLIENT_ID': 'cid', 'GSP_CLIENT_SECRET': 'cs', 'EINV_USERNAME': 'apiuser',
               'EINV_PASSWORD': 'pw', 'EINV_PUBLIC_KEY': pem.decode()}
        with mock.patch.dict(os.environ, env):
            obj, mode = gsp.generate_irn(Voucher.objects.get(pk=self.sale_id), self.manager, http=server)
        self.assertEqual((mode, obj.irn, obj.ack_number), ('LIVE', 'a' * 64, '112610000000123'))
        self.assertEqual(seen['login']['UserName'], 'apiuser')
        self.assertEqual(seen['invoice']['DocDtls']['No'], 'INV-7')
        self.assertEqual(seen['invoice']['ValDtls']['TotInvVal'], 11800.0)

    def credit_note(self, ref, against=None):
        s = get_settings(self.tenant)
        meta = {'mode': 'invoice', 'interState': False, 'items': [{'ledger': self.sales, 'description': 'Pipes returned', 'hsn': '7306', 'qty': '1',
                                                                   'unit': 'MTR', 'rate': '1000', 'amount': '1000', 'gst_rate': '18'}]}
        bill = {'bill_type': 'AGST_REF', 'bill_reference': against} if against else {'bill_type': 'ON_ACCOUNT'}
        vid = self.draft('CREDIT_NOTE', [self.line(self.customer, 'CR', 1180, **bill), self.line(self.sales, 'DR', 1000),
                                         self.line(str(s.output_cgst_ledger_id), 'DR', 90), self.line(str(s.output_sgst_ledger_id), 'DR', 90)],
                         entry_meta=meta, reference_number=ref)
        return self.submit(vid)['id']

    def test_credit_note_is_a_crn_with_the_original_invoice(self):
        cn = self.credit_note('CN-1', against='INV-7')
        data = self.client.get(f'/api/finance/gst/einvoice/{cn}/').data
        self.assertEqual(data['errors'], [])
        self.assertEqual(data['payload']['DocDtls']['Typ'], 'CRN')
        sale = Voucher.objects.get(pk=self.sale_id)
        self.assertEqual(data['payload']['RefDtls'], {'PrecDocDtls': [{'InvNo': 'INV-7', 'InvDt': sale.voucher_date.strftime('%d/%m/%Y')}]})
        on_account = self.client.get(f'/api/finance/gst/einvoice/{self.credit_note("CN-2")}/').data
        self.assertNotIn('RefDtls', on_account['payload'])                              # nothing to point to: optional on the portal

        s = get_settings(self.tenant)
        s.gsp_mode = 'SANDBOX'
        s.save()
        res = self.client.post(f'/api/finance/gsp/{cn}/irn/', format='json')
        self.assertEqual(res.status_code, 200, res.data)
        fy = f'{self.fy_start.year}-{str(self.fy_start.year + 1)[2:]}'
        self.assertEqual(res.data['irn'], gsp.irn_for(HO_GSTIN, fy, 'CRN', 'CN-1'))
        self.assertEqual(EInvoice.objects.get(voucher_id=cn).payload['RefDtls']['PrecDocDtls'][0]['InvNo'], 'INV-7')

    def test_supplier_debit_note_is_never_e_invoiced(self):
        s = get_settings(self.tenant)
        self.submit(self.draft('PURCHASE', [self.line(self.vendor, 'CR', 11800, bill_type='NEW_REF', bill_reference='SK/1'),
                                            self.line(self.purchase, 'DR', 10000), self.line(str(s.input_cgst_ledger_id), 'DR', 900),
                                            self.line(str(s.input_sgst_ledger_id), 'DR', 900)], reference_number='SK/1'))
        dn = self.submit(self.draft('DEBIT_NOTE', [self.line(self.vendor, 'DR', 1180, bill_type='AGST_REF', bill_reference='SK/1'),
                                                   self.line(self.purchase, 'CR', 1000), self.line(str(s.input_cgst_ledger_id), 'CR', 90),
                                                   self.line(str(s.input_sgst_ledger_id), 'CR', 90)], reference_number='DN-1'))['id']
        data = self.client.get(f'/api/finance/gst/einvoice/{dn}/').data
        self.assertIn("A debit note to a supplier is not e-invoiced — the supplier's credit note is the GST document.", data['errors'])
        self.assertEqual(self.client.get(f'/api/finance/gst/einvoice/{dn}/?download=1').status_code, 400)
        self.assertEqual(self.client.post(f'/api/finance/gst/einvoice/{dn}/', {'irn': 'b' * 64}, format='json').status_code, 400)
        s.gsp_mode = 'SANDBOX'
        s.save()
        self.assertEqual(self.client.post(f'/api/finance/gsp/{dn}/irn/', format='json').status_code, 400)
        self.assertFalse(EInvoice.objects.filter(voucher_id=dn).exists())
        period = self.today.strftime('%Y-%m')
        listed = lambda: {r['id'] for r in self.client.get(f'/api/finance/gst/invoices/?period={period}').data}
        self.assertNotIn(dn, listed())

        # One e-invoiced before the block stays visible, and its IRN can still be recorded as cancelled.
        EInvoice.objects.create(tenant=self.tenant, voucher_id=dn, irn='b' * 64, created_by=self.manager)
        self.assertIn(dn, listed())
        res = self.client.post(f'/api/finance/gst/einvoice/{dn}/', {'is_cancelled': True}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(EInvoice.objects.get(voucher_id=dn).is_cancelled)
        self.assertEqual(EInvoice.objects.get(voucher_id=dn).payload, {})                # the old record is not rewritten as an invoice


# ─────────────────────────────────────────────────────────────────────────────
class MobileTests(Phase3Base):

    def test_mobile_home_shows_cash_and_approvals(self):
        self.fund_bank(50000)
        from .models import ApprovalRule
        ApprovalRule.objects.filter(tenant=self.tenant, voucher_type='PAYMENT').update(is_active=True, min_amount=0)
        self.as_user(self.employee)
        vid = self.draft('PAYMENT', [self.line(self.rent, 'DR', 4000), self.line(self.bank, 'CR', 4000)])
        self.submit(vid)
        self.as_user(self.manager)
        home = self.client.get('/api/finance/mobile/home/').data
        self.assertEqual(home['cash_total'], Decimal('50000.00'))
        self.assertEqual(len(home['approvals']), 1)
        self.assertEqual(home['approvals'][0]['amount'], Decimal('4000.00'))
