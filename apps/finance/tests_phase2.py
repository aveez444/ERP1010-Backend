# apps/finance/tests_phase2.py
"""
Phase 2 features end to end: tamper-evident ledger, ITC-at-risk hold, credit limits, smart collections
and interest, Guardian 2.0 with reviews, learning forecast & what-if, month-end close, auditor portal,
AI bill capture (offline PDF reader), Ask your books (offline engine), variance explanations,
working capital, Ctrl+K search and expiring access.
Run: python manage.py test apps.finance
"""

import json
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings

from . import access, chain, guardian
from .models import ApprovalRule, LedgerEntry, Voucher
from .models_p2 import AuditSampleItem, BillCapture, LedgerSeal
from .services import get_settings
from .tests_phase1 import Phase1Base


def make_pdf(lines):
    """A tiny valid PDF with one page of text — like a computer-printed bill."""
    esc = lambda t: t.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    ops = ['BT /F1 10 Tf 50 780 Td 14 TL'] + [f'({esc(l)}) Tj T*' for l in lines] + ['ET']
    stream = '\n'.join(ops).encode('latin-1')
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>',
            b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
            b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    out, offsets = bytearray(b'%PDF-1.4\n'), []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + o + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode()
    for off in offsets:
        out += f'{off:010d} 00000 n \n'.encode()
    out += f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF'.encode()
    return bytes(out)


def valid_gstin(prefix14):
    chars = guardian.GST_CHARS
    total = 0
    for i, ch in enumerate(prefix14):
        p = chars.index(ch) * (1 if i % 2 == 0 else 2)
        total += p // 36 + p % 36
    return prefix14 + chars[(36 - total % 36) % 36]


VENDOR_GSTIN = valid_gstin('27AAFCS9999Q1Z')


class Phase2Base(Phase1Base):

    def back(self, days):
        """A date `days` ago, but never before the start of this financial year."""
        return str(max(self.today - timedelta(days=days), self.fy_start))

    def sale(self, customer, amount, ref, when=None, due=None):
        vid = self.draft('SALES', [self.line(customer, 'DR', amount, bill_type='NEW_REF', bill_reference=ref, bill_due_date=due or when),
                                   self.line(self.sales, 'CR', amount)], voucher_date=when or str(self.today), reference_number=ref)
        return self.submit(vid)


# ─────────────────────────────────────────────────────────────────────────────
class ChainTests(Phase2Base):

    def test_every_posting_is_sealed_and_tampering_is_caught(self):
        self.fund_bank(100000)
        self.post('PAYMENT', [self.line(self.rent, 'DR', 25000), self.line(self.bank, 'CR', 25000)])
        v = self.client.get('/api/finance/integrity/').data
        self.assertTrue(v['ok'], v['problems'])
        self.assertEqual(v['sealed'], LedgerEntry.objects.filter(tenant=self.tenant).count())
        self.assertEqual(v['unsealed'], 0)
        self.assertEqual(self.client.post('/api/finance/integrity/', {'note': 'Year-end'}, format='json').status_code, 201)

        entry = LedgerEntry.objects.filter(tenant=self.tenant, debit=25000).first()
        table = LedgerEntry._meta.db_table
        tamper = f'UPDATE {table} SET debit = 2500 WHERE id = %s'
        with connection.cursor() as c:        # someone edits the database directly
            if connection.vendor == 'postgresql':
                # PostgreSQL refuses the edit outright (trigger from migration 0002) …
                from django.db import DatabaseError, transaction
                with self.assertRaises(DatabaseError), transaction.atomic():
                    c.execute(tamper, [entry.id])
                # … so a database owner would have to switch the trigger off first. The seal still catches it.
                c.execute('SET CONSTRAINTS ALL IMMEDIATE')      # run the pending balance checks first
                c.execute(f'ALTER TABLE {table} DISABLE TRIGGER finance_ledgerentry_immutable')
                c.execute(tamper, [entry.id])
                c.execute(f'ALTER TABLE {table} ENABLE TRIGGER finance_ledgerentry_immutable')
            else:
                c.execute(tamper, [entry.id.hex])
        bad = chain.verify(self.tenant)
        self.assertFalse(bad['ok'])
        self.assertTrue(any(p['kind'] == 'changed' for p in bad['problems']))
        with self.assertRaises(PermissionError):
            LedgerSeal.objects.filter(tenant=self.tenant).delete()


# ─────────────────────────────────────────────────────────────────────────────
class ItcAndCreditTests(Phase2Base):

    def _upload_2b(self, invoices):
        period = f'{self.today:%Y-%m}'
        twob = {'data': {'docdata': {'b2b': [{'ctin': VENDOR_GSTIN, 'trdnm': 'Shree Krishna', 'inv': invoices}]}}}
        f = SimpleUploadedFile('2b.json', json.dumps(twob).encode(), content_type='application/json')
        return self.client.post('/api/finance/gst/2b/', {'period': period, 'file': f}, format='multipart')

    def test_payment_held_back_when_gst_credit_missing_in_2b(self):
        self.fund_bank(500000)
        self.client.patch(f'/api/finance/ledgers/{self.vendor}/', {'gstin': VENDOR_GSTIN}, format='json')
        self.book_purchase('SK/0931', 100000)                                   # ₹1,18,000 with ₹18,000 GST
        self.assertEqual(self._upload_2b([{'inum': 'SK/0777', 'dt': self.today.strftime('%d-%m-%Y'), 'val': 1180, 'itcavl': 'Y',
                                           'items': [{'txval': 1000, 'igst': 0, 'cgst': 90, 'sgst': 90, 'cess': 0}]}]).status_code, 201)
        risk = self.client.get('/api/finance/itc/').data
        self.assertEqual(Decimal(risk['total_at_risk']), Decimal('18000.00'))
        chk = self.client.get(f'/api/finance/itc/?party={self.vendor}&amount=118000').data
        self.assertEqual((Decimal(chk['safe_to_pay']), chk['warning'], chk['blocked']), (Decimal('100000.00'), True, False))

        s = get_settings(self.tenant)
        s.itc_hold_mode = 'HOLD'
        s.save()
        vid = self.draft('PAYMENT', [self.line(self.vendor, 'DR', 118000, bill_type='AGST_REF', bill_reference='SK/0931'),
                                     self.line(self.bank, 'CR', 118000)])
        res = self.client.post(f'/api/finance/vouchers/{vid}/submit/', format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('GST credit', res.data['detail'])
        ok = self.draft('PAYMENT', [self.line(self.vendor, 'DR', 100000, bill_type='AGST_REF', bill_reference='SK/0931'),
                                    self.line(self.bank, 'CR', 100000)])
        self.assertEqual(self.submit(ok)['status'], 'POSTED')

    def test_credit_limit_blocks_sale(self):
        self.sale(self.customer, 80000, 'INV-1')
        self.client.patch(f'/api/finance/ledgers/{self.customer}/', {'credit_limit': '100000'}, format='json')
        chk = self.client.get(f'/api/finance/collections/credit-check/?party={self.customer}&amount=50000').data
        self.assertTrue(chk['exceeded'])
        self.assertFalse(chk['blocked'])                                         # WARN is the default
        s = get_settings(self.tenant)
        s.credit_limit_mode = 'BLOCK'
        s.save()
        vid = self.draft('SALES', [self.line(self.customer, 'DR', 50000, bill_type='NEW_REF', bill_reference='INV-2'),
                                   self.line(self.sales, 'CR', 50000)], reference_number='INV-2')
        self.assertIn('credit limit', self.client.post(f'/api/finance/vouchers/{vid}/submit/', format='json').data['detail'])


# ─────────────────────────────────────────────────────────────────────────────
class CollectionsTests(Phase2Base):

    def test_reminder_upi_link_and_interest_without_double_charging(self):
        when = self.back(40)
        if when == str(self.today):
            self.skipTest('First day of the financial year — nothing can be overdue yet.')
        self.client.patch(f'/api/finance/ledgers/{self.customer}/', {'phone': '98200 12345', 'contact_person': 'Mr Rao'}, format='json')
        self.sale(self.customer, 100000, 'INV-9', when=when)
        s = get_settings(self.tenant)
        s.upi_id, s.overdue_interest_rate = 'apotest@hdfcbank', Decimal('18')
        s.save()

        ov = self.client.get('/api/finance/collections/').data
        row = ov['customers'][0]
        self.assertEqual((row['name'], row['overdue_bills']), ('Deccan Petrochem', 1))
        msg = self.client.get(f'/api/finance/collections/{self.customer}/message/?tone=firm').data
        self.assertIn('INV-9', msg['text'])
        self.assertTrue(msg['upi_link'].startswith('upi://pay?pa=apotest%40hdfcbank'))
        sent = self.client.post(f'/api/finance/collections/{self.customer}/send/',
                                {'channel': 'WHATSAPP', 'tone': 'firm', 'text': msg['text'], 'promise_date': str(self.today)}, format='json').data
        self.assertTrue(sent['link'].startswith('https://wa.me/919820012345?text='))
        qr = self.client.get(f'/api/finance/collections/{self.customer}/qr/?amount=100000')
        self.assertEqual((qr.status_code, qr['Content-Type']), (200, 'image/png'))

        pv = self.client.get('/api/finance/collections/interest/').data
        self.assertEqual(len(pv['parties']), 1)
        days = (self.today - Voucher.objects.get(reference_number='INV-9').voucher_date).days   # due on the bill date
        self.assertEqual(Decimal(pv['total']), (Decimal(100000) * 18 / 100 * days / 365).quantize(Decimal('1')))
        res = self.client.post('/api/finance/collections/interest/', {'parties': [self.customer]}, format='json').data['results']
        self.assertEqual(res[0]['status'], 'POSTED')
        again = self.client.get('/api/finance/collections/interest/').data
        self.assertEqual(again['parties'], [])                                # same days are never charged twice


# ─────────────────────────────────────────────────────────────────────────────
class GuardianTests(Phase2Base):

    def test_split_payments_flagged_and_review_clears_the_count(self):
        self.fund_bank(500000)
        rule = ApprovalRule.objects.get(tenant=self.tenant, voucher_type='PAYMENT')
        rule.is_active, rule.min_amount = True, Decimal('50000')
        rule.save()
        for _ in range(2):
            self.post('PAYMENT', [self.line(self.vendor, 'DR', 30000, bill_type='ON_ACCOUNT'), self.line(self.bank, 'CR', 30000)])
        g = self.client.get('/api/finance/guardian/').data
        split = next(f for f in g['findings'] if f['kind'] == 'split_approval')
        before = g['counts']['serious']
        r = self.client.post('/api/finance/guardian/review/', {'key': split['key'], 'status': 'OK', 'title': split['title']}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        after = self.client.get('/api/finance/guardian/').data
        self.assertEqual(after['counts']['serious'], before - 1)
        self.assertFalse(next(f for f in after['findings'] if f['key'] == split['key'])['open'])

    def test_gstin_check_digit_and_bank_change_then_payment(self):
        good = valid_gstin('27AABCA1234F1Z')
        self.assertTrue(guardian.gstin_valid(good))
        self.assertFalse(guardian.gstin_valid(good[:-1] + ('A' if good[-1] != 'A' else 'B')))
        self.fund_bank(500000)
        self.client.patch(f'/api/finance/ledgers/{self.vendor}/', {'account_number': '50100012345678', 'ifsc': 'HDFC0000123'}, format='json')
        self.post('PAYMENT', [self.line(self.vendor, 'DR', 40000, bill_type='ON_ACCOUNT'), self.line(self.bank, 'CR', 40000)])
        kinds = {f['kind'] for f in self.client.get('/api/finance/guardian/').data['findings']}
        self.assertIn('master_change_pay', kinds)


# ─────────────────────────────────────────────────────────────────────────────
class ForecastTests(Phase2Base):

    def test_forecast_learns_saves_snapshot_and_what_if(self):
        self.fund_bank(300000)
        self.sale(self.customer, 100000, 'INV-1', due=str(self.today + timedelta(days=10)))
        base = self.client.get('/api/finance/forecast/').data
        self.assertEqual(len(base['base']['weeks']), 13)
        self.assertEqual(Decimal(base['base']['opening']), Decimal('300000.00'))
        from .models_p2 import ForecastSnapshot
        self.assertEqual(ForecastSnapshot.objects.filter(tenant=self.tenant).count(), 1)
        one_off = {'one_offs': [{'date': str(self.today + timedelta(days=14)), 'amount': 50000, 'label': 'Loan'}]}
        wi = self.client.post('/api/finance/forecast/', {'scenario': one_off}, format='json').data
        self.assertEqual(Decimal(wi['scenario']['difference_at_end']), Decimal('50000.00'))


# ─────────────────────────────────────────────────────────────────────────────
class CloseTests(Phase2Base):

    def test_checklist_blocks_lock_until_done_or_forced(self):
        from .models import AccountingPeriod
        self.fund_bank(100000)
        rule = ApprovalRule.objects.get(tenant=self.tenant, voucher_type='JOURNAL')
        rule.is_active = True
        rule.save()
        vid = self.draft('JOURNAL', [self.line(self.rent, 'DR', 1000), self.line(self.capital, 'CR', 1000)])
        self.submit(vid)                                                       # waits for approval
        period = AccountingPeriod.objects.get(financial_year__tenant=self.tenant, start_date__lte=self.today, end_date__gte=self.today)
        c = self.client.get(f'/api/finance/close/{period.id}/').data
        approvals = next(i for i in c['items'] if i['key'] == 'approvals')
        self.assertEqual(approvals['state'], 'todo')
        self.assertFalse(c['ready_to_lock'])
        self.assertEqual(self.client.post(f'/api/finance/close/{period.id}/signoff/', {'key': 'approvals'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(f'/api/finance/close/{period.id}/lock/', {}, format='json').status_code, 400)
        self.as_user(self.manager2)
        self.client.post(f'/api/finance/vouchers/{vid}/approve/', format='json')
        self.as_user(self.manager)
        locked = self.client.post(f'/api/finance/close/{period.id}/lock/', {'force_note': 'Test month'}, format='json')
        self.assertEqual(locked.status_code, 200, locked.data)
        self.assertEqual(locked.data['period']['status'], 'CLOSED')
        overview = self.client.get('/api/finance/close/').data
        self.assertTrue(overview['months'])


# ─────────────────────────────────────────────────────────────────────────────
class AuditPortalTests(Phase2Base):

    def test_auditor_samples_ticks_queries_and_loses_access(self):
        self.fund_bank(900000)
        for i in range(12):
            self.post('PAYMENT', [self.line(self.rent, 'DR', 5000 * (i + 1)), self.line(self.bank, 'CR', 5000 * (i + 1))])
        res = self.client.post('/api/finance/audit/engagements/', {
            'name': 'Statutory audit', 'period_from': str(self.fy_start), 'period_to': str(self.today),
            'materiality': '50000', 'access_until': str(self.today + timedelta(days=30)),
            'new_auditor': {'username': 'ca.sharma', 'password': 'Audit@12345', 'full_name': 'CA Sharma'}}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        eid = res.data['id']
        from django.contrib.auth.models import User
        auditor = User.objects.get(username='ca.sharma')
        self.as_user(auditor)
        self.assertEqual(len(self.client.get('/api/finance/audit/engagements/').data['engagements']), 1)
        pop = self.client.post(f'/api/finance/audit/engagements/{eid}/population/', {'filters': {'types': ['PAYMENT']}}, format='json').data
        self.assertEqual(pop['count'], 12)
        sample = self.client.post(f'/api/finance/audit/engagements/{eid}/samples/',
                                  {'method': 'MUS', 'size': 5, 'seed': 42, 'filters': {'types': ['PAYMENT']}}, format='json')
        self.assertEqual(sample.status_code, 201, sample.data)
        rows = self.client.get(f'/api/finance/audit/samples/{sample.data["id"]}/').data['rows']
        self.assertTrue(rows)
        again = self.client.post(f'/api/finance/audit/engagements/{eid}/samples/',
                                 {'method': 'MUS', 'size': 5, 'seed': 42, 'filters': {'types': ['PAYMENT']}}, format='json')
        rows2 = self.client.get(f'/api/finance/audit/samples/{again.data["id"]}/').data['rows']
        self.assertEqual([r['voucher_id'] for r in rows], [r['voucher_id'] for r in rows2])      # same seed, same sample
        self.assertEqual(self.client.patch(f'/api/finance/audit/items/{rows[0]["id"]}/', {'status': 'VERIFIED'}, format='json').status_code, 200)
        q = self.client.post(f'/api/finance/audit/engagements/{eid}/queries/',
                             {'subject': 'Rent agreement', 'question': 'Please share the agreement.', 'voucher': rows[0]['voucher_id']}, format='json')
        self.assertEqual(q.status_code, 201)
        self.assertEqual(self.client.post('/api/finance/vouchers/', {'voucher_type': 'JOURNAL', 'voucher_date': str(self.today), 'lines': []},
                                          format='json').status_code, 403)   # still read-only
        wp = self.client.get(f'/api/finance/audit/engagements/{eid}/working-paper/')
        self.assertEqual(wp.status_code, 200)

        self.as_user(self.manager)
        self.assertEqual(self.client.patch(f'/api/finance/audit/queries/{q.data["id"]}/', {'answer': 'Attached.'}, format='json').status_code, 200)
        self.client.patch(f'/api/finance/audit/engagements/{eid}/', {'access_until': str(self.today - timedelta(days=1))}, format='json')
        self.as_user(auditor)
        me = self.client.get('/api/finance/access/me/').data
        self.assertEqual((me['capabilities'], me['access_expired']), ([], True))
        self.assertEqual(self.client.get('/api/finance/audit/engagements/').status_code, 403)
        self.assertEqual(AuditSampleItem.objects.filter(status='VERIFIED').count(), 1)


# ─────────────────────────────────────────────────────────────────────────────
@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class CaptureTests(Phase2Base):

    def test_pdf_bill_read_checked_and_turned_into_a_draft(self):
        self.client.patch(f'/api/finance/ledgers/{self.vendor}/', {'gstin': VENDOR_GSTIN}, format='json')
        pdf = make_pdf(['Shree Krishna Fabricators', f'GSTIN: {VENDOR_GSTIN}', 'TAX INVOICE',
                        'Invoice No: SK/1001', f'Invoice Date: {self.today:%d/%m/%Y}', 'Fabrication work HSN 998873',
                        'Taxable Value: 50,000.00', 'CGST @ 9% 4,500.00', 'SGST @ 9% 4,500.00', 'Grand Total 59,000.00'])
        up = self.client.post('/api/finance/capture/', {'file': SimpleUploadedFile('bill.pdf', pdf, content_type='application/pdf')},
                              format='multipart')
        self.assertEqual(up.status_code, 201, up.data)
        ex = up.data['extracted']
        self.assertEqual((up.data['engine'], ex['supplier_gstin'], ex['invoice_number'], ex['total'], ex['cgst']),
                         ('text', VENDOR_GSTIN, 'SK/1001', '59000.00', '4500.00'))
        self.assertEqual(ex['suggest']['supplier'], self.vendor)
        self.assertFalse(ex['suggest']['inter_state'])

        payload = {'voucher_type': 'PURCHASE', 'supplier': self.vendor, 'invoice_number': ex['invoice_number'],
                   'invoice_date': ex['invoice_date'], 'inter_state': False, 'round_off': True,
                   'items': [{'ledger': self.purchase, 'description': 'Fabrication', 'amount': '50000', 'gst_rate': '18'}]}
        d = self.client.post(f'/api/finance/capture/{up.data["id"]}/draft/', payload, format='json')
        self.assertEqual(d.status_code, 201, d.data)
        v = Voucher.objects.get(pk=d.data['voucher_id'])
        self.assertEqual((v.status, v.amount, v.reference_number, bool(v.attachment)), ('DRAFT', Decimal('59000.00'), 'SK/1001', True))
        self.assertEqual(self.submit(str(v.id))['status'], 'POSTED')

        again = self.client.post('/api/finance/capture/', {'file': SimpleUploadedFile('bill.pdf', pdf, content_type='application/pdf')},
                                 format='multipart').data
        texts = ' '.join(w['text'] for w in again['warnings'])
        self.assertIn('uploaded before', texts)
        self.assertIn('already entered', texts)

    def test_photo_without_ai_asks_for_typing(self):
        png = bytes.fromhex('89504e470d0a1a0a0000000d4948445200000001000000010806000000'
                            '1f15c4890000000d49444154789c6360000002000100e221bc330000000049454e44ae426082')
        up = self.client.post('/api/finance/capture/', {'file': SimpleUploadedFile('bill.png', png, content_type='image/png')},
                              format='multipart')
        self.assertEqual((up.status_code, up.data['status']), (201, 'MANUAL'))
        self.assertEqual(BillCapture.objects.filter(tenant=self.tenant).count(), 1)


# ─────────────────────────────────────────────────────────────────────────────
class InsightTests(Phase2Base):

    def test_assistant_offline_answers_from_the_books(self):
        self.fund_bank(250000)
        self.post('PAYMENT', [self.line(self.rent, 'DR', 30000), self.line(self.bank, 'CR', 30000)])
        cash = self.client.post('/api/finance/assistant/', {'question': 'How much cash do we have?'}, format='json').data
        self.assertEqual(cash['engine'], 'offline')
        self.assertIn('2.20 L', cash['answer'])
        rent = self.client.post('/api/finance/assistant/', {'question': 'How much did we spend on rent this year?'}, format='json').data
        self.assertIn('Rent', rent['answer'])
        self.assertIn('30,000', rent['answer'])
        self.assertIn('ledger_movement', rent['tools_used'])

    def test_variance_working_capital_and_search(self):
        prev = (self.today.replace(day=1) - timedelta(days=1)).replace(day=15)
        if prev < self.fy_start:
            self.skipTest('Last month belongs to the previous financial year.')
        self.fund_bank(500000)
        self.post('PAYMENT', [self.line(self.rent, 'DR', 20000), self.line(self.bank, 'CR', 20000)], when=str(prev))
        self.post('PAYMENT', [self.line(self.rent, 'DR', 60000), self.line(self.bank, 'CR', 60000)])
        r = self.client.get(f'/api/finance/variance/?month={self.today:%Y-%m}&compare=previous').data
        rent = next(h for h in r['heads'] if h['ledger'] == 'Rent')
        self.assertEqual((Decimal(rent['difference']), rent['favourable']), (Decimal('40000.00'), False))
        wc = self.client.get('/api/finance/working-capital/').data
        self.assertIn('actions', wc)
        number = Voucher.objects.filter(tenant=self.tenant, voucher_type='PAYMENT').first().voucher_number
        found = self.client.get(f'/api/finance/search/?q={number}').data
        self.assertEqual(found['vouchers'][0]['number'], number)

    def test_expired_access_removes_every_capability(self):
        m = access.get_member(self.tenant, self.employee)
        m.access_until = self.today - timedelta(days=1)
        m.save()
        self.as_user(self.employee)
        self.assertEqual(self.client.get('/api/finance/dashboard/').status_code, 403)
        self.assertIn('ended', self.client.get('/api/finance/reports/trial-balance/').data['detail'])


# ─────────────────────────────────────────────────────────────────────────────
@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class ClaudeEngineTests(Phase2Base):
    """The AI paths with Claude's replies simulated — no network, no API key needed."""

    def setUp(self):
        super().setUp()
        s = get_settings(self.tenant)
        s.ai_enabled = True
        s.save()

    def test_assistant_runs_tools_then_answers(self):
        from types import SimpleNamespace as NS
        from unittest import mock
        self.fund_bank(150000)
        replies = [
            NS(stop_reason='tool_use', content=[NS(type='tool_use', id='t1', name='cash_position', input={})]),
            NS(stop_reason='end_turn', content=[NS(type='text', text='You have ₹1.50 L in the bank.')]),
        ]
        seen = []

        def fake_create(tenant, **kw):
            seen.append(kw['messages'][-1])
            return replies[len(seen) - 1]

        with mock.patch.dict('os.environ', {'ANTHROPIC_API_KEY': 'test'}), mock.patch('apps.finance.ai.create', side_effect=fake_create):
            r = self.client.post('/api/finance/assistant/', {'question': 'Cash?'}, format='json').data
        self.assertEqual((r['engine'], r['answer'], r['tools_used']), ('claude', 'You have ₹1.50 L in the bank.', ['cash_position']))
        result = json.loads(seen[1]['content'][0]['content'])
        self.assertEqual(Decimal(result['total']), Decimal('150000.00'))

    def test_bill_read_by_claude_is_checked(self):
        from types import SimpleNamespace as NS
        from unittest import mock
        read = {'supplier_name': 'Shree Krishna Fabricators', 'supplier_gstin': VENDOR_GSTIN, 'supplier_address': '', 'buyer_gstin': '',
                'invoice_number': 'SK/2002', 'invoice_date': str(self.today), 'due_date': '', 'place_of_supply': 'Maharashtra',
                'currency': 'INR', 'items': [{'description': 'Steel', 'hsn': '7308', 'quantity': 1, 'rate': 10000,
                                              'taxable_value': 10000, 'gst_rate': 18}],
                'taxable_total': 10000, 'cgst': 0, 'sgst': 0, 'igst': 1800, 'cess': 0, 'round_off': 0, 'total': 11800,
                'is_tax_invoice': True, 'reading_notes': ''}
        with mock.patch.dict('os.environ', {'ANTHROPIC_API_KEY': 'test'}), \
                mock.patch('apps.finance.ai.create', return_value=NS(stop_reason='end_turn', content=[NS(type='text', text=json.dumps(read))])):
            up = self.client.post('/api/finance/capture/', {'file': SimpleUploadedFile('scan.jpg', b'\xff\xd8\xff fake', content_type='image/jpeg')},
                                  format='multipart').data
        self.assertEqual((up['engine'], up['extracted']['invoice_number']), ('claude', 'SK/2002'))
        self.assertTrue(any('should charge CGST + SGST' in w['text'] for w in up['warnings']))   # same-state supplier charged IGST
