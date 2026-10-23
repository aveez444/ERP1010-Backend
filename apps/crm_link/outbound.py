# apps/crm_link/outbound.py
"""
ERP → CRM sync. sync(settings) sends only what changed since the last run (a fingerprint per record in CrmLink):

  customers   PUT …/external/erp/account/<customer code>/  (the CRM creates the account the first time; before that
              an account with the same GSTIN or exact name is looked for in the CRM and linked, so nothing is doubled)
  items       PUT …/external/erp/product/<part no.>/       (a CRM product with the same code is linked, not doubled)
  documents   POST …/integrations/erp/documents/  for customers the CRM knows:
                order        every OA (with its order number once converted)
                invoice      every confirmed / cancelled sales invoice; outstanding from Finance when Finance has it
                payment      Finance receipts on the customer's ledger (or proforma payments when Finance isn't used)
                credit_note  Finance credit notes on the customer's ledger
                delivery     delivery challans
              a document that disappeared (voucher cancelled, record deleted) is removed from the CRM

At most CALL_BUDGET calls per run (the CRM allows 600 a minute per key); the rest goes on the next run.
Run by: the "Sync now" button, `python manage.py crm_sync` (schedule it every 10 minutes), and automatically
in the background at most every AUTO_EVERY minutes while people use the ERP's CRM link page or the CRM sends messages.
"""
import hashlib
import json
import logging
import threading
from datetime import timedelta
from decimal import Decimal

from django.db import close_old_connections, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.customers.models import Customer
from apps.products.models import Product

from .client import Crm, CrmError
from .models import CrmLink, CrmLinkSettings

log = logging.getLogger(__name__)

CALL_BUDGET = 300
BATCH = 200
AUTO_EVERY = 10          # minutes
ZERO = Decimal('0.00')


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _clean(d):
    return {k: v for k, v in d.items() if v not in (None, '')}


def _money(v):
    return str(Decimal(str(v or 0)).quantize(Decimal('0.01')))


class OutOfBudget(Exception):
    pass


def _spend(crm, budget):
    if crm.calls >= budget:
        raise OutOfBudget()


def _bad_data(exc):
    """A 400 / 403 / 404 is about this record — note it and move on. Anything else (CRM down, 5xx, 429) stops the run."""
    return isinstance(exc, CrmError) and exc.status in (400, 403, 404, 409)


# ── customers ─────────────────────────────────────────────────────────────────

def customer_payload(c):
    addr = next((a for a in c.addresses.all() if a.address_type == 'BILLING' and a.is_default), None) \
        or next((a for a in c.addresses.all() if a.address_type == 'BILLING'), None)
    return _clean({
        'name': c.company_name, 'account_number': c.customer_code, 'tax_id': (c.gst_number or '')[:30],
        'phone': c.telephone_primary, 'email': c.email, 'website': c.website,
        'billing_street': addr.address_line[:255] if addr else '', 'billing_city': c.city or (addr.city if addr else ''),
        'billing_state': c.state or (addr.state if addr else ''), 'billing_country': c.country or (addr.country if addr else ''),
    })


def link_customer(settings, link, crm=None):
    crm = crm or Crm(settings)
    crm.link('account', link.erp_code, link.crm_id)
    link.linked_in_crm, link.error = True, ''
    link.save(update_fields=['linked_in_crm', 'error', 'updated_at'])


def _find_in_crm(crm, plural, payload, match):
    """An unlinked CRM record that is clearly the same (exact GSTIN / code, or the only exact name match).
    A CRM record that already carries an ERP code belongs to another ERP record — two ERP customers with the
    same name must not end up on one CRM account."""
    for text, test in match(payload):
        if not text:
            continue
        hits = [r for r in crm.search(plural, text) if test(r)]
        if len(hits) == 1:
            codes = crm.call('GET', f'integrations/external/?object={plural[:-1]}&id={hits[0]["id"]}') or {}
            if any(c.get('system') == 'erp' for c in codes.get('results', [])):
                return None
            return hits[0]
    return None


def _account_match(p):
    gst, name = (p.get('tax_id') or '').lower(), (p.get('name') or '').lower()
    return [(gst, lambda r: gst and (r.get('tax_id') or '').lower() == gst),
            (p.get('name'), lambda r: (r.get('name') or '').strip().lower() == name)]


def push_customers(settings, crm, stats, budget):
    tenant = settings.tenant
    links = {l.erp_id: l for l in CrmLink.objects.filter(tenant=tenant, object='customer')}
    qs = Customer.objects.filter(tenant=tenant, is_customer=True).prefetch_related('addresses').order_by('created_at')
    if not settings.push_customers:
        qs = qs.filter(pk__in=[k for k, l in links.items() if l.crm_id])
    for c in qs.iterator(chunk_size=500):
        link = links.get(str(c.pk))
        payload = customer_payload(c)
        h = fingerprint(payload)
        if link and link.crm_id and not link.linked_in_crm:
            _spend(crm, budget)
            try:
                link.erp_code = c.customer_code
                link_customer(settings, link, crm)
                stats['customers_linked'] += 1
            except CrmError as exc:
                if not _bad_data(exc):
                    raise
                link.error = str(exc)[:1000]
                link.save(update_fields=['error', 'updated_at'])
                continue
        if link and link.sent_hash == h:
            continue
        _spend(crm, budget)
        if link is None:
            link = CrmLink(tenant=tenant, object='customer', erp_id=str(c.pk))
        link.erp_code = c.customer_code
        try:
            if not link.crm_id and not crm.get_linked('account', c.customer_code):
                same = _find_in_crm(crm, 'accounts', payload, _account_match)
                if same:
                    crm.link('account', c.customer_code, same['id'])
                    stats['customers_linked'] += 1
            res = crm.upsert('account', c.customer_code, payload)
            link.crm_id, link.linked_in_crm, link.error = res['id'], True, ''
            stats['customers_created' if res.get('created') else 'customers_updated'] += 1
        except CrmError as exc:
            if not _bad_data(exc):
                raise
            link.error = str(exc)[:1000]
            stats['errors'] += 1
        link.sent_hash, link.sent_at = h, timezone.now()      # a bad record is tried again only once it changes
        link.save()


# ── items ─────────────────────────────────────────────────────────────────────

def product_payload(p):
    return _clean({
        'name': p.name[:255], 'code': p.part_no[:60], 'unit': (p.unit.symbol if p.unit else '')[:20],
        'hsn_code': (p.hsn_code or '')[:20], 'description': p.description, 'family': (p.category.name if p.category else '')[:60],
        'list_price': _money(p.default_sale_price) if p.default_sale_price else None, 'is_active': p.is_active,
    })


def push_items(settings, crm, stats, budget):
    tenant = settings.tenant
    links = {l.erp_id: l for l in CrmLink.objects.filter(tenant=tenant, object='product')}
    qs = Product.objects.filter(tenant=tenant).exclude(part_no='').select_related('unit', 'category').order_by('created_at')
    for p in qs.iterator(chunk_size=500):
        link = links.get(str(p.pk))
        if link is None and not p.is_active:
            continue                                     # never send items that were already switched off
        payload = product_payload(p)
        h = fingerprint(payload)
        if link and link.sent_hash == h:
            continue
        _spend(crm, budget)
        link = link or CrmLink(tenant=tenant, object='product', erp_id=str(p.pk))
        link.erp_code = p.part_no
        try:
            try:
                res = crm.upsert('product', p.part_no, payload)
            except CrmError as exc:
                if exc.status != 400 or 'code' not in (exc.data or {}):
                    raise
                same = _find_in_crm(crm, 'products', payload,
                                    lambda d: [(d['code'], lambda r: (r.get('code') or '').lower() == d['code'].lower())])
                if not same:
                    raise
                crm.link('product', p.part_no, same['id'])
                res = crm.upsert('product', p.part_no, payload)
            link.crm_id, link.linked_in_crm, link.error = res['id'], True, ''
            stats['items_created' if res.get('created') else 'items_updated'] += 1
        except CrmError as exc:
            if not _bad_data(exc):
                raise
            link.error = str(exc)[:1000]
            stats['errors'] += 1
        link.sent_hash, link.sent_at = h, timezone.now()
        link.save()


# ── documents ─────────────────────────────────────────────────────────────────

def _finance(tenant, customer_ids):
    """Customer → Finance ledger, and which sales invoices Finance has posted. Empty when Finance isn't used."""
    try:
        from apps.finance.models import VoucherStatus
        from apps.finance.models_erp import ErpDocType, ErpDocument, ErpPartyLink
    except Exception:                                    # Finance not installed
        return {}, {}
    ledgers = dict(ErpPartyLink.objects.filter(tenant=tenant, kind='CUSTOMER', erp_id__in=[str(i) for i in customer_ids])
                   .values_list('erp_id', 'ledger_id'))
    posted = dict(ErpDocument.objects.filter(tenant=tenant, doc_type=ErpDocType.SALES_INVOICE, voucher__status=VoucherStatus.POSTED)
                  .values_list('erp_id', 'voucher__party_ledger_id'))
    return ledgers, posted


def documents(settings):
    """→ ({'kind:number': document}, kinds that were read completely). Only customers the CRM knows."""
    from apps.logistics.models import DeliveryChallan, SalesInvoice
    from apps.orders.models import OrderAcknowledgement
    tenant = settings.tenant
    codes = {l.erp_id: l.erp_code for l in CrmLink.objects.filter(tenant=tenant, object='customer', linked_in_crm=True).exclude(crm_id='')}
    deals = dict(CrmLink.objects.filter(tenant=tenant, object='enquiry').values_list('erp_code', 'crm_id'))
    out, complete = {}, set()
    if not codes:
        return out, {'order', 'invoice', 'payment', 'credit_note', 'delivery'}
    ids = list(codes)

    def add(doc):
        out[f'{doc["kind"]}:{doc["number"]}'] = _clean(doc)

    for oa in (OrderAcknowledgement.objects.filter(tenant=tenant, quotation__enquiry__customer_id__in=ids)
               .select_related('quotation__enquiry', 'order')):
        enq = oa.quotation.enquiry
        order = getattr(oa, 'order', None)
        add({'kind': 'order', 'number': oa.oa_number, 'account_code': codes[str(enq.customer_id)],
             'opportunity': deals.get(enq.enquiry_number), 'date': timezone.localdate(oa.created_at),
             'amount': _money(oa.total_value), 'currency': oa.currency or 'INR',
             'status': 'Cancelled' if oa.is_cancelled else (order.get_status_display() if order else oa.get_status_display()),
             'reference': oa.quotation.po_number,
             'data': _clean({'order_number': order.order_number if order else None, 'stage': order.get_stage_display() if order else None,
                             'enquiry': enq.enquiry_number, 'quotation': oa.quotation.quotation_number})})
    complete.add('order')

    ledgers, posted = {}, {}
    try:
        ledgers, posted = _finance(tenant, ids)
    except Exception as exc:
        log.warning('CRM link: Finance not readable: %s', exc)
    bills = {}

    def pending(ledger_id, number):
        from apps.finance.models import Ledger
        from apps.finance.services import bill_outstanding
        if ledger_id not in bills:
            bills[ledger_id] = bill_outstanding(tenant, Ledger.objects.get(pk=ledger_id))
        pos = bills[ledger_id].get(number[:100])
        return abs(pos['pending']) if pos else ZERO

    invoices = (SalesInvoice.objects.filter(tenant=tenant, status__in=['CONFIRMED', 'CANCELLED'],
                                            order__oa__quotation__enquiry__customer_id__in=ids)
                .select_related('order__oa__quotation__enquiry'))
    for inv in invoices:
        enq = inv.order.oa.quotation.enquiry
        total = Decimal(str(inv.grand_total or 0))
        if inv.status == 'CANCELLED':
            owed, status = ZERO, 'Cancelled'
        elif str(inv.pk) in posted and posted[str(inv.pk)]:
            owed = pending(posted[str(inv.pk)], inv.invoice_number)
            status = 'Paid' if owed == 0 else ('Part paid' if owed < total else 'Open')
        else:
            owed, status = total, 'Open'                  # not in Finance: nothing known to be paid
        add({'kind': 'invoice', 'number': inv.invoice_number, 'account_code': codes[str(enq.customer_id)],
             'opportunity': deals.get(enq.enquiry_number), 'date': inv.invoice_date, 'due_date': inv.payment_due_date,
             'amount': _money(total), 'outstanding': _money(owed), 'currency': inv.order.currency or 'INR', 'status': status,
             'reference': inv.po_number, 'data': {'order': inv.order.order_number}})
    complete.add('invoice')

    for ch in (DeliveryChallan.objects.filter(tenant=tenant, invoice__order__oa__quotation__enquiry__customer_id__in=ids)
               .select_related('invoice__order__oa__quotation__enquiry')):
        inv = ch.invoice
        add({'kind': 'delivery', 'number': ch.challan_number, 'account_code': codes[str(inv.order.oa.quotation.enquiry.customer_id)],
             'date': ch.challan_date, 'amount': _money(inv.grand_total), 'reference': inv.invoice_number,
             'status': 'Dispatched', 'data': _clean({'transporter': inv.transporter, 'vehicle': inv.vehicle_number, 'lr': inv.lr_number})})
    complete.add('delivery')

    try:
        if ledgers:
            from apps.finance.models import Side, VoucherLine, VoucherStatus, VoucherType
            by_ledger = {v: k for k, v in ledgers.items()}
            rows = (VoucherLine.objects.filter(voucher__tenant=tenant, voucher__status=VoucherStatus.POSTED, side=Side.CR,
                                               voucher__voucher_type__in=[VoucherType.RECEIPT, VoucherType.CREDIT_NOTE],
                                               ledger_id__in=list(by_ledger))
                    .values('ledger_id', 'voucher__voucher_type', 'voucher__voucher_number', 'voucher__voucher_date',
                            'voucher__instrument_number', 'voucher__reference_number', 'voucher__payment_mode')
                    .annotate(total=Sum('amount')))
            for r in rows:
                kind = 'payment' if r['voucher__voucher_type'] == VoucherType.RECEIPT else 'credit_note'
                add({'kind': kind, 'number': r['voucher__voucher_number'], 'account_code': codes[by_ledger[r['ledger_id']]],
                     'date': r['voucher__voucher_date'], 'amount': _money(r['total']),
                     'reference': r['voucher__instrument_number'] or r['voucher__reference_number'],
                     'status': 'Received' if kind == 'payment' else 'Issued',
                     'data': _clean({'mode': r['voucher__payment_mode']})})
        from apps.proforma.models import ProformaPayment
        no_ledger = [i for i in ids if i not in ledgers]
        for pay in (ProformaPayment.objects.filter(proforma__tenant=tenant,
                                                   proforma__order__oa__quotation__enquiry__customer_id__in=no_ledger)
                    .select_related('proforma__order__oa__quotation__enquiry').order_by('payment_date', 'pk')):
            pf = pay.proforma
            add({'kind': 'payment', 'number': f'{pf.proforma_number}/P{pay.pk}', 'account_code': codes[str(pf.order.oa.quotation.enquiry.customer_id)],
                 'date': pay.payment_date, 'amount': _money(pay.amount), 'currency': pf.currency or 'INR',
                 'reference': pay.reference_number, 'status': 'Received', 'data': _clean({'mode': pay.mode, 'proforma': pf.proforma_number})})
        complete.update({'payment', 'credit_note'})
    except Exception as exc:                             # payments are skipped this time, never deleted by mistake
        log.warning('CRM link: payments not readable: %s', exc)
    return out, complete


def push_documents(settings, crm, stats, budget):
    tenant = settings.tenant
    docs, complete = documents(settings)
    sent = {l.erp_id: l for l in CrmLink.objects.filter(tenant=tenant, object='document')}
    changed = [(key, doc, fingerprint(doc)) for key, doc in docs.items()
               if key not in sent or sent[key].sent_hash != fingerprint(doc)]
    for i in range(0, len(changed), BATCH):
        chunk = changed[i:i + BATCH]
        _spend(crm, budget)
        try:
            crm.send_documents([d for _, d, _ in chunk])
            ok = chunk
        except CrmError as exc:
            if not _bad_data(exc):
                raise
            ok = []
            for item in chunk:                            # find the bad one(s): send one at a time
                _spend(crm, budget)
                try:
                    crm.send_documents([item[1]])
                    ok.append(item)
                except CrmError as one:
                    if not _bad_data(one):
                        raise
                    stats['errors'] += 1
                    _remember(tenant, sent, item[0], item[1], item[2], str(one)[:1000])
        for key, doc, h in ok:
            _remember(tenant, sent, key, doc, h, '')
        stats['documents_sent'] += len(ok)
    for key, link in sent.items():
        kind, number = key.split(':', 1)
        if key in docs or kind not in complete:
            continue
        _spend(crm, budget)
        try:
            crm.call('DELETE', f'integrations/erp/documents/{kind}/{Crm.q(number)}/', ok=(204, 404))
        except CrmError as exc:
            if not _bad_data(exc):
                raise
        link.delete()
        stats['documents_removed'] += 1


def _remember(tenant, sent, key, doc, h, error):
    link = sent.get(key) or CrmLink(tenant=tenant, object='document', erp_id=key)
    link.erp_code, link.crm_id = doc['number'][:100], ''
    link.sent_hash, link.sent_at, link.error = h, timezone.now(), error
    link.save()
    sent[key] = link


# ── a whole run ───────────────────────────────────────────────────────────────

_running = set()
_lock = threading.Lock()


def sync(settings, budget=CALL_BUDGET):
    """One sync run for one company. Never two at once for the same company."""
    with _lock:
        if settings.pk in _running:
            return {'skipped': 'A sync is already running.'}
        _running.add(settings.pk)
    stats = {k: 0 for k in ('customers_created', 'customers_updated', 'customers_linked', 'items_created', 'items_updated',
                            'documents_sent', 'documents_removed', 'errors')}
    error, more = '', False
    try:
        if not settings.ready:
            raise CrmError('Fill in the CRM address and API key and switch the link on first.')
        crm = Crm(settings)
        try:
            push_customers(settings, crm, stats, budget)
            if settings.push_items:
                push_items(settings, crm, stats, budget)
            if settings.push_documents:
                push_documents(settings, crm, stats, budget)
        except OutOfBudget:
            more = True
        stats['calls'] = crm.calls
    except CrmError as exc:
        error = str(exc)
    except Exception as exc:                             # shown on the CRM link page
        log.exception('CRM link sync failed')
        error = f'{type(exc).__name__}: {exc}'
    finally:
        with _lock:
            _running.discard(settings.pk)
    stats['more_to_send'] = more
    CrmLinkSettings.objects.filter(pk=settings.pk).update(last_sync_at=timezone.now(), last_sync_result=stats,
                                                          last_error=error[:2000])
    settings.last_sync_result, settings.last_error = stats, error
    return {**stats, 'error': error}


def maybe_sync_soon(settings):
    """Background run if the last one is older than AUTO_EVERY minutes (or left more to send)."""
    if not settings.ready:
        return
    due = (settings.last_sync_at is None or timezone.now() - settings.last_sync_at > timedelta(minutes=AUTO_EVERY)
           or (settings.last_sync_result or {}).get('more_to_send'))
    if not due or settings.pk in _running:
        return

    def run():
        try:
            sync(CrmLinkSettings.objects.select_related('tenant').get(pk=settings.pk))
        finally:
            close_old_connections()
    transaction.on_commit(lambda: threading.Thread(target=run, daemon=True).start())
