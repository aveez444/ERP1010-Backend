"""
Fill a company with realistic demo data, from April of the current financial year up to today.

  venv\\Scripts\\python manage.py load_demo_data --tenant apocorp

Everything goes through the normal validation and posting rules (services.py), exactly as if
it had been typed on the screens. Existing data is kept. Runs once per company.

What it creates
  • Ledgers: 3 banks, cash, petty cash, 5 customers, 5 suppliers, fixed assets, stock, deposit,
    term loan, capital, income and expense heads — with opening balances that balance.
  • Every month: sales and service invoices, supplier bills (GST, IGST, TDS), customer receipts
    (some partial, some with TDS), supplier payments, salaries, rent, loan EMI, power, phone,
    TDS deposit, bank charges, cash withdrawals, petty-cash top-ups, small cash expenses,
    depreciation.
  • One credit note, one debit note, interest received, scrap sale, an audit-fee provision.
  • Workflow examples: vouchers approved by a manager, one rejected, one cancelled (with its
    reversal), drafts, and vouchers still waiting for approval.
  • April and May are closed (locked) to show month-end locking.
"""
import random
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.finance import services
from apps.finance.models import (
    AccountGroup, CostCentre, FinanceAuditLog, Ledger, Voucher, VoucherLine, VoucherStatus,
)
from apps.tenants.models import Tenant

D = Decimal
R2 = Decimal('0.01')


class Command(BaseCommand):
    help = 'Load realistic demo data (ledgers + six months of vouchers) into a company'

    def add_arguments(self, parser):
        parser.add_argument('--tenant', default='apocorp', help='Company code (default: apocorp)')

    def handle(self, *args, **opts):
        tenant = Tenant.objects.filter(subdomain__iexact=opts['tenant']).first()
        if not tenant:
            raise CommandError(f'No company with code "{opts["tenant"]}".')
        if FinanceAuditLog.objects.filter(tenant=tenant, action='DEMO_DATA').exists():
            self.stdout.write(self.style.WARNING('Demo data is already loaded for this company. Nothing to do.'))
            return
        with transaction.atomic():
            Loader(tenant, self.stdout, self.style).run()


class Loader:
    def __init__(self, tenant, out, style):
        self.t = tenant
        self.out = out
        self.style = style
        self.rng = random.Random(2026)
        self.today = timezone.localdate()
        self.count = {'posted': 0, 'pending': 0, 'other': 0}

    # ── helpers ─────────────────────────────────────────────────────────────
    def log(self, msg):
        self.out.write(msg)

    def group(self, name):
        return AccountGroup.objects.get(tenant=self.t, name=name)

    def ledger(self, name, group, **fields):
        led = Ledger.objects.filter(tenant=self.t, name=name).first()
        if not led:
            led = Ledger(tenant=self.t, name=name, group=self.group(group), created_by=self.manager)
        for k, v in fields.items():
            setattr(led, k, v)
        led.save()
        return led

    def cc(self, name):
        obj, _ = CostCentre.objects.get_or_create(tenant=self.t, name=name)
        return obj

    def users(self):
        managers = TenantUser.objects.filter(tenant=self.t, role='manager', is_active=True).select_related('user')
        if not managers:
            raise CommandError('The company needs at least one manager.')
        self.manager = next((m.user for m in managers if m.user.username == 'admin'), managers[0].user)
        # One clerk login per company (a login belongs to exactly one company).
        name = 'accounts1' if self.t.subdomain == 'apocorp' else f'accounts_{self.t.subdomain}'
        clerk = User.objects.filter(username=name).first()
        if not clerk:
            clerk = User(username=name, first_name='Accounts', last_name='Executive')
            clerk.set_password('Accounts@12345')
            clerk.save()
            TenantUser.objects.create(user=clerk, tenant=self.t, role='employee')
            self.log(f'  created employee login: {name} / Accounts@12345')
        clerk.user_permissions.add(*Permission.objects.filter(content_type__app_label='finance'))
        self.clerk = clerk

    def voucher(self, vtype, d, lines, *, submit=True, approve=True, maker=None, **header):
        """lines: (ledger, side, amount, {extra line fields})"""
        v = Voucher.objects.create(tenant=self.t, voucher_type=vtype, voucher_date=d,
                                   created_by=maker or self.clerk, **header)
        for i, line in enumerate(lines, start=1):
            ledger, side, amount = line[:3]
            extra = line[3] if len(line) > 3 else {}
            VoucherLine.objects.create(voucher=v, line_no=i, ledger=ledger, side=side,
                                       amount=D(amount).quantize(R2), **extra)
        services.refresh_totals(v)
        if not submit:
            self.count['other'] += 1
            return v
        v = services.submit_voucher(v, maker or self.clerk)
        if v.status == VoucherStatus.PENDING_APPROVAL and approve:
            v = services.approve_voucher(v, self.manager)
        self.count['posted' if v.status == VoucherStatus.POSTED else 'pending'] += 1
        return v

    def pending_on(self, ledger, ref):
        info = services.bill_outstanding(self.t, ledger).get(ref)
        return abs(info['pending']) if info else D('0')

    def gst(self, kind, taxable, rate, inter, side, cc=None):
        """Tax lines for a purchase (kind='input') or sale (kind='output')."""
        s = self.settings
        tax = (D(taxable) * D(rate) / 100).quantize(R2)
        if not tax:
            return []
        if inter:
            return [(getattr(s, f'{kind}_igst_ledger'), side, tax)]
        half = (tax / 2).quantize(R2)
        return [(getattr(s, f'{kind}_cgst_ledger'), side, half), (getattr(s, f'{kind}_sgst_ledger'), side, tax - half)]

    @staticmethod
    def total(lines, side):
        return sum((D(l[2]) for l in lines if l[1] == side), D('0'))

    # ── masters ─────────────────────────────────────────────────────────────
    def masters(self):
        s = self.settings
        self.fy_start = services.fy_start_for(self.today)

        # Banks & cash
        self.hdfc = self.ledger('HDFC Bank Current A/c', 'Bank Accounts', bank_name='HDFC Bank', account_number='50200012345678',
                                ifsc='HDFC0000123', branch='Pune Camp', opening_balance=D('2500000'), opening_side='DR')
        self.icici = self.ledger('ICICI Bank CC A/c', 'Bank OD A/c', bank_name='ICICI Bank', account_number='000405123456',
                                 ifsc='ICIC0000004', branch='Pune Main', opening_balance=D('350000'), opening_side='CR')
        self.cash = Ledger.objects.get(tenant=self.t, name='Cash')
        self.cash.opening_balance, self.cash.opening_side = D('150000'), 'DR'
        self.cash.save()
        self.petty = self.ledger('Petty Cash', 'Cash-in-Hand', opening_balance=D('15000'), opening_side='DR')

        # Customers
        C = lambda name, state, days, gstin, **kw: self.ledger(name, 'Sundry Debtors', state=state, credit_days=days,
                                                               gstin=gstin, is_bill_wise=True, **kw)
        self.customers = [
            C('Deccan Petrochem Ltd', 'Karnataka', 30, '29AAACD9876P1Z3', contact_person='R. Hegde', phone='8045671234'),
            C('Konkan Refineries Ltd', 'Maharashtra', 45, '27AABCK2468Q1Z7', contact_person='S. Patil', phone='2227561100'),
            C('Gujarat Gas Processing Ltd', 'Gujarat', 30, '24AAACG1357R1Z1', contact_person='M. Shah', phone='7926583300'),
            C('Mahagenco Thermal Power Station', 'Maharashtra', 60, '27AAACM2468S1Z9', contact_person='A. Deshmukh',
              phone='7122561200', opening_balance=D('472000'), opening_side='DR'),
            C('Bharat Fertilisers Ltd', 'Tamil Nadu', 30, '33AAACB9753T1Z6', contact_person='K. Raman', phone='4428461100'),
        ]
        # Suppliers
        V = lambda name, state, days, gstin, **kw: self.ledger(name, 'Sundry Creditors', state=state, credit_days=days,
                                                               gstin=gstin, is_bill_wise=True, **kw)
        self.suppliers = {
            'steel': V('Maharashtra Steel Suppliers', 'Maharashtra', 45, '27AADCM5678L1Z9', phone='2025671188',
                       opening_balance=D('118000'), opening_side='CR'),
            'fab': V('Shree Krishna Fabricators', 'Maharashtra', 30, '27ABCPS1234K1Z2', phone='9820012345'),
            'valves': V('Gujarat Valves Pvt Ltd', 'Gujarat', 30, '24AAECG4321M1Z4', phone='2652340011'),
            'instr': V('Emerson Process Instruments', 'Maharashtra', 30, '27AAACE4455N1Z8', phone='2066882200'),
            'freight': V('Pune Roadways Logistics', 'Maharashtra', 15, '27AAKFP3344C1Z5', phone='9890011223'),
        }

        # Assets, liabilities, capital
        self.plant = self.ledger('Plant & Machinery', 'Fixed Assets', opening_balance=D('1800000'), opening_side='DR')
        self.computers = self.ledger('Computers & Peripherals', 'Fixed Assets', opening_balance=D('320000'), opening_side='DR')
        self.ledger('Furniture & Fixtures', 'Fixed Assets', opening_balance=D('150000'), opening_side='DR')
        self.ledger('Inventory (Stock-in-Hand)', 'Stock-in-Hand', opening_balance=D('650000'), opening_side='DR')
        self.ledger('Security Deposit - Factory Rent', 'Deposits (Asset)', opening_balance=D('300000'), opening_side='DR')
        self.loan = self.ledger('HDFC Term Loan', 'Secured Loans', opening_balance=D('1200000'), opening_side='CR')
        self.audit_payable = self.ledger('Audit Fees Payable', 'Provisions')
        self.capital = self.ledger('Partners Capital A/c', 'Capital Account')

        # Income & expense heads
        self.sales = Ledger.objects.get(tenant=self.t, name='Sales Account')
        self.purchase = Ledger.objects.get(tenant=self.t, name='Purchase Account')
        self.service_income = self.ledger('Service & Commissioning Income', 'Direct Incomes')
        self.scrap = self.ledger('Scrap Sales', 'Indirect Incomes')
        self.interest_recd = Ledger.objects.get(tenant=self.t, name='Interest Received')
        self.jobwork = self.ledger('Job Work Charges', 'Direct Expenses')
        self.power = self.ledger('Power & Fuel', 'Direct Expenses')
        self.freight_in = Ledger.objects.get(tenant=self.t, name='Freight Inward')
        self.salaries = Ledger.objects.get(tenant=self.t, name='Salaries & Wages')
        self.rent = Ledger.objects.get(tenant=self.t, name='Rent')
        self.phone = Ledger.objects.get(tenant=self.t, name='Telephone & Internet')
        self.stationery = Ledger.objects.get(tenant=self.t, name='Printing & Stationery')
        self.travel = Ledger.objects.get(tenant=self.t, name='Travelling & Conveyance')
        self.repairs = Ledger.objects.get(tenant=self.t, name='Repairs & Maintenance')
        self.depreciation = Ledger.objects.get(tenant=self.t, name='Depreciation')
        self.bank_charges = Ledger.objects.get(tenant=self.t, name='Bank Charges')
        self.tds_recv = Ledger.objects.get(tenant=self.t, name='TDS Receivable')
        self.staff_welfare = self.ledger('Staff Welfare', 'Indirect Expenses')
        self.courier = self.ledger('Postage & Courier', 'Indirect Expenses')
        self.prof_fees = self.ledger('Professional & Audit Fees', 'Indirect Expenses')
        self.loan_interest = self.ledger('Interest on Term Loan', 'Indirect Expenses')
        self.tds_payable = s.tds_payable_ledger
        self.salary_bank = Ledger.objects.filter(tenant=self.t, name='YES BANK').first() or self.hdfc

        # Cost centres
        self.cc_prod, self.cc_sales = self.cc('Production'), self.cc('Sales')
        self.cc_ho, self.cc_proj = self.cc('Head Office'), self.cc('Projects')

        # Capital balances every opening balance (including ledgers that already existed)
        net = D('0')
        for led in Ledger.objects.filter(tenant=self.t).exclude(pk=self.capital.pk):
            net += services.signed_opening(led)
        self.capital.opening_balance = abs(net)
        self.capital.opening_side = 'CR' if net >= 0 else 'DR'
        self.capital.save()
        self.log(f'  opening balances set; Partners Capital = {services.inr(abs(net))} {self.capital.opening_side}')

    # ── plan ────────────────────────────────────────────────────────────────
    def months(self):
        m = date(self.fy_start.year, self.fy_start.month, 1)
        while m <= self.today:
            yield m
            m = date(m.year + (m.month // 12), m.month % 12 + 1, 1)

    def day(self, month, d):
        return date(month.year, month.month, d)

    def plan(self):
        ev = []   # (date, order, callable)
        add = lambda d, fn, order=5: ev.append((d, order, fn)) if d <= self.today else None
        pick = lambda lo, hi, step=5000: self.rng.randrange(lo, hi + step, step)
        receipt_delay = [32, 48, 40, 75, 30]
        supplier_pay = {'steel': 40, 'fab': 28, 'valves': 33, 'instr': 30, 'freight': 12}
        inv_no, bill_no = [0], {}

        for mi, m in enumerate(self.months()):
            is_current = m.year == self.today.year and m.month == self.today.month

            # ── sales & service invoices ──
            for d, cust_i, lo, hi in ((8, mi % 5, 600000, 1500000), (22, (mi + 2) % 5, 400000, 1000000)):
                inv_no[0] += 1
                ref = f'INV/26-27/{inv_no[0]:04d}'
                cust = self.customers[cust_i]
                taxable = pick(lo, hi)
                add(self.day(m, d), self.make_sale(cust, ref, taxable, self.sales, 'Supply of analyser systems'))
                if cust_i != 3 or mi % 2 == 0:
                    pay_date = self.day(m, d) + timedelta(days=receipt_delay[cust_i])
                    add(pay_date, self.make_receipt(cust, ref, taxable, partial=(inv_no[0] % 4 == 0),
                                                    tds=cust_i in (1, 3), bank=self.icici if cust_i == 2 else self.hdfc), 6)
            inv_no[0] += 1
            ref = f'INV/26-27/{inv_no[0]:04d}'
            svc_cust = self.customers[1 if mi % 2 else 3]
            add(self.day(m, 26), self.make_sale(svc_cust, ref, 120000, self.service_income, 'Commissioning & site services', cc=self.cc_proj))

            # ── supplier bills ──
            for key, d, ledger, lo, hi, rate, cc, tds in (
                ('steel', 5, self.purchase, 200000, 450000, 18, self.cc_prod, 0),
                ('valves', 12, self.purchase, 120000, 280000, 18, self.cc_prod, 0),
                ('fab', 18, self.jobwork, 60000, 140000, 18, self.cc_prod, 2),
                ('instr', 20, self.purchase, 80000, 200000, 18, self.cc_proj, 0),
                ('freight', 24, self.freight_in, 18000, 35000, 5, self.cc_prod, 0),
            ):
                bill_no[key] = bill_no.get(key, 0) + 1
                sup = self.suppliers[key]
                ref = f'{key[:3].upper()}/{m.strftime("%b").upper()}/{bill_no[key]:03d}'
                taxable = pick(lo, hi, 1000 if key == 'freight' else 5000)
                add(self.day(m, d), self.make_purchase(sup, ref, ledger, taxable, rate, cc, tds))
                pay_date = self.day(m, d) + timedelta(days=supplier_pay[key])
                add(pay_date, self.make_supplier_payment(sup, ref, bank=self.icici if key == 'valves' else self.hdfc), 6)

            # ── monthly routine ──
            last_day = (self.day(m, 28) if m.month == 2 else self.day(m, 30 if m.month in (4, 6, 9, 11) else 31))
            add(self.day(m, 1), self.simple_payment(self.salaries, 425000, f'Salaries for {(m - timedelta(days=1)).strftime("%B %Y")}',
                                                    cc=self.cc_ho, approve=not is_current, bank=self.salary_bank), 1)
            add(self.day(m, 2), self.contra(self.cash, self.hdfc, 60000, 'Cash withdrawn for factory expenses', 'CHEQUE', f'0045{mi:02d}'))
            add(self.day(m, 3), self.simple_payment(self.rent, 85000, f'Factory rent — {m.strftime("%B")}', cc=self.cc_ho))
            add(self.day(m, 3), self.contra(self.petty, self.cash, 20000, 'Petty cash top-up'), 6)
            add(self.day(m, 5), self.emi(m))
            add(self.day(m, 7), self.tds_deposit(m))
            add(self.day(m, 10), self.simple_payment(self.power, pick(48000, 62000, 500), f'MSEDCL electricity bill — {m.strftime("%B")}', cc=self.cc_prod))
            add(self.day(m, 15), self.simple_payment(self.phone, 4720, 'Airtel leased line and mobiles', cc=self.cc_ho))
            add(self.day(m, 27), self.simple_payment(self.bank_charges, 590, 'Bank charges — NEFT/RTGS', mode=''))
            for d, ledger, amount, gst_rate, ref, narration in (
                (6, self.stationery, 2000, 18, 'STN', 'Printer cartridges and stationery'),
                (11, self.travel, 3450, 0, 'TRV', 'Local conveyance — site visits'),
                (16, self.staff_welfare, 4200, 0, 'SWF', 'Tea, snacks and water for shop floor'),
                (23, self.repairs, 5000, 18, 'RPR', 'Compressor servicing'),
            ):
                add(self.day(m, d), self.cash_expense(self.petty, ledger, amount, gst_rate, f'{ref}/{m.month:02d}{d:02d}', narration))
            add(self.day(m, 19), self.cash_expense(self.cash, self.courier, 1000, 18, f'BD/{m.month:02d}19', 'Courier of drawings to customers'))
            add(last_day, self.depreciation_journal(m, approve=not is_current), 8)

        # ── one-off events ──
        q1_end = date(self.fy_start.year, 6, 30)
        add(q1_end, self.interest_receipt(18450, 'Interest on fixed deposit — Q1'), 7)
        add(q1_end, self.audit_provision(q1_end, 45000, 'Provision for statutory audit fees — Q1'), 8)
        add(date(self.fy_start.year, 7, 14), self.scrap_sale(8500))
        add(date(self.fy_start.year, 7, 18), self.credit_note())
        add(date(self.fy_start.year, 8, 21), self.debit_note())
        add(date(self.fy_start.year, 8, 9), self.cancelled_duplicate())
        add(self.today - timedelta(days=4), self.rejected_journal())
        add(self.today - timedelta(days=2), self.audit_provision(self.today - timedelta(days=2), 45000,
                                                                 'Provision for statutory audit fees — Q2', approve=False), 8)
        add(self.today - timedelta(days=1), self.draft_sale())
        add(self.today, self.draft_payment())
        return sorted(ev, key=lambda e: (e[0], e[1]))

    # ── voucher builders (each returns a function run on its date) ──────────
    def make_sale(self, cust, ref, taxable, income_ledger, narration, cc=None):
        def run(d):
            inter = cust.state != self.settings.company_state
            lines = [(income_ledger, 'CR', taxable, {'cost_centre': cc or self.cc_sales})] + self.gst('output', taxable, 18, inter, 'CR')
            total = self.total(lines, 'CR')
            lines.insert(0, (cust, 'DR', total, {'bill_type': 'NEW_REF', 'bill_reference': ref,
                                                 'bill_due_date': d + timedelta(days=cust.credit_days)}))
            self.voucher('SALES', d, lines, reference_number=ref, reference_date=d, narration=f'{narration} — {ref}')
        return run

    def make_receipt(self, cust, ref, taxable, partial=False, tds=False, bank=None):
        def run(d):
            pending = self.pending_on(cust, ref)
            if not pending:
                return
            amount = (pending * D('0.6')).quantize(D('1')) if partial else pending
            tds_amt = (D(taxable) * D('0.02')).quantize(R2) if (tds and not partial) else D('0')
            lines = [(bank, 'DR', amount - tds_amt)]
            if tds_amt:
                lines.append((self.tds_recv, 'DR', tds_amt))
            lines.append((cust, 'CR', amount, {'bill_type': 'AGST_REF', 'bill_reference': ref}))
            note = ' (part payment)' if partial else (' — TDS 2% deducted by customer' if tds_amt else '')
            self.voucher('RECEIPT', d, lines, payment_mode='RTGS' if amount > 200000 else 'NEFT',
                         instrument_number=f'UTR{d:%y%m%d}{self.rng.randrange(100000, 999999)}',
                         instrument_date=d, narration=f'Received against {ref}{note}')
        return run

    def make_purchase(self, sup, ref, ledger, taxable, rate, cc, tds_pct):
        def run(d):
            inter = sup.state != self.settings.company_state
            lines = [(ledger, 'DR', taxable, {'cost_centre': cc})] + self.gst('input', taxable, rate, inter, 'DR')
            total = self.total(lines, 'DR')
            tds = (D(taxable) * D(tds_pct) / 100).quantize(R2)
            lines.append((sup, 'CR', total - tds, {'bill_type': 'NEW_REF', 'bill_reference': ref,
                                                   'bill_due_date': d + timedelta(days=sup.credit_days)}))
            if tds:
                lines.append((self.tds_payable, 'CR', tds))
            what = {'Job Work Charges': 'Fabrication job work', 'Freight Inward': 'Freight inward'}.get(ledger.name, 'Material purchase')
            self.voucher('PURCHASE', d, lines, reference_number=ref, reference_date=d,
                         narration=f'{what} — bill {ref}' + (f' (TDS 194C {tds_pct}%)' if tds else ''))
        return run

    def make_supplier_payment(self, sup, ref, bank):
        def run(d):
            pending = self.pending_on(sup, ref)
            if not pending:
                return
            approve = d < self.today - timedelta(days=3)
            self.voucher('PAYMENT', d, [(sup, 'DR', pending, {'bill_type': 'AGST_REF', 'bill_reference': ref}), (bank, 'CR', pending)],
                         approve=approve, payment_mode='NEFT', instrument_number=f'N{d:%y%m%d}{self.rng.randrange(10000, 99999)}',
                         instrument_date=d, narration=f'Payment of bill {ref}')
        return run

    def simple_payment(self, ledger, amount, narration, cc=None, approve=True, mode='NEFT', bank=None):
        def run(d):
            extra = {'cost_centre': cc} if cc else {}
            self.voucher('PAYMENT', d, [(ledger, 'DR', amount, extra), (bank or self.hdfc, 'CR', amount)], approve=approve,
                         payment_mode=mode, narration=narration)
        return run

    def contra(self, to_ledger, from_ledger, amount, narration, mode='', inst=''):
        def run(d):
            self.voucher('CONTRA', d, [(to_ledger, 'DR', amount), (from_ledger, 'CR', amount)],
                         payment_mode=mode, instrument_number=inst, narration=narration)
        return run

    def emi(self, m):
        def run(d):
            self.voucher('PAYMENT', d, [(self.loan, 'DR', 45000), (self.loan_interest, 'DR', 11000), (self.hdfc, 'CR', 56000)],
                         payment_mode='OTHER', narration=f'Term loan EMI — {m.strftime("%B %Y")} (auto-debit)')
        return run

    def tds_deposit(self, m):
        def run(d):
            due = -services.ledger_balance(self.tds_payable, d - timedelta(days=d.day))
            if due <= 0:
                return
            self.voucher('PAYMENT', d, [(self.tds_payable, 'DR', due), (self.hdfc, 'CR', due)], payment_mode='NEFT',
                         narration=f'TDS deposited for {(d - timedelta(days=d.day)).strftime("%B %Y")} (challan 281)')
        return run

    def cash_expense(self, paid_from, ledger, amount, gst_rate, ref, narration):
        def run(d):
            lines = [(ledger, 'DR', amount, {'cost_centre': self.cc_prod if ledger == self.repairs else self.cc_ho})]
            lines += self.gst('input', amount, gst_rate, False, 'DR')
            lines.append((paid_from, 'CR', self.total(lines, 'DR')))
            self.voucher('EXPENSE', d, lines, reference_number=ref, reference_date=d, narration=narration)
        return run

    def depreciation_journal(self, m, approve=True):
        def run(d):
            self.voucher('JOURNAL', d, [(self.depreciation, 'DR', 20000), (self.plant, 'CR', 15000), (self.computers, 'CR', 5000)],
                         approve=approve, narration=f'Depreciation for {m.strftime("%B %Y")} (straight line)')
        return run

    def audit_provision(self, d0, amount, narration, approve=True):
        def run(d):
            self.voucher('JOURNAL', d, [(self.prof_fees, 'DR', amount, {'cost_centre': self.cc_ho}), (self.audit_payable, 'CR', amount)],
                         approve=approve, narration=narration)
        return run

    def interest_receipt(self, amount, narration):
        def run(d):
            self.voucher('RECEIPT', d, [(self.hdfc, 'DR', amount), (self.interest_recd, 'CR', amount)], payment_mode='OTHER', narration=narration)
        return run

    def scrap_sale(self, amount):
        def run(d):
            self.voucher('RECEIPT', d, [(self.cash, 'DR', amount), (self.scrap, 'CR', amount)], payment_mode='CASH',
                         reference_number='SCR/0714', narration='Sale of MS scrap to local dealer')
        return run

    def credit_note(self):
        def run(d):
            cust = self.customers[1]
            refs = services.bill_outstanding(self.t, cust)
            ref = next((r for r, i in refs.items() if i['pending'] > 59000), None)
            if not ref:
                return
            lines = [(self.sales, 'DR', 50000)] + self.gst('output', 50000, 18, False, 'DR')
            lines.append((cust, 'CR', self.total(lines, 'DR'), {'bill_type': 'AGST_REF', 'bill_reference': ref}))
            self.voucher('CREDIT_NOTE', d, lines, reference_number='CN/26-27/0001', narration=f'Rate difference allowed on {ref}')
        return run

    def debit_note(self):
        def run(d):
            sup = self.suppliers['steel']
            refs = services.bill_outstanding(self.t, sup)
            ref = next((r for r, i in refs.items() if -i['pending'] > 29500), None)
            if not ref:
                return
            lines = [(self.purchase, 'CR', 25000)] + self.gst('input', 25000, 18, False, 'CR')
            lines.insert(0, (sup, 'DR', self.total(lines, 'CR'), {'bill_type': 'AGST_REF', 'bill_reference': ref}))
            self.voucher('DEBIT_NOTE', d, lines, reference_number='DN/26-27/0001', narration=f'Rejected plates returned against {ref}')
        return run

    def cancelled_duplicate(self):
        def run(d):
            v = self.voucher('PAYMENT', d, [(self.rent, 'DR', 85000, {'cost_centre': self.cc_ho}), (self.hdfc, 'CR', 85000)],
                             payment_mode='NEFT', narration='Factory rent — August')
            services.cancel_voucher(v, self.manager, 'Entered twice — rent for August was already paid on 3 Aug')
        return run

    def rejected_journal(self):
        def run(d):
            v = self.voucher('JOURNAL', d, [(self.travel, 'DR', 6200, {'cost_centre': self.cc_ho}), (self.freight_in, 'CR', 6200)],
                             approve=False, narration='Reclassify transport charges')
            services.reject_voucher(v, self.manager, 'Wrong ledger: these are freight charges, keep them in Freight Inward.')
            self.count['pending'] -= 1
            self.count['other'] += 1
        return run

    def draft_sale(self):
        def run(d):
            cust = self.customers[0]
            lines = [(self.sales, 'CR', 480000, {'cost_centre': self.cc_sales})] + self.gst('output', 480000, 18, True, 'CR')
            lines.insert(0, (cust, 'DR', self.total(lines, 'CR'), {'bill_type': 'NEW_REF', 'bill_reference': 'INV/26-27/DRAFT',
                                                                   'bill_due_date': d + timedelta(days=30)}))
            self.voucher('SALES', d, lines, submit=False, reference_number='INV/26-27/DRAFT', narration='Draft — awaiting dispatch confirmation')
        return run

    def draft_payment(self):
        def run(d):
            self.voucher('PAYMENT', d, [(self.prof_fees, 'DR', 35400, {'cost_centre': self.cc_ho}), (self.hdfc, 'CR', 35400)],
                         submit=False, payment_mode='NEFT', narration='Draft — CA retainership fees for September')
        return run

    # ── run ─────────────────────────────────────────────────────────────────
    def run(self):
        self.settings = services.get_settings(self.t)
        if not self.settings.is_initialized:
            services.initialize_finance(self.t, None, company_state='Maharashtra')
            self.settings = services.get_settings(self.t)
        self.users()
        self.log('Creating ledgers and opening balances…')
        self.masters()
        self.log('Posting vouchers month by month…')
        for d, _, fn in self.plan():
            fn(d)

        # Lock the first two months to demonstrate month-end closing
        fy = services.get_financial_year(self.t, self.today)
        for period in fy.periods.filter(start_date__lt=date(self.fy_start.year, 6, 1)).order_by('start_date'):
            if period.end_date < self.today and period.status == 'OPEN':
                services.close_period(period, self.manager)

        services.audit(self.t, self.manager, 'DEMO_DATA', 'FinanceSettings', self.t.id, 'Demo data loaded')
        self.log(self.style.SUCCESS(
            f'Done: {self.count["posted"]} vouchers posted, {self.count["pending"]} waiting for approval, '
            f'{self.count["other"]} drafts/rejected. April and May are locked.'))
