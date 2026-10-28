# apps/finance/tests_erp_link.py
"""
ERP → Finance link, end to end through the ERP's own endpoints:
customer / vendor → ledgers, sales invoice → Sales voucher (and its cancellation), vendor bill → Purchase voucher
with TDS, payment → bill marked paid in Purchase, PO advance, proforma payment → Receipt, waiting until Finance
setup, access defaults for ERP users, and the three-way-match fix.

Run: python manage.py test apps.finance.tests_erp_link
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant

from . import erp_link
from .models import ApprovalRule, BillType, Ledger, LedgerEntry, Voucher, VoucherStatus
from .models_erp import ErpDocStatus, ErpDocType, ErpDocument, ErpPartyLink


class ErpLinkBase(APITestCase):

    def setUp(self):
        self.tenant = Tenant.objects.create(company_name='Apocorp Link Test', subdomain='apolink')
        self.manager = self._user('gm', 'manager')
        self.manager2 = self._user('gm2', 'manager')
        self.sales_exec = self._user('sales1', 'employee')
        self.today = timezone.localdate()
        # ERP masters made BEFORE Finance is set up — setup must pick them up.
        self.customer = self._customer('Deccan Petrochem', state='Maharashtra', gst='27AAACD1234F1Z5')
        self.vendor = self._vendor('Shree Krishna Fabricators', state='Gujarat', gstin='24AAACS9999K1Z2')

    # ── helpers ──
    def _user(self, username, role):
        user = User.objects.create_user(username=username, password='x')
        user.user_permissions.set(Permission.objects.all())
        TenantUser.objects.create(user=user, tenant=self.tenant, role=role)
        return user

    def as_user(self, user):
        self.client.force_authenticate(user)
        self.client.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def setup_finance(self):
        self.as_user(self.manager)
        res = self.client.post('/api/finance/setup/', {'company_state': 'Maharashtra'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        ApprovalRule.objects.filter(tenant=self.tenant).update(is_active=False)

    def _customer(self, name, state, gst):
        from apps.customers.models import Customer, CustomerAddress
        c = Customer.objects.create(tenant=self.tenant, company_name=name, state=state, gst_number=gst,
                                    pan_number=gst[2:12], credit_period_days=30, email='ap@deccan.example')
        CustomerAddress.objects.create(customer=c, address_type='BILLING', entity_name=name, country='India', state=state,
                                       city='Pune', address_line='Plot 4, MIDC', is_default=True)
        return c

    def _vendor(self, name, state, gstin):
        from apps.vendors.models import Vendor, VendorAddress, VendorBankDetail
        v = Vendor.objects.create(tenant=self.tenant, name=name, gstin=gstin, pan=gstin[2:12], credit_days=45, msme_registered=True)
        VendorAddress.objects.create(vendor=v, address_type='BILLING', line1='GIDC Estate', city='Vadodara', state=state, pincode='390010')
        VendorBankDetail.objects.create(vendor=v, bank_name='SBI', account_number='30001234567', ifsc='SBIN0001234', is_primary=True)
        return v

    def _order(self, customer, n=1):
        from apps.enquiries.models import Enquiry
        from apps.orders.models import Order, OrderAcknowledgement
        from apps.quotations.models import Quotation
        enq = Enquiry.objects.create(tenant=self.tenant, customer=customer, subject='Valves')
        q = Quotation.objects.create(tenant=self.tenant, enquiry=enq, quotation_number=f'QT-T-{n}', currency='INR')
        oa = OrderAcknowledgement.objects.create(tenant=self.tenant, quotation=q, oa_number=f'OA-T-{n}',
                                                 billing_snapshot={'state': customer.state})
        return Order.objects.create(tenant=self.tenant, oa=oa, order_number=f'ORD-T-{n}', stage='DISPATCH')

    def _invoice(self, order, lines, bill_state=None):
        """lines: [(qty, price, tax_pct)]"""
        from apps.logistics.models import SalesInvoice, SalesInvoiceLineItem
        inv = SalesInvoice.objects.create(tenant=self.tenant, order=order, invoice_date=self.today,
                                          bill_to={'state': bill_state or order.oa.quotation.enquiry.customer.state})
        net = tax = Decimal('0')
        for i, (qty, price, pct) in enumerate(lines, start=1):
            q, p, r = Decimal(str(qty)), Decimal(str(price)), Decimal(str(pct))
            line_tax = round(q * p * r / 100, 2)
            SalesInvoiceLineItem.objects.create(invoice=inv, description=f'Gate valve {i}', hsn_code='84818030', quantity=q,
                                                unit='NOS', unit_price=p, tax_percent=r, tax_amount=line_tax, total=q * p + line_tax)
            net, tax = net + q * p, tax + line_tax
        inv.net_amount, inv.tax_amount, inv.grand_total = net, tax, net + tax
        inv.save()
        return inv

    def _vendor_bill(self, number, amount, tax, po=None):
        from apps.purchase.models import VendorInvoice
        return VendorInvoice.objects.create(tenant=self.tenant, vendor=self.vendor, invoice_number=number, invoice_date=self.today,
                                            amount=Decimal(amount), tax_amount=Decimal(tax), total_amount=Decimal(amount) + Decimal(tax),
                                            match_status='MATCHED', po=po)

    def doc(self, doc_type, erp_id):
        return ErpDocument.objects.get(tenant=self.tenant, doc_type=doc_type, erp_id=str(erp_id))

    def lines_of(self, voucher):
        return {(l.ledger.name, l.side): l.amount for l in voucher.lines.select_related('ledger')}

    def bank(self):
        from .models import AccountGroup
        return Ledger.objects.create(tenant=self.tenant, name='HDFC Current A/c',
                                     group=AccountGroup.objects.get(tenant=self.tenant, system_code='BANK_ACCOUNTS'))


class PartyAndSalesTests(ErpLinkBase):

    def test_setup_links_existing_masters_and_later_saves_update_the_ledger(self):
        self.setup_finance()
        link = ErpPartyLink.objects.get(tenant=self.tenant, kind='CUSTOMER', erp_id=str(self.customer.pk))
        led = link.ledger
        self.assertEqual((led.name, led.gstin, led.pan, led.state, led.credit_days), ('Deccan Petrochem', '27AAACD1234F1Z5', 'AAACD1234F', 'Maharashtra', 30))
        self.assertTrue(led.is_bill_wise)
        self.assertEqual(led.group.system_code, 'SUNDRY_DEBTORS')
        vled = ErpPartyLink.objects.get(tenant=self.tenant, kind='VENDOR', erp_id=str(self.vendor.pk)).ledger
        self.assertEqual((vled.group.system_code, vled.state, vled.is_msme, vled.ifsc, vled.credit_days),
                         ('SUNDRY_CREDITORS', 'Gujarat', True, 'SBIN0001234', 45))
        # A rename in the ERP renames the same ledger (no duplicate).
        self.customer.company_name = 'Deccan Petrochem Ltd'
        self.customer.save()
        led.refresh_from_db()
        self.assertEqual(led.name, 'Deccan Petrochem Ltd')
        self.assertEqual(Ledger.objects.filter(tenant=self.tenant, group__system_code='SUNDRY_DEBTORS').count(), 1)

    def test_confirmed_invoice_posts_sales_voucher_with_gst_and_bill(self):
        self.setup_finance()
        inv = self._invoice(self._order(self.customer), [(2, '50000.00', 18), (3, '1000.50', 12)])
        res = self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['finance']['status'], 'SUBMITTED', res.data)
        doc = self.doc(ErpDocType.SALES_INVOICE, inv.pk)
        v = doc.voucher
        self.assertEqual((v.voucher_type, v.status, v.reference_number), ('SALES', VoucherStatus.POSTED, inv.invoice_number))
        # Same-state customer → CGST + SGST, half each; party = printed grand total.
        tax = Decimal('18000.00') + Decimal('360.18')
        lines = self.lines_of(v)
        self.assertEqual(lines[('Sales Account', 'CR')], Decimal('103001.50'))
        self.assertEqual(lines[('Output CGST', 'CR')], (tax / 2).quantize(Decimal('0.01')))
        self.assertEqual(lines[('Output SGST', 'CR')], (tax / 2).quantize(Decimal('0.01')))
        self.assertEqual(lines[('Deccan Petrochem', 'DR')], Decimal('103001.50') + 2 * (tax / 2).quantize(Decimal('0.01')))
        party = v.lines.get(side='DR')
        self.assertEqual((party.bill_type, party.bill_reference), (BillType.NEW_REF, inv.invoice_number))
        # GSTR-1 sees HSN-wise items from the ERP invoice.
        from .gst import document
        d = document(v)
        self.assertEqual({i['hsn'] for i in d['items']}, {'84818030'})
        self.assertFalse(d['inter_state'])
        # Confirming again does not post twice.
        erp_link.on_sales_invoice_confirmed(inv, self.manager)
        self.assertEqual(Voucher.objects.filter(tenant=self.tenant, voucher_type='SALES').count(), 1)

    def test_other_state_customer_gets_igst(self):
        self.setup_finance()
        cust = self._customer('Karnataka Steels', state='Karnataka', gst='29AAACK1111L1Z9')
        inv = self._invoice(self._order(cust, 2), [(1, '10000', 18)])
        self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json')
        lines = self.lines_of(self.doc(ErpDocType.SALES_INVOICE, inv.pk).voucher)
        self.assertEqual(lines[('Output IGST', 'CR')], Decimal('1800.00'))
        self.assertNotIn(('Output CGST', 'CR'), lines)

    def test_cancel_reverses_voucher_but_is_refused_once_paid(self):
        self.setup_finance()
        inv = self._invoice(self._order(self.customer), [(1, '10000', 18)])
        self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json')
        v = self.doc(ErpDocType.SALES_INVOICE, inv.pk).voucher
        # A receipt settles the bill → the ERP may not cancel the invoice.
        bank = self.bank()
        party = v.party_ledger
        r = Voucher.objects.create(tenant=self.tenant, voucher_type='RECEIPT', voucher_date=self.today, created_by=self.manager)
        from .models import VoucherLine
        VoucherLine.objects.create(voucher=r, line_no=1, ledger=bank, side='DR', amount=Decimal('11800'))
        VoucherLine.objects.create(voucher=r, line_no=2, ledger=party, side='CR', amount=Decimal('11800'),
                                   bill_type=BillType.AGST_REF, bill_reference=inv.invoice_number)
        from . import services
        services.submit_voucher(r, self.manager)
        res = self.client.post(f'/api/logistics/invoices/{inv.pk}/cancel/', format='json')
        self.assertEqual(res.status_code, 400, res.data)
        inv.refresh_from_db()
        self.assertEqual(inv.status, 'CONFIRMED')
        # Cancel the receipt, then the invoice cancels and the Sales voucher is reversed.
        services.cancel_voucher(r, self.manager, 'Wrong receipt')
        res = self.client.post(f'/api/logistics/invoices/{inv.pk}/cancel/', format='json')
        self.assertEqual(res.status_code, 200, res.data)
        v.refresh_from_db()
        self.assertEqual(v.status, VoucherStatus.CANCELLED)
        self.assertEqual(self.doc(ErpDocType.SALES_INVOICE, inv.pk).status, ErpDocStatus.CANCELLED)
        self.assertEqual(sum(e.debit - e.credit for e in LedgerEntry.objects.filter(ledger=party)), 0)

    def test_invoice_waits_until_finance_setup_then_posts(self):
        self.as_user(self.manager)
        inv = self._invoice(self._order(self.customer), [(1, '5000', 18)])
        res = self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json')
        self.assertEqual(res.status_code, 200)               # the ERP is never blocked by Finance
        self.assertEqual(self.doc(ErpDocType.SALES_INVOICE, inv.pk).status, ErpDocStatus.WAITING)
        self.setup_finance()
        doc = self.doc(ErpDocType.SALES_INVOICE, inv.pk)
        self.assertEqual(doc.status, ErpDocStatus.SUBMITTED)
        self.assertEqual(doc.voucher.status, VoucherStatus.POSTED)

    def test_closed_period_keeps_a_draft_with_the_reason_and_retry_posts_it(self):
        self.setup_finance()
        from .models import AccountingPeriod
        period = AccountingPeriod.objects.get(financial_year__tenant=self.tenant, start_date__lte=self.today, end_date__gte=self.today)
        period.status = 'CLOSED'
        period.save()
        inv = self._invoice(self._order(self.customer), [(1, '5000', 18)])
        self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json')
        doc = self.doc(ErpDocType.SALES_INVOICE, inv.pk)
        self.assertEqual(doc.status, ErpDocStatus.DRAFT)
        self.assertIn('closed', doc.error)
        self.assertEqual(doc.voucher.status, VoucherStatus.DRAFT)
        period.status = 'OPEN'
        period.save()
        res = self.client.post(f'/api/finance/erp-link/documents/{doc.id}/retry/', format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['status'], 'SUBMITTED')
        self.assertEqual(res.data['voucher_status'], 'POSTED')
        listing = self.client.get('/api/finance/erp-link/documents/').data
        self.assertEqual(listing['counts']['SUBMITTED'], 1)


class PurchaseTests(ErpLinkBase):

    def test_approved_bill_posts_purchase_with_igst_tds_and_payment_marks_it_paid(self):
        self.setup_finance()
        from .tds import ensure_sections
        from .models import TdsSection
        ensure_sections(self.tenant)
        vled = erp_link.vendor_ledger(self.vendor)
        vled.tds_section = TdsSection.objects.get(tenant=self.tenant, code='194C')
        vled.save()
        bill = self._vendor_bill('SKF/2627/118', '100000.00', '18000.00')
        res = self.client.post(f'/api/purchase/vendor-invoices/{bill.pk}/approve/', format='json')
        self.assertEqual(res.status_code, 200, res.data)
        doc = self.doc(ErpDocType.VENDOR_BILL, bill.pk)
        v = doc.voucher
        self.assertEqual((v.voucher_type, v.status), ('PURCHASE', VoucherStatus.POSTED), doc.error)
        lines = self.lines_of(v)
        self.assertEqual(lines[('Purchase Account', 'DR')], Decimal('100000.00'))
        self.assertEqual(lines[('Input IGST', 'DR')], Decimal('18000.00'))       # Gujarat vendor, Maharashtra company
        tds = [amt for (name, side), amt in lines.items() if side == 'CR' and name != vled.name]
        self.assertEqual(tds, [Decimal('2000.00')])                                # 194C company 2% on 1,00,000
        self.assertEqual(lines[(vled.name, 'CR')], Decimal('116000.00'))
        from .models_ext import TdsEntry
        self.assertTrue(TdsEntry.objects.filter(voucher=v, amount=Decimal('2000.00')).exists())
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'UNPAID')

        # Part payment from Finance → PARTIAL; the rest → PAID.
        bank = self.bank()
        from . import services
        from .models import VoucherLine

        def pay(amount):
            p = Voucher.objects.create(tenant=self.tenant, voucher_type='PAYMENT', voucher_date=self.today, created_by=self.manager)
            VoucherLine.objects.create(voucher=p, line_no=1, ledger=vled, side='DR', amount=Decimal(amount),
                                       bill_type=BillType.AGST_REF, bill_reference='SKF/2627/118')
            VoucherLine.objects.create(voucher=p, line_no=2, ledger=bank, side='CR', amount=Decimal(amount))
            services.get_settings(self.tenant).__class__.objects.filter(tenant=self.tenant).update(block_negative_cash=False)
            return services.submit_voucher(p, self.manager)

        first = pay('16000')
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PARTIAL')
        pay('100000')
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PAID')
        services.cancel_voucher(first, self.manager, 'Bounced')
        bill.refresh_from_db()
        self.assertEqual(bill.payment_status, 'PARTIAL')

    def test_po_advance_needs_finance_role_and_posts_payment(self):
        self.setup_finance()
        from apps.purchase.models import PurchaseOrder
        po = PurchaseOrder.objects.create(tenant=self.tenant, vendor=self.vendor, status='APPROVED', total_value=Decimal('500000'))
        bank = self.bank()
        self.as_user(self.sales_exec)                                      # ERP employee: No Access in Finance
        res = self.client.post(f'/api/purchase/purchase-orders/{po.pk}/pay-advance/',
                               {'bank_ledger_id': str(bank.id), 'advance_amount': '40000'}, format='json')
        self.assertEqual(res.status_code, 403, res.data)
        self.as_user(self.manager)
        res = self.client.post(f'/api/purchase/purchase-orders/{po.pk}/pay-advance/',
                               {'bank_ledger_id': str(bank.id), 'advance_amount': '40000', 'payment_mode': 'NEFT',
                                'reference_number': 'UTR123'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        v = Voucher.objects.get(pk=res.data['voucher_id'])
        self.assertEqual((v.voucher_type, v.status, v.payment_mode, v.amount), ('PAYMENT', 'POSTED', 'NEFT', Decimal('40000.00')))
        dr = v.lines.get(side='DR')
        self.assertEqual((dr.bill_type, dr.bill_reference), (BillType.ADVANCE, f'ADV/{po.po_number}'))
        status = self.client.get('/api/finance/erp-link/status/', {'type': 'PO_ADVANCE', 'ids': str(po.pk)}).data
        self.assertEqual(len(status['documents'][str(po.pk)]), 1)

    def test_three_way_match_compares_grn_value_before_gst(self):
        from apps.inventory.models import ItemMaster, Warehouse
        from apps.purchase.models import GRN, GRNItem, PurchaseOrder, PurchaseOrderItem
        from apps.purchase.services import three_way_match
        wh = Warehouse.objects.create(tenant=self.tenant, name='Main', code='MAIN')
        item = ItemMaster.objects.create(tenant=self.tenant, name='Valve body')
        po = PurchaseOrder.objects.create(tenant=self.tenant, vendor=self.vendor, status='APPROVED')
        poi = PurchaseOrderItem.objects.create(po=po, item=item, quantity=10, uom='NOS', unit_price=Decimal('1000'), tax_pct=18)
        po.sub_total, po.tax_amount, po.total_value = Decimal('10000'), Decimal('1800'), Decimal('11800')
        po.save()
        grn = GRN.objects.create(tenant=self.tenant, po=po, vendor=self.vendor, received_date=self.today, warehouse=wh)
        GRNItem.objects.create(grn=grn, po_item=poi, item=item, received_qty=10, accepted_qty=10, uom='NOS', unit_cost=Decimal('1000'))
        bill = self._vendor_bill('SKF-9', '10000', '1800', po=po)
        bill.grn = grn
        bill.save()
        self.assertTrue(three_way_match(bill)['matched'])


class ReceiptAndAccessTests(ErpLinkBase):

    def test_proforma_payment_waits_for_bank_then_posts_customer_advance(self):
        self.setup_finance()
        from apps.proforma.models import ProformaInvoice
        order = self._order(self.customer)
        pf = ProformaInvoice.objects.create(tenant=self.tenant, order=order, proforma_number='PF-T-1', invoice_date=self.today,
                                            status='SENT', total_amount=Decimal('118000'), total_receivable=Decimal('118000'))
        res = self.client.post(f'/api/proforma/{pf.pk}/add_payment/',
                               {'payment_date': str(self.today), 'amount': '50000', 'mode': 'NEFT', 'reference_number': 'UTR77'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        pay = pf.payments.get()
        doc = self.doc(ErpDocType.CUSTOMER_RECEIPT, pay.pk)
        self.assertEqual(doc.status, ErpDocStatus.FAILED)
        self.assertIn('bank account', doc.error)
        bank = self.bank()
        res = self.client.patch('/api/finance/erp-link/settings/', {'receipt_bank_ledger': str(bank.id)}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.client.post('/api/finance/erp-link/actions/', {'action': 'retry_all'}, format='json')
        doc.refresh_from_db()
        v = doc.voucher
        self.assertEqual((v.voucher_type, v.status, v.amount), ('RECEIPT', 'POSTED', Decimal('50000.00')))
        cr = v.lines.get(side='CR')
        self.assertEqual((cr.bill_type, cr.bill_reference, cr.ledger.name), (BillType.ADVANCE, 'ADV/PF-T-1', 'Deccan Petrochem'))

    def test_erp_employees_have_no_finance_access_until_given_a_role(self):
        self.setup_finance()
        self.as_user(self.sales_exec)
        self.assertEqual(self.client.get('/api/finance/access/me/').data['capabilities'], [])
        self.assertEqual(self.client.get('/api/finance/reports/trial-balance/').status_code, 403)
        # The ERP screens may still ask whether an invoice reached the books.
        inv = self._invoice(self._order(self.customer), [(1, '5000', 18)])
        erp_link.on_sales_invoice_confirmed(inv, self.manager)
        st = self.client.get('/api/finance/erp-link/status/', {'type': 'SALES_INVOICE', 'ids': str(inv.pk)})
        self.assertEqual(st.status_code, 200)
        self.assertEqual(st.data['documents'][str(inv.pk)]['voucher_status'], 'POSTED')
        self.assertFalse(st.data['documents'][str(inv.pk)]['can_open'])
        # The manager changes the default for employees → they become Data Entry.
        self.as_user(self.manager)
        roles = self.client.get('/api/finance/erp-link/settings/').data['roles']
        data_entry = next(r['id'] for r in roles if r['name'] == 'Data Entry')
        self.client.patch('/api/finance/erp-link/settings/', {'employee_role': data_entry}, format='json')
        other = self._user('stores1', 'employee')
        self.as_user(other)
        self.assertEqual(self.client.get('/api/finance/access/me/').data['capabilities'], ['voucher.create'])

    def test_api_key_works_only_on_finance(self):
        self.setup_finance()
        roles = self.client.get('/api/finance/erp-link/settings/').data['roles']
        role = next(r['id'] for r in roles if r['name'] == 'Accountant')
        res = self.client.post('/api/finance/developer/keys/', {'name': 'Website', 'role': role}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        raw = res.data['key']
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f'ApiKey {raw}')
        self.assertEqual(self.client.get('/api/finance/ledgers/lookup/').status_code, 200)
        self.assertIn(self.client.get('/api/customers/', HTTP_X_TENANT_ID=str(self.tenant.id)).status_code, (401, 403))
        self.assertFalse(TenantUser.objects.filter(user__username__startswith='api-').exists())


class EInvoiceGuardTests(ErpLinkBase):

    def test_erp_invoice_cannot_get_a_second_irn_from_finance(self):
        self.setup_finance()
        inv = self._invoice(self._order(self.customer), [(1, '10000', 18)])
        self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json')
        v = self.doc(ErpDocType.SALES_INVOICE, inv.pk).voucher
        res = self.client.post(f'/api/finance/gsp/{v.id}/irn/', format='json')
        self.assertEqual(res.status_code, 400, res.data)
        self.assertIn('Logistics', str(res.data))


class HowToGuideTests(ErpLinkBase):

    def test_how_to_questions_get_steps_and_page_buttons_and_figures_still_come_from_books(self):
        self.setup_finance()
        r = self.client.post('/api/finance/assistant/', {'question': 'How do I make a payment voucher?'}, format='json').data
        self.assertEqual(r['engine'], 'guide')
        self.assertIn('1. Open **Vouchers → Payment (F5)**', r['answer'])
        self.assertEqual(r['actions'][0]['path'], 'vouchers/new/payment')
        r = self.client.post('/api/finance/assistant/', {'question': 'how to create a group'}, format='json').data
        self.assertIn('New group', r['answer'])
        r = self.client.post('/api/finance/assistant/', {'question': 'anything', 'guide': 'ledger'}, format='json').data
        self.assertIn('Create ledger', r['answer'])
        home = self.client.get('/api/finance/assistant/').data
        self.assertTrue(any(c['category'] == 'Masters' for c in home['howto']))
        r = self.client.post('/api/finance/assistant/', {'question': 'How much cash do we have?'}, format='json').data
        self.assertEqual(r['engine'], 'offline')            # figures still come from the books
        from . import howto
        paths = {p for g in howto.GUIDES for _, p in g[6]}
        self.assertTrue(paths)                              # every guide points somewhere
