# apps/finance/tests_phase1.py
"""
Phase 1 features end to end: banking, recurring & reversing entries, budgets, fixed assets,
TDS/TCS, GST, statutory statements, foreign currency, roles & approvals, import, backups.
Run: python manage.py test apps.finance
"""

import io
import json
import tempfile
import zipfile
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from apps.accounts.models import TenantUser

from . import access, assets, backup, banking, budgets, forex, gst, schedules, statements, tds
from .models import ApprovalRule, LedgerEntry, Voucher
from .models_ext import (
    ApprovalLevel, BankClearing, Budget, BudgetLine, Currency, ExchangeRate, FinanceRole, FixedAsset, TdsEntry, TdsSection,
)
from .services import get_settings
from .tests import FinanceTestBase


class Phase1Base(FinanceTestBase):

    def setUp(self):
        super().setUp()
        self.s = get_settings(self.tenant)
        # Keep the approval queue out of the way unless a test is about approvals.
        ApprovalRule.objects.filter(tenant=self.tenant).update(is_active=False)
        self.fy_start = date(self.today.year if self.today.month >= 4 else self.today.year - 1, 4, 1)

    def d(self, days_ago=0):
        return str(self.today - timedelta(days=days_ago))

    def post(self, vtype, lines, when=None, **extra):
        vid = self.draft(vtype, lines, voucher_date=when or str(self.today), **extra)
        return self.submit(vid)


# ─────────────────────────────────────────────────────────────────────────────
class BankingTests(Phase1Base):

    CSV = """HDFC BANK LTD
Statement of account
Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance
{d1},NEFT CR-DECCAN PETROCHEM-UTR998877,UTR998877,{d1},,"1,18,000.00","6,18,000.00"
{d2},CHQ PAID-000123-SHREE KRISHNA,000123,{d2},"20,000.00",,"5,98,000.00"
{d2},BANK CHARGES GST,,{d2},590.00,,"5,97,410.00"
"""

    def _statement(self):
        d1 = (self.today - timedelta(days=2)).strftime('%d/%m/%Y')
        d2 = (self.today - timedelta(days=1)).strftime('%d/%m/%Y')
        return SimpleUploadedFile('hdfc.csv', self.CSV.format(d1=d1, d2=d2).encode(), content_type='text/csv')

    def _books(self):
        self.fund_bank(500000)
        self.post('RECEIPT', [self.line(self.bank, 'DR', 118000), self.line(self.customer, 'CR', 118000, bill_type='ON_ACCOUNT')],
                  when=self.d(3), instrument_number='UTR998877', payment_mode='NEFT')
        self.post('PAYMENT', [self.line(self.vendor, 'DR', 20000, bill_type='ON_ACCOUNT'), self.line(self.bank, 'CR', 20000)],
                  when=self.d(4), instrument_number='000123', payment_mode='CHEQUE')

    def test_import_auto_match_and_brs(self):
        self._books()
        res = self.client.post('/api/finance/banking/import/', {'bank_ledger': self.bank, 'file': self._statement()}, format='multipart')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['lines'], 3)
        self.assertEqual(res.data['auto_matched'], 2)          # receipt + cheque; bank charges not in books

        again = self.client.post('/api/finance/banking/import/', {'bank_ledger': self.bank, 'file': self._statement()}, format='multipart')
        self.assertEqual(again.data['lines'], 0)
        self.assertEqual(again.data['duplicates_skipped'], 3)

        brs = self.client.get(f'/api/finance/banking/brs/?bank_ledger={self.bank}').data
        self.assertEqual(Decimal(brs['total_debits_in_bank_only']), Decimal('590.00'))
        # The opening capital receipt is not on this statement → deposit not yet credited in the BRS.
        self.assertEqual(Decimal(brs['total_deposits_not_credited']), Decimal('500000.00'))

        charges = self.ledger_by_name('Bank Charges')
        line = next(l for l in self.client.get(f'/api/finance/banking/{self.bank}/workspace/').data['lines'] if l['status'] == 'UNMATCHED')
        booked = self.client.post(f'/api/finance/banking/lines/{line["id"]}/book/', {'ledger': charges}, format='json')
        self.assertEqual(booked.status_code, 200, booked.data)
        self.assertEqual(booked.data['line']['status'], 'MATCHED')
        brs = self.client.get(f'/api/finance/banking/brs/?bank_ledger={self.bank}').data
        self.assertEqual(Decimal(brs['total_debits_in_bank_only']), Decimal('0'))

    def test_manual_bank_date_and_unmatch(self):
        self._books()
        entry = LedgerEntry.objects.filter(ledger_id=self.bank, credit=20000).first()
        res = self.client.post(f'/api/finance/banking/entries/{entry.id}/bank-date/', {'bank_date': self.d(0)}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(BankClearing.objects.filter(ledger_entry=entry).exists())
        self.client.post(f'/api/finance/banking/entries/{entry.id}/bank-date/', {'bank_date': None}, format='json')
        self.assertFalse(BankClearing.objects.filter(ledger_entry=entry).exists())

    def test_parses_single_amount_column_with_drcr(self):
        csv = f'Txn Date,Description,Amount,Dr/Cr,Balance\n{self.today:%d-%b-%Y},SALARY,"25,000.00",DR,"75,000.00"\n'
        parsed = banking.parse_statement(SimpleUploadedFile('x.csv', csv.encode()))
        self.assertEqual(parsed['lines'][0]['withdrawal'], Decimal('25000.00'))


# ─────────────────────────────────────────────────────────────────────────────
class RecurringTests(Phase1Base):

    def test_monthly_schedule_catches_up_and_auto_reverses(self):
        self.fund_bank(500000)
        start = self.fy_start + timedelta(days=4)                 # 5 April
        res = self.client.post('/api/finance/recurring/', {
            'name': 'Office rent', 'voucher_type': 'PAYMENT', 'frequency': 'MONTHLY', 'day_of_month': 5,
            'start_date': str(start), 'narration': 'Monthly rent',
            'lines': [self.line(self.rent, 'DR', 25000), self.line(self.bank, 'CR', 25000)],
        }, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        out = self.client.post('/api/finance/recurring/run/', format='json').data
        months = (self.today.year - start.year) * 12 + self.today.month - start.month + (1 if self.today.day >= 5 else 0)
        self.assertEqual(len(out['generated']), months)
        self.assertTrue(all(r['status'] == 'POSTED' for r in out['generated']))
        self.assertEqual(self.client.post('/api/finance/recurring/run/', format='json').data['generated'], [])

        # Accrual journal that reverses itself on the 1st of next month
        prov = self.ledger('Provision for Audit Fee', 'Provisions')
        audit_fee = self.ledger('Audit Fees', 'Indirect Expenses')
        month_end = date(self.today.year, self.today.month, 1) - timedelta(days=1)
        v = self.post('JOURNAL', [self.line(audit_fee, 'DR', 50000), self.line(prov, 'CR', 50000)],
                      when=str(month_end), auto_reverse_date=str(month_end + timedelta(days=1)))
        self.assertEqual(v['status'], 'POSTED')
        out = schedules.run_due(self.tenant)
        self.assertEqual(len(out['reversed']), 1)
        from .services import ledger_balance
        from .models import Ledger
        self.assertEqual(ledger_balance(Ledger.objects.get(pk=prov)), Decimal('0.00'))


# ─────────────────────────────────────────────────────────────────────────────
class BudgetTests(Phase1Base):

    def test_budget_vs_actual(self):
        self.fund_bank()
        self.post('PAYMENT', [self.line(self.rent, 'DR', 30000), self.line(self.bank, 'CR', 30000)])
        fy = self.s.tenant.financialyear_objects.get(start_date=self.fy_start)
        b = self.client.post('/api/finance/budgets/', {'name': 'Main', 'financial_year': str(fy.id)}, format='json')
        self.assertEqual(b.status_code, 201, b.data)
        res = self.client.put(f'/api/finance/budgets/{b.data["id"]}/lines/', {'lines': [{'ledger': self.rent, 'amounts': [20000] * 12}]}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        r = self.client.get(f'/api/finance/budgets/{b.data["id"]}/report/').data
        row = r['rows'][0]
        months = r['upto_month'] + 1
        self.assertEqual(Decimal(row['budget_ytd']), Decimal(20000 * months))
        self.assertEqual(Decimal(row['actual_ytd']), Decimal('30000'))
        self.assertEqual(Decimal(row['variance_ytd']), Decimal(20000 * months - 30000))


# ─────────────────────────────────────────────────────────────────────────────
class FixedAssetTests(Phase1Base):

    def test_slm_depreciation_run_and_disposal(self):
        self.client.post('/api/finance/asset-categories/defaults/', format='json')
        cat = self.client.get('/api/finance/asset-categories/').data
        pm = next(c for c in cat if c['name'] == 'Plant & Machinery')          # 15-year life, 5% residual
        put = self.fy_start
        res = self.client.post('/api/finance/assets/', {'name': 'CNC lathe', 'category': pm['id'], 'purchase_date': str(put),
                                                        'put_to_use_date': str(put), 'cost': '180000'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data['residual_value']), Decimal('9000.00'))
        first_month_end = assets.month_end(put)
        run = self.client.post('/api/finance/assets/run-depreciation/', {'period_end': str(first_month_end)}, format='json')
        self.assertEqual(run.status_code, 200, run.data)
        self.assertEqual(Decimal(run.data['total']), Decimal('950.00'))                # (180000-9000)/180 months
        self.assertEqual(run.data['voucher_status'], 'POSTED')
        again = self.client.post('/api/finance/assets/run-depreciation/', {'period_end': str(first_month_end)}, format='json')
        self.assertEqual(again.status_code, 400)

        # An asset put to use mid-month is charged for the days it was used in that first month.
        mid = put + timedelta(days=45)                                                   # 16 May
        self.client.post('/api/finance/assets/', {'name': 'Compressor', 'category': pm['id'], 'purchase_date': str(mid),
                                                  'put_to_use_date': str(mid), 'cost': '180000'}, format='json')
        comp = FixedAsset.objects.get(tenant=self.tenant, name='Compressor')
        first = assets.plan(comp, assets.month_end(mid))
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['amount'], (Decimal('950') * 16 / 31).quantize(Decimal('0.01')))

        # Dispose next month for ₹1,50,000 into the bank: WDV 179,050 → loss 29,050
        asset = FixedAsset.objects.get(tenant=self.tenant, name='CNC lathe')
        disp = self.client.post(f'/api/finance/assets/{asset.id}/dispose/', {
            'date': str(first_month_end + timedelta(days=10)), 'sale_amount': '150000', 'proceeds_ledger': self.bank}, format='json')
        self.assertEqual(disp.status_code, 200, disp.data)
        self.assertEqual(Decimal(str(disp.data['profit_or_loss'])), Decimal('-29050.00'))
        reg = self.client.get('/api/finance/assets/register/').data
        self.assertEqual(next(r for r in reg['rows'] if r['name'] == 'CNC lathe')['status'], 'DISPOSED')


# ─────────────────────────────────────────────────────────────────────────────
class TdsTests(Phase1Base):

    def test_threshold_rate_record_and_late_challan(self):
        self.client.get('/api/finance/tds-sections/')                                   # seeds sections
        sec = TdsSection.objects.get(tenant=self.tenant, code='194C')
        self.client.patch(f'/api/finance/ledgers/{self.vendor}/', {'pan': 'AAACS1234K', 'tds_section': str(sec.id)}, format='json')
        c = self.client.get(f'/api/finance/tds/compute/?party={self.vendor}&section={sec.id}&amount=25000').data
        self.assertFalse(c['applicable'])                                                 # below ₹30,000 single limit
        c = self.client.get(f'/api/finance/tds/compute/?party={self.vendor}&section={sec.id}&amount=50000').data
        self.assertTrue(c['applicable'])
        self.assertEqual(Decimal(c['rate']), Decimal('2'))                                # company (4th PAN letter C)
        self.assertEqual(Decimal(c['tds']), Decimal('1000.00'))

        tds_ledger = str(self.s.tds_payable_ledger_id)
        vid = self.draft('PURCHASE', [self.line(self.purchase, 'DR', 50000), self.line(tds_ledger, 'CR', 1000),
                                      self.line(self.vendor, 'CR', 49000, bill_type='NEW_REF', bill_reference='JW-1')],
                         reference_number='JW-1', entry_meta={'mode': 'invoice', 'tds': {'enabled': True, 'section': str(sec.id), 'rate': '2', 'base': '50000'},
                                                              'items': [{'ledger': self.purchase, 'amount': '50000', 'gst_rate': '0'}]})
        self.submit(vid)
        e = TdsEntry.objects.get(voucher_id=vid)
        self.assertEqual((e.section.code, e.amount, e.base_amount), ('194C', Decimal('1000.00'), Decimal('50000.00')))

        month = self.today.replace(day=1)
        pending = self.client.get('/api/finance/tds/pending/').data
        self.assertEqual(Decimal(pending[0]['tax']), Decimal('1000.00'))
        late = tds.due_date(month) + timedelta(days=40)                                   # 2 months (or part) late
        self.fund_bank()
        res = self.client.post('/api/finance/tds/challans/', {'month': f'{month:%Y-%m}', 'deposit_date': str(late), 'challan_number': '00123',
                                                              'bsr_code': '0510308', 'bank_ledger': self.bank,
                                                              'interest_ledger': self.ledger('Interest on TDS', 'Indirect Expenses')}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        months = tds.months_or_part(self.today, late)
        self.assertEqual(Decimal(str(res.data['interest'])), Decimal('1000') * Decimal('0.015') * months)
        ret = self.client.get(f'/api/finance/tds/return/?fy={self.fy_start.year}&quarter={((self.today.month - 4) % 12) // 3 + 1}').data
        self.assertEqual(len(ret['rows']), 1)
        self.assertTrue(ret['rows'][0]['deposited'])


    def test_tcs_collected_on_scrap_sale(self):
        self.client.get('/api/finance/tds-sections/')                                   # seeds sections and the TCS ledger
        self.s.refresh_from_db()
        sec = TdsSection.objects.get(tenant=self.tenant, code='206C-1')
        self.client.patch(f'/api/finance/ledgers/{self.customer}/', {'pan': 'AAACD1234E', 'tds_section': str(sec.id)}, format='json')
        c = self.client.get(f'/api/finance/tds/compute/?party={self.customer}&section={sec.id}&amount=118000').data
        self.assertEqual((c['applicable'], Decimal(c['rate']), Decimal(c['tds'])), (True, Decimal('1'), Decimal('1180.00')))
        tcs = str(self.s.tcs_payable_ledger_id)
        vid = self.draft('SALES', [self.line(self.customer, 'DR', 119180, bill_type='NEW_REF', bill_reference='SCR-1'), self.line(self.sales, 'CR', 100000),
                                   self.line(str(self.s.output_cgst_ledger_id), 'CR', 9000), self.line(str(self.s.output_sgst_ledger_id), 'CR', 9000),
                                   self.line(tcs, 'CR', 1180)],
                         entry_meta={'mode': 'invoice', 'tds': {'enabled': True, 'section': str(sec.id), 'rate': '1', 'base': '118000'}})
        self.submit(vid)
        e = TdsEntry.objects.get(voucher_id=vid)
        self.assertEqual((e.nature, e.amount, e.base_amount), ('TCS', Decimal('1180.00'), Decimal('118000.00')))


# ─────────────────────────────────────────────────────────────────────────────
class GstTests(Phase1Base):

    def _sale(self, customer, taxable, rate=18, inter=False, ref='INV-1', hsn='8413'):
        tax = Decimal(taxable) * rate / 100
        lines = [self.line(self.sales, 'CR', taxable)]
        if inter:
            lines.append(self.line(str(self.s.output_igst_ledger_id), 'CR', tax))
        else:
            lines += [self.line(str(self.s.output_cgst_ledger_id), 'CR', tax / 2), self.line(str(self.s.output_sgst_ledger_id), 'CR', tax / 2)]
        lines.append(self.line(customer, 'DR', Decimal(taxable) + tax, bill_type='NEW_REF', bill_reference=ref))
        meta = {'mode': 'invoice', 'interState': inter, 'items': [{'ledger': self.sales, 'description': 'Pump', 'hsn': hsn, 'qty': '2',
                                                                    'rate': str(Decimal(taxable) / 2), 'amount': str(taxable), 'gst_rate': str(rate)}]}
        return self.post('SALES', lines, reference_number=ref, entry_meta=meta)

    def test_gstr1_gstr3b_and_2b_matching(self):
        self.client.patch(f'/api/finance/ledgers/{self.customer}/', {'gstin': '27AABCD1234E1Z5', 'state': 'Maharashtra'}, format='json')
        walkin = self.ledger('Walk-in Customer', 'Sundry Debtors', is_bill_wise=True, state='Karnataka')
        self._sale(self.customer, 100000, ref='INV-1')
        self._sale(walkin, 20000, inter=True, ref='INV-2')
        self.client.patch(f'/api/finance/ledgers/{self.vendor}/', {'gstin': '27AAFCS9999Q1Z2'}, format='json')
        self.book_purchase('SK/0931', 50000)                                                  # ITC 4,500 + 4,500

        period = f'{self.today:%Y-%m}'
        g1 = self.client.get(f'/api/finance/gst/GSTR1/?period={period}').data
        self.assertEqual(g1['summary']['sections']['B2B'], 1)
        self.assertEqual(g1['summary']['sections']['B2CS'], 1)
        b2b_inv = g1['payload']['b2b'][0]['inv'][0]
        self.assertEqual((b2b_inv['inum'], b2b_inv['pos'], b2b_inv['itms'][0]['itm_det']['camt']), ('INV-1', '27', 9000.0))
        self.assertEqual(g1['payload']['b2cs'][0]['pos'], '29')

        g3 = self.client.get(f'/api/finance/gst/GSTR3B/?period={period}').data['summary']
        self.assertEqual(Decimal(str(g3['liability']['cgst'])), Decimal('9000.00'))
        self.assertEqual(Decimal(str(g3['liability']['igst'])), Decimal('3600.00'))
        self.assertEqual(Decimal(str(g3['cash_payable']['cgst'])), Decimal('4500.00'))       # 9,000 − 4,500 ITC

        twob = {'data': {'docdata': {'b2b': [{'ctin': '27AAFCS9999Q1Z2', 'trdnm': 'Shree Krishna', 'inv': [
            {'inum': 'SK/931', 'dt': self.today.strftime('%d-%m-%Y'), 'val': 59000, 'itcavl': 'Y',
             'items': [{'txval': 50000, 'igst': 0, 'cgst': 4500, 'sgst': 4500, 'cess': 0}]},
            {'inum': 'SK/999', 'dt': self.today.strftime('%d-%m-%Y'), 'val': 11800, 'itcavl': 'Y',
             'items': [{'txval': 10000, 'igst': 0, 'cgst': 900, 'sgst': 900, 'cess': 0}]}]}]}}}
        f = SimpleUploadedFile('2b.json', json.dumps(twob).encode(), content_type='application/json')
        rep = self.client.post('/api/finance/gst/2b/', {'period': period, 'file': f}, format='multipart')
        self.assertEqual(rep.status_code, 201, rep.data)
        self.assertEqual((rep.data['summary']['matched'], rep.data['summary']['not_in_books']), (1, 1))

    def test_einvoice_payload_and_checks(self):
        self.client.patch(f'/api/finance/ledgers/{self.customer}/', {'gstin': '29AABCD1234E1Z5', 'state': 'Karnataka'}, format='json')
        v = self._sale(self.customer, 50000, inter=True, ref='INV-9')
        data = self.client.get(f'/api/finance/gst/einvoice/{v["id"]}/').data
        self.assertEqual(data['payload']['DocDtls']['No'], 'INV-9')
        self.assertEqual(data['payload']['ValDtls']['IgstVal'], 9000.0)
        self.assertTrue(any('address' in e.lower() for e in data['errors']))            # company address not filled yet


# ─────────────────────────────────────────────────────────────────────────────
class StatementTests(Phase1Base):

    def test_cash_flow_ties_to_cash_and_schedule3_balances(self):
        self.fund_bank(800000)
        self.book_purchase()
        self.post('PAYMENT', [self.line(self.vendor, 'DR', 50000, bill_type='AGST_REF', bill_reference='SK/0931'), self.line(self.bank, 'CR', 50000)])
        self.post('PAYMENT', [self.line(self.rent, 'DR', 15000), self.line(self.bank, 'CR', 15000)])
        vid = self.draft('SALES', [self.line(self.customer, 'DR', 236000, bill_type='NEW_REF', bill_reference='S1'), self.line(self.sales, 'CR', 200000),
                                   self.line(str(self.s.output_cgst_ledger_id), 'CR', 18000), self.line(str(self.s.output_sgst_ledger_id), 'CR', 18000)])
        self.submit(vid)
        self.post('RECEIPT', [self.line(self.bank, 'DR', 100000), self.line(self.customer, 'CR', 100000, bill_type='AGST_REF', bill_reference='S1')])
        cf = self.client.get('/api/finance/reports/cash-flow/').data
        self.assertEqual(Decimal(str(cf['difference'])), Decimal('0.00'), cf)
        self.assertEqual(Decimal(str(cf['closing_cash'])), Decimal('835000.00'))
        s3 = self.client.get('/api/finance/reports/schedule-iii/').data
        self.assertEqual(Decimal(str(s3['balance_sheet']['difference'])), Decimal('0.00'))
        heads = {r['key'] for r in s3['balance_sheet']['rows']}
        self.assertTrue({'TRADE_RECEIVABLES', 'TRADE_PAYABLES', 'CASH', 'SHARE_CAPITAL'} <= heads)


# ─────────────────────────────────────────────────────────────────────────────
class ForexTests(Phase1Base):

    def test_foreign_invoice_and_revaluation(self):
        forex.ensure_currencies(self.tenant)
        usd = Currency.objects.get(tenant=self.tenant, code='USD')
        buyer = self.ledger('Gulf Pumps LLC', 'Sundry Debtors', is_bill_wise=True, currency=str(usd.id))
        v = self.post('SALES', [self.line(buyer, 'DR', 830000, fc_amount='10000', bill_type='NEW_REF', bill_reference='EXP-1'),
                                self.line(self.sales, 'CR', 830000, fc_amount='10000')],
                      currency=str(usd.id), exchange_rate='83.00', reference_number='EXP-1')
        self.assertEqual(v['currency_code'], 'USD')
        month_end = self.today
        pv = self.client.get(f'/api/finance/forex/revaluation/?as_of={month_end}&rates={json.dumps({"USD": 84.5})}').data
        row = next(r for r in pv['rows'] if r['ledger'] == 'Gulf Pumps LLC')
        self.assertEqual(Decimal(str(row['difference'])), Decimal('15000.00'))
        res = self.client.post('/api/finance/forex/revalue/', {'as_of': str(month_end), 'rates': {'USD': 84.5}}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        gain = forex.settlement_gain(self.s.tenant.ledger_objects.get(pk=buyer), 'EXP-1', Decimal('10000'), Decimal('82'))
        self.assertEqual(gain['gain'], Decimal('-10000.00'))                                  # received less than booked


# ─────────────────────────────────────────────────────────────────────────────
class AccessTests(Phase1Base):

    def test_role_limits_and_two_level_approval(self):
        self.fund_bank()
        roles = access.ensure_roles(self.tenant)
        m = access.get_member(self.tenant, self.employee)
        m.role, m.max_voucher_amount = roles['Data Entry'], Decimal('10000')
        m.save()
        self.as_user(self.employee)
        vid = self.draft('PAYMENT', [self.line(self.rent, 'DR', 25000), self.line(self.bank, 'CR', 25000)])
        self.submit(vid, expect=403)                                                          # above ₹10,000 limit
        self.assertEqual(self.client.get('/api/finance/reports/trial-balance/').status_code, 403)   # no reports for data entry

        # Payments ≥ 20,000 need approval; ≥ 1,00,000 need a second, different approver.
        self.as_user(self.manager)
        rule = ApprovalRule.objects.get(tenant=self.tenant, voucher_type='PAYMENT')
        rule.is_active, rule.min_amount = True, Decimal('20000')
        rule.save()
        r = self.client.put(f'/api/finance/approval-rules/{rule.id}/levels/', [{'min_amount': '100000'}], format='json')
        self.assertEqual(r.status_code, 200, r.data)
        m.max_voucher_amount = None
        m.save()
        self.as_user(self.employee)
        vid = self.draft('PAYMENT', [self.line(self.rent, 'DR', 150000), self.line(self.bank, 'CR', 150000)])
        self.assertEqual(self.submit(vid)['status'], 'PENDING_APPROVAL')
        self.as_user(self.manager)
        first = self.client.post(f'/api/finance/vouchers/{vid}/approve/', format='json')
        self.assertEqual(first.data['status'], 'PENDING_APPROVAL')
        self.assertEqual(self.client.post(f'/api/finance/vouchers/{vid}/approve/', format='json').status_code, 403)   # same person again
        self.as_user(self.manager2)
        self.assertEqual(self.client.post(f'/api/finance/vouchers/{vid}/approve/', format='json').data['status'], 'POSTED')

    def test_auditor_is_read_only_and_sod_report(self):
        roles = access.ensure_roles(self.tenant)
        m = access.get_member(self.tenant, self.employee)
        m.role = roles['Auditor']
        m.save()
        self.as_user(self.employee)
        self.assertEqual(self.client.get('/api/finance/reports/trial-balance/').status_code, 200)
        res = self.client.post('/api/finance/vouchers/', {'voucher_type': 'JOURNAL', 'voucher_date': str(self.today), 'lines': []}, format='json')
        self.assertEqual(res.status_code, 403)
        self.as_user(self.manager)
        sod = self.client.get('/api/finance/access/sod/').data
        admin = next(p for p in sod['people'] if p['username'] == 'manager1')
        self.assertTrue(admin['conflicts'])


# ─────────────────────────────────────────────────────────────────────────────
TALLY_XML = """<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA><REQUESTDATA>
<TALLYMESSAGE><GROUP NAME="Pune Customers"><PARENT>Sundry Debtors</PARENT></GROUP></TALLYMESSAGE>
<TALLYMESSAGE><LEDGER NAME="Kirloskar Pumps"><PARENT>Pune Customers</PARENT><OPENINGBALANCE>-50000.00</OPENINGBALANCE>
<PARTYGSTIN>27AAACK1234A1Z9</PARTYGSTIN><LEDSTATENAME>Maharashtra</LEDSTATENAME><ISBILLWISEON>Yes</ISBILLWISEON></LEDGER></TALLYMESSAGE>
<TALLYMESSAGE><VOUCHERTYPE NAME="Sales GST"><PARENT>Sales</PARENT></VOUCHERTYPE></TALLYMESSAGE>
<TALLYMESSAGE><VOUCHER VCHTYPE="Sales GST"><DATE>{date}</DATE><GUID>abc-123</GUID><VOUCHERTYPENAME>Sales GST</VOUCHERTYPENAME>
<VOUCHERNUMBER>T-17</VOUCHERNUMBER><NARRATION>Imported sale</NARRATION>
<ALLLEDGERENTRIES.LIST><LEDGERNAME>Kirloskar Pumps</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-11800.00</AMOUNT>
<BILLALLOCATIONS.LIST><NAME>T-17</NAME><BILLTYPE>New Ref</BILLTYPE><AMOUNT>-11800.00</AMOUNT></BILLALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>
<ALLLEDGERENTRIES.LIST><LEDGERNAME>Sales Account</LEDGERNAME><AMOUNT>10000.00</AMOUNT></ALLLEDGERENTRIES.LIST>
<ALLLEDGERENTRIES.LIST><LEDGERNAME>Output CGST</LEDGERNAME><AMOUNT>900.00</AMOUNT></ALLLEDGERENTRIES.LIST>
<ALLLEDGERENTRIES.LIST><LEDGERNAME>Output SGST</LEDGERNAME><AMOUNT>900.00</AMOUNT></ALLLEDGERENTRIES.LIST>
</VOUCHER></TALLYMESSAGE>
<TALLYMESSAGE><VOUCHER VCHTYPE="Stock Journal"><DATE>{date}</DATE><VOUCHERTYPENAME>Stock Journal</VOUCHERTYPENAME></VOUCHER></TALLYMESSAGE>
</REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>"""


class ImportTests(Phase1Base):

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_tally_xml_preview_and_commit(self):
        xml = TALLY_XML.format(date=self.today.strftime('%Y%m%d')).encode('utf-8')
        res = self.client.post('/api/finance/import/', {'source': 'TALLY_XML', 'file': SimpleUploadedFile('daybook.xml', xml)}, format='multipart')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual((res.data['summary']['groups_new'], res.data['summary']['ledgers_new'], res.data['summary']['vouchers']), (1, 1, 1))
        self.assertTrue(any('Stock Journal' in p for p in res.data['problems']))
        done = self.client.post('/api/finance/import/', {'commit': res.data['id']}, format='json').data
        self.assertEqual(done['summary']['created'], {'groups': 1, 'ledgers': 1, 'vouchers': 1})
        v = Voucher.objects.get(tenant=self.tenant, entry_mode='import')
        self.assertEqual((v.status, v.amount, v.reference_number), ('POSTED', Decimal('11800.00'), 'T-17'))
        # Importing the same file again skips the voucher already brought in.
        res2 = self.client.post('/api/finance/import/', {'source': 'TALLY_XML', 'file': SimpleUploadedFile('daybook.xml', xml)}, format='multipart')
        self.assertEqual(res2.data['summary']['duplicates_skipped'], 1)

    def test_excel_templates_download(self):
        res = self.client.get('/api/finance/import/?template=vouchers')
        self.assertEqual(res.status_code, 200)
        self.assertIn('spreadsheetml', res['Content-Type'])


# ─────────────────────────────────────────────────────────────────────────────
class BackupTests(Phase1Base):

    def test_backup_zip_contains_database(self):
        with tempfile.TemporaryDirectory() as tmp, self.settings(MEDIA_ROOT=tmp):
            import os
            os.environ['FINANCE_BACKUP_DIR'] = tmp
            try:
                # ERP: the database holds every company, so only the system administrator may take a backup.
                self.assertEqual(self.client.post('/api/finance/backups/', format='json').status_code, 403)
                self.manager.is_superuser = True
                self.manager.save()
                res = self.client.post('/api/finance/backups/', format='json')
                self.assertEqual(res.status_code, 201, res.data)
                with zipfile.ZipFile(backup.path_for(res.data['name'])) as z:
                    self.assertTrue({'finance.sqlite3', 'finance.pgdump', 'finance-data.json'} & set(z.namelist()), z.namelist())
            finally:
                os.environ.pop('FINANCE_BACKUP_DIR', None)
