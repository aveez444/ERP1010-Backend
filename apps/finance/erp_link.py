# apps/finance/erp_link.py
"""
ERP → Finance link.

What happens automatically
  Customer / Vendor saved            → its Sundry Debtor / Creditor ledger is created or updated (ErpPartyLink)
  Sales invoice confirmed (Logistics) → Sales voucher: Dr customer (bill = invoice no.), Cr sales + output GST
  Sales invoice cancelled             → the Sales voucher is reversed (or its draft removed)
  Vendor bill approved (Purchase)     → Purchase voucher: Dr purchases + input GST, Cr vendor (bill = vendor's invoice no.), TDS if the vendor has a section
  PO advance paid (Purchase)          → Payment voucher: Dr vendor (advance), Cr the bank chosen
  Payment added to a proforma         → Receipt voucher: Dr receipt bank, Cr customer (advance)
  A payment settles a vendor bill     → VendorInvoice.payment_status becomes PARTIAL / PAID

Every ERP document gets one ErpDocument row (unique), so nothing is posted twice and anything that could not be
posted stays visible on Finance → ERP link with the reason and a Retry button. ERP work is never blocked because
Finance is not set up — except cancelling an invoice whose voucher can no longer be reversed (a payment is
settled against it), which would leave the books wrong.

Vouchers go through services.submit_voucher(), so numbering, period locks, approval rules, the hash chain, TDS
records and webhooks behave exactly as for a voucher typed on the screen. Only the user's personal money limits are
skipped — the ERP document was already approved in its own module.
"""

import functools
import logging
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import services
from .reqcache import memo
from .gst import state_code
from .models import (
    AccountGroup, BillType, FinanceSettings, Ledger, LedgerKind, PaymentMode, Side, Voucher, VoucherLine,
    VoucherStatus, VoucherType,
)
from .models_erp import ErpDocStatus, ErpDocType, ErpDocument, ErpLinkSettings, ErpPartyLink

log = logging.getLogger(__name__)

ZERO = Decimal('0.00')
PAISA = Decimal('0.01')
STANDARD_RATES = [0, 0.1, 0.25, 1, 1.5, 3, 5, 6, 7.5, 12, 18, 28]


def money(v):
    return services.money(v)


def india_time(fn):
    """ERP screens run in the ERP's TIME_ZONE; Finance dates ("today", periods) are Indian dates."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from django.conf import settings
        with timezone.override(getattr(settings, 'FINANCE_TIME_ZONE', 'Asia/Kolkata')):
            return fn(*args, **kwargs)
    return wrapper


def notify(fn, *args, **kwargs):
    """For ERP views: send a document to Finance without ever failing the ERP action. Returns the ErpDocument or None."""
    try:
        with transaction.atomic():
            return fn(*args, **kwargs)
    except Exception as exc:
        log.exception('ERP link: %s failed: %s', getattr(fn, '__name__', fn), exc)
        return None


def _err(exc):
    """Plain message from a ValidationError / any exception."""
    if isinstance(exc, ValidationError):
        d = exc.detail
        if isinstance(d, dict):
            d = d.get('detail') or d.get('errors') or d
        if isinstance(d, (list, tuple)):
            d = d[0] if d else ''
        return str(d)
    return str(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Settings
# ─────────────────────────────────────────────────────────────────────────────

@memo
def link_settings(tenant):
    s, _ = ErpLinkSettings.objects.get_or_create(tenant=tenant)
    return s


@memo
def finance_ready(tenant):
    return FinanceSettings.objects.filter(tenant=tenant, is_initialized=True).exists()


def _system_ledger(tenant, name, group_code):
    """A seeded ledger by name (falls back to the first ledger in its group)."""
    return (Ledger.objects.filter(tenant=tenant, name=name, is_active=True).first()
            or Ledger.objects.filter(tenant=tenant, group__system_code=group_code, is_active=True).order_by('created_at').first())


def sales_ledger(tenant):
    s = link_settings(tenant)
    return s.sales_ledger if s.sales_ledger_id and s.sales_ledger.is_active else _system_ledger(tenant, 'Sales Account', 'SALES_ACCOUNTS')


def purchase_ledger(tenant):
    s = link_settings(tenant)
    return s.purchase_ledger if s.purchase_ledger_id and s.purchase_ledger.is_active else _system_ledger(tenant, 'Purchase Account', 'PURCHASE_ACCOUNTS')


@memo
def company_state(tenant, prefer_letterhead=False):
    """
    The state our GST registration is in: Finance settings, then the ERP letterhead.
    Sales invoices use the letterhead first, because that is what the printed ERP invoice used to choose
    CGST + SGST or IGST — the books must say what the customer's copy says.
    """
    fs = FinanceSettings.objects.filter(tenant=tenant).first()
    finance = (fs.company_state or fs.company_gstin) if fs else ''
    try:
        lh = tenant.letterhead
        letterhead = lh.company_state or ''
    except Exception:
        letterhead = ''
    return (letterhead or finance) if prefer_letterhead else (finance or letterhead)


def same_state(state_a, state_b):
    """True when both are known and are the same GST state (names or GSTINs both work)."""
    a, b = state_code(state_a or ''), state_code(state_b or '')
    return bool(a and b and a == b)


def default_role_name(tenant, tenant_role):
    """Finance role for an ERP user who has no Finance role yet (see access.get_member)."""
    s = ErpLinkSettings.objects.filter(tenant=tenant).select_related('manager_role', 'employee_role').first()
    if tenant_role == 'manager':
        return s.manager_role.name if s and s.manager_role_id else 'Administrator'
    return s.employee_role.name if s and s.employee_role_id else 'No Access'


# ─────────────────────────────────────────────────────────────────────────────
# Customers and vendors → party ledgers
# ─────────────────────────────────────────────────────────────────────────────

def _free_name(tenant, name, code, ledger=None):
    """Ledger names are unique per company: add the ERP code when another ledger already uses the name."""
    name = (name or '').strip()[:150] or code
    clash = Ledger.objects.filter(tenant=tenant, name__iexact=name)
    if ledger:
        clash = clash.exclude(pk=ledger.pk)
    if clash.exists() and code:
        name = f'{name[:150 - len(code) - 3]} ({code})'
    return name


def _sync_party(tenant, kind, erp_id, erp_code, fields, group_code, user=None):
    if not finance_ready(tenant):
        return None
    group = AccountGroup.objects.filter(tenant=tenant, system_code=group_code).first()
    if not group:
        return None
    link = ErpPartyLink.objects.select_related('ledger').filter(tenant=tenant, kind=kind, erp_id=str(erp_id)).first()
    ledger = link.ledger if link else None

    if not ledger:
        # Adopt a ledger made by hand or imported from Tally: same GSTIN, else same name, in the same group.
        candidates = Ledger.objects.filter(tenant=tenant, group__system_code=group_code).exclude(erp_links__isnull=False)
        gstin = fields.get('gstin')
        if gstin:
            ledger = candidates.filter(gstin__iexact=gstin).first()
        if not ledger:
            ledger = candidates.filter(name__iexact=(fields.get('name') or '').strip()).first()

    fields = {**fields, 'name': _free_name(tenant, fields.get('name'), erp_code, ledger)}
    if ledger:
        changed = [k for k, v in fields.items() if getattr(ledger, k) != v]
        if changed:
            for k in changed:
                setattr(ledger, k, fields[k])
            ledger.save(update_fields=changed + ['updated_at'])
            services.audit(tenant, user, 'UPDATE', 'Ledger', ledger.id, ledger.name, source='ERP', fields=changed)
    else:
        ledger = Ledger.objects.create(tenant=tenant, group=group, is_bill_wise=True, created_by=user, **fields)
        services.audit(tenant, user, 'CREATE', 'Ledger', ledger.id, ledger.name, source='ERP', erp_code=erp_code)

    if not link:
        ErpPartyLink.objects.create(tenant=tenant, kind=kind, erp_id=str(erp_id), erp_code=erp_code or '', ledger=ledger)
    elif link.erp_code != (erp_code or ''):
        link.erp_code = erp_code or ''
        link.save(update_fields=['erp_code', 'synced_at'])
    return ledger


def _clean(v, n):
    return str(v or '').strip()[:n]


def customer_fields(customer):
    addr = (customer.addresses.filter(address_type='BILLING', is_default=True).first()
            or customer.addresses.filter(address_type='BILLING').first())
    poc = customer.pocs.filter(is_primary=True).first() or customer.pocs.first()
    gstin = _clean(customer.gst_number, 15).upper()
    return {
        'name': customer.company_name,
        'gstin': gstin,
        'pan': (_clean(customer.pan_number, 10) or (gstin[2:12] if len(gstin) == 15 else '')).upper(),
        'state': _clean(customer.state or (addr.state if addr else ''), 100),
        'address': _clean(', '.join(x for x in [addr.address_line if addr else '', customer.city, customer.country] if x), 1000),
        'email': _clean(customer.email or (poc.email if poc else ''), 254),
        'phone': _clean(customer.telephone_primary or (poc.phone if poc else ''), 20),
        'contact_person': _clean(poc.name if poc else '', 150),
        'credit_days': abs(int(customer.credit_period_days or 0)),
        'is_active': bool(customer.is_active),
    }


def vendor_fields(vendor):
    addr = vendor.addresses.filter(address_type='BILLING').first() or vendor.addresses.first()
    contact = vendor.contacts.filter(is_primary=True).first() or vendor.contacts.first()
    bank = vendor.bank_details.filter(is_primary=True).first() or vendor.bank_details.first()
    gstin = _clean(vendor.gstin, 15).upper()
    out = {
        'name': vendor.name,
        'gstin': gstin,
        'pan': (_clean(vendor.pan, 10) or (gstin[2:12] if len(gstin) == 15 else '')).upper(),
        'state': _clean(addr.state if addr else '', 100),
        'address': _clean(', '.join(x for x in [addr.line1, addr.line2, addr.city] if x) if addr else '', 1000),
        'pincode': _clean(addr.pincode if addr else '', 6),
        'email': _clean(contact.email if contact else '', 254),
        'phone': _clean(contact.phone if contact else '', 20),
        'contact_person': _clean(contact.name if contact else '', 150),
        'credit_days': abs(int(vendor.credit_days or 0)),
        'is_msme': bool(vendor.msme_registered),
        'is_active': vendor.status != 'BLACKLISTED',
    }
    if bank:
        out.update({'bank_name': _clean(bank.bank_name, 150), 'account_number': _clean(bank.account_number, 30),
                    'ifsc': _clean(bank.ifsc, 15).upper(), 'branch': _clean(bank.branch, 150)})
    return out


def sync_customer(customer, user=None):
    if not customer.tenant_id or not link_settings(customer.tenant).enabled:
        return None
    return _sync_party(customer.tenant, 'CUSTOMER', customer.pk, customer.customer_code, customer_fields(customer),
                       'SUNDRY_DEBTORS', user)


def sync_vendor(vendor, user=None):
    if not vendor.tenant_id or not link_settings(vendor.tenant).enabled:
        return None
    return _sync_party(vendor.tenant, 'VENDOR', vendor.pk, vendor.vendor_code, vendor_fields(vendor),
                       'SUNDRY_CREDITORS', user)


def customer_ledger(customer, user=None):
    """The customer's ledger, creating it if needed (also when the link is switched off, for posting)."""
    link = ErpPartyLink.objects.filter(tenant=customer.tenant, kind='CUSTOMER', erp_id=str(customer.pk)).select_related('ledger').first()
    return link.ledger if link else _sync_party(customer.tenant, 'CUSTOMER', customer.pk, customer.customer_code,
                                                customer_fields(customer), 'SUNDRY_DEBTORS', user)


def vendor_ledger(vendor, user=None):
    link = ErpPartyLink.objects.filter(tenant=vendor.tenant, kind='VENDOR', erp_id=str(vendor.pk)).select_related('ledger').first()
    return link.ledger if link else _sync_party(vendor.tenant, 'VENDOR', vendor.pk, vendor.vendor_code,
                                                vendor_fields(vendor), 'SUNDRY_CREDITORS', user)


def sync_all_parties(tenant, user=None):
    """Every ERP customer and vendor of the company. Returns (customers, vendors, problems)."""
    from apps.customers.models import Customer
    from apps.vendors.models import Vendor
    done_c = done_v = 0
    problems = []
    for c in Customer.objects.filter(tenant=tenant):
        try:
            with transaction.atomic():
                done_c += 1 if sync_customer(c, user) else 0
        except Exception as exc:
            problems.append(f'Customer {c.company_name}: {_err(exc)}')
    for v in Vendor.objects.filter(tenant=tenant):
        try:
            with transaction.atomic():
                done_v += 1 if sync_vendor(v, user) else 0
        except Exception as exc:
            problems.append(f'Vendor {v.name}: {_err(exc)}')
    return done_c, done_v, problems


# ─────────────────────────────────────────────────────────────────────────────
# Documents → vouchers
# ─────────────────────────────────────────────────────────────────────────────

def _document(tenant, doc_type, erp_id, **fields):
    doc, _ = ErpDocument.objects.select_for_update().get_or_create(
        tenant=tenant, doc_type=doc_type, erp_id=str(erp_id), defaults=fields)
    return doc


def _nearest_rate(pct):
    return Decimal(str(min(STANDARD_RATES, key=lambda r: abs(r - float(pct)))))


def _split_tax(tax, intra):
    """(cgst, sgst, igst) the way the ERP prints it: intra-state = half each, rounded to the paisa."""
    tax = money(tax)
    if not tax:
        return ZERO, ZERO, ZERO
    if intra:
        half = (tax / 2).quantize(PAISA, rounding=ROUND_HALF_UP)
        return half, half, ZERO
    return ZERO, ZERO, tax


def _build_voucher(tenant, user, vtype, vdate, lines, *, reference='', reference_date=None, narration='',
                   entry_mode='invoice', meta=None, payment_mode='', instrument=''):
    """lines: [(ledger, side, amount, extra_dict)] — a balanced voucher saved as a draft."""
    v = Voucher.objects.create(
        tenant=tenant, voucher_type=vtype, voucher_date=vdate, reference_number=(reference or '')[:100],
        reference_date=reference_date, narration=(narration or '')[:500], created_by=user, entry_mode=entry_mode,
        entry_meta=meta or {}, payment_mode=payment_mode, instrument_number=(instrument or '')[:50],
    )
    for n, (ledger, side, amount, extra) in enumerate([l for l in lines if money(l[2]) > 0], start=1):
        if ledger is None:
            services.fail('A GST, round-off or TDS ledger is not set in Finance → Settings → Default ledgers.')
        VoucherLine.objects.create(voucher=v, line_no=n, ledger=ledger, side=side, amount=money(amount), **(extra or {}))
    services.refresh_totals(v)
    return v


def _submit(doc, voucher, user):
    """Posts the draft (or leaves it for review). A rule that stops posting keeps the draft, with the reason."""
    doc.voucher = voucher
    doc.amount = voucher.amount
    if not link_settings(doc.tenant).auto_post:
        doc.status, doc.error = ErpDocStatus.DRAFT, 'Waiting for an accountant to check and post it.'
        return doc
    try:
        with transaction.atomic():
            doc.voucher = services.submit_voucher(voucher, user, check_limits=False)
        doc.status, doc.error = ErpDocStatus.SUBMITTED, ''
    except ValidationError as exc:
        doc.voucher = Voucher.objects.get(pk=voucher.pk)
        doc.status, doc.error = ErpDocStatus.DRAFT, f'Saved as a draft — {_err(exc)}'
    return doc


def _run(doc, build, user, strict=False):
    """
    Builds the voucher for an ErpDocument and records the outcome on it.
    strict=True (a person paying from the ERP screen) raises instead of queueing.
    """
    tenant = doc.tenant
    doc.attempts += 1
    if not finance_ready(tenant):
        if strict:
            services.fail('Finance is not set up for this company yet. Open Finance → Settings and run setup first.')
        doc.status, doc.error = ErpDocStatus.WAITING, 'Finance is not set up yet — it will be posted once setup is done.'
        doc.save()
        return doc
    try:
        with transaction.atomic():
            voucher = build(doc, user)
            _submit(doc, voucher, user)
            if strict and doc.status == ErpDocStatus.DRAFT and doc.error.startswith('Saved as a draft'):
                services.fail(doc.error.replace('Saved as a draft — ', ''))
    except Exception as exc:
        if strict:
            raise
        log.warning('ERP link: %s %s not posted: %s', doc.doc_type, doc.erp_number, _err(exc))
        doc.voucher = None
        doc.status, doc.error = ErpDocStatus.FAILED, _err(exc)[:1000]
    doc.save()
    return doc


# ── Sales invoice ───────────────────────────────────────────────────────────

def _invoice_customer(invoice):
    return invoice.order.oa.quotation.enquiry.customer


def _build_sales(doc, user):
    from apps.logistics.models import SalesInvoice
    invoice = SalesInvoice.objects.select_related('order__oa__quotation__enquiry__customer').get(pk=doc.erp_id, tenant=doc.tenant)
    tenant = doc.tenant
    customer = _invoice_customer(invoice)
    party = customer_ledger(customer, user)
    income = sales_ledger(tenant)
    s = services.get_settings(tenant)
    if not party:
        services.fail(f'Could not make a ledger for customer {customer.company_name}.')
    if not income:
        services.fail('No sales ledger found. Choose one in Finance → ERP link.')

    lines_qs = list(invoice.line_items.all())
    if not lines_qs:
        services.fail(f'Invoice {invoice.invoice_number} has no line items.')
    customer_state = (invoice.bill_to or {}).get('state') or customer.state or invoice.consignee_gst or customer.gst_number
    intra = same_state(customer_state, company_state(tenant, prefer_letterhead=True))

    # Same arithmetic as the printed invoice: taxable = Σ qty × price rounded once, tax = Σ line tax.
    raw = sum((Decimal(str(li.quantity)) * Decimal(str(li.unit_price)) for li in lines_qs), Decimal('0'))
    taxable = money(raw)
    tax = money(sum((Decimal(str(li.tax_amount or 0)) for li in lines_qs), Decimal('0')))
    items = []
    for li in lines_qs:
        amt = money(Decimal(str(li.quantity)) * Decimal(str(li.unit_price)))
        items.append({'ledger': str(income.id), 'description': (li.description or li.part_no or '')[:200],
                      'hsn': (li.hsn_code or '')[:10], 'qty': str(li.quantity), 'unit': (li.unit or 'NOS')[:8],
                      'rate': str(li.unit_price), 'amount': str(amt), 'gst_rate': str(li.tax_percent or 0), 'cost_centre': ''})
    drift = taxable - sum((Decimal(i['amount']) for i in items), ZERO)
    if drift:
        items[-1]['amount'] = str(money(Decimal(items[-1]['amount']) + drift))
    cgst, sgst, igst = _split_tax(tax, intra)
    total = taxable + cgst + sgst + igst
    if total <= 0:
        services.fail(f'Invoice {invoice.invoice_number} has no value.')

    due = invoice.payment_due_date or (invoice.invoice_date + timedelta(days=party.credit_days or 0))
    lines = [
        (party, Side.DR, total, {'bill_type': BillType.NEW_REF, 'bill_reference': invoice.invoice_number[:100], 'bill_due_date': due}),
        (income, Side.CR, taxable, {}),
        (s.output_cgst_ledger, Side.CR, cgst, {}),
        (s.output_sgst_ledger, Side.CR, sgst, {}),
        (s.output_igst_ledger, Side.CR, igst, {}),
    ]
    meta = {'mode': 'invoice', 'party': str(party.id), 'interState': not intra, 'interStateManual': True, 'items': items,
            'roundOff': False, 'dueDate': due.isoformat(), 'rows': [], 'journal': [], 'account': '',
            'erp': {'type': doc.doc_type, 'id': doc.erp_id, 'number': invoice.invoice_number,
                    'order': invoice.order.order_number}}
    return _build_voucher(tenant, user, VoucherType.SALES, invoice.invoice_date, lines,
                          reference=invoice.invoice_number, reference_date=invoice.invoice_date,
                          narration=f'Sales invoice {invoice.invoice_number} (order {invoice.order.order_number}) — {customer.company_name}',
                          meta=meta)


@india_time
def on_sales_invoice_confirmed(invoice, user=None):
    """Logistics → Invoice → Confirm."""
    tenant = invoice.tenant
    if not link_settings(tenant).enabled:
        return None
    with transaction.atomic():
        doc = _document(tenant, ErpDocType.SALES_INVOICE, invoice.pk, erp_number=invoice.invoice_number,
                        doc_date=invoice.invoice_date, party_name=_invoice_customer(invoice).company_name,
                        amount=money(invoice.grand_total), created_by=user)
        if doc.voucher_id and doc.status in (ErpDocStatus.SUBMITTED, ErpDocStatus.DRAFT):
            return doc
        return _run(doc, _build_sales, user)


@india_time
def on_sales_invoice_cancelled(invoice, user=None, reason=''):
    """
    Logistics → Invoice → Cancel. Call BEFORE the invoice is marked cancelled: if its voucher cannot be reversed
    (a receipt is settled against the bill) this raises, so the ERP keeps the invoice as it is.
    """
    doc = ErpDocument.objects.filter(tenant=invoice.tenant, doc_type=ErpDocType.SALES_INVOICE, erp_id=str(invoice.pk)).first()
    if not doc:
        return None
    with transaction.atomic():
        _withdraw(doc, user, reason or f'Invoice {invoice.invoice_number} cancelled in Logistics')
    return doc


def _withdraw(doc, user, reason):
    v = doc.voucher
    if v and v.status == VoucherStatus.POSTED:
        services.cancel_voucher(v, user, reason)
    elif v and v.status == VoucherStatus.CANCELLED:
        pass
    elif v:
        services.audit(doc.tenant, user, 'DELETE', 'Voucher', v.id, f'Draft from {doc.erp_number}', reason=reason, source='ERP')
        doc.voucher = None
        v.delete()
    doc.status, doc.error = ErpDocStatus.CANCELLED, reason[:1000]
    doc.save()


# ── Vendor bill ─────────────────────────────────────────────────────────────

def _vendor_state(vendor):
    addr = vendor.addresses.filter(address_type='BILLING').first() or vendor.addresses.first()
    return (addr.state if addr and addr.state else '') or vendor.gstin


def _bill_items(vi, ledger):
    """Item rows from the GRN (accepted qty × cost) when they add up to the bill; otherwise one row for the bill."""
    taxable = money(vi.amount)
    rows = []
    if vi.grn_id:
        for gi in vi.grn.items.select_related('po_item', 'item'):
            qty = Decimal(str(gi.accepted_qty or 0))
            cost = Decimal(str(gi.unit_cost or (gi.po_item.unit_price if gi.po_item else 0)))
            amt = money(qty * cost)
            if amt <= 0:
                continue
            rows.append({'ledger': str(ledger.id), 'description': (gi.item.name if gi.item_id else '')[:200],
                         'hsn': ((gi.po_item.hsn_code if gi.po_item else '') or getattr(gi.item, 'hsn_code', '') or '')[:10],
                         'qty': str(qty), 'unit': (gi.uom or 'NOS')[:8], 'rate': str(cost), 'amount': str(amt),
                         'gst_rate': str(gi.po_item.tax_pct if gi.po_item else 0), 'cost_centre': ''})
    if rows and abs(sum((Decimal(r['amount']) for r in rows), ZERO) - taxable) <= Decimal('1.00'):
        diff = taxable - sum((Decimal(r['amount']) for r in rows), ZERO)
        rows[-1]['amount'] = str(money(Decimal(rows[-1]['amount']) + diff))
        return rows
    rate = _nearest_rate(money(vi.tax_amount) / taxable * 100) if taxable else Decimal('0')
    return [{'ledger': str(ledger.id), 'description': f'Bill {vi.invoice_number}' + (f' (PO {vi.po.po_number})' if vi.po_id else ''),
             'hsn': '', 'qty': '', 'unit': 'NOS', 'rate': '', 'amount': str(taxable), 'gst_rate': str(rate), 'cost_centre': ''}]


def _build_purchase(doc, user):
    from apps.purchase.models import VendorInvoice
    from .tds import compute as tds_compute
    vi = VendorInvoice.objects.select_related('vendor', 'po', 'grn').get(pk=doc.erp_id, tenant=doc.tenant)
    tenant = doc.tenant
    party = vendor_ledger(vi.vendor, user)
    expense = purchase_ledger(tenant)
    s = services.get_settings(tenant)
    if not party:
        services.fail(f'Could not make a ledger for vendor {vi.vendor.name}.')
    if not expense:
        services.fail('No purchase ledger found. Choose one in Finance → ERP link.')

    taxable, tax, total = money(vi.amount), money(vi.tax_amount), money(vi.total_amount)
    intra = same_state(_vendor_state(vi.vendor), company_state(tenant))
    cgst, sgst, igst = _split_tax(tax, intra)
    round_off = total - (taxable + cgst + sgst + igst)
    if abs(round_off) > Decimal('1.00'):
        services.fail(f'Bill {vi.invoice_number}: amount {taxable} + tax {tax} does not add up to the total {total}.')

    tds_line, tds_meta = None, {'enabled': False}
    section = party.tds_section if party.tds_section_id and party.tds_section.nature == 'TDS' else None
    if section:
        calc = tds_compute(tenant, party, section, taxable, vi.invoice_date)
        amount = money(calc['tds'])
        payable = section.payable_ledger or s.tds_payable_ledger
        if calc['applicable'] and amount > 0 and payable:
            tds_line = (payable, Side.CR, amount, {})
            tds_meta = {'enabled': True, 'ledger': str(payable.id), 'rate': calc['rate'], 'section': str(section.id),
                        'base': calc['base'], 'reason': calc['reason'], 'auto': True}

    party_amount = total - (tds_line[2] if tds_line else ZERO)
    lines = [
        (expense, Side.DR, taxable, {}),
        (s.input_cgst_ledger, Side.DR, cgst, {}),
        (s.input_sgst_ledger, Side.DR, sgst, {}),
        (s.input_igst_ledger, Side.DR, igst, {}),
        (s.round_off_ledger, Side.DR if round_off > 0 else Side.CR, abs(round_off), {}),
    ]
    if tds_line:
        lines.append(tds_line)
    lines.append((party, Side.CR, party_amount, {'bill_type': BillType.NEW_REF, 'bill_reference': vi.invoice_number[:100],
                                                  'bill_due_date': vi.due_date}))
    meta = {'mode': 'invoice', 'party': str(party.id), 'interState': not intra, 'interStateManual': True,
            'items': _bill_items(vi, expense), 'tds': tds_meta, 'roundOff': bool(round_off),
            'dueDate': vi.due_date.isoformat() if vi.due_date else '', 'rows': [], 'journal': [], 'account': '',
            'erp': {'type': doc.doc_type, 'id': doc.erp_id, 'number': vi.invoice_number,
                    'po': vi.po.po_number if vi.po_id else '', 'grn': vi.grn.grn_number if vi.grn_id else ''}}
    v = _build_voucher(tenant, user, VoucherType.PURCHASE, vi.invoice_date, lines,
                       reference=vi.invoice_number, reference_date=vi.invoice_date,
                       narration=f'Bill {vi.invoice_number} from {vi.vendor.name}'
                                 + (f' — PO {vi.po.po_number}' if vi.po_id else '') + (f', GRN {vi.grn.grn_number}' if vi.grn_id else ''),
                       meta=meta)
    if vi.attachment:
        try:
            vi.attachment.open('rb')
            v.attachment.save(vi.attachment.name.rsplit('/', 1)[-1], ContentFile(vi.attachment.read()), save=True)
            vi.attachment.close()
        except Exception as exc:                       # a missing file must not stop the posting
            log.warning('ERP link: could not copy bill file for %s: %s', vi.invoice_number, exc)
    return v


@india_time
def on_vendor_bill_approved(vendor_invoice, user=None):
    """Purchase → Vendor invoice → Approve."""
    tenant = vendor_invoice.tenant
    if not link_settings(tenant).enabled:
        return None
    with transaction.atomic():
        doc = _document(tenant, ErpDocType.VENDOR_BILL, vendor_invoice.pk, erp_number=vendor_invoice.invoice_number,
                        doc_date=vendor_invoice.invoice_date, party_name=vendor_invoice.vendor.name,
                        amount=money(vendor_invoice.total_amount), created_by=user)
        if doc.voucher_id and doc.status in (ErpDocStatus.SUBMITTED, ErpDocStatus.DRAFT):
            return doc
        return _run(doc, _build_purchase, user)


# ── PO advance (paid from the ERP screen) ───────────────────────────────────

def _bank(tenant, ledger_id):
    bank = Ledger.objects.filter(tenant=tenant, pk=ledger_id or None, kind__in=[LedgerKind.BANK, LedgerKind.CASH], is_active=True).first()
    if not bank:
        services.fail('Choose the bank or cash account the money is paid from.')
    return bank


def _mode(text):
    t = (text or '').upper().strip()
    return t if t in PaymentMode.values else (PaymentMode.CASH if t.startswith('CASH') else PaymentMode.OTHER if t else '')


def _build_po_advance(doc, user):
    from apps.purchase.models import PurchaseOrder
    po = PurchaseOrder.objects.select_related('vendor').get(pk=doc.payload['po'], tenant=doc.tenant)
    party = vendor_ledger(po.vendor, user)
    if not party:
        services.fail(f'Could not make a ledger for vendor {po.vendor.name}.')
    bank = _bank(doc.tenant, doc.payload.get('bank_ledger'))
    amount = money(doc.payload.get('amount'))
    if amount <= 0:
        services.fail('Advance amount must be greater than zero.')
    ref = f'ADV/{po.po_number}'
    lines = [(party, Side.DR, amount, {'bill_type': BillType.ADVANCE, 'bill_reference': ref}),
             (bank, Side.CR, amount, {})]
    meta = {'erp': {'type': doc.doc_type, 'id': doc.erp_id, 'number': po.po_number}}
    return _build_voucher(doc.tenant, user, VoucherType.PAYMENT, timezone.localdate(), lines,
                          reference=doc.payload.get('reference') or po.po_number, reference_date=timezone.localdate(),
                          narration=f'Advance against PO {po.po_number} to {po.vendor.name} (PO value {services.inr(po.total_value)})',
                          entry_mode='account', meta=meta, payment_mode=_mode(doc.payload.get('mode')),
                          instrument=doc.payload.get('reference') or '')


@india_time
def pay_po_advance(po, bank_ledger_id, amount, payment_mode='NEFT', reference='', user=None):
    """Purchase → PO → Pay advance. Raises with the reason if it cannot be booked (nothing is saved then)."""
    with transaction.atomic():
        n = ErpDocument.objects.filter(tenant=po.tenant, doc_type=ErpDocType.PO_ADVANCE, payload__po=str(po.pk)).count() + 1
        doc = _document(po.tenant, ErpDocType.PO_ADVANCE, f'{po.pk}:{n}', erp_number=f'{po.po_number} advance {n}',
                        doc_date=timezone.localdate(), party_name=po.vendor.name, amount=money(amount), created_by=user,
                        payload={'po': str(po.pk), 'bank_ledger': str(bank_ledger_id or ''), 'amount': str(amount),
                                 'mode': payment_mode or '', 'reference': reference or ''})
        _run(doc, _build_po_advance, user, strict=True)
        return doc


# ── Customer payment against a proforma ─────────────────────────────────────

def _build_receipt(doc, user):
    from apps.proforma.models import ProformaPayment
    pay = ProformaPayment.objects.select_related('proforma__order__oa__quotation__enquiry__customer').get(pk=doc.erp_id)
    proforma = pay.proforma
    if proforma.tenant_id != doc.tenant_id:
        services.fail('This payment belongs to another company.')
    customer = proforma.order.oa.quotation.enquiry.customer
    party = customer_ledger(customer, user)
    if not party:
        services.fail(f'Could not make a ledger for customer {customer.company_name}.')
    settings = link_settings(doc.tenant)
    if _mode(pay.mode) == PaymentMode.CASH:
        bank = Ledger.objects.filter(tenant=doc.tenant, kind=LedgerKind.CASH, is_active=True).order_by('created_at').first()
    else:
        bank = settings.receipt_bank_ledger if settings.receipt_bank_ledger_id else None
    if not bank:
        services.fail('Choose the bank account customer payments go into (Finance → ERP link → Receipts bank).')
    rate = Decimal(str(proforma.exchange_rate or 1)) if (proforma.currency or 'INR').upper() != 'INR' else Decimal('1')
    amount = money(Decimal(str(pay.amount)) * rate)
    ref = f'ADV/{proforma.proforma_number}'[:100]
    lines = [(bank, Side.DR, amount, {}),
             (party, Side.CR, amount, {'bill_type': BillType.ADVANCE, 'bill_reference': ref})]
    fx = f' ({proforma.currency} {pay.amount} @ {rate})' if rate != 1 else ''
    meta = {'erp': {'type': doc.doc_type, 'id': doc.erp_id, 'number': proforma.proforma_number,
                    'order': proforma.order.order_number}}
    return _build_voucher(doc.tenant, user, VoucherType.RECEIPT, pay.payment_date, lines,
                          reference=pay.reference_number or proforma.proforma_number, reference_date=pay.payment_date,
                          narration=f'Payment from {customer.company_name} against proforma {proforma.proforma_number}{fx}',
                          entry_mode='account', meta=meta, payment_mode=_mode(pay.mode), instrument=pay.reference_number)


@india_time
def on_customer_payment(payment, user=None):
    """Proforma → Add payment."""
    proforma = payment.proforma
    tenant = proforma.tenant
    if not link_settings(tenant).enabled:
        return None
    with transaction.atomic():
        doc = _document(tenant, ErpDocType.CUSTOMER_RECEIPT, payment.pk, erp_number=f'{proforma.proforma_number} payment',
                        doc_date=payment.payment_date, party_name=proforma.order.oa.quotation.enquiry.customer.company_name,
                        amount=money(payment.amount), created_by=user)
        if doc.voucher_id and doc.status in (ErpDocStatus.SUBMITTED, ErpDocStatus.DRAFT):
            return doc
        return _run(doc, _build_receipt, user)


# ─────────────────────────────────────────────────────────────────────────────
# Retry, back-fill and status
# ─────────────────────────────────────────────────────────────────────────────

BUILDERS = {
    ErpDocType.SALES_INVOICE: _build_sales,
    ErpDocType.VENDOR_BILL: _build_purchase,
    ErpDocType.PO_ADVANCE: _build_po_advance,
    ErpDocType.CUSTOMER_RECEIPT: _build_receipt,
}


@india_time
def retry(doc, user=None):
    """Tries an ErpDocument again (after fixing the reason). Drafts left from an earlier try are posted, not rebuilt."""
    with transaction.atomic():
        doc = ErpDocument.objects.select_for_update().get(pk=doc.pk)
        if doc.status == ErpDocStatus.CANCELLED:
            services.fail('This document was cancelled in the ERP.')
        v = doc.voucher
        if v and v.status in (VoucherStatus.POSTED, VoucherStatus.PENDING_APPROVAL):
            doc.status, doc.error = ErpDocStatus.SUBMITTED, ''
            doc.save()
            return doc
        if v and v.is_editable:
            doc.attempts += 1
            try:
                with transaction.atomic():
                    doc.voucher = services.submit_voucher(v, user, check_limits=False)
                doc.status, doc.error = ErpDocStatus.SUBMITTED, ''
            except ValidationError as exc:
                doc.voucher = Voucher.objects.get(pk=v.pk)
                doc.status, doc.error = ErpDocStatus.DRAFT, f'Saved as a draft — {_err(exc)}'
            doc.save()
            return doc
        doc.voucher = None
        return _run(doc, BUILDERS[doc.doc_type], user)


@india_time
def process_pending(tenant, user=None):
    """Posts everything that was waiting for Finance setup or failed before. Returns how many are now in the books."""
    done = 0
    for doc in ErpDocument.objects.filter(tenant=tenant, status__in=[ErpDocStatus.WAITING, ErpDocStatus.FAILED])\
            .exclude(doc_type=ErpDocType.PO_ADVANCE).order_by('doc_date', 'created_at'):
        if retry(doc, user).status == ErpDocStatus.SUBMITTED:
            done += 1
    return done


@india_time
def backfill(tenant, user=None):
    """Queues ERP documents made before the link existed: confirmed invoices, approved bills, proforma payments."""
    from apps.logistics.models import SalesInvoice
    from apps.proforma.models import ProformaPayment
    from apps.purchase.models import VendorInvoice
    known = {(d, e) for d, e in ErpDocument.objects.filter(tenant=tenant).values_list('doc_type', 'erp_id')}
    added = 0
    for inv in SalesInvoice.objects.filter(tenant=tenant, status='CONFIRMED').order_by('invoice_date', 'created_at'):
        if (ErpDocType.SALES_INVOICE, str(inv.pk)) not in known:
            on_sales_invoice_confirmed(inv, user)
            added += 1
    for vi in VendorInvoice.objects.filter(tenant=tenant, match_status='APPROVED').order_by('invoice_date', 'created_at'):
        if (ErpDocType.VENDOR_BILL, str(vi.pk)) not in known:
            on_vendor_bill_approved(vi, user)
            added += 1
    for pay in ProformaPayment.objects.filter(proforma__tenant=tenant).order_by('payment_date', 'created_at'):
        if (ErpDocType.CUSTOMER_RECEIPT, str(pay.pk)) not in known:
            on_customer_payment(pay, user)
            added += 1
    return added


@india_time
def after_setup(tenant, user=None):
    """Called when Finance setup finishes: ledgers for every customer / vendor, then anything that was waiting."""
    link_settings(tenant)
    c, v, problems = sync_all_parties(tenant, user)
    posted = process_pending(tenant, user)
    return {'customers': c, 'vendors': v, 'posted': posted, 'problems': problems}


def effective_status(doc):
    """The status to show: follows the voucher (an accountant may have posted, rejected or deleted it since)."""
    v = doc.voucher
    if doc.status == ErpDocStatus.CANCELLED:
        return ErpDocStatus.CANCELLED, ''
    if doc.status in (ErpDocStatus.DRAFT, ErpDocStatus.SUBMITTED) and not v:
        return ErpDocStatus.FAILED, 'The voucher made from this document was deleted. Retry to make it again.'
    if v and v.status in (VoucherStatus.POSTED, VoucherStatus.PENDING_APPROVAL):
        return ErpDocStatus.SUBMITTED, ''
    if v and v.status == VoucherStatus.REJECTED:
        return ErpDocStatus.DRAFT, f'Rejected: {v.reject_reason}'
    if v and v.status == VoucherStatus.CANCELLED:
        return ErpDocStatus.CANCELLED, f'Voucher cancelled: {v.cancel_reason}'
    return doc.status, doc.error


def bill_position(doc):
    """{'pending', 'original'} of the invoice / bill this document made (None if not posted)."""
    v = doc.voucher
    if not v or v.status != VoucherStatus.POSTED or doc.doc_type not in (ErpDocType.SALES_INVOICE, ErpDocType.VENDOR_BILL):
        return None
    party_line = v.lines.filter(bill_type=BillType.NEW_REF).select_related('ledger').first()
    if not party_line:
        return None
    pos = services.bill_outstanding(doc.tenant, party_line.ledger).get(party_line.bill_reference)
    original = money(party_line.amount)
    pending = abs(pos['pending']) if pos else ZERO
    return {'original': original, 'pending': pending, 'paid': original - pending}


# ─────────────────────────────────────────────────────────────────────────────
# Back to the ERP: vendor bill payment status
# ─────────────────────────────────────────────────────────────────────────────

def after_post(voucher):
    """Called by services._post(): a payment, debit note or reversal may have changed what is still owed on a vendor bill."""
    refs = {(l.ledger_id, l.bill_reference) for l in voucher.lines.select_related('ledger')
            if l.bill_reference and l.ledger.kind == LedgerKind.VENDOR}
    if not refs:
        return
    try:
        with transaction.atomic():
            for doc in ErpDocument.objects.filter(tenant=voucher.tenant, doc_type=ErpDocType.VENDOR_BILL,
                                                  erp_number__in=[r for _, r in refs], voucher__isnull=False):
                if (doc.voucher.party_ledger_id, doc.erp_number[:100]) in refs or doc.voucher_id == voucher.id:
                    _refresh_vendor_bill(doc)
    except Exception as exc:                            # never let the ERP side stop a posting
        log.warning('ERP link: could not update vendor bill status after %s: %s', voucher.voucher_number, exc)


def _refresh_vendor_bill(doc):
    from apps.purchase.models import VendorInvoice
    pos = bill_position(doc)
    if pos is None:
        status = 'UNPAID'
    elif pos['pending'] <= 0:
        status = 'PAID'
    elif pos['paid'] > 0:
        status = 'PARTIAL'
    else:
        status = 'UNPAID'
    VendorInvoice.objects.filter(pk=doc.erp_id, tenant=doc.tenant).exclude(payment_status=status).update(payment_status=status)


# ─────────────────────────────────────────────────────────────────────────────
# Stock value from the ERP Inventory module
# ─────────────────────────────────────────────────────────────────────────────

@memo
def uses_erp_stock(tenant):
    s = ErpLinkSettings.objects.filter(tenant=tenant).first()
    source = s.stock_source if s else 'AUTO'
    if source == 'AUTO':
        return not FinanceSettings.objects.filter(tenant=tenant, inventory_enabled=True).exists()
    return source == 'ERP'


def erp_stock_value(tenant):
    """Stock on hand today × batch cost in the ERP Inventory module (QC-rejected stock left out)."""
    from django.db.models import DecimalField, ExpressionWrapper, F, Sum
    from apps.inventory.models import StockBatch
    value = (StockBatch.objects.filter(tenant=tenant, quantity_on_hand__gt=0).exclude(qc_status__in=['REJECTED', 'FAILED'])
             .aggregate(v=Sum(ExpressionWrapper(F('quantity_on_hand') * F('unit_cost'),
                                                output_field=DecimalField(max_digits=24, decimal_places=5))))['v'])
    return money(value or 0)


def erp_has_stock(tenant):
    from apps.inventory.models import StockBatch
    return StockBatch.objects.filter(tenant=tenant).exists()
