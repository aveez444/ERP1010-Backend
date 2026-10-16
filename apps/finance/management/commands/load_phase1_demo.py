"""
Show every Phase 1 feature with realistic data — in its own demo company, so real books are never touched.

  venv\\Scripts\\python manage.py load_phase1_demo

Creates (once) the company "apodemo" with login demo / Demo@12345, loads the normal demo data,
then adds:
  • company address, PAN, TAN (e-invoice ready) and customer PIN codes
  • users: approver1 / Approver@12345 (Approver) and dataentry1 / Entry@12345 (Data Entry, ₹50,000 limit)
  • a second approval step for payments of ₹5 lakh and more
  • TDS sections on suppliers, and existing TDS linked to them
  • two new fixed assets bought this year, with depreciation run and approved
  • a company budget (some heads deliberately over budget)
  • recurring rent and EMI, and a monthly audit-fee provision that reverses itself
  • an HDFC bank statement (CSV) imported and auto-matched, with a few items left to reconcile
  • a GSTR-2B file for last month imported and matched (one mismatch, one missing, one unbooked)
  • a US-dollar customer with an export invoice, and exchange rates for revaluation
The sample statement and 2B file are also saved in the docs folder so you can try importing them.
"""
import csv
import json
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path

from django.conf import settings as dj_settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.finance import access, assets, banking, budgets, forex, gst, schedules, services, tds
from apps.finance.models import ApprovalRule, FinancialYear, Ledger, LedgerEntry, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from apps.finance.models_ext import (
    ApprovalLevel, AssetCategory, Budget, BudgetLine, Currency, ExchangeRate, FinanceMember, FixedAsset, TdsSection,
)
from apps.tenants.models import Tenant

D = Decimal
DOCS = Path(dj_settings.BASE_DIR).parent / 'docs'


class Command(BaseCommand):
    help = 'Create the "apodemo" company with demo data that exercises every Phase 1 feature'

    def handle(self, *args, **opts):
        if not Tenant.objects.filter(subdomain='apodemo').exists():
            call_command('create_company', code='apodemo', name='ApoCorp Demo (Phase 1)', username='demo',
                         password='Demo@12345', full_name='Demo Manager', gstin='27AABCA1234F1Z5')
            services.initialize_finance(Tenant.objects.get(subdomain='apodemo'), None, company_state='Maharashtra',
                                        company_gstin='27AABCA1234F1Z5')
        tenant = Tenant.objects.get(subdomain='apodemo')
        call_command('load_demo_data', tenant='apodemo')
        if tenant.financeauditlog_objects.filter(action='DEMO_PHASE1').exists():
            self.stdout.write(self.style.WARNING('Phase 1 demo data is already loaded. Log in with company code apodemo, user demo.'))
            return
        with transaction.atomic():
            Phase1(tenant, self.stdout).run()
        self.stdout.write(self.style.SUCCESS('Phase 1 demo ready: company code apodemo · user demo · password Demo@12345'))


class Phase1:
    def __init__(self, tenant, out):
        self.t = tenant
        self.out = out
        self.today = timezone.localdate()
        self.s = services.get_settings(tenant)
        self.manager = TenantUser.objects.filter(tenant=tenant, role='manager').select_related('user').first().user
        self.fy = FinancialYear.objects.get(tenant=tenant, start_date__lte=self.today, end_date__gte=self.today)
        self.last_month_end = self.today.replace(day=1) - timedelta(days=1)

    def log(self, msg):
        self.out.write(f'  {msg}')

    def L(self, name):
        return Ledger.objects.get(tenant=self.t, name=name)

    def run(self):
        self.company()
        self.users_and_approvals()
        self.tds_setup()
        self.fixed_assets()
        self.budget()
        self.recurring()
        self.bank_statement()
        self.gstr2b()
        self.foreign_currency()
        services.audit(self.t, self.manager, 'DEMO_PHASE1', 'FinanceSettings', self.t.id, 'Phase 1 demo data')

    # ── company & parties ──
    def company(self):
        s = self.s
        s.legal_name, s.address_line1, s.address_line2 = 'ApoCorp Demo Industries Pvt Ltd', 'Plot 12, MIDC Bhosari', 'Near Landewadi Chowk'
        s.city, s.pincode, s.phone, s.email = 'Pune', '411026', '2027120000', 'accounts@apodemo.example'
        s.pan, s.tan = 'AABCA1234F', 'PNEA12345B'
        s.save()
        pins = {'Deccan Petrochem Ltd': ('560058', 'Peenya Industrial Area, Bengaluru'), 'Konkan Refineries Ltd': ('402107', 'Nagothane, Raigad'),
                'Gujarat Gas Processing Ltd': ('392130', 'GIDC Dahej, Bharuch'), 'Mahagenco Thermal Power Station': ('441111', 'Koradi, Nagpur'),
                'Bharat Fertilisers Ltd': ('600068', 'Manali Industrial Area, Chennai')}
        for name, (pin, addr) in pins.items():
            Ledger.objects.filter(tenant=self.t, name=name).update(pincode=pin, address=addr)
        self.log('company details and customer addresses filled (e-invoice ready)')

    # ── roles ──
    def users_and_approvals(self):
        roles = access.ensure_roles(self.t)
        for username, pw, role, full, limit in (('approver1', 'Approver@12345', 'Approver', 'Priya Approver', None),
                                                 ('dataentry1', 'Entry@12345', 'Data Entry', 'Ravi Entry', D('50000'))):
            user = User.objects.filter(username=username).first()
            if not user:
                user = User.objects.create_user(username=username, password=pw, first_name=full.split()[0], last_name=full.split()[1])
                TenantUser.objects.create(user=user, tenant=self.t, role='manager' if role == 'Approver' else 'employee')
            FinanceMember.objects.update_or_create(user=user, defaults={'tenant': self.t, 'role': roles[role], 'max_voucher_amount': limit})
        rule = ApprovalRule.objects.get(tenant=self.t, voucher_type=VoucherType.PAYMENT)
        ApprovalLevel.objects.get_or_create(rule=rule, level=2, defaults={'min_amount': D('500000'), 'approver_role': roles['Approver']})
        self.approver = User.objects.get(username='approver1')
        self.log('users approver1 / dataentry1 and a second payment approval step from ₹5,00,000')

    # ── TDS ──
    def tds_setup(self):
        tds.ensure_tcs_ledger(self.t)
        tds.ensure_sections(self.t)
        sec = {x.code: x for x in TdsSection.objects.filter(tenant=self.t)}
        for name, code in (('Shree Krishna Fabricators', '194C'), ('Pune Roadways Logistics', '194C'),
                           ('Emerson Process Instruments', '194J-a'), ('Maharashtra Steel Suppliers', '194Q')):
            led = Ledger.objects.filter(tenant=self.t, name=name).first()
            if led:
                led.tds_section = sec[code]
                led.pan = led.gstin[2:12] if len(led.gstin) == 15 else led.pan
                led.save()
        r = tds.backfill(self.t)
        # The demo already paid TDS each month with a Payment voucher — record those challans (no second payment).
        paid = 0
        for m in tds.pending_by_month(self.t):
            if m['due_date'] < self.today:
                tds.create_challan(self.t, self.manager, 'TDS', m['month'], m['due_date'] - timedelta(days=1),
                                   challan_number=f'{m["month"]:%m}{paid + 1:03d}', bsr_code='0510308')
                paid += 1
        self.log(f'TDS sections set on suppliers; {r["linked"]} earlier deduction(s) linked; {paid} challan(s) recorded')

    # ── fixed assets ──
    def post(self, vtype, d, lines, user=None, **header):
        v = Voucher.objects.create(tenant=self.t, voucher_type=vtype, voucher_date=d, created_by=user or self.manager, **header)
        for i, (ledger, side, amount, *extra) in enumerate(lines, start=1):
            VoucherLine.objects.create(voucher=v, line_no=i, ledger=ledger, side=side, amount=D(amount), **(extra[0] if extra else {}))
        services.refresh_totals(v)
        v = services.submit_voucher(v, user or self.manager)
        while v.status == VoucherStatus.PENDING_APPROVAL:
            v = services.approve_voucher(v, self.approver if v.approval_level == 0 else self.manager)
        return v

    def fixed_assets(self):
        assets.setup_default_categories(self.t)
        AssetCategory.objects.filter(tenant=self.t, name='Computers').update(asset_ledger=self.L('Computers & Peripherals'))
        cats = {c.name: c for c in AssetCategory.objects.filter(tenant=self.t)}
        s = self.s
        steel = self.L('Maharashtra Steel Suppliers')
        buys = [('Forklift 3-tonne (electric)', 'Plant & Machinery', self.L('Plant & Machinery'), D('850000'), date(self.fy.start_date.year, 7, 10), 'FL-2291'),
                ('Dell Latitude laptops ×5', 'Computers', self.L('Computers & Peripherals'), D('325000'), date(self.fy.start_date.year, 8, 5), 'DL-7781')]
        for name, cat, ledger, cost, d, ref in buys:
            tax = (cost * D('0.09')).quantize(D('0.01'))
            v = self.post(VoucherType.PURCHASE, d, [(ledger, Side.DR, cost), (s.input_cgst_ledger, Side.DR, tax), (s.input_sgst_ledger, Side.DR, tax),
                                                    (steel, Side.CR, cost + 2 * tax, {'bill_type': 'NEW_REF', 'bill_reference': ref})],
                          reference_number=ref, narration=f'Purchase of {name}')
            FixedAsset.objects.create(tenant=self.t, name=name, category=cats[cat], purchase_date=d, put_to_use_date=d, cost=cost,
                                      residual_value=(cost * D('0.05')).quantize(D('0.01')), purchase_voucher=v, supplier=steel.name,
                                      invoice_number=ref, location='Bhosari plant', created_by=self.manager)
        run = assets.run_depreciation(self.t, self.last_month_end, self.manager)
        if run.voucher and run.voucher.status == VoucherStatus.PENDING_APPROVAL:
            services.approve_voucher(run.voucher, self.approver)
        self.log(f'2 assets bought and registered; depreciation up to {self.last_month_end:%b %Y}: ₹{run.total:,.2f}')

    # ── budget ──
    def budget(self):
        b, _ = Budget.objects.get_or_create(tenant=self.t, financial_year=self.fy, name='Company budget', defaults={'created_by': self.manager})
        ledgers = list(Ledger.objects.filter(tenant=self.t, nature__in=['INCOME', 'EXPENSE']))
        act = budgets.actuals(self.t, self.fy, [l.id for l in ledgers])
        months_done = max(1, (self.today.year - self.fy.start_date.year) * 12 + self.today.month - self.fy.start_date.month)
        tight = {'Salaries & Wages': D('0.9'), 'Power & Fuel': D('0.8'), 'Travelling & Conveyance': D('0.7'), 'Repairs & Maintenance': D('0.75')}
        lines = []
        for l in ledgers:
            total = sum((max(x, D('0')) for x in act.get(l.id, [])[:months_done]), D('0'))
            if not total:
                continue
            factor = D('1.10') if l.nature == 'INCOME' else tight.get(l.name, D('1.15'))
            monthly = (total / months_done * factor).quantize(D('1'))
            lines.append({'ledger': str(l.id), 'amounts': [str(monthly)] * 12})
        budgets.save_lines(b, lines)
        self.log(f'company budget with {len(lines)} heads (salaries, power, travel and repairs set tight)')

    # ── recurring ──
    def recurring(self):
        hdfc = self.L('HDFC Bank Current A/c')
        nxt = (self.today.replace(day=28) + timedelta(days=4)).replace(day=1)
        items = [('Factory rent', VoucherType.PAYMENT, 3, [(self.L('Rent'), 'DR', '85000'), (hdfc, 'CR', '85000')], True, False),
                 ('Term loan EMI', VoucherType.PAYMENT, 5, [(self.L('HDFC Term Loan'), 'DR', '41000'), (self.L('Interest on Term Loan'), 'DR', '15000'), (hdfc, 'CR', '56000')], True, False),
                 ('Audit fee provision', VoucherType.JOURNAL, 31, [(self.L('Professional & Audit Fees'), 'DR', '15000'), (self.L('Audit Fees Payable'), 'CR', '15000')], True, True)]
        from apps.finance.models_ext import RecurringVoucher
        for name, vt, day, lines, auto, rev in items:
            if RecurringVoucher.objects.filter(tenant=self.t, name=name).exists():
                continue
            RecurringVoucher.objects.create(
                tenant=self.t, name=name, voucher_type=vt, frequency='MONTHLY', day_of_month=day, start_date=nxt,
                next_run_date=schedules.first_date('MONTHLY', day, nxt), narration=name,
                lines=[{'ledger': str(l.id), 'side': sd, 'amount': a, 'bill_type': 'ON_ACCOUNT' if l.is_bill_wise else ''} for l, sd, a in lines],
                auto_post=auto, reverse_next_period=rev, created_by=self.manager)
        self.log('recurring rent, EMI and a self-reversing audit-fee provision from next month')

    # ── bank statement ──
    def bank_statement(self):
        hdfc = self.L('HDFC Bank Current A/c')
        start = self.fy.start_date                                                           # the whole year so far
        end = self.today - timedelta(days=4)
        entries = list(LedgerEntry.objects.filter(tenant=self.t, ledger=hdfc, entry_date__gte=start, entry_date__lte=end)
                       .exclude(voucher__status=VoucherStatus.CANCELLED).exclude(voucher__reversal_of__isnull=False)
                       .select_related('voucher', 'voucher__party_ledger').order_by('entry_date', 'created_at'))
        payments = [e for e in entries if e.credit]
        unpresented = {e.id for e in payments[-2:]}                               # two cheques not yet presented
        balance = services.ledger_balance(hdfc, start - timedelta(days=1))
        rows = []
        for i, e in enumerate(entries):
            if e.id in unpresented:
                continue
            v = e.voucher
            party = (v.party_ledger.name if v.party_ledger else v.narration[:30]).upper()
            lag = i % 3
            if e.debit:
                ref = v.instrument_number or f'UTR{v.voucher_date:%y%m%d}{i:04d}'
                rows.append((e.entry_date + timedelta(days=lag), f'NEFT CR-{party}-{ref}', ref, D('0'), e.debit))
            else:
                ref = v.instrument_number or f'N{v.voucher_date:%y%m%d}{i:03d}'
                rows.append((e.entry_date + timedelta(days=lag), f'NEFT DR-{party}/{ref}', ref, e.credit, D('0')))
        rows += [(self.last_month_end, 'SMS ALERT CHARGES INCL GST', '', D('17.70'), D('0')),
                 (self.last_month_end - timedelta(days=12), 'INT ON SWEEP FD 5004411', '', D('0'), D('4210.00')),
                 (end, 'IMPS P2A CHG + GST', '', D('11.80'), D('0'))]
        rows.sort(key=lambda r: r[0])
        buf = StringIO()
        w = csv.writer(buf)
        w.writerow(['HDFC BANK LTD'])
        w.writerow([f'Statement of account {hdfc.account_number} from {start:%d/%m/%Y} to {end:%d/%m/%Y}'])
        w.writerow([])
        w.writerow(['Date', 'Narration', 'Chq./Ref.No.', 'Value Dt', 'Withdrawal Amt.', 'Deposit Amt.', 'Closing Balance'])
        for d, narr, ref, wd, dep in rows:
            balance = balance - wd + dep
            w.writerow([f'{d:%d/%m/%y}', narr, ref, f'{d:%d/%m/%y}', f'{wd:,.2f}' if wd else '', f'{dep:,.2f}' if dep else '', f'{balance:,.2f}'])
        data = buf.getvalue().encode()
        DOCS.mkdir(exist_ok=True)
        (DOCS / 'sample_bank_statement_HDFC.csv').write_bytes(data)
        stmt, matched = banking.import_statement(self.t, hdfc, SimpleUploadedFile('HDFC_statement.csv', data), self.manager)
        banking.BankRule.objects.get_or_create(tenant=self.t, name='Bank charges', defaults={
            'contains': 'CHG', 'direction': 'OUT', 'ledger': self.L('Bank Charges'), 'narration': 'Bank charges as per statement'})
        banking.BankRule.objects.get_or_create(tenant=self.t, name='FD interest', defaults={
            'contains': 'INT ON', 'direction': 'IN', 'ledger': self.L('Interest Received'), 'narration': 'Interest on sweep FD'})
        self.log(f'HDFC statement: {stmt.line_count} lines imported, {matched} matched automatically')

    # ── GSTR-2B ──
    def gstr2b(self):
        period = self.last_month_end.replace(day=1)
        purchases = list(Voucher.objects.filter(tenant=self.t, voucher_type__in=['PURCHASE', 'EXPENSE'], status='POSTED',
                                                reversal_of__isnull=True, voucher_date__gte=period, voucher_date__lte=self.last_month_end,
                                                party_ledger__gstin__regex=r'^\d{2}').select_related('party_ledger'))
        docs = []
        s = self.s
        ids = {'igst': s.input_igst_ledger_id, 'cgst': s.input_cgst_ledger_id, 'sgst': s.input_sgst_ledger_id}
        for n, v in enumerate(purchases):
            if n == len(purchases) - 1 and len(purchases) > 2:
                continue                                              # supplier did not file → ITC at risk
            tax = {k: sum((l.amount for l in v.lines.all() if l.ledger_id == lid and l.side == 'DR'), D('0')) for k, lid in ids.items()}
            if not sum(tax.values()):
                continue
            taxable = sum((l.amount for l in v.lines.all() if l.side == 'DR' and l.ledger_id not in ids.values()), D('0'))
            if n == 0:
                tax['cgst'] += 250
                tax['sgst'] += 250                                     # supplier reported ₹500 more tax
            docs.append((v.party_ledger.gstin, v.party_ledger.name, v.reference_number, v.reference_date or v.voucher_date, v.amount, taxable, tax))
        emerson = self.L('Emerson Process Instruments')
        docs.append((emerson.gstin, emerson.name, 'EPI/26/1187', self.last_month_end - timedelta(days=3), D('23600'), D('20000'),
                     {'igst': D('0'), 'cgst': D('1800'), 'sgst': D('1800')}))
        by_sup = {}
        for g, name, num, d, val, txval, t in docs:
            by_sup.setdefault(g, {'ctin': g, 'trdnm': name, 'inv': []})['inv'].append(
                {'inum': num, 'dt': f'{d:%d-%m-%Y}', 'val': float(val), 'typ': 'R', 'itcavl': 'Y',
                 'items': [{'num': 1, 'rt': 18, 'txval': float(txval), 'igst': float(t['igst']), 'cgst': float(t['cgst']), 'sgst': float(t['sgst']), 'cess': 0}]})
        payload = {'data': {'gstin': s.company_gstin, 'rtnprd': f'{period:%m%Y}', 'docdata': {'b2b': list(by_sup.values())}}}
        raw = json.dumps(payload, indent=2).encode()
        (DOCS / 'sample_gstr2b.json').write_bytes(raw)
        up = gst.import_2b(self.t, self.manager, period, SimpleUploadedFile('GSTR2B.json', raw))
        r = gst.report_2b(up)['summary']
        self.log(f'GSTR-2B {period:%b %Y}: {r["matched"]} matched, {r["mismatch"]} differ, {r["not_in_books"]} not booked, {r["books_only"]} at risk')

    # ── foreign currency ──
    def foreign_currency(self):
        forex.ensure_currencies(self.t)
        usd = Currency.objects.get(tenant=self.t, code='USD')
        d0 = date(self.fy.start_date.year, 7, 15)
        for d, rate in ((d0, D('83.10')), (self.last_month_end, D('83.62')), (self.today, D('83.45'))):
            ExchangeRate.objects.update_or_create(tenant=self.t, currency=usd, rate_date=d, defaults={'rate': rate})
        gulf = Ledger.objects.filter(tenant=self.t, name='Gulf Pumps LLC').first()
        if not gulf:
            gulf = Ledger.objects.create(tenant=self.t, name='Gulf Pumps LLC', group=self.L('Deccan Petrochem Ltd').group, is_bill_wise=True,
                                         credit_days=60, state='Other Country', currency=usd, address='Jebel Ali Free Zone, Dubai', created_by=self.manager)
        fc = D('12000')
        inr = (fc * D('83.10')).quantize(D('0.01'))
        self.post(VoucherType.SALES, d0, [(gulf, Side.DR, inr, {'fc_amount': fc, 'bill_type': 'NEW_REF', 'bill_reference': 'EXP/26/004'}),
                                          (self.L('Sales Account'), Side.CR, inr, {'fc_amount': fc})],
                  currency=usd, exchange_rate=D('83.10'), reference_number='EXP/26/004', narration='Export of 4 centrifugal pumps under LUT (zero-rated)')
        self.log('USD customer Gulf Pumps LLC with a $12,000 export invoice; USD rates entered for revaluation')
