"""
Show every Phase 3 feature with realistic data — in the demo company only, so real books are never touched.

  venv\\Scripts\\python manage.py load_phase3_demo

Runs load_phase2_demo first, then adds, once:
  • a Bengaluru branch with its own GSTIN (own invoice numbers, own GST returns) and a Pune plant without one
  • analysis tags: Department (Sales / Production / Admin) and Project, with tagged expenses
  • inventory: two godowns, four stock items, purchases and sales with item rows, a godown transfer and
    the closing-stock journal for last month
  • supplier bank details, a cheque book, a written and printed cheque, and a draft supplier payment run
  • a bank feed reading an MT940 statement from backend/bank_feeds/hdfc
  • saved report views with a weekly e-mail schedule
  • a subsidiary "apodemosub" (75% owned, with a loan from the parent) in a consolidation group
  • an API key for a demo website (printed once, here)
  • practice-mode e-invoicing with an IRN and e-way bill on the Bengaluru sale
"""
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings as dj_settings
from django.contrib.auth.models import Permission, User
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.finance import apikeys, chain, cheques, consolidation, feeds, gsp, inventory, payments, report_center, services
from apps.finance.guardian import GST_CHARS
from apps.finance.models import AccountGroup, Ledger, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from apps.finance.models_ext import FinanceRole
from apps.finance.models_p3 import (
    BankFeed, Branch, ChequeBook, ConsolidationGroup, Dimension, DimensionValue, Godown, IntercompanyLedger, ReportSchedule,
    SavedReport, StockItem,
)
from apps.tenants.models import Tenant

D = Decimal


def gstin(prefix14):
    total = 0
    for i, ch in enumerate(prefix14):
        p = GST_CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += p // 36 + p % 36
    return prefix14 + GST_CHARS[(36 - total % 36) % 36]


class Command(BaseCommand):
    help = 'Add demo data that exercises every Phase 3 feature to the "apodemo" company'

    def handle(self, *args, **opts):
        call_command('load_phase2_demo')
        tenant = Tenant.objects.get(subdomain='apodemo')
        if tenant.financeauditlog_objects.filter(action='DEMO_PHASE3').exists():
            self.stdout.write(self.style.WARNING('Phase 3 demo data is already loaded. Log in with company code apodemo, user demo.'))
            return
        with transaction.atomic():
            key = Phase3(tenant, self.stdout).run()
        self.stdout.write(self.style.SUCCESS('Phase 3 demo ready: company code apodemo · user demo · password Demo@12345'))
        self.stdout.write('  Subsidiary: company code apodemosub · user subadmin · password Demo@12345')
        self.stdout.write(f'  Demo API key (shown only now): {key}')


class Phase3:
    def __init__(self, tenant, out):
        self.t, self.out = tenant, out
        self.today = timezone.localdate()
        self.s = services.get_settings(tenant)
        self.manager = User.objects.get(username='demo')
        self.approver = User.objects.get(username='approver1')
        self.month_start = self.today.replace(day=1)
        self.last_month_end = self.month_start - timedelta(days=1)

    def log(self, msg):
        self.out.write(f'  {msg}')

    def L(self, name, tenant=None):
        return Ledger.objects.get(tenant=tenant or self.t, name=name)

    def day(self, n):
        """n days ago, but never in a closed month."""
        return max(self.today - timedelta(days=n), self.today.replace(day=1) - timedelta(days=55))

    def post(self, vtype, d, lines, tenant=None, user=None, approver=None, **header):
        t, user = tenant or self.t, user or self.manager
        v = Voucher.objects.create(tenant=t, voucher_type=vtype, voucher_date=d, created_by=user, **header)
        for i, (ledger, side, amount, *extra) in enumerate(lines, start=1):
            VoucherLine.objects.create(voucher=v, line_no=i, ledger=ledger, side=side, amount=D(amount), **(extra[0] if extra else {}))
        services.refresh_totals(v)
        v = services.submit_voucher(v, user)
        from apps.finance.access import assert_can_approve
        from rest_framework.exceptions import PermissionDenied
        while v.status == VoucherStatus.PENDING_APPROVAL:
            for who in (approver, self.manager, self.approver):          # whoever the approval chain allows for this step
                if who is None:
                    continue
                try:
                    assert_can_approve(v, who)
                except PermissionDenied:
                    continue
                v = services.approve_voucher(v, who)
                break
            else:
                raise RuntimeError(f'No demo user can approve {v}')
        return v

    def run(self):
        self.branches()
        self.tags()
        self.inventory()
        key = self.payments_and_cheques()
        self.bank_feed()
        self.reports()
        self.group()
        self.einvoice()
        chain.anchor(self.t, self.manager, 'Demo fingerprint after Phase 3 data')
        services.audit(self.t, self.manager, 'DEMO_PHASE3', 'FinanceSettings', self.t.id, 'Phase 3 demo data')
        return key

    # ── branches with their own GSTIN ──
    def branches(self):
        home = self.s.company_gstin
        self.blr = Branch.objects.create(tenant=self.t, code='BLR', name='Bengaluru branch', gstin=gstin('29' + home[2:14]), state='Karnataka',
                                         address_line1='14, Residency Road', city='Bengaluru', pincode='560025', phone='08041234567')
        self.pune = Branch.objects.create(tenant=self.t, code='PNP', name='Pune plant', state='Maharashtra', address_line1='Plot 22, Chakan MIDC',
                                          city='Pune', pincode='410501')
        s = self.s
        s.address_line1 = s.address_line1 or '501, Business Bay, Shivajinagar'
        s.city, s.pincode = s.city or 'Pune', s.pincode or '411005'
        s.inventory_enabled, s.gsp_mode = True, 'SANDBOX'
        s.save()
        self.log(f'Branches: Bengaluru ({self.blr.gstin}) and Pune plant; inventory and practice e-invoicing switched on')

    # ── analysis tags ──
    def tags(self):
        dept = Dimension.objects.create(tenant=self.t, name='Department', sequence=1)
        proj = Dimension.objects.create(tenant=self.t, name='Project', sequence=2)
        v = {n: DimensionValue.objects.create(tenant=self.t, dimension=dept, name=n) for n in ('Sales', 'Production', 'Admin')}
        p = {n: DimensionValue.objects.create(tenant=self.t, dimension=proj, name=n) for n in ('Konkan refinery revamp', 'Pipeline AMC')}
        bank = self.L('HDFC Bank Current A/c')
        spend = [('Travelling & Conveyance', 18600, 'Sales', 'Konkan refinery revamp'), ('Travelling & Conveyance', 7400, 'Production', 'Pipeline AMC'),
                 ('Repairs & Maintenance', 26800, 'Production', 'Pipeline AMC'), ('Printing & Stationery', 4200, 'Admin', None),
                 ('Telephone & Internet', 6900, 'Admin', None), ('Travelling & Conveyance', 12300, 'Sales', None)]
        for n, (ledger, amt, d, pr) in enumerate(spend):
            tags = {str(dept.id): str(v[d].id), **({str(proj.id): str(p[pr].id)} if pr else {})}
            self.post(VoucherType.PAYMENT, self.day(3 + n * 4), [(self.L(ledger), Side.DR, amt), (bank, Side.CR, amt)],
                      narration=f'{ledger} — {d.lower()}', payment_mode='NEFT', tags=tags, branch=self.pune if d == 'Production' else None)
        self.log('Tags: Department and Project, six tagged payments (Production ones booked at the Pune plant)')

    # ── inventory ──
    def inventory(self):
        main = Godown.objects.create(tenant=self.t, name='Main store, Pune')
        blr_store = Godown.objects.create(tenant=self.t, name='Bengaluru warehouse', branch=self.blr)
        sales, purchase = self.L('Sales Account'), self.L('Purchase Account')
        mk = lambda **k: StockItem.objects.create(tenant=self.t, sales_ledger=sales, purchase_ledger=purchase, **k)
        pipe = mk(name='SS Pipe 2" Sch 40', category='Pipes', unit='MTR', hsn='7306', gst_rate=18, purchase_rate=950, sale_rate=1250,
                  reorder_level=150)
        valve = mk(name='Gate Valve 4" Class 150', category='Valves', unit='NOS', hsn='8481', gst_rate=18, purchase_rate=6500, sale_rate=8900, reorder_level=10)
        gauge = mk(name='Pressure Gauge 0-40 bar', category='Instruments', unit='NOS', hsn='9026', gst_rate=18, purchase_rate=1800, sale_rate=2600, reorder_level=20)
        mk(name='Installation & commissioning', category='Services', unit='OTH', hsn='998719', gst_rate=18, is_service=True, sale_rate=15000)
        inventory.ensure_ledgers(self.t)
        s = services.get_settings(self.t)
        cgst, sgst = s.input_cgst_ledger, s.input_sgst_ledger
        ocgst, osgst = s.output_cgst_ledger, s.output_sgst_ledger

        def invoice(vtype, d, party, rows, ref, branch=None, intra=True):
            taxable = sum(D(q) * D(r) for _, q, r, _ in rows)
            tax = (taxable * D('0.18')).quantize(D('0.01'))
            half = (tax / 2).quantize(D('0.01'))
            selling = vtype == VoucherType.SALES
            items = [{'ledger': str(sales.id if selling else purchase.id), 'stock_item': str(it.id), 'godown': str(g.id), 'description': it.name, 'hsn': it.hsn,
                      'qty': str(q), 'unit': it.unit, 'rate': str(r), 'amount': str(D(q) * D(r)), 'gst_rate': '18'} for it, q, r, g in rows]
            meta = {'mode': 'invoice', 'items': items, 'interState': not intra, 'party': str(party.id)}
            item_side, party_side = (Side.CR, Side.DR) if selling else (Side.DR, Side.CR)
            lines = [(sales if selling else purchase, item_side, taxable),
                     (ocgst if selling else cgst, item_side, half), (osgst if selling else sgst, item_side, tax - half),
                     (party, party_side, taxable + tax, {'bill_type': 'NEW_REF', 'bill_reference': ref, 'bill_due_date': d + timedelta(days=30)})]
            return self.post(vtype, d, lines, entry_mode='invoice', entry_meta=meta, reference_number=ref, reference_date=d, branch=branch,
                             narration=f'{"Sale" if selling else "Purchase"} of {", ".join(it.name for it, *_ in rows)}')

        ms = self.L('Maharashtra Steel Suppliers')
        emerson = self.L('Emerson Process Instruments')
        invoice(VoucherType.PURCHASE, self.day(40), ms, [(pipe, 450, 960, main)], 'MSS/2026/0418')
        invoice(VoucherType.PURCHASE, self.day(36), emerson, [(valve, 24, 6450, main), (gauge, 60, 1780, main)], 'EPI/26-27/1102')
        invoice(VoucherType.SALES, self.day(30), self.L('Konkan Refineries Ltd'), [(pipe, 220, 1240, main), (valve, 8, 8900, main)], 'KR-STK-001')
        inventory.create_journal(self.t, self.manager, 'TRANSFER', self.day(26), [
            {'item': str(pipe.id), 'godown': str(main.id), 'to_godown': str(blr_store.id), 'qty': '120'},
            {'item': str(gauge.id), 'godown': str(main.id), 'to_godown': str(blr_store.id), 'qty': '30'}], 'Stock for the Bengaluru branch')
        self.blr_sale = invoice(VoucherType.SALES, self.day(20), self.L('Deccan Petrochem Ltd'), [(pipe, 100, 1260, blr_store), (gauge, 25, 2600, blr_store)],
                                'DP-BLR-0007', branch=self.blr)
        inventory.create_journal(self.t, self.manager, 'ADJUST', self.day(15), [{'item': str(gauge.id), 'godown': str(main.id), 'qty': '-2'}],
                                 'Physical count: 2 gauges damaged')
        if self.last_month_end >= self.day(55):
            v, p = inventory.post_valuation(self.t, self.manager, self.last_month_end)
            if v is not None and v.status == VoucherStatus.PENDING_APPROVAL:
                services.approve_voucher(v, self.approver)
        self.log('Inventory: 2 godowns, 4 items, purchases & sales with item rows, a transfer to Bengaluru, a count adjustment, '
                 'last month\'s closing-stock journal')

    # ── cheques, supplier bank details and a payment run ──
    def payments_and_cheques(self):
        bank = self.L('HDFC Bank Current A/c')
        for name, acno, ifsc, bname in (('Shree Krishna Fabricators', '50100234567891', 'HDFC0001102', 'HDFC Bank'),
                                        ('Maharashtra Steel Suppliers', '36210100004455', 'BARB0PUNEXX', 'Bank of Baroda'),
                                        ('Pune Roadways Logistics', '912010033221100', 'UTIB0000123', 'Axis Bank'),
                                        ('Emerson Process Instruments', '00402560001234', 'ICIC0000040', 'ICICI Bank')):
            Ledger.objects.filter(tenant=self.t, name=name).update(account_number=acno, ifsc=ifsc, bank_name=bname)
        ChequeBook.objects.create(tenant=self.t, bank_ledger=bank, first_number=101, last_number=150, digits=6, received_on=self.day(50))
        cheques.save_layout(self.t, bank, {'fields': {}, 'width_mm': 203, 'height_mm': 92, 'font_size': 12, 'print_ac_payee': True})
        pay = self.post(VoucherType.PAYMENT, self.day(6), [(self.L('Pune Roadways Logistics'), Side.DR, 23600, {'bill_type': 'ON_ACCOUNT'}), (bank, Side.CR, 23600)],
                        narration='Freight for September dispatches', payment_mode='CHEQUE')
        c = cheques.issue(pay, self.manager)
        cheques.mark_printed(c, self.manager)
        cheques.record_spoilt(self.t, bank, '000102', self.manager, 'Mis-printed — amount in words cut off')

        bills = payments.payable_bills(self.t, self.today + timedelta(days=60))
        items = []
        for p in bills['parties']:
            if not p['bank_problems'] and p['bills']:
                b = p['bills'][0]
                items.append({'party': p['ledger_id'], 'bill_reference': b['bill_reference'], 'amount': str(min(b['pending'], D('150000')))})
            if len(items) == 2:
                break
        if items:
            payments.create_batch(self.t, self.manager, bank, self.today, 'NEFT', items, 'Demo run — press "Make payment vouchers"')
        role = FinanceRole.objects.get(tenant=self.t, name='Data Entry')
        _, raw = apikeys.create(self.t, self.manager, 'Demo website orders', role)
        self.log(f'Cheques: book 000101–000150, cheque {c.number} written & printed, leaf 000102 spoilt; '
                 f'supplier bank details; draft payment run with {len(items)} bill(s); API key for the demo website')
        return raw

    # ── a live bank feed (folder with an MT940 statement) ──
    def bank_feed(self):
        bank = self.L('HDFC Bank Current A/c')
        folder = Path(dj_settings.BASE_DIR) / 'bank_feeds' / 'hdfc'
        folder.mkdir(parents=True, exist_ok=True)
        d1, d2, d3 = self.day(5), self.day(4), self.day(2)
        text = '\n'.join([
            ':20:DEMO-STMT', ':25:50200012345678', ':28C:1/1', f':60F:C{d1:%y%m%d}INR1000000,00',
            f':61:{d1:%y%m%d}{d1:%m%d}D23600,00NCHK000101//HDFC0001', ':86:CHQ PAID 000101 PUNE ROADWAYS LOGISTICS',
            f':61:{d2:%y%m%d}{d2:%m%d}D354,00NCHGNONREF', ':86:SMS ALERT CHARGES INCL GST',
            f':61:{d3:%y%m%d}{d3:%m%d}C1250,00NINTNONREF', ':86:SB INTEREST CREDIT', f':62F:C{d3:%y%m%d}INR977296,00', '-'])
        (folder / f'HDFC_{d3:%Y%m%d}.sta').write_text(text, encoding='utf-8')
        feed = BankFeed.objects.create(tenant=self.t, bank_ledger=bank, source='FOLDER', folder_path=str(folder))
        feeds.poll(feed)
        self.log(f'Bank feed: folder {folder} — {feed.last_status}')

    # ── saved reports and a schedule ──
    def reports(self):
        dept = Dimension.objects.get(tenant=self.t, name='Department')
        a = SavedReport.objects.create(tenant=self.t, name='Monthly P&L', report='profit_loss', params={'period': 'last_month'}, owner=self.manager)
        b = SavedReport.objects.create(tenant=self.t, name='Receivables — every Monday', report='receivables', params={'as_of': 'today'}, owner=self.manager)
        SavedReport.objects.create(tenant=self.t, name='P&L by department (this year)', report='tag_pnl', params={'period': 'this_fy', 'dimension': str(dept.id)}, owner=self.manager)
        SavedReport.objects.create(tenant=self.t, name='Bengaluru branch P&L', report='profit_loss', params={'period': 'this_fy', 'branch': str(self.blr.id)}, owner=self.manager)
        for saved, freq in ((b, 'WEEKLY'), (a, 'MONTHLY')):
            x = ReportSchedule(tenant=self.t, saved_report=saved, frequency=freq, weekday=0, day_of_month=2, hour=9,
                               recipients='directors@apocorp-demo.in', created_by=self.manager)
            x.next_run_at = report_center.next_run(x)
            x.save()
        report_center.run_saved(b, ReportSchedule.objects.get(saved_report=b))
        self.log('Report centre: 4 saved views, weekly and monthly e-mail schedules, one run kept for download')

    # ── consolidation: a 75% subsidiary ──
    def group(self):
        sub = Tenant.objects.create(company_name='ApoCorp Demo Exports Pvt Ltd', subdomain='apodemosub', gstin=gstin('27AAKCA5678E1Z'))
        boss = User.objects.create_user('subadmin', password='Demo@12345', first_name='Sub', last_name='Admin')
        boss.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
        TenantUser.objects.create(user=boss, tenant=sub, role='manager')
        services.initialize_finance(sub, boss, company_state='Maharashtra', company_gstin=sub.gstin, books_beginning=self.today.replace(month=4, day=1)
                                    if self.today.month >= 4 else self.today.replace(year=self.today.year - 1, month=4, day=1))
        from apps.finance.models import ApprovalRule
        ApprovalRule.objects.filter(tenant=sub).update(is_active=False)
        g = lambda n: AccountGroup.objects.get(tenant=sub, name=n)
        mk = lambda name, grp, **k: Ledger.objects.create(tenant=sub, name=name, group=g(grp), created_by=boss, **k)
        sbank = mk('SBI Current A/c', 'Bank Accounts')
        share = mk('Share Capital', 'Capital Account')
        loan = mk('Loan from ApoCorp Demo Industries', 'Unsecured Loans')
        cust = mk('Gulf Engineering FZE', 'Sundry Debtors', is_bill_wise=True)
        acq = self.day(50)
        self.post(VoucherType.RECEIPT, acq, [(sbank, Side.DR, 1000000), (share, Side.CR, 1000000)], tenant=sub, user=boss,
                  narration='Share capital subscribed')
        self.post(VoucherType.RECEIPT, self.day(45), [(sbank, Side.DR, 500000), (loan, Side.CR, 500000)], tenant=sub, user=boss,
                  narration='Loan from the parent')
        self.post(VoucherType.SALES, self.day(20), [(cust, Side.DR, 840000, {'bill_type': 'NEW_REF', 'bill_reference': 'EXP-001'}),
                                                    (Ledger.objects.get(tenant=sub, name='Sales Account'), Side.CR, 840000)],
                  tenant=sub, user=boss, narration='Export of valves (LUT, zero-rated)', reference_number='EXP-001')
        self.post(VoucherType.PAYMENT, self.day(12), [(Ledger.objects.get(tenant=sub, name='Salaries & Wages'), Side.DR, 210000), (sbank, Side.CR, 210000)],
                  tenant=sub, user=boss, narration='Salaries', payment_mode='NEFT')
        code = consolidation.make_link_code(sub, boss)

        bank = self.L('HDFC Bank Current A/c')
        inv_grp = AccountGroup.objects.get(tenant=self.t, name='Investments')
        adv_grp = AccountGroup.objects.get(tenant=self.t, name='Loans & Advances (Asset)')
        inv = Ledger.objects.create(tenant=self.t, name='Investment in ApoCorp Demo Exports', group=inv_grp, created_by=self.manager)
        lent = Ledger.objects.create(tenant=self.t, name='Loan to ApoCorp Demo Exports', group=adv_grp, created_by=self.manager)
        # A big customer pays first, so the investment does not overdraw the bank.
        self.post(VoucherType.RECEIPT, self.day(52), [(bank, Side.DR, 1500000), (self.L('Mahagenco Thermal Power Station'), Side.CR, 1500000, {'bill_type': 'ON_ACCOUNT'})],
                  narration='Advance received against the boiler-tube order', payment_mode='RTGS', instrument_number='MAHAG26092401')
        clerk = User.objects.get(username='accounts_apodemo')       # large payments: entered by the accountant, approved by two others
        self.post(VoucherType.PAYMENT, acq, [(inv, Side.DR, 750000), (bank, Side.CR, 750000)], narration='Shares in ApoCorp Demo Exports (75%)',
                  payment_mode='RTGS', user=clerk)
        self.post(VoucherType.PAYMENT, self.day(45), [(lent, Side.DR, 500000), (bank, Side.CR, 500000)], narration='Loan to the subsidiary',
                  payment_mode='RTGS', user=clerk)
        grp = ConsolidationGroup.objects.create(tenant=self.t, name='ApoCorp Demo Group', created_by=self.manager)
        consolidation.add_member(grp, code, 75, acq, inv, self.manager)
        IntercompanyLedger.objects.create(group=grp, ledger=lent, counterparty=sub)
        IntercompanyLedger.objects.create(group=grp, ledger=loan, counterparty=self.t)
        self.log('Group: subsidiary apodemosub (75%, user subadmin / Demo@12345) with a ₹5 lakh intercompany loan, in "ApoCorp Demo Group"')

    # ── practice e-invoice on the Bengaluru sale ──
    def einvoice(self):
        Ledger.objects.filter(tenant=self.t, name='Deccan Petrochem Ltd').update(address='Plot 7, Peenya Industrial Area', pincode='560058')
        v = Voucher.objects.get(pk=self.blr_sale.pk)
        try:
            gsp.generate_irn(v, self.manager)
            gsp.eway_by_irn(v, self.manager, {'distance_km': 12, 'vehicle_number': 'KA01AB1234', 'transport_mode': '1'})
            self.log(f'E-invoice (practice mode): IRN and e-way bill for {v.voucher_number}')
        except Exception as exc:                       # never stop the demo for this
            self.log(f'E-invoice skipped: {exc}')
