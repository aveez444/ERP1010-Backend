# apps/finance/capture.py
"""
AI bill capture: a supplier bill (PDF or photo) → a checked draft Purchase / Expense voucher.

  1. read      Claude reads the bill when AI is on; otherwise the text inside a PDF is parsed.
               A photo with AI off is shown next to an empty form for typing.
  2. check     supplier matched by GSTIN (or name), GSTIN check digit, CGST+SGST vs IGST against the
               supplier's state, taxable + tax = total, already booked?, period open?, TDS section
  3. suggest   the ledger this supplier's bills usually go to, due date from credit days, TDS
  4. draft     a voucher in the normal invoice screen, with the bill attached, for a person to post

Nothing is posted automatically — a person always checks and submits the draft.
"""

import base64
import difflib
import hashlib
import io
import re
from collections import Counter
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from .models import Ledger, LedgerKind, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_p2 import BillCapture

ZERO = Decimal('0')
STANDARD_RATES = [0, 0.25, 3, 5, 12, 18, 28, 40]
MAX_BYTES = 12 * 1024 * 1024
IMAGE_TYPES = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp', '.gif': 'image/gif'}
GSTIN_FIND = re.compile(r'\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b')
MONTHS = {m: i for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], start=1)}

EXTRACT_SCHEMA = {
    'type': 'object',
    'properties': {
        'supplier_name': {'type': 'string'}, 'supplier_gstin': {'type': 'string'}, 'supplier_address': {'type': 'string'},
        'buyer_gstin': {'type': 'string'}, 'invoice_number': {'type': 'string'},
        'invoice_date': {'type': 'string', 'description': 'YYYY-MM-DD, or empty'},
        'due_date': {'type': 'string', 'description': 'YYYY-MM-DD, or empty'},
        'place_of_supply': {'type': 'string'}, 'currency': {'type': 'string'},
        'items': {'type': 'array', 'items': {
            'type': 'object',
            'properties': {'description': {'type': 'string'}, 'hsn': {'type': 'string'}, 'quantity': {'type': 'number'},
                           'rate': {'type': 'number'}, 'taxable_value': {'type': 'number'}, 'gst_rate': {'type': 'number'}},
            'required': ['description', 'hsn', 'quantity', 'rate', 'taxable_value', 'gst_rate'], 'additionalProperties': False}},
        'taxable_total': {'type': 'number'}, 'cgst': {'type': 'number'}, 'sgst': {'type': 'number'}, 'igst': {'type': 'number'},
        'cess': {'type': 'number'}, 'round_off': {'type': 'number'}, 'total': {'type': 'number'},
        'is_tax_invoice': {'type': 'boolean'}, 'reading_notes': {'type': 'string'},
    },
    'required': ['supplier_name', 'supplier_gstin', 'supplier_address', 'buyer_gstin', 'invoice_number', 'invoice_date',
                 'due_date', 'place_of_supply', 'currency', 'items', 'taxable_total', 'cgst', 'sgst', 'igst', 'cess',
                 'round_off', 'total', 'is_tax_invoice', 'reading_notes'],
    'additionalProperties': False,
}


def _d(v):
    try:
        return Decimal(str(v if v not in (None, '') else 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except ArithmeticError:
        return Decimal('0.00')


def _nearest_rate(pct):
    return min(STANDARD_RATES, key=lambda r: abs(r - pct))


# ─────────────────────────────────────────────────────────────────────────────
# Reading
# ─────────────────────────────────────────────────────────────────────────────

def _kind(name):
    ext = ('.' + name.rsplit('.', 1)[-1].lower()) if '.' in name else ''
    if ext == '.pdf':
        return 'pdf', 'application/pdf'
    if ext in IMAGE_TYPES:
        return 'image', IMAGE_TYPES[ext]
    return None, ''


def read_with_claude(tenant, data, kind, media_type):
    from .ai import create
    from .services import get_settings
    import json
    s = get_settings(tenant)
    block = ({'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf',
                                             'data': base64.standard_b64encode(data).decode()}}
             if kind == 'pdf' else
             {'type': 'image', 'source': {'type': 'base64', 'media_type': media_type, 'data': base64.standard_b64encode(data).decode()}})
    prompt = (
        'This is a bill we received from a supplier in India. Read it and fill every field.\n'
        f'We are the buyer: {s.legal_name or tenant.company_name}, GSTIN {s.company_gstin or "not given"}. '
        'The supplier is the other business on the bill.\n'
        'Rules: dates as YYYY-MM-DD; amounts in rupees as plain numbers (no commas); taxable_value is the line value '
        'before GST; gst_rate is the total GST % for the line (e.g. 18, not 9+9). Use an empty string or 0 for anything '
        'not printed on the bill — never guess a GSTIN or invoice number. Mention anything unclear (handwriting, a cut-off '
        'page, totals that do not add up) in reading_notes.'
    )
    response = create(tenant, messages=[{'role': 'user', 'content': [block, {'type': 'text', 'text': prompt}]}],
                      output_config={'format': {'type': 'json_schema', 'schema': EXTRACT_SCHEMA}, 'effort': 'medium'})
    text = next((b.text for b in response.content if b.type == 'text'), '{}')
    raw = json.loads(text)
    return {
        'supplier_name': raw.get('supplier_name', '').strip(), 'supplier_gstin': raw.get('supplier_gstin', '').strip().upper(),
        'supplier_address': raw.get('supplier_address', ''), 'buyer_gstin': raw.get('buyer_gstin', '').strip().upper(),
        'invoice_number': raw.get('invoice_number', '').strip(), 'invoice_date': _iso(raw.get('invoice_date')),
        'due_date': _iso(raw.get('due_date')), 'place_of_supply': raw.get('place_of_supply', ''),
        'items': [{'description': i.get('description', '')[:200], 'hsn': str(i.get('hsn', ''))[:10], 'qty': i.get('quantity') or '',
                   'rate': i.get('rate') or '', 'amount': str(_d(i.get('taxable_value'))),
                   'gst_rate': str(_nearest_rate(float(i.get('gst_rate') or 0)))} for i in raw.get('items', []) if i.get('taxable_value')],
        'taxable': str(_d(raw.get('taxable_total'))), 'cgst': str(_d(raw.get('cgst'))), 'sgst': str(_d(raw.get('sgst'))),
        'igst': str(_d(raw.get('igst'))), 'cess': str(_d(raw.get('cess'))), 'round_off': str(_d(raw.get('round_off'))),
        'total': str(_d(raw.get('total'))), 'notes': raw.get('reading_notes', ''), 'is_tax_invoice': raw.get('is_tax_invoice', True),
    }


def _iso(value):
    if not value:
        return ''
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return _parse_date(str(value)) or ''


def _parse_date(text):
    t = text.strip().replace(',', ' ')
    m = re.match(r'(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})', t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    m = re.match(r'(\d{1,2})[\s\-]+([A-Za-z]{3,9})[\s\-]+(\d{2,4})', t)
    if m and m.group(2)[:3].lower() in MONTHS:
        y = int(m.group(3))
        y = y + 2000 if y < 100 else y
        try:
            return date(y, MONTHS[m.group(2)[:3].lower()], int(m.group(1))).isoformat()
        except ValueError:
            return None
    return None


def _amount(s):
    try:
        return Decimal(s.replace(',', ''))
    except (ArithmeticError, ValueError):
        return None


def read_pdf_text(tenant, data):
    """Offline reader: works on computer-made PDFs (e-invoices, Tally/Busy/Zoho prints). Scans need AI."""
    from pypdf import PdfReader
    from .services import get_settings
    try:
        reader = PdfReader(io.BytesIO(data))
        text = '\n'.join((p.extract_text() or '') for p in reader.pages[:6])
    except Exception:                                        # damaged or encrypted PDF
        return None
    if len(text.strip()) < 40:
        return None
    ours = (get_settings(tenant).company_gstin or '').upper()
    upper = text.upper()
    gstins = [g for g in dict.fromkeys(GSTIN_FIND.findall(upper)) if g != ours]
    out = {'supplier_gstin': gstins[0] if gstins else '', 'buyer_gstin': ours if ours in upper else '', 'notes': ''}

    lines = [l.strip() for l in text.splitlines() if l.strip()]
    skip = re.compile(r'tax\s*invoice|invoice|original|duplicate|bill of supply|page', re.I)
    out['supplier_name'] = next((l for l in lines[:8] if not skip.search(l) and not GSTIN_FIND.search(l.upper()) and len(l) > 3), '')[:150]

    m = re.search(r'(?:invoice|inv|bill)\s*(?:no\.?|number|#)\s*[:\-.]?\s*([A-Za-z0-9][A-Za-z0-9/\-]{1,30})', text, re.I)
    out['invoice_number'] = m.group(1).strip() if m else ''
    m = re.search(r'(?:invoice\s*date|inv\.?\s*date|bill\s*date|dated|date)\s*[:\-.]?\s*'
                  r'(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{1,2}[\s\-]+[A-Za-z]{3,9}[\s\-,]+\d{2,4})', text, re.I)
    out['invoice_date'] = (_parse_date(m.group(1)) if m else None) or ''
    m = re.search(r'due\s*(?:date|on)\s*[:\-.]?\s*(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{1,2}[\s\-]+[A-Za-z]{3,9}[\s\-,]+\d{2,4})', text, re.I)
    out['due_date'] = (_parse_date(m.group(1)) if m else None) or ''

    num = r'(?:rs\.?|inr|₹)?\s*([\d,]+\.\d{2}|[\d,]{3,})'

    def last_amount(label):
        vals = []
        for line in lines:
            if re.search(label, line, re.I):
                found = [_amount(x) for x in re.findall(r'[\d,]+\.\d{2}', line)]
                found = [x for x in found if x is not None]
                if found:
                    vals.append(found[-1])
        return vals

    taxes = {}
    for k in ('cgst', 'sgst', 'igst', 'cess'):
        vals = last_amount(rf'\b{k}\b' if k != 'sgst' else r'\b(?:sgst|utgst)\b')
        taxes[k] = max(vals) if vals else ZERO
    totals = last_amount(r'grand\s*total|total\s*amount|invoice\s*(?:total|value)|amount\s*payable|net\s*payable|^total')
    total = max(totals) if totals else ZERO
    m = re.search(r'(?:taxable\s*(?:value|amount)|sub\s*-?\s*total|assessable\s*value)\s*[:\-.]?\s*' + num, text, re.I)
    taxable = _amount(m.group(1)) if m else None
    tax_sum = sum(taxes.values(), ZERO)
    if not taxable and total:
        taxable = total - tax_sum
    taxable = taxable or ZERO
    rate = _nearest_rate(float((taxes['cgst'] + taxes['sgst'] + taxes['igst']) / taxable * 100)) if taxable else 18
    round_off = total - taxable - tax_sum if total and abs(total - taxable - tax_sum) < 1 else ZERO
    hsn = re.search(r'\b(?:hsn|sac)\b[^\d]{0,20}(\d{4,8})', text, re.I)
    out.update({
        'items': [{'description': 'As per bill', 'hsn': hsn.group(1) if hsn else '', 'qty': '', 'rate': '',
                   'amount': str(_d(taxable)), 'gst_rate': str(rate)}] if taxable else [],
        'taxable': str(_d(taxable)), 'cgst': str(_d(taxes['cgst'])), 'sgst': str(_d(taxes['sgst'])),
        'igst': str(_d(taxes['igst'])), 'cess': str(_d(taxes['cess'])), 'round_off': str(_d(round_off)),
        'total': str(_d(total)), 'place_of_supply': '', 'supplier_address': '', 'is_tax_invoice': True,
    })
    return out


EMPTY = {'supplier_name': '', 'supplier_gstin': '', 'supplier_address': '', 'buyer_gstin': '', 'invoice_number': '',
         'invoice_date': '', 'due_date': '', 'place_of_supply': '', 'items': [], 'taxable': '0.00', 'cgst': '0.00',
         'sgst': '0.00', 'igst': '0.00', 'cess': '0.00', 'round_off': '0.00', 'total': '0.00', 'notes': '', 'is_tax_invoice': True}


# ─────────────────────────────────────────────────────────────────────────────
# Checking and suggesting
# ─────────────────────────────────────────────────────────────────────────────

def match_supplier(tenant, gstin, name):
    vendors = Ledger.objects.filter(tenant=tenant, kind=LedgerKind.VENDOR, is_active=True)
    if gstin:
        hit = vendors.filter(gstin__iexact=gstin).first()
        if hit:
            return hit, 'GSTIN'
    if name:
        clean = lambda s: re.sub(r'\b(pvt|private|ltd|limited|llp|co|company|the|m/s|and|&)\b|[^a-z0-9 ]', '', s.lower()).strip()
        target = clean(name)
        best, score = None, 0
        for v in vendors:
            r = difflib.SequenceMatcher(None, target, clean(v.name)).ratio()
            if r > score:
                best, score = v, r
        if best and score >= 0.82:
            return best, f'name ({round(score * 100)}% alike)'
    return None, None


def usual_ledgers(tenant, supplier):
    """The purchase / expense ledgers this supplier's bills were booked to, most used first."""
    if not supplier:
        return []
    lines = (VoucherLine.objects.filter(voucher__tenant=tenant, voucher__party_ledger=supplier, voucher__status=VoucherStatus.POSTED,
                                        voucher__voucher_type__in=[VoucherType.PURCHASE, VoucherType.EXPENSE], side=Side.DR,
                                        voucher__reversal_of__isnull=True)
             .exclude(ledger__kind=LedgerKind.TAX).exclude(ledger__name__iexact='Round Off')
             .values_list('ledger_id', 'voucher__voucher_type')[:200])
    counts = Counter(lines)
    return [{'ledger': str(lid), 'voucher_type': vt, 'times': n} for (lid, vt), n in counts.most_common(3)]


def check(tenant, data, supplier=None, exclude_voucher=None):
    """(warnings, suggestions) for the fields read from a bill."""
    from .gst import norm_doc, state_code
    from .guardian import gstin_valid
    from .services import get_financial_year, get_settings
    s = get_settings(tenant)
    warnings = []
    gstin = (data.get('supplier_gstin') or '').upper()
    if supplier is None:
        supplier, how = match_supplier(tenant, gstin, data.get('supplier_name'))
    else:
        how = 'chosen'
    if gstin and not gstin_valid(gstin):
        warnings.append({'level': 'bad', 'text': f'GSTIN {gstin} fails its check digit — probably misread or wrong on the bill. '
                         'Input credit on a wrong GSTIN is lost.'})
    if not gstin and _d(data.get('cgst')) + _d(data.get('sgst')) + _d(data.get('igst')) > 0:
        warnings.append({'level': 'bad', 'text': 'The bill charges GST but shows no supplier GSTIN — you cannot claim this credit.'})
    if data.get('buyer_gstin') and s.company_gstin and data['buyer_gstin'].upper() != s.company_gstin.upper():
        warnings.append({'level': 'bad', 'text': f'The bill is addressed to GSTIN {data["buyer_gstin"]}, not ours ({s.company_gstin}). '
                         'Ask the supplier for a corrected bill before claiming credit.'})
    if supplier and gstin and supplier.gstin and supplier.gstin.upper() != gstin:
        warnings.append({'level': 'warn', 'text': f'{supplier.name} has GSTIN {supplier.gstin} in our books but {gstin} on this bill.'})

    ours = state_code(s.company_gstin or s.company_state)
    theirs = state_code(gstin or (supplier.gstin if supplier else '') or (supplier.state if supplier else ''))
    inter = bool(ours and theirs and ours != theirs)
    cg, sg, ig = _d(data.get('cgst')), _d(data.get('sgst')), _d(data.get('igst'))
    if ours and theirs:
        if inter and (cg or sg):
            warnings.append({'level': 'bad', 'text': 'Supplier is in another state, so the bill should charge IGST — it charges CGST + SGST.'})
        if not inter and ig:
            warnings.append({'level': 'bad', 'text': 'Supplier is in our state, so the bill should charge CGST + SGST — it charges IGST.'})
    taxable = sum((_d(i.get('amount')) for i in data.get('items') or []), ZERO) or _d(data.get('taxable'))
    total = _d(data.get('total'))
    diff = taxable + cg + sg + ig + _d(data.get('cess')) + _d(data.get('round_off')) - total
    if total and abs(diff) > 1:
        warnings.append({'level': 'warn', 'text': f'Line values + tax come to ₹{total + diff:,.2f} but the bill total is ₹{total:,.2f} '
                         f'(difference ₹{abs(diff):,.2f}). Check the amounts.'})
    if abs(cg - sg) > 1:
        warnings.append({'level': 'warn', 'text': 'CGST and SGST should be equal.'})

    booked = None
    if supplier and data.get('invoice_number'):
        key = norm_doc(data['invoice_number'])
        for v in (Voucher.objects.filter(tenant=tenant, party_ledger=supplier, voucher_type__in=[VoucherType.PURCHASE, VoucherType.EXPENSE])
                  .exclude(status=VoucherStatus.CANCELLED).exclude(reference_number='')):
            if v.id != exclude_voucher and norm_doc(v.reference_number) == key:
                booked = v
                break
    if booked:
        warnings.append({'level': 'bad', 'text': f'Bill {data["invoice_number"]} from {supplier.name} is already entered '
                         f'({booked.voucher_number or "a draft"}, {booked.get_status_display().lower()}).',
                         'voucher_id': str(booked.id)})

    inv_date = data.get('invoice_date')
    if inv_date:
        d = date.fromisoformat(inv_date)
        today = timezone.localdate()
        if d > today:
            warnings.append({'level': 'warn', 'text': 'The bill date is in the future.'})
        fy = get_financial_year(tenant, d, required=False)
        closed = (not fy) or fy.is_closed or fy.periods.filter(start_date__lte=d, end_date__gte=d, status='CLOSED').exists()
        if closed:
            warnings.append({'level': 'warn', 'text': f'{d:%d %b %Y} is in a closed month — the draft will be dated today instead.'})
        if (today - d).days > 365:
            warnings.append({'level': 'warn', 'text': 'The bill is more than a year old — GST credit may be time-barred (30 Nov after the year end).'})

    usual = usual_ledgers(tenant, supplier)
    default_ledger = usual[0]['ledger'] if usual else str(Ledger.objects.filter(tenant=tenant, name='Purchase Account').values_list('id', flat=True).first() or '')
    due = data.get('due_date') or ''
    if not due and inv_date and supplier and supplier.credit_days:
        due = (date.fromisoformat(inv_date) + timedelta(days=supplier.credit_days)).isoformat()
    tds_info = None
    if supplier and supplier.tds_section_id and taxable and inv_date:
        from .tds import compute
        try:
            tds_info = compute(tenant, supplier, supplier.tds_section, taxable, date.fromisoformat(inv_date))
            tds_info['section'] = str(supplier.tds_section_id)
            tds_info['payable_ledger'] = tds_info['payable_ledger'] or (str(s.tds_payable_ledger_id) if s.tds_payable_ledger_id else '')
            tds_info['section_code'] = supplier.tds_section.code
        except Exception:                                    # TDS suggestion is a convenience only
            tds_info = None
    if supplier and supplier.is_msme:
        warnings.append({'level': 'info', 'text': f'{supplier.name} is an MSME — pay within 45 days of the bill date '
                         '(section 43B(h)).'})
    suggest = {
        'supplier': str(supplier.id) if supplier else None, 'supplier_name': supplier.name if supplier else '',
        'matched_by': how, 'inter_state': inter, 'ledger': default_ledger, 'usual': usual,
        'voucher_type': usual[0]['voucher_type'] if usual else VoucherType.PURCHASE, 'due_date': due, 'tds': tds_info,
        'duplicate_of': str(booked.id) if booked else None,
    }
    return warnings, suggest


def _confidence(engine, data, warnings):
    fields = ['supplier_gstin', 'invoice_number', 'invoice_date', 'total']
    found = sum(1 for f in fields if data.get(f) and data.get(f) != '0.00')
    base = {'claude': 60, 'text': 40, 'manual': 0}[engine] + found * 10
    base -= 15 * sum(1 for w in warnings if w['level'] == 'bad')
    return max(0, min(100, base))


# ─────────────────────────────────────────────────────────────────────────────
# Upload, re-check, create the draft
# ─────────────────────────────────────────────────────────────────────────────

def upload(tenant, user, uploaded):
    from .ai import AIUnavailable, status
    from .services import fail
    name = getattr(uploaded, 'name', 'bill')[:200]
    kind, media_type = _kind(name)
    if not kind:
        fail('Upload a PDF or a photo (JPG, PNG, WEBP) of the bill.')
    data = uploaded.read()
    if len(data) > MAX_BYTES:
        fail('The file is larger than 12 MB. Scan at a lower resolution.')
    digest = hashlib.sha256(data).hexdigest()
    earlier = BillCapture.objects.filter(tenant=tenant, file_hash=digest).exclude(status='DISCARDED').first()

    engine, extracted, notes = 'manual', dict(EMPTY), []
    ai = status(tenant)
    if ai['ready']:
        try:
            extracted, engine = {**EMPTY, **read_with_claude(tenant, data, kind, media_type)}, 'claude'
        except AIUnavailable as exc:
            notes.append(f'AI could not read it ({exc}).')
        except (ValueError, KeyError, TypeError):
            notes.append('AI returned something unreadable.')
    if engine == 'manual' and kind == 'pdf':
        text = read_pdf_text(tenant, data)
        if text:
            extracted, engine = {**EMPTY, **text}, 'text'
        else:
            notes.append('This PDF is a scan (a picture), so there is no text to read.' + ('' if ai['ready'] else ' Turn on AI to read scans and photos.'))
    elif engine == 'manual' and kind == 'image' and not ai['ready']:
        notes.append('Photos can only be read with AI switched on. Type the details from the picture.')

    warnings, suggest = check(tenant, extracted)
    if earlier:
        warnings.insert(0, {'level': 'bad', 'text': f'This exact file was uploaded before, on {timezone.localtime(earlier.created_at):%d %b %Y}.'
                            + (' A voucher was made from it.' if earlier.voucher_id else ''),
                            'voucher_id': str(earlier.voucher_id) if earlier.voucher_id else None})
    for n in notes:
        warnings.append({'level': 'info', 'text': n})
    if extracted.get('notes'):
        warnings.append({'level': 'info', 'text': f'Reader\'s note: {extracted["notes"]}'})
    extracted['suggest'] = suggest
    cap = BillCapture(tenant=tenant, file_name=name, content_type=media_type, file_hash=digest, engine=engine,
                      status='READ' if engine != 'manual' else 'MANUAL', extracted=extracted, warnings=warnings,
                      confidence=_confidence(engine, extracted, warnings), created_by=user,
                      supplier_id=suggest['supplier'])
    cap.file.save(name, ContentFile(data), save=False)
    cap.save()
    from .services import audit
    audit(tenant, user, 'CAPTURE', 'BillCapture', cap.id, name, engine=engine)
    return cap


def _paise(v):
    return int((_d(v) * 100).to_integral_value())


def _round(x):
    """Half-up like JavaScript's Math.round, so a draft matches what the entry screen computes."""
    return int(Decimal(str(x)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def build_lines(settings, voucher_type, supplier, items, inter_state, round_off=True, tds=None):
    """The same lines the invoice screen would make (VoucherEntry.computeInvoice), in paise."""
    taxable = cgst = sgst = igst = 0
    by_ledger = {}
    for it in items:
        amt = _paise(it['amount'])
        if not it.get('ledger') or amt <= 0:
            continue
        taxable += amt
        by_ledger[it['ledger']] = by_ledger.get(it['ledger'], 0) + amt
        tax = _round(Decimal(amt) * Decimal(str(it.get('gst_rate') or 0)) / 100)
        if inter_state:
            igst += tax
        else:
            half = _round(Decimal(tax) / 2)
            cgst, sgst = cgst + half, sgst + tax - half
    gross = taxable + cgst + sgst + igst
    total = _round(Decimal(gross) / 100) * 100 if round_off else gross
    ro = total - gross
    tds_amt = _round(Decimal(_paise(tds['base'])) * Decimal(str(tds['rate'])) / 10000) * 100 if tds and tds.get('enabled') and tds.get('ledger') else 0
    lines = [(lid, Side.DR, p, {}) for lid, p in by_ledger.items()]
    for ledger_id, amount in ((settings.input_cgst_ledger_id, cgst), (settings.input_sgst_ledger_id, sgst), (settings.input_igst_ledger_id, igst)):
        if amount:
            lines.append((str(ledger_id), Side.DR, amount, {}))
    if ro:
        lines.append((str(settings.round_off_ledger_id), Side.DR if ro > 0 else Side.CR, abs(ro), {}))
    if tds_amt:
        lines.append((tds['ledger'], Side.CR, tds_amt, {}))
    lines.append((str(supplier.id), Side.CR, total - tds_amt, {'party': True}))
    return lines, {'taxable': taxable, 'cgst': cgst, 'sgst': sgst, 'igst': igst, 'total': total, 'tds': tds_amt}


@transaction.atomic
def create_draft(tenant, user, cap, payload):
    from .services import assert_date_open, audit, fail, get_settings, refresh_totals
    from rest_framework.exceptions import ValidationError
    if cap.voucher_id and Voucher.objects.filter(pk=cap.voucher_id).exists():
        fail('A voucher was already made from this bill.')
    s = get_settings(tenant)
    vtype = payload.get('voucher_type') or VoucherType.PURCHASE
    if vtype not in (VoucherType.PURCHASE, VoucherType.EXPENSE):
        fail('Choose Purchase or Expense.')
    supplier = Ledger.objects.filter(tenant=tenant, pk=payload.get('supplier') or None).first()
    if not supplier and payload.get('new_supplier'):
        from .models import AccountGroup
        ns = payload['new_supplier']
        if not (ns.get('name') or '').strip():
            fail('Enter the new supplier\'s name.')
        if Ledger.objects.filter(tenant=tenant, name__iexact=ns['name'].strip()).exists():
            fail(f'A ledger called "{ns["name"].strip()}" already exists — pick it instead.')
        from .gst import STATE_CODES
        code = (ns.get('gstin') or '')[:2]
        state = next((k.title() for k, v in STATE_CODES.items() if v == code), '')
        supplier = Ledger.objects.create(tenant=tenant, name=ns['name'].strip()[:150], gstin=(ns.get('gstin') or '').upper()[:15],
                                         pan=(ns.get('gstin') or '')[2:12].upper() if ns.get('gstin') else '', state=state,
                                         group=AccountGroup.objects.get(tenant=tenant, system_code='SUNDRY_CREDITORS'),
                                         is_bill_wise=True, credit_days=int(ns.get('credit_days') or 0), created_by=user)
        audit(tenant, user, 'CREATE', 'Ledger', supplier.id, supplier.name, source='bill capture')
    if not supplier or supplier.kind not in (LedgerKind.VENDOR, LedgerKind.CASH, LedgerKind.BANK):
        fail('Choose the supplier (or the cash / bank account that paid, for an expense).')
    items = [i for i in (payload.get('items') or []) if i.get('ledger') and _d(i.get('amount')) > 0]
    if not items:
        fail('Add at least one line with a ledger and an amount.')
    ids = {i['ledger'] for i in items}
    if Ledger.objects.filter(tenant=tenant, id__in=ids).count() != len(ids):
        fail('One of the ledgers does not belong to this company.')
    number = (payload.get('invoice_number') or '').strip()
    if not number:
        fail('Enter the bill number.')
    inv_date = date.fromisoformat(payload.get('invoice_date') or timezone.localdate().isoformat())
    try:
        assert_date_open(tenant, inv_date)
        vdate = inv_date
    except ValidationError:
        vdate = timezone.localdate()
    inter = bool(payload.get('inter_state'))
    tds = payload.get('tds') if (payload.get('tds') or {}).get('enabled') else None
    lines, totals = build_lines(s, vtype, supplier, items, inter, payload.get('round_off', True), tds)
    due = payload.get('due_date') or ''
    v = Voucher.objects.create(
        tenant=tenant, voucher_type=vtype, voucher_date=vdate, reference_number=number[:100], reference_date=inv_date,
        narration=(payload.get('narration') or f'Bill {number} from {supplier.name}')[:500], created_by=user, entry_mode='invoice',
        entry_meta={
            'mode': 'invoice', 'party': str(supplier.id), 'interState': inter, 'interStateManual': True,
            'items': [{'ledger': i['ledger'], 'description': (i.get('description') or '')[:200], 'hsn': str(i.get('hsn') or '')[:10],
                       'qty': str(i.get('qty') or ''), 'unit': 'NOS', 'rate': str(i.get('rate') or ''), 'amount': str(_d(i['amount'])),
                       'gst_rate': str(i.get('gst_rate') or '0'), 'cost_centre': i.get('cost_centre') or ''} for i in items],
            'tds': {'enabled': bool(tds), 'ledger': (tds or {}).get('ledger', ''), 'rate': str((tds or {}).get('rate', '')),
                    'section': (tds or {}).get('section', ''), 'base': str((tds or {}).get('base', '')), 'reason': (tds or {}).get('reason', ''),
                    'auto': True},
            'roundOff': bool(payload.get('round_off', True)), 'dueDate': due, 'againstBill': '', 'currency': '', 'exchangeRate': '',
            'rows': [], 'journal': [], 'account': '', 'captured_from': str(cap.id),
        })
    for n, (lid, side, paise, extra) in enumerate(lines, start=1):
        bill = {}
        if extra.get('party') and supplier.is_bill_wise:
            bill = {'bill_type': 'NEW_REF', 'bill_reference': number[:100], 'bill_due_date': due or None}
        VoucherLine.objects.create(voucher=v, line_no=n, ledger_id=lid, side=side, amount=Decimal(paise) / 100, **bill)
    refresh_totals(v)
    cap.file.open('rb')
    v.attachment.save(cap.file_name or 'bill.pdf', ContentFile(cap.file.read()), save=True)
    cap.file.close()
    cap.status, cap.voucher, cap.supplier = 'DRAFTED', v, supplier
    cap.save(update_fields=['status', 'voucher', 'supplier'])
    audit(tenant, user, 'CREATE', 'Voucher', v.id, f'Draft from bill {number}', source='bill capture', capture=str(cap.id))
    return v, totals


def capture_row(cap):
    return {
        'id': str(cap.id), 'file_name': cap.file_name, 'content_type': cap.content_type, 'status': cap.status,
        'status_label': cap.get_status_display(), 'engine': cap.engine, 'engine_label': cap.get_engine_display(),
        'extracted': cap.extracted, 'warnings': cap.warnings, 'confidence': cap.confidence,
        'supplier': str(cap.supplier_id) if cap.supplier_id else None, 'supplier_name': cap.supplier.name if cap.supplier else '',
        'voucher_id': str(cap.voucher_id) if cap.voucher_id else None,
        'voucher_number': cap.voucher.voucher_number if cap.voucher else None,
        'voucher_status': cap.voucher.status if cap.voucher else None,
        'created_at': cap.created_at, 'created_by': (cap.created_by.get_full_name() or cap.created_by.username) if cap.created_by else '',
    }
