# apps/crm_link/tests.py
"""
ERP ↔ ApoCorp CRM link: signed webhooks in (accounts → customers, won deals → enquiry + draft quotation), the sync out
(customers, items, orders, invoices with Finance outstanding, receipts, deliveries) against a stand-in CRM, no doubles,
no echo, bad records noted, and the settings screen API.

Run: python manage.py test apps.crm_link --noinput
"""
import hashlib
import hmac
import json
import time
import urllib.parse
import uuid
from decimal import Decimal
from unittest import mock

from apps.customers.models import Customer
from apps.enquiries.models import Enquiry
from apps.finance.tests_erp_link import ErpLinkBase
from apps.products.models import Product

from . import client, inbound, outbound
from .models import CrmInbox, CrmLink, CrmLinkSettings

SECRET = 'whsec_test_secret'


class FakeCrm:
    """Just enough of the CRM's bridge API: external codes, create-or-update, link, search, ERP documents."""

    def __init__(self):
        self.records = {'account': {}, 'product': {}}       # crm id → fields
        self.codes = {'account': {}, 'product': {}}         # erp code → crm id
        self.docs = {}                                       # (kind, number) → doc
        self.calls = []
        self.down = False

    def add(self, obj, **fields):
        rid = str(uuid.uuid4())
        self.records[obj][rid] = {'id': rid, **fields}
        return rid

    def __call__(self, method, url, headers, body=None, timeout=20):
        if self.down:
            raise client.CrmError('Could not reach the CRM: ConnectionRefusedError')
        assert headers['Authorization'] == 'Bearer crm_abcd1234_secret'
        path = url.split('/api/', 1)[1]
        self.calls.append((method, path))
        parts = [urllib.parse.unquote(x) for x in path.split('?')[0].strip('/').split('/')]   # like Django: %2F stays in one part
        if parts[0] in ('accounts', 'products') and len(parts) == 1:
            obj = parts[0][:-1]
            q = urllib.parse.unquote(path.split('q=')[1].split('&')[0]).lower() if 'q=' in path else ''
            hits = [r for r in self.records[obj].values() if not q or any(q in str(v).lower() for v in r.values())]
            return 200, {'count': len(hits), 'results': hits}
        if parts == ['integrations', 'external']:
            qs = urllib.parse.parse_qs(path.split('?', 1)[1])
            obj, rid = qs['object'][0], qs['id'][0]
            return 200, {'results': [{'system': 'erp', 'external_id': c} for c, i in self.codes[obj].items() if i == rid]}
        if parts[:3] == ['integrations', 'external', 'erp']:
            obj, code = parts[3], parts[4]
            if len(parts) == 6:                              # …/link/
                rid = body['id']
                self.records[obj].setdefault(rid, {'id': rid})
                self.codes[obj] = {c: i for c, i in self.codes[obj].items() if i != rid}
                self.codes[obj][code] = rid
                return 200, {'id': rid, 'external_id': code}
            rid = self.codes[obj].get(code)
            if method == 'GET':
                return (200, self.records[obj][rid]) if rid else (404, {'detail': 'not linked'})
            if body.get('email') == 'bad':
                return 400, {'email': ['Enter a valid email address.']}
            if rid is None:
                if obj == 'product' and any(r.get('code') == body.get('code') for r in self.records['product'].values()):
                    return 400, {'code': ['Another product already has this code.']}
                rid = self.add(obj, **body)
                self.codes[obj][code] = rid
                return 201, {**self.records[obj][rid], 'created': True}
            self.records[obj][rid].update(body)
            return 200, {**self.records[obj][rid], 'created': False}
        if parts[:3] == ['integrations', 'erp', 'documents']:
            if method == 'DELETE':
                self.docs.pop((parts[3], parts[4]), None)
                return 204, None
            for d in body['documents']:
                if d['account_code'] not in self.codes['account']:
                    return 400, {'documents': [f'Unknown account code {d["account_code"]}']}
            for d in body['documents']:
                self.docs[(d['kind'], d['number'])] = d
            return 200, {'saved': len(body['documents'])}
        raise AssertionError(f'unexpected call {method} {path}')

    def count(self, method, prefix):
        return sum(1 for m, p in self.calls if m == method and p.startswith(prefix))


class CrmLinkBase(ErpLinkBase):
    def setUp(self):
        super().setUp()
        inbound.BACKGROUND = False
        self.crm = FakeCrm()
        patcher = mock.patch.object(client, 'request', self.crm)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, inbound, 'BACKGROUND', True)
        self.manager.email = 'gm@apocorp.example'
        self.manager.save()
        self.settings = CrmLinkSettings.objects.create(tenant=self.tenant, enabled=True, crm_url='http://crm.test',
                                                       api_key='crm_abcd1234_secret', webhook_secret=SECRET, push_items=False)

    def post_event(self, event, secret=SECRET, key=None, ts=None):
        body = json.dumps(event).encode()
        ts = ts or int(time.time())
        sig = hmac.new(secret.encode(), f'{ts}.'.encode() + body, hashlib.sha256).hexdigest()
        self.client.credentials()                            # the CRM sends no ERP login and no tenant header
        return self.client.post(f'/api/crm-link/webhook/{key or self.settings.id}/', body, content_type='application/json',
                                HTTP_X_APOCORP_SIGNATURE=f't={ts},v1={sig}')

    def account_event(self, crm_id, action='created', changes=None, **fields):
        data = {'name': 'Narmada Water Works', 'tax_id': '24AAACN1111A1Z1', 'phone': '0265 222 1111', 'billing_city': 'Vadodara',
                'billing_state': 'Gujarat', 'billing_country': 'India', 'billing_street': 'GIDC, Makarpura', 'owner_email': 'gm@apocorp.example',
                **fields}
        return {'id': f'evt_{uuid.uuid4().hex[:8]}', 'type': f'account.{action}', 'object': 'account', 'record_id': crm_id,
                'action': action, 'changes': changes or {}, 'external_ids': {}, 'data': data, 'related': {}}

    def won_event(self, deal_id, account_id, lines, quote=None):
        account = {**self.account_event(account_id)['data'], 'id': account_id, 'external_ids': {}}
        related = {'account': account, 'lines': lines,
                   'contact': {'first_name': 'Ravi', 'last_name': 'Patel', 'email': 'ravi@narmada.example', 'mobile': '98250 11111', 'title': 'Purchase head'}}
        if quote:
            related['accepted_quote'] = quote
        return {'id': f'evt_{uuid.uuid4().hex[:8]}', 'type': 'opportunity.won', 'object': 'opportunity', 'record_id': deal_id,
                'action': 'updated', 'changes': {'is_won': [False, True]}, 'external_ids': {},
                'data': {'name': 'Narmada — dosing skids', 'amount': '450000.00', 'currency': 'INR', 'account': account_id,
                         'owner_email': 'GM@apocorp.example'}, 'related': related}


class WebhookTests(CrmLinkBase):

    def test_signature_address_and_switch_are_checked(self):
        ev = self.account_event('acc-1')
        self.assertEqual(self.post_event(ev, secret='whsec_wrong').status_code, 401)
        self.assertEqual(self.post_event(ev, ts=int(time.time()) - 3600).status_code, 401)    # too old
        self.assertEqual(self.post_event(ev, key=uuid.uuid4()).status_code, 404)
        CrmLinkSettings.objects.filter(pk=self.settings.pk).update(enabled=False)
        self.assertEqual(self.post_event(ev).status_code, 403)
        self.assertFalse(CrmInbox.objects.exists())

    def test_accounts_become_customers_only_when_the_company_chose_so(self):
        r = self.post_event(self.account_event('acc-1'))
        self.assertEqual((r.status_code, r.json()['status']), (200, 'ignored'))            # default: when a deal is won
        self.assertFalse(Customer.objects.filter(company_name='Narmada Water Works').exists())
        CrmLinkSettings.objects.filter(pk=self.settings.pk).update(customer_rule='all')
        r = self.post_event(self.account_event('acc-1'))
        self.assertEqual(r.json()['status'], 'done', r.json())
        c = Customer.objects.get(tenant=self.tenant, company_name='Narmada Water Works')
        self.assertEqual((c.gst_number, c.city, c.state, c.account_manager), ('24AAACN1111A1Z1', 'Vadodara', 'Gujarat', self.manager))
        self.assertEqual(c.addresses.get().address_line, 'GIDC, Makarpura')
        link = CrmLink.objects.get(object='customer', erp_id=str(c.pk))
        self.assertTrue(link.linked_in_crm)                                                 # code sent back to the CRM
        self.assertEqual(self.crm.codes['account'][c.customer_code], 'acc-1')

    def test_existing_customer_is_found_by_gstin_and_only_changed_fields_are_copied(self):
        CrmLinkSettings.objects.filter(pk=self.settings.pk).update(customer_rule='all')
        self.post_event(self.account_event('acc-9', name='Deccan Petrochem Pvt', tax_id='27AAACD1234F1Z5'))
        self.assertEqual(Customer.objects.filter(tenant=self.tenant).count(), 1)            # matched, not doubled
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.company_name, 'Deccan Petrochem')                   # a new link changes nothing
        Customer.objects.filter(pk=self.customer.pk).update(email='accounts@deccan.example')   # edited in the ERP
        r = self.post_event(self.account_event('acc-9', action='updated', changes={'phone': ['', '020 1111']},
                                               name='Deccan Petrochem Pvt', tax_id='27AAACD1234F1Z5', phone='020 1111', email='old@x.example'))
        self.assertIn('telephone_primary', r.json()['result'])
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.telephone_primary, self.customer.email, self.customer.company_name),
                         ('020 1111', 'accounts@deccan.example', 'Deccan Petrochem'))
        self.assertEqual(outbound.sync(self.settings)['customers_updated'], 1)             # the ERP's details go to the CRM
        self.assertEqual(self.crm.records['account']['acc-9']['email'], 'accounts@deccan.example')
        self.post_event(self.account_event('acc-9', action='updated', changes={'website': ['', 'deccan.example']},
                                           website='deccan.example'))
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).website, 'deccan.example')
        self.assertEqual(outbound.sync(self.settings)['calls'], 0)                          # no echo back to the CRM

    def test_won_deal_makes_enquiry_and_draft_quotation_once(self):
        Product.objects.create(tenant=self.tenant, part_no='ME.SKD.DOS.001', name='Dosing skid', hsn_code='84137010')
        lines = [{'product_external_ids': {'erp': 'ME.SKD.DOS.001'}, 'name': 'Dosing skid 2 pump', 'quantity': '2.00',
                  'unit_price': '200000.00', 'discount_pct': '10.00', 'tax_rate': '18.00'},
                 {'product_external_ids': {}, 'name': 'Commissioning', 'quantity': '1', 'unit_price': '50000', 'discount_pct': '0',
                  'tax_rate': None}]
        ev = self.won_event('deal-1', 'acc-5', lines)
        r = self.post_event(ev)
        self.assertEqual(r.json()['status'], 'done', r.json())
        enq = Enquiry.objects.get(tenant=self.tenant, subject='Narmada — dosing skids')
        self.assertEqual((enq.status, enq.enquiry_type, enq.source_of_enquiry, enq.assigned_to, enq.prospective_value, enq.customer.company_name),
                         ('NEGOTIATION', 'FIRM', 'ApoCorp CRM', self.manager, Decimal('450000.00'), 'Narmada Water Works'))
        self.assertEqual((enq.poc.name, enq.poc_email), ('Ravi Patel', 'ravi@narmada.example'))
        q = enq.quotation
        rows = list(q.line_items.order_by('id'))
        self.assertEqual(rows[0].product.part_no, 'ME.SKD.DOS.001')
        self.assertEqual((rows[0].unit_price, rows[0].line_total, rows[0].tax_amount), (Decimal('180000.00'), Decimal('360000.00'), Decimal('64800.00')))
        self.assertEqual((rows[1].product, rows[1].tax_percent), (None, Decimal('18.00')))
        self.assertEqual((q.client_status, q.review_status, q.grand_total), ('ACCEPTED', 'UNDER_REVIEW', Decimal('483800.00')))
        self.assertTrue(CrmLink.objects.get(object='customer', crm_id='acc-5').linked_in_crm)
        self.assertEqual(self.post_event(ev).json()['status'], 'done')                     # the same message again: nothing new
        again = {**ev, 'id': 'evt_other'}
        self.assertEqual(self.post_event(again).json()['status'], 'ignored')               # the same deal again: nothing new
        self.assertEqual(Enquiry.objects.filter(tenant=self.tenant).count(), 1)

    def test_failed_message_is_kept_and_can_be_retried(self):
        ev = self.won_event('deal-2', 'acc-6', [])
        ev['related'].pop('account')
        self.assertEqual(self.post_event(ev).json()['status'], 'failed')
        m = CrmInbox.objects.get()
        m.payload = self.won_event('deal-2', 'acc-6', [])
        m.save()
        self.as_user(self.manager)
        r = self.client.post(f'/api/crm-link/inbox/{m.pk}/retry/')
        self.assertEqual(r.data['status'], 'done', r.data)
        self.assertFalse(hasattr(Enquiry.objects.get(subject='Narmada — dosing skids'), 'quotation'))   # no products → enquiry only


class SyncTests(CrmLinkBase):

    def test_customers_items_and_documents_flow_once_with_finance_outstanding(self):
        self.setup_finance()
        other_id = self.crm.add('account', name='Deccan Petrochem Ltd', tax_id='27AAACD1234F1Z5')   # already in the CRM
        Product.objects.create(tenant=self.tenant, part_no='VA.GAT.GAT.001', name='Gate valve 2"', default_sale_price=Decimal('4500'))
        self.crm.add('product', name='Gate valve', code='VA.GAT.GAT.001')
        CrmLinkSettings.objects.filter(pk=self.settings.pk).update(push_items=True)
        self.settings.refresh_from_db()
        order = self._order(self.customer)
        inv = self._invoice(order, [(2, '10000', 18)])
        self.as_user(self.manager)
        self.assertEqual(self.client.post(f'/api/logistics/invoices/{inv.pk}/confirm/', format='json').status_code, 200)

        r = outbound.sync(self.settings)
        self.assertEqual(r['error'], '')
        code = self.customer.customer_code
        self.assertEqual(self.crm.codes['account'][code], other_id)                         # linked by GSTIN, not doubled
        self.assertEqual(len(self.crm.records['account']), 1)
        self.assertEqual(self.crm.records['account'][other_id]['account_number'], code)
        self.assertEqual(len(self.crm.records['product']), 1)                               # code clash → linked
        self.assertEqual(self.crm.records['product'][self.crm.codes['product']['VA.GAT.GAT.001']]['list_price'], '4500.00')
        invoice = self.crm.docs[('invoice', inv.invoice_number)]
        self.assertEqual((invoice['amount'], invoice['outstanding'], invoice['status']), ('23600.00', '23600.00', 'Open'))
        self.assertEqual(self.crm.docs[('order', 'OA-T-1')]['data']['order_number'], 'ORD-T-1')

        # a receipt in Finance → the invoice is part paid and the payment appears; nothing else is sent again
        from apps.finance import services
        from apps.finance.models import BillType, Voucher, VoucherLine
        from apps.finance.models_erp import ErpDocType
        party = self.doc(ErpDocType.SALES_INVOICE, inv.pk).voucher.party_ledger
        rv = Voucher.objects.create(tenant=self.tenant, voucher_type='RECEIPT', voucher_date=self.today, created_by=self.manager)
        VoucherLine.objects.create(voucher=rv, line_no=1, ledger=self.bank(), side='DR', amount=Decimal('10000'))
        VoucherLine.objects.create(voucher=rv, line_no=2, ledger=party, side='CR', amount=Decimal('10000'),
                                   bill_type=BillType.AGST_REF, bill_reference=inv.invoice_number)
        services.submit_voucher(rv, self.manager)
        rv.refresh_from_db()
        self.crm.calls.clear()
        r = outbound.sync(self.settings)
        self.assertEqual(r['documents_sent'], 2)
        self.assertEqual(self.crm.count('PUT', 'integrations/external'), 0)
        self.assertEqual(self.crm.docs[('invoice', inv.invoice_number)]['outstanding'], '13600.00')
        self.assertEqual(self.crm.docs[('payment', rv.voucher_number)]['amount'], '10000.00')

        # the receipt is cancelled → removed from the CRM, invoice open again
        services.cancel_voucher(rv, self.manager, 'Bounced cheque')
        r = outbound.sync(self.settings)
        self.assertEqual((r['documents_removed'], r['documents_sent']), (1, 1))
        self.assertNotIn(('payment', rv.voucher_number), self.crm.docs)
        self.assertEqual(outbound.sync(self.settings)['calls'], 0)                          # nothing changed → no calls

    def test_bad_record_is_noted_and_crm_down_is_reported(self):
        Customer.objects.create(tenant=self.tenant, company_name='Bad Mail Co', email='bad')
        r = outbound.sync(self.settings)
        self.assertEqual((r['errors'], r['customers_created']), (1, 1))
        self.as_user(self.manager)
        problems = self.client.get('/api/crm-link/problems/').data['results']
        self.assertIn('valid email', problems[0]['error'])
        self.assertEqual(outbound.sync(self.settings)['calls'], 0)                          # not tried again until it changes
        self.crm.down = True
        Customer.objects.filter(company_name='Bad Mail Co').update(email='ok@badmail.example')
        r = outbound.sync(self.settings)
        self.assertIn('Could not reach the CRM', r['error'])
        self.settings.refresh_from_db()
        self.assertIn('Could not reach', self.settings.last_error)

    def test_two_erp_customers_with_the_same_name_get_two_crm_accounts(self):
        a = Customer.objects.create(tenant=self.tenant, company_name='Shree Steel Works Ltd')
        b = Customer.objects.create(tenant=self.tenant, company_name='Shree Steel Works Ltd')
        outbound.sync(self.settings)
        ids = {self.crm.codes['account'][a.customer_code], self.crm.codes['account'][b.customer_code]}
        self.assertEqual(len(ids), 2)
        self.assertEqual(outbound.sync(self.settings)['calls'], 0)                          # stable: no swapping links

    def test_budget_leaves_the_rest_for_the_next_run(self):
        for i in range(5):
            Customer.objects.create(tenant=self.tenant, company_name=f'Customer {i}')
        r = outbound.sync(self.settings, budget=4)
        self.assertTrue(r['more_to_send'])
        r = outbound.sync(self.settings)
        self.assertFalse(r['more_to_send'])
        self.assertEqual(len(self.crm.records['account']), 6)


class SettingsApiTests(CrmLinkBase):

    def test_managers_set_it_up_and_secrets_are_never_shown(self):
        self.as_user(self.sales_exec)
        self.assertEqual(self.client.get('/api/crm-link/settings/').status_code, 403)
        self.as_user(self.manager)
        d = self.client.get('/api/crm-link/settings/').data
        self.assertNotIn('crm_abcd1234_secret', json.dumps(d, default=str))
        self.assertEqual((d['api_key_hint'], d['webhook_secret_hint']), ('…cret', '…cret'))
        self.assertTrue(d['webhook_url'].endswith(f'/api/crm-link/webhook/{self.settings.id}/'))
        bad = self.client.put('/api/crm-link/settings/', {'api_key': 'sk-something'}, format='json')
        self.assertEqual(bad.status_code, 400)
        ok = self.client.put('/api/crm-link/settings/', {'customer_rule': 'all', 'default_assignee': self.sales_exec.pk}, format='json')
        self.assertEqual((ok.status_code, ok.data['customer_rule'], ok.data['default_assignee']), (200, 'all', self.sales_exec.pk))
        self.assertEqual(self.client.post('/api/crm-link/test/').data['ok'], True)
