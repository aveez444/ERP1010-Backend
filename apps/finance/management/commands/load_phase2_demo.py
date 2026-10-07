"""
Show every Phase 2 feature with realistic data — in the demo company only, so real books are never touched.

  venv\\Scripts\\python manage.py load_phase2_demo

Runs load_phase1_demo first (which creates "apodemo" if needed), then adds, once:
  • UPI ID and interest rate for collections; credit limits on the big customers
  • two late payers settling their oldest bills (so the forecast and collections learn from them),
    a reminder with a broken promise and a logged phone call
  • an MSME supplier with bills older than 45 days (43B(h) warning)
  • Guardian cases: payments split to stay under the approval limit, a supplier's bank account changed
    and paid days later, and a duplicate supplier master sharing that bank account
  • default month-end close steps, with last month's petty-cash step signed off
  • an auditor login  ca.demo / Audit@12345  with an interim-audit engagement, a value-weighted sample,
    ticks, one exception and an answered query
  • a sample supplier bill PDF (docs/sample_supplier_bill.pdf) uploaded to Scan a bill, ready to turn into a draft
  • a saved ledger fingerprint
"""
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings as dj_settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.finance import audit_portal, capture, chain, close, collect, guardian, services
from apps.finance.models import AccountGroup, AccountingPeriod, Ledger, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from apps.finance.models_p2 import AuditEngagement, AuditQuery, CloseTask
from apps.tenants.models import Tenant

D = Decimal
DOCS = Path(dj_settings.BASE_DIR).parent / 'docs'


def make_pdf(lines):
    """A one-page text PDF, like a bill printed from an accounting package."""
    esc = lambda t: t.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    ops = ['BT /F1 11 Tf 56 780 Td 16 TL'] + [f'({esc(l)}) Tj T*' for l in lines] + ['ET']
    stream = '\n'.join(ops).encode('latin-1')
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
            b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    out, offsets = bytearray(b'%PDF-1.4\n'), []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + o + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode() + b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets)
    out += f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF'.encode()
    return bytes(out)


class Command(BaseCommand):
    help = 'Add demo data that exercises every Phase 2 feature to the "apodemo" company'

    def handle(self, *args, **opts):
        call_command('load_phase1_demo')
        tenant = Tenant.objects.get(subdomain='apodemo')
        if tenant.financeauditlog_objects.filter(action='DEMO_PHASE2').exists():
            self.stdout.write(self.style.WARNING('Phase 2 demo data is already loaded. Log in with company code apodemo, user demo.'))
            return
        with transaction.atomic():
            Phase2(tenant, self.stdout).run()
        self.stdout.write(self.style.SUCCESS('Phase 2 demo ready: company code apodemo · user demo · password Demo@12345 '
                                             '(auditor: ca.demo / Audit@12345)'))


class Phase2:
    def __init__(self, tenant, out):
        self.t, self.out = tenant, out
        self.today = timezone.localdate()
        self.s = services.get_settings(tenant)
        self.manager = User.objects.get(username='demo')
        self.approver = User.objects.get(username='approver1')

    def log(self, msg):
        self.out.write(f'  {msg}')

    def L(self, name):
        return Ledger.objects.get(tenant=self.t, name=name)

    def post(self, vtype, d, lines, **header):
        v = Voucher.objects.create(tenant=self.t, voucher_type=vtype, voucher_date=d, created_by=self.manager, **header)
        for i, (ledger, side, amount, *extra) in enumerate(lines, start=1):
            VoucherLine.objects.create(voucher=v, line_no=i, ledger=ledger, side=side, amount=D(amount), **(extra[0] if extra else {}))
        services.refresh_totals(v)
        v = services.submit_voucher(v, self.manager)
        while v.status == VoucherStatus.PENDING_APPROVAL:
            v = services.approve_voucher(v, self.approver if v.approval_level == 0 else self.manager)
        return v

    def run(self):
        self.collections()
        self.suppliers_and_guardian()
        self.month_close()
        self.auditor()
        self.bill()
        chain.anchor(self.t, self.manager, 'Demo fingerprint after Phase 2 data')
        services.audit(self.t, self.manager, 'DEMO_PHASE2', 'FinanceSettings', self.t.id, 'Phase 2 demo data')

    # ── collections, credit limits, payment behaviour ──
    def collections(self):
        s = self.s
        s.upi_id, s.upi_name, s.overdue_interest_rate = 'apodemo@hdfcbank', 'ApoCorp Demo Industries', D('18')
        s.itc_hold_mode, s.credit_limit_mode = 'WARN', 'WARN'
        s.save()
        bank = self.L('HDFC Bank Current A/c')
        bank.account_number, bank.ifsc, bank.bank_name = bank.account_number or '50200011223344', bank.ifsc or 'HDFC0000547', bank.bank_name or 'HDFC Bank, Bhosari'
        bank.save()
        paid = []
        for name, ref in (('Mahagenco Thermal Power Station', 'INV/26-27/0003'), ('Konkan Refineries Ltd', 'INV/26-27/0004')):
            cust = self.L(name)
            pending = services.bill_outstanding(self.t, cust).get(ref)
            if not pending:
                continue
            amt = pending['pending']
            self.post(VoucherType.RECEIPT, self.today - timedelta(days=2), [
                (bank, Side.DR, amt), (cust, Side.CR, amt, {'bill_type': 'AGST_REF', 'bill_reference': ref})],
                narration=f'Received against {ref} (paid late)', payment_mode='NEFT', instrument_number=f'UTR{ref[-4:]}')
            paid.append(name)
        for name, limit in (('Mahagenco Thermal Power Station', '2000000'), ('Konkan Refineries Ltd', '1500000'),
                            ('Deccan Petrochem Ltd', '1500000'), ('Gujarat Gas Processing Ltd', '1000000')):
            Ledger.objects.filter(tenant=self.t, name=name).update(credit_limit=D(limit), contact_person='Accounts Payable')
        konkan = self.L('Konkan Refineries Ltd')
        text = collect.draft_message(self.t, konkan, 'firm', 'WHATSAPP')['text']
        a = collect.log_action(self.t, self.manager, konkan, 'WHATSAPP', 'firm', text, promise_date=self.today - timedelta(days=5), status='SENT')
        a.created_at = timezone.now() - timedelta(days=12)
        a.save(update_fields=['created_at'])
        collect.log_action(self.t, self.manager, self.L('Mahagenco Thermal Power Station'), 'CALL',
                           message='Spoke to Mr Deshmukh (accounts) — balance cleared once the plant head signs the June bill.',
                           promise_date=self.today + timedelta(days=6))
        self.log(f'UPI + interest set; {", ".join(paid) or "no"} late receipts; credit limits on 4 customers; a broken promise and a call logged')

    # ── suppliers & Guardian scenarios ──
    def suppliers_and_guardian(self):
        steel = self.L('Maharashtra Steel Suppliers')
        steel.is_msme = True
        steel.save(update_fields=['is_msme'])
        bank = self.L('HDFC Bank Current A/c')
        sk = self.L('Shree Krishna Fabricators')
        day = self.today - timedelta(days=1)
        for amt in ('30000', '25000'):
            self.post(VoucherType.PAYMENT, day, [(sk, Side.DR, amt, {'bill_type': 'ON_ACCOUNT'}), (bank, Side.CR, amt)],
                      narration='Part payment — fabrication work', payment_mode='NEFT')
        valves = self.L('Gujarat Valves Pvt Ltd')
        old = valves.account_number
        valves.account_number, valves.ifsc = '918020045566771', 'UTIB0001234'
        valves.save()
        services.audit(self.t, self.approver, 'UPDATE', 'Ledger', valves.id, valves.name, fields=['account_number', 'ifsc'],
                       changed=['account_number', 'ifsc'], **{'from': {'account_number': old or ''}})
        pend = services.bill_outstanding(self.t, valves).get('VAL/SEP/006')
        if pend:
            self.post(VoucherType.PAYMENT, self.today, [(valves, Side.DR, '100000', {'bill_type': 'AGST_REF', 'bill_reference': 'VAL/SEP/006'}),
                                                        (bank, Side.CR, '100000')], narration='Part payment VAL/SEP/006 to new bank account',
                      payment_mode='RTGS')
        if not Ledger.objects.filter(tenant=self.t, name='Gujarat Valves Private Limited').exists():
            Ledger.objects.create(tenant=self.t, name='Gujarat Valves Private Limited', created_by=self.approver, is_bill_wise=True,
                                  group=AccountGroup.objects.get(tenant=self.t, system_code='SUNDRY_CREDITORS'),
                                  account_number='918020045566771', ifsc='UTIB0001234', state='Gujarat', credit_days=30)
        g = guardian.run(self.t)
        sunday = next((f for f in g['findings'] if f['kind'] == 'sunday'), None)
        if sunday:
            guardian.review(self.t, self.manager, sunday['key'], 'OK', 'Site work — Sunday bills are normal for field jobs.',
                            sunday['kind'], sunday['title'])
        self.log('MSME supplier; split payments; bank-account change then payment; duplicate supplier master; one finding reviewed')

    # ── close ──
    def month_close(self):
        close.default_tasks(self.t)
        last_end = self.today.replace(day=1) - timedelta(days=1)
        period = AccountingPeriod.objects.filter(financial_year__tenant=self.t, start_date__lte=last_end, end_date__gte=last_end).first()
        task = CloseTask.objects.filter(tenant=self.t, title__startswith='Petty cash').first()
        if period and task:
            close.sign_off(self.t, self.manager, period, f'task:{task.id}', 'DONE', 'Counted ₹39,540 — matches the books.')
        self.log('month-end close steps created; last month\'s petty cash signed off')

    # ── auditor ──
    def auditor(self):
        from django.contrib.auth.models import Permission
        from apps.finance import access
        from apps.finance.models_ext import FinanceMember
        user = User.objects.filter(username='ca.demo').first()
        until = self.today + timedelta(days=60)
        if not user:
            user = User.objects.create_user(username='ca.demo', password='Audit@12345', first_name='CA', last_name='Mehta')
            user.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
            TenantUser.objects.create(user=user, tenant=self.t, role='employee')
        FinanceMember.objects.update_or_create(user=user, defaults={'tenant': self.t, 'role': access.ensure_roles(self.t)['Auditor'], 'access_until': until})
        fy_start = services.fy_start_for(self.today)
        e = AuditEngagement.objects.create(tenant=self.t, name=f'Interim statutory audit FY {fy_start.year}-{str(fy_start.year + 1)[2:]}',
                                           period_from=fy_start, period_to=self.today.replace(day=1) - timedelta(days=1),
                                           materiality=D('100000'), access_until=until, created_by=self.manager,
                                           notes='Interim visit — payments and purchases.')
        e.auditors.set([user])
        sample = audit_portal.create_sample(e, user, 'MUS', 15, seed=2026, filters={'types': ['PAYMENT', 'PURCHASE']})
        items = list(sample.items.select_related('voucher').order_by('id'))
        now = timezone.now()
        for it in items[:6]:
            it.status, it.reviewed_by, it.reviewed_at = 'VERIFIED', user, now
            it.note = 'Bill, approval and bank entry seen.'
            it.save()
        if len(items) > 6:
            ex = items[6]
            ex.status, ex.reviewed_by, ex.reviewed_at, ex.note = 'EXCEPTION', user, now, 'No supplier bill attached to the voucher.'
            ex.save()
            q = AuditQuery.objects.create(tenant=self.t, engagement=e, voucher=ex.voucher, raised_by=user,
                                          subject=f'{ex.voucher.voucher_number} — supporting bill',
                                          question='Please attach the supplier bill and the approval note for this payment.')
            q.answer, q.status, q.answered_by, q.answered_at = 'Bill scanned and attached; approval was on e-mail — copy attached too.', 'ANSWERED', self.manager, now
            q.save()
        self.log(f'auditor ca.demo / Audit@12345 with a {len(items)}-item value-weighted sample, ticks, an exception and a query')

    # ── a bill to scan ──
    def bill(self):
        sk = self.L('Shree Krishna Fabricators')
        lines = [
            'SHREE KRISHNA FABRICATORS', 'Gat No. 114, Chakan Industrial Area, Pune 410501', f'GSTIN: {sk.gstin}', '',
            'TAX INVOICE', f'Invoice No: SKF/{self.today:%y%m}/118', f'Invoice Date: {self.today:%d/%m/%Y}',
            f'Bill To: ApoCorp Demo Industries Pvt Ltd   GSTIN {self.s.company_gstin}', '',
            'Description                                   HSN      Amount',
            'Fabrication of skid frame (MS, 2 nos)         998873   42,000.00',
            'Site erection charges                         998873    6,500.00', '',
            'Taxable Value: 48,500.00', 'CGST @ 9%  4,365.00', 'SGST @ 9%  4,365.00', 'Grand Total 57,230.00',
            'Payment terms: 30 days', 'Bank: SBI Chakan  A/c 38811223344  IFSC SBIN0012345',
        ]
        pdf = make_pdf(lines)
        DOCS.mkdir(exist_ok=True)
        (DOCS / 'sample_supplier_bill.pdf').write_bytes(pdf)
        capture.upload(self.t, self.manager, SimpleUploadedFile('Shree Krishna SKF-118.pdf', pdf, content_type='application/pdf'))
        self.log('sample bill uploaded to Scan a bill (also saved as docs/sample_supplier_bill.pdf)')
