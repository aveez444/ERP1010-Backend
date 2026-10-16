"""
Demo company for the ERP → Finance link (safe to re-run: stops if the company already exists).

  python manage.py load_erp_link_demo

Creates company code  erpdemo  with
  demo / Demo@12345        ERP manager  → Finance Administrator
  sales.demo / Demo@12345  ERP employee → no Finance access (sees "Accounts" status on ERP pages only)
and walks the real ERP flows: customers and vendors, a confirmed sales invoice (same state → CGST + SGST),
an inter-state invoice (IGST), a proforma payment (customer advance), an approved vendor bill with TDS,
a part payment against it (the bill shows PARTIAL in Purchase) and a PO advance.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = 'Load a demo company that shows the ERP → Finance link'

    def handle(self, *args, **opts):
        timezone.activate('Asia/Kolkata')                  # Finance dates are Indian dates
        if Tenant.objects.filter(subdomain='erpdemo').exists():
            self.stdout.write('Demo company "erpdemo" already exists — nothing to do.')
            return
        with transaction.atomic():
            self._load()
        self.stdout.write(self.style.SUCCESS('Loaded. Log in with company code erpdemo, user demo, password Demo@12345.'))

    def _user(self, tenant, username, role, first, last):
        user = User.objects.create_user(username=username, password='Demo@12345', first_name=first, last_name=last)
        user.user_permissions.set(Permission.objects.all())        # demo only: every ERP screen
        TenantUser.objects.create(user=user, tenant=tenant, role=role)
        return user

    def _load(self):
        from apps.customers.models import Customer, CustomerAddress, CustomerPOC
        from apps.documents.models import TenantLetterhead
        from apps.enquiries.models import Enquiry
        from apps.logistics.models import SalesInvoice, SalesInvoiceLineItem
        from apps.orders.models import Order, OrderAcknowledgement
        from apps.proforma.models import ProformaInvoice
        from apps.purchase.models import PurchaseOrder, VendorInvoice
        from apps.quotations.models import Quotation
        from apps.vendors.models import Vendor, VendorAddress, VendorBankDetail, VendorContact

        from apps.finance import erp_link, services
        from apps.finance.models import AccountGroup, ApprovalRule, BillType, Ledger, Side, Voucher, VoucherLine
        from apps.finance.tds import ensure_sections
        from apps.finance.models import TdsSection

        today = timezone.localdate()
        tenant = Tenant.objects.create(company_name='ApoCorp ERP Demo', subdomain='erpdemo', gstin='27AAACA1234A1Z5')
        try:
            with transaction.atomic():
                TenantLetterhead.objects.create(tenant=tenant, company_name='ApoCorp ERP Demo', company_state='Maharashtra',
                                                company_gstin='27AAACA1234A1Z5')
        except Exception:                      # letterhead needs extra fields on some versions — Finance state is enough
            pass
        gm = self._user(tenant, 'demo', 'manager', 'Demo', 'Manager')
        self._user(tenant, 'gm2.demo', 'manager', 'Second', 'Approver')
        self._user(tenant, 'sales.demo', 'employee', 'Sales', 'Executive')

        # ERP masters first — Finance setup picks them up.
        def customer(name, state, gst, city):
            c = Customer.objects.create(tenant=tenant, company_name=name, state=state, city=city, country='India', gst_number=gst,
                                        pan_number=gst[2:12], credit_period_days=30, email=f'accounts@{name.split()[0].lower()}.example')
            CustomerAddress.objects.create(customer=c, address_type='BILLING', entity_name=name, country='India', state=state,
                                           city=city, address_line='Industrial Area', is_default=True)
            CustomerPOC.objects.create(customer=c, name='Accounts Head', email=c.email, phone='9800000000', is_primary=True)
            return c

        deccan = customer('Deccan Petrochem Pvt Ltd', 'Maharashtra', '27AAACD1234F1Z5', 'Pune')
        kstl = customer('Karnataka Steels Ltd', 'Karnataka', '29AAACK1111L1Z9', 'Bengaluru')

        def vendor(name, state, gstin, city, msme=False):
            v = Vendor.objects.create(tenant=tenant, name=name, gstin=gstin, pan=gstin[2:12], credit_days=45, msme_registered=msme,
                                      created_by=gm, is_approved=True)
            VendorAddress.objects.create(vendor=v, address_type='BILLING', line1='GIDC Estate', city=city, state=state, pincode='390010')
            VendorContact.objects.create(vendor=v, name='Sales desk', email=f'sales@{name.split()[0].lower()}.example', phone='9811111111', is_primary=True)
            VendorBankDetail.objects.create(vendor=v, bank_name='State Bank of India', account_number='30001234567', ifsc='SBIN0001234', is_primary=True)
            return v

        skf = vendor('Shree Krishna Fabricators', 'Gujarat', '24AAACS9999K1Z2', 'Vadodara', msme=True)
        vendor('Pune Castings LLP', 'Maharashtra', '27AAKFP5555Q1Z1', 'Pune')

        # Finance setup → ledgers for every customer / vendor.
        services.initialize_finance(tenant, gm, company_state='Maharashtra', company_gstin='27AAACA1234A1Z5',
                                    books_beginning=services.fy_start_for(today))
        ApprovalRule.objects.filter(tenant=tenant, voucher_type='PAYMENT').update(min_amount=Decimal('100000'))
        erp_link.after_setup(tenant, gm)
        banks = AccountGroup.objects.get(tenant=tenant, system_code='BANK_ACCOUNTS')
        hdfc = Ledger.objects.create(tenant=tenant, name='HDFC Bank — Current A/c', group=banks, created_by=gm)
        capital = Ledger.objects.create(tenant=tenant, name="Promoters' Capital",
                                        group=AccountGroup.objects.get(tenant=tenant, system_code='CAPITAL'), created_by=gm)
        s = erp_link.link_settings(tenant)
        s.receipt_bank_ledger = hdfc
        s.save()

        def post(vtype, lines, narration, **extra):
            v = Voucher.objects.create(tenant=tenant, voucher_type=vtype, voucher_date=today - timedelta(days=20), narration=narration,
                                       created_by=gm, **extra)
            for n, (ledger, side, amount, bill) in enumerate(lines, start=1):
                VoucherLine.objects.create(voucher=v, line_no=n, ledger=ledger, side=side, amount=Decimal(amount), **bill)
            services.refresh_totals(v)
            return services.submit_voucher(v, gm, check_limits=False)

        post('RECEIPT', [(hdfc, Side.DR, '2500000', {}), (capital, Side.CR, '2500000', {})], 'Capital brought in')

        # Sales: order → invoice → confirm (what Logistics → Confirm does).
        def order(cust, n, value):
            enq = Enquiry.objects.create(tenant=tenant, customer=cust, subject='Steam valves', created_by=gm)
            q = Quotation.objects.create(tenant=tenant, enquiry=enq, quotation_number=f'QT-DEMO-{n}', currency='INR', grand_total=value)
            oa = OrderAcknowledgement.objects.create(tenant=tenant, quotation=q, oa_number=f'OA-DEMO-{n}', total_value=value,
                                                     billing_snapshot={'state': cust.state, 'city': cust.city})
            return Order.objects.create(tenant=tenant, oa=oa, order_number=f'ORD-DEMO-{n}', stage='DISPATCH')

        def invoice(od, cust, lines, days_ago):
            inv = SalesInvoice.objects.create(tenant=tenant, order=od, invoice_date=today - timedelta(days=days_ago),
                                              bill_to={'state': cust.state}, payment_due_date=today - timedelta(days=days_ago) + timedelta(days=30),
                                              consignee_gst=cust.gst_number, state_code=cust.state)
            net = tax = Decimal('0')
            for desc, hsn, qty, price, pct in lines:
                q, p, r = Decimal(qty), Decimal(price), Decimal(pct)
                t = round(q * p * r / 100, 2)
                SalesInvoiceLineItem.objects.create(invoice=inv, description=desc, hsn_code=hsn, quantity=q, unit='NOS', unit_price=p,
                                                    tax_percent=r, tax_amount=t, total=q * p + t)
                net, tax = net + q * p, tax + t
            inv.net_amount, inv.tax_amount, inv.grand_total, inv.status = net, tax, net + tax, 'CONFIRMED'
            inv.save()
            erp_link.on_sales_invoice_confirmed(inv, gm)
            return inv

        o1 = order(deccan, 1, Decimal('590000'))
        invoice(o1, deccan, [('Gate valve 4" class 300', '84818030', '10', '35000', '18'),
                             ('Pressure gauge 0-40 bar', '90262000', '20', '4000', '18')], 12)
        o2 = order(kstl, 2, Decimal('236000'))
        invoice(o2, kstl, [('Steam trap assembly', '84818090', '8', '25000', '18')], 6)

        # Customer advance on a proforma (what Proforma → Add payment does).
        o3 = order(deccan, 3, Decimal('354000'))
        pf = ProformaInvoice.objects.create(tenant=tenant, order=o3, proforma_number='PF-DEMO-0001', invoice_date=today - timedelta(days=4),
                                            status='PARTIAL', total_amount=Decimal('354000'))
        pay = pf.payments.create(payment_date=today - timedelta(days=3), amount=Decimal('100000'), mode='NEFT', reference_number='UTR4471200')
        pf.recalculate_payments()
        pf.save()
        erp_link.on_customer_payment(pay, gm)

        # Purchase: vendor bill approved (TDS 194C on the vendor), then a part payment from Finance.
        ensure_sections(tenant)
        vled = erp_link.vendor_ledger(skf)
        vled.tds_section = TdsSection.objects.get(tenant=tenant, code='194C')
        vled.save(update_fields=['tds_section'])
        po = PurchaseOrder.objects.create(tenant=tenant, vendor=skf, status='APPROVED', sub_total=Decimal('400000'),
                                          tax_amount=Decimal('72000'), total_value=Decimal('472000'), created_by=gm)
        bill = VendorInvoice.objects.create(tenant=tenant, vendor=skf, po=po, invoice_number='SKF/26-27/0118',
                                            invoice_date=today - timedelta(days=9), amount=Decimal('200000'), tax_amount=Decimal('36000'),
                                            total_amount=Decimal('236000'), match_status='APPROVED', approved_by=gm)
        erp_link.on_vendor_bill_approved(bill, gm)
        post('PAYMENT', [(vled, Side.DR, '80000', {'bill_type': BillType.AGST_REF, 'bill_reference': 'SKF/26-27/0118'}),
                         (hdfc, Side.CR, '80000', {})], 'Part payment of SKF/26-27/0118', payment_mode='NEFT')

        # PO advance (what Purchase → PO → Pay advance does).
        erp_link.pay_po_advance(po, hdfc.id, Decimal('50000'), 'RTGS', 'UTR998877', gm)
