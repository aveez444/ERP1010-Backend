# apps/crm_link/inbound.py
"""
CRM → ERP: what the ERP does with each webhook message.

  account.created / account.updated   linked customer → updated; new account → customer made (only when the
                                      company chose "for every new CRM account"; otherwise when a deal is won)
  opportunity.won                     customer made or found, then an Enquiry (status New, source "ApoCorp CRM")
                                      and — when the deal has products — a draft Quotation from them, so the sales
                                      team only reviews, approves and makes the OA as usual
  anything else                       stored as "nothing to do"

A customer that already exists is found by the CRM's ERP code, then by GSTIN, then by exact name — never doubled.
Each message is handled once (the CRM's event id is unique per company); a repeat answers "already done".
"""
import hashlib
import hmac
import logging
import threading
import time
from decimal import Decimal, InvalidOperation

from django.contrib.auth.models import User
from django.db import close_old_connections, transaction
from django.utils import timezone

from apps.customers.models import Customer, CustomerAddress, CustomerPOC
from apps.enquiries.models import Enquiry
from apps.products.models import Product
from apps.quotations.models import Quotation, QuotationLineItem

from .models import CrmInbox, CrmLink

log = logging.getLogger(__name__)

SIGNATURE_AGE = 300           # seconds a signed message stays valid
TWO = Decimal('0.01')


class Skip(Exception):
    """Nothing to do for this message (not an error)."""


# ── signature ─────────────────────────────────────────────────────────────────

def valid_signature(secret, header, body: bytes, now=None):
    try:
        parts = dict(p.split('=', 1) for p in (header or '').split(','))
        ts = int(parts['t'])
        given = parts['v1']
    except (KeyError, ValueError):
        return False
    if abs((now or time.time()) - ts) > SIGNATURE_AGE:
        return False
    want = hmac.new(secret.encode(), str(ts).encode() + b'.' + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, given)


# ── small helpers ─────────────────────────────────────────────────────────────

def _s(v, n):
    return ('' if v is None else str(v)).strip()[:n]


def _d(v, default='0'):
    try:
        return Decimal(str(v if v not in (None, '') else default))
    except (InvalidOperation, ValueError):
        return Decimal(default)


def erp_user(tenant, email):
    if not email:
        return None
    return User.objects.filter(email__iexact=email, is_active=True, tenantuser__tenant=tenant,
                               tenantuser__is_active=True).first()


def customer_from_crm(account):
    """CRM account fields → ERP customer fields (only what the CRM has)."""
    out = {
        'company_name': _s(account.get('name'), 255),
        'gst_number': _s(account.get('tax_id'), 20),
        'telephone_primary': _s(account.get('phone'), 20),
        'email': _s(account.get('email'), 254),
        'website': _s(account.get('website'), 255),
        'city': _s(account.get('billing_city'), 100),
        'state': _s(account.get('billing_state'), 100),
        'country': _s(account.get('billing_country'), 100),
    }
    return {k: v for k, v in out.items() if v}


def customer_hash(customer):
    from .outbound import customer_payload, fingerprint
    return fingerprint(customer_payload(customer))


def remember_sent(link, customer, before=None):
    """After a CRM change is applied, the next sync must not send the same values straight back — unless the
    ERP had its own unsent change (`before` ≠ what was last sent), which must still go to the CRM."""
    if before is None or link.sent_hash == before:
        link.sent_hash = customer_hash(customer)
        link.sent_at = timezone.now()


# ── customers ─────────────────────────────────────────────────────────────────

def find_customer(tenant, account, crm_id):
    link = CrmLink.objects.filter(tenant=tenant, object='customer', crm_id=crm_id).first()
    if link:
        c = Customer.objects.filter(tenant=tenant, pk=link.erp_id).first()
        if c:
            return c, link
        link.delete()                                   # the customer was deleted in the ERP
    code = ((account.get('external_ids') or {}).get('erp') or '').strip()
    candidates = Customer.objects.filter(tenant=tenant)
    c = None
    if code:
        c = candidates.filter(customer_code__iexact=code).first()
    gst = _s(account.get('tax_id'), 20)
    if not c and gst:
        c = candidates.filter(gst_number__iexact=gst).first()
    name = _s(account.get('name'), 255)
    if not c and name:
        same = list(candidates.filter(company_name__iexact=name)[:2])
        c = same[0] if len(same) == 1 else None
    return c, None


def ensure_customer(settings, account, crm_id, create=True):
    """→ (customer, link, made) for a CRM account; None when it should not exist in the ERP yet."""
    tenant = settings.tenant
    customer, link = find_customer(tenant, account, crm_id)
    made = False
    if customer is None:
        if not create:
            return None, None, False
        fields = customer_from_crm(account)
        if not fields.get('company_name'):
            raise ValueError('The CRM account has no name.')
        owner = erp_user(tenant, account.get('owner_email'))
        customer = Customer.objects.create(tenant=tenant, account_manager=owner, **fields)
        street = _s(account.get('billing_street'), 2000)
        if street:
            CustomerAddress.objects.create(customer=customer, address_type='BILLING', entity_name=customer.company_name,
                                           country=fields.get('country', ''), state=fields.get('state', ''),
                                           city=fields.get('city', ''), address_line=street, is_default=True)
        made = True
    if link is None:
        link, _ = CrmLink.objects.get_or_create(tenant=tenant, object='customer', erp_id=str(customer.pk),
                                                defaults={'erp_code': customer.customer_code, 'crm_id': crm_id})
        if link.crm_id != crm_id:
            link.crm_id, link.linked_in_crm = crm_id, False
    link.erp_code = customer.customer_code
    if ((account.get('external_ids') or {}).get('erp') or '') == customer.customer_code:
        link.linked_in_crm = True
    if made:
        remember_sent(link, customer)      # made from the CRM's values; an existing customer's ERP values go to the CRM
    link.save()
    return customer, link, made


def update_customer(customer, account, changes):
    """Copies only the fields that changed in the CRM, so an ERP-side edit of another field is kept."""
    fields = customer_from_crm(account)
    crm_names = {'name': 'company_name', 'tax_id': 'gst_number', 'phone': 'telephone_primary', 'email': 'email',
                 'website': 'website', 'billing_city': 'city', 'billing_state': 'state', 'billing_country': 'country'}
    touched = [erp for crm, erp in crm_names.items() if crm in (changes or {}) and erp in fields]
    for f in touched:
        setattr(customer, f, fields[f])
    if touched:
        customer.save()
    return touched


def on_account(settings, event):
    account, crm_id = event.get('data') or {}, event.get('record_id')
    if not account:
        raise Skip('The account was deleted in the CRM.')
    create = settings.customer_rule == 'all'
    customer, link, made = ensure_customer(settings, {**account, 'external_ids': event.get('external_ids') or {}}, crm_id, create)
    if customer is None:
        raise Skip('Not a customer yet — it is made in the ERP when a deal with it is won.')
    if made:
        return f'Customer {customer.customer_code} made', link
    if event.get('action') != 'updated':
        return f'Linked to existing customer {customer.customer_code} (the ERP details are kept)', link
    before = customer_hash(customer)
    touched = update_customer(customer, account, event.get('changes'))
    remember_sent(link, customer, before)
    link.save()
    return (f'Customer {customer.customer_code} updated ({", ".join(touched)})' if touched
            else f'Customer {customer.customer_code} linked — nothing to change'), link


# ── won deal → enquiry (+ draft quotation) ────────────────────────────────────

def poc_for(customer, contact):
    if not contact:
        return None
    name = ' '.join(x for x in (contact.get('first_name'), contact.get('last_name')) if x).strip()[:255]
    email = _s(contact.get('email'), 254)
    poc = None
    if email:
        poc = customer.pocs.filter(email__iexact=email).first()
    if not poc and name:
        poc = customer.pocs.filter(name__iexact=name).first()
    if not poc and name:
        poc = CustomerPOC.objects.create(customer=customer, name=name, email=email,
                                         phone=_s(contact.get('mobile') or contact.get('phone'), 20),
                                         designation=_s(contact.get('title'), 255), is_primary=not customer.pocs.exists())
    return poc


def quotation_lines(tenant, lines):
    out = []
    codes = {((l.get('product_external_ids') or {}).get('erp') or '') for l in lines} - {''}
    products = {p.part_no: p for p in Product.objects.filter(tenant=tenant, part_no__in=codes).select_related('unit')}
    for l in lines:
        product = products.get((l.get('product_external_ids') or {}).get('erp') or '')
        qty = _d(l.get('quantity'), '1')
        price = (_d(l.get('unit_price')) * (1 - _d(l.get('discount_pct')) / 100)).quantize(TWO)   # net price after discount
        tax = _d(l.get('tax_rate'), '18')
        line_total = (qty * price).quantize(TWO)
        out.append({
            'product': product, 'part_no': product.part_no if product else '',
            'product_name_snapshot': _s(l.get('name') or (product.name if product else 'Item'), 255),
            'description_snapshot': l.get('description') or (product.description if product else ''),
            'hsn_snapshot': _s(l.get('hsn_code') or (product.hsn_code if product else ''), 50),
            'unit_snapshot': _s(l.get('unit') or (product.unit.symbol if product and product.unit else ''), 50),
            'quantity': qty, 'unit_price': price, 'tax_percent': tax,
            'tax_amount': (line_total * tax / 100).quantize(TWO), 'line_total': line_total,
        })
    return out


def on_won(settings, event):
    tenant = settings.tenant
    deal, crm_id = event.get('data') or {}, event.get('record_id')
    if not settings.create_enquiries:
        raise Skip('Enquiries from won deals are switched off.')
    existing = CrmLink.objects.filter(tenant=tenant, object='enquiry', erp_id=crm_id).first()
    if existing:
        raise Skip(f'Already made enquiry {existing.erp_code}.')
    related = event.get('related') or {}
    account = related.get('account')
    if not account:
        raise ValueError('The won deal has no account.')
    customer, link, made = ensure_customer(settings, account, deal.get('account'))
    owner = erp_user(tenant, deal.get('owner_email')) or settings.default_assignee
    poc = poc_for(customer, related.get('contact'))
    quote = related.get('accepted_quote') or {}
    lines = quote.get('lines') or related.get('lines') or []
    names = [l.get('name') for l in lines if l.get('name')]
    amount = _d(deal.get('amount')) if deal.get('amount') not in (None, '') else None
    enquiry = Enquiry.objects.create(
        tenant=tenant, customer=customer, poc=poc,
        poc_name=poc.name if poc else '', poc_email=poc.email if poc else '', poc_phone=poc.phone if poc else '',
        poc_designation=poc.designation if poc else '',
        subject=_s(deal.get('name'), 255), product_name=_s(', '.join(names), 255),
        assigned_to=owner, sales_rep=owner, priority='HIGH', enquiry_type='FIRM', source_of_enquiry='ApoCorp CRM',
        enquiry_date=timezone.localdate(), prospective_value=amount, currency=_s(deal.get('currency') or 'INR', 10),
        last_activity_at=timezone.now(),
    )
    result = f'Enquiry {enquiry.enquiry_number}'
    if settings.create_quotations and lines:
        rows = quotation_lines(tenant, lines)
        q = Quotation.objects.create(
            tenant=tenant, enquiry=enquiry, currency=enquiry.currency or 'INR', client_status='ACCEPTED',
            manager_remark=f'Made from won CRM deal “{deal.get("name")}”' + (f' (accepted quote {quote["number"]})' if quote.get('number') else '')
                           + ' — check prices, terms and GST, then approve and make the OA.')
        for r in rows:
            QuotationLineItem.objects.create(quotation=q, **r)
        q.total_amount = sum((r['line_total'] for r in rows), Decimal('0'))
        q.tax_amount = sum((r['tax_amount'] for r in rows), Decimal('0'))
        q.grand_total = q.total_amount + q.tax_amount
        q.save()
        Enquiry.objects.filter(pk=enquiry.pk).update(status='NEGOTIATION')
        result += f' + draft quotation {q.quotation_number}'
    CrmLink.objects.create(tenant=tenant, object='enquiry', erp_id=crm_id, erp_code=enquiry.enquiry_number,
                           crm_id=crm_id, sent_at=timezone.now())
    if made:
        result = f'Customer {customer.customer_code} made, ' + result
    if owner is None:
        result += ' (nobody assigned — the CRM owner has no ERP login and no default person is set)'
    return result + ' for ' + customer.company_name, link


HANDLERS = {
    'account.created': on_account,
    'account.updated': on_account,
    'opportunity.won': on_won,
}


# ── one message ───────────────────────────────────────────────────────────────

def handle(settings, event, inbox=None):
    """Handles one webhook message; returns the CrmInbox row. Errors are stored, never raised."""
    tenant = settings.tenant
    if inbox is None:
        inbox, created = CrmInbox.objects.get_or_create(
            tenant=tenant, event_id=str(event.get('id') or ''),
            defaults={'event_type': _s(event.get('type'), 60), 'payload': event, 'status': 'failed'})
        if not created and inbox.status != 'failed':
            return inbox                                   # a repeat of a message already handled
        if not created:
            inbox.attempts += 1
    handler = HANDLERS.get(inbox.event_type)
    link = None
    try:
        if handler is None:
            raise Skip('This kind of message needs nothing in the ERP.')
        with transaction.atomic():
            inbox.result, link = handler(settings, inbox.payload)
        inbox.status, inbox.error = 'done', ''
    except Skip as s:
        inbox.status, inbox.result, inbox.error = 'ignored', str(s)[:255], ''
    except Exception as exc:                               # stored and shown with a Retry button
        log.warning('CRM link: %s %s failed: %s', inbox.event_type, inbox.event_id, exc)
        inbox.status, inbox.error = 'failed', f'{type(exc).__name__}: {exc}'[:2000]
    inbox.processed_at = timezone.now()
    inbox.save()
    if link is not None and settings.ready and not link.linked_in_crm:
        if BACKGROUND:
            transaction.on_commit(lambda: link_back(settings, link.pk))
        else:
            link_back(settings, link.pk)
    return inbox


BACKGROUND = True      # tests switch this off to link back at once


def link_back(settings, link_pk):
    """Tells the CRM our customer code — in the background, so the CRM gets its answer at once.
    If the CRM can't be reached now, the next sync tries again."""
    def run():
        from .outbound import link_customer
        try:
            link_customer(settings, CrmLink.objects.get(pk=link_pk))
        except Exception as exc:
            log.info('CRM link: link-back later: %s', exc)
        finally:
            if BACKGROUND:
                close_old_connections()
    if BACKGROUND:
        threading.Thread(target=run, daemon=True).start()
    else:
        run()
