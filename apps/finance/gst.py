# apps/finance/gst.py
"""
GST returns and documents, built from posted vouchers.

  invoice_rows()   every sales / credit-note document of a month, split by GST rate
  gstr1()          B2B, B2CL, B2CS, CDNR, CDNUR, HSN summary, documents issued → portal JSON
  gstr3b()         3.1 outward supplies, 4 ITC, 5 exempt inward, 6.1 tax payable after set-off
  import_2b()      read GSTR-2B (portal JSON or Excel) and match every supplier invoice to our books
  einvoice_json()  NIC e-invoice schema 1.1 for one sales invoice / credit note (with the invoices it is against)
  ewaybill_json()  NIC e-way bill JSON for one invoice

The JSON follows the published schemas; always validate with the GST offline tool
before uploading, because the portal changes formats from time to time.
"""

import io
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q, Sum

from .models import BillType, LedgerEntry, LedgerKind, Side, TaxType, Voucher, VoucherStatus, VoucherType
from .models_ext import EInvoice, EwayBill, GstReturn, Gstr2bLine, Gstr2bUpload

ZERO = Decimal('0.00')
P = Decimal('0.01')
STANDARD_RATES = [0, 0.1, 0.25, 1, 1.5, 3, 5, 6, 7.5, 12, 18, 28, 40]
B2CL_LIMIT = Decimal('100000')   # inter-state B2C invoices above ₹1 lakh are reported invoice-wise

STATE_CODES = {
    'jammu and kashmir': '01', 'himachal pradesh': '02', 'punjab': '03', 'chandigarh': '04', 'uttarakhand': '05',
    'haryana': '06', 'delhi': '07', 'rajasthan': '08', 'uttar pradesh': '09', 'bihar': '10', 'sikkim': '11',
    'arunachal pradesh': '12', 'nagaland': '13', 'manipur': '14', 'mizoram': '15', 'tripura': '16', 'meghalaya': '17',
    'assam': '18', 'west bengal': '19', 'jharkhand': '20', 'odisha': '21', 'chhattisgarh': '22', 'madhya pradesh': '23',
    'gujarat': '24', 'daman and diu': '26', 'dadra and nagar haveli': '26', 'maharashtra': '27',
    'andhra pradesh': '37', 'andhra pradesh (new)': '37', 'karnataka': '29', 'goa': '30', 'lakshadweep': '31', 'kerala': '32',
    'tamil nadu': '33', 'puducherry': '34', 'andaman and nicobar': '35', 'telangana': '36', 'ladakh': '38',
    'other territory': '97', 'other country': '96',
}


def q(v):
    return Decimal(v).quantize(P, rounding=ROUND_HALF_UP)


def f(v):
    return float(q(v))


def state_code(state_or_gstin):
    s = (state_or_gstin or '').strip()
    if re.match(r'^\d{2}[A-Z]', s.upper()):
        return s[:2]
    return STATE_CODES.get(s.lower(), '')


def month_bounds(period):
    start = period.replace(day=1)
    return start, (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def norm_doc(no):
    """'INV/0042/25-26' and 'inv-42/2526' → same key: letters and digits only, no leading zeros in number groups."""
    parts = re.findall(r'[a-z]+|\d+', (no or '').lower())
    return ''.join(p.lstrip('0') or '0' if p.isdigit() else p for p in parts)


def _settings(tenant):
    from .services import get_settings
    return get_settings(tenant)


def gstin_scope(tenant, gstin=None):
    """
    Which vouchers belong to one GSTIN (multi-branch companies file one return per GSTIN).
    Returns (gstin, voucher_q, entry_q, state). The head-office GSTIN covers vouchers without a branch
    and branches that have no GSTIN of their own (or share the head-office one).
    """
    from .models_p3 import Branch
    settings = _settings(tenant)
    home = (settings.company_gstin or '').upper()
    gstin = (gstin or home).upper()
    branches = list(Branch.objects.filter(tenant=tenant))
    if not branches:
        return gstin, None, None, settings.company_state
    if gstin == home or not gstin:
        ids = [b.id for b in branches if not b.gstin or b.gstin == home]
        return home, Q(branch__isnull=True) | Q(branch_id__in=ids), Q(branch__isnull=True) | Q(branch_id__in=ids), settings.company_state
    ids = [b.id for b in branches if b.gstin == gstin]
    state = next((b.state for b in branches if b.gstin == gstin), '')
    return gstin, Q(branch_id__in=ids), Q(branch_id__in=ids), state


def gstins(tenant):
    """Every GSTIN this company files under: head office first, then branches with their own."""
    from .models_p3 import Branch
    settings = _settings(tenant)
    out = [{'gstin': settings.company_gstin or '', 'name': 'Head office', 'state': settings.company_state}]
    for b in Branch.objects.filter(tenant=tenant, is_active=True).exclude(gstin=''):
        if b.gstin != settings.company_gstin and b.gstin not in [o['gstin'] for o in out]:
            out.append({'gstin': b.gstin, 'name': b.name, 'state': b.state})
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Invoice extraction
# ─────────────────────────────────────────────────────────────────────────────

def _nearest_rate(pct):
    return min(STANDARD_RATES, key=lambda r: abs(r - pct))


def _tax_split(voucher, settings, output=True):
    """IGST / CGST / SGST / cess actually posted on the voucher (from its lines)."""
    prefix = 'output' if output else 'input'
    ids = {'igst': getattr(settings, f'{prefix}_igst_ledger_id'), 'cgst': getattr(settings, f'{prefix}_cgst_ledger_id'),
           'sgst': getattr(settings, f'{prefix}_sgst_ledger_id')}
    out = {'igst': ZERO, 'cgst': ZERO, 'sgst': ZERO, 'cess': ZERO}
    for l in voucher.lines.all():
        for k, lid in ids.items():
            if l.ledger_id == lid:
                out[k] += l.amount
        if l.ledger.kind == LedgerKind.TAX and l.ledger.tax_type == TaxType.CESS:
            out['cess'] += l.amount
    return out


def document(voucher, settings=None, output=True):
    """
    One GST document: header + rate-wise items. Uses the invoice screen's item rows when present
    (HSN, qty, rate), otherwise rebuilds taxable value and rate from the posted lines.
    """
    settings = settings or _settings(voucher.tenant)
    party = voucher.party_ledger
    meta = voucher.entry_meta or {}
    taxes = _tax_split(voucher, settings, output)
    tax_total = sum(taxes.values(), ZERO)
    inter = bool(meta.get('interState')) if 'interState' in meta else bool(taxes['igst'])
    items = []
    for i, it in enumerate(meta.get('items') or [], start=1):
        amt = q(it.get('amount') or 0)
        if not it.get('ledger') or amt <= 0:
            continue
        rate = Decimal(str(it.get('gst_rate') or 0))
        tax = q(amt * rate / 100)
        items.append({'sl': i, 'description': it.get('description') or '', 'hsn': (it.get('hsn') or '').strip(),
                      'qty': Decimal(str(it.get('qty') or 0)) if it.get('qty') not in (None, '') else ZERO,
                      'unit': (it.get('unit') or 'NOS').upper()[:8], 'unit_price': q(it.get('rate') or 0),
                      'taxable': amt, 'rate': rate, 'igst': tax if inter else ZERO,
                      'cgst': ZERO if inter else q(tax / 2), 'sgst': ZERO if inter else tax - q(tax / 2), 'cess': ZERO})
    if not items:
        tax_ledgers = {settings.output_igst_ledger_id, settings.output_cgst_ledger_id, settings.output_sgst_ledger_id,
                       settings.input_igst_ledger_id, settings.input_cgst_ledger_id, settings.input_sgst_ledger_id,
                       settings.round_off_ledger_id}
        taxable = sum((l.amount for l in voucher.lines.all()
                       if l.ledger_id not in tax_ledgers and l.ledger.kind not in (LedgerKind.CUSTOMER, LedgerKind.VENDOR, LedgerKind.TAX)), ZERO)
        rate = Decimal(str(_nearest_rate(float(tax_total / taxable * 100)))) if taxable else ZERO
        items.append({'sl': 1, 'description': voucher.narration[:100], 'hsn': '', 'qty': ZERO, 'unit': 'OTH', 'unit_price': ZERO,
                      'taxable': taxable, 'rate': rate, **taxes})
    else:
        # Align item tax with what was actually posted (rounding differences go to the last item).
        for k in ('igst', 'cgst', 'sgst'):
            diff = taxes[k] - sum((i[k] for i in items), ZERO)
            if diff and abs(diff) <= Decimal('1.00'):
                items[-1][k] += diff
    taxable = sum((i['taxable'] for i in items), ZERO)
    gstin = (party.gstin if party else '') or ''
    home_state = voucher.branch.state if voucher.branch_id and voucher.branch.state else settings.company_state
    pos = state_code(party.state if party and party.state else gstin) or state_code(home_state)
    return {
        'voucher_id': str(voucher.id), 'voucher_number': voucher.voucher_number, 'voucher_type': voucher.voucher_type,
        'number': (voucher.reference_number or voucher.voucher_number)[:16], 'date': voucher.reference_date or voucher.voucher_date,
        'party': party.name if party else '', 'gstin': gstin, 'registered': len(gstin) == 15, 'pos': pos,
        'inter_state': inter, 'taxable': taxable, 'value': voucher.amount, 'items': items,
        'igst': sum((i['igst'] for i in items), ZERO), 'cgst': sum((i['cgst'] for i in items), ZERO),
        'sgst': sum((i['sgst'] for i in items), ZERO), 'cess': sum((i['cess'] for i in items), ZERO),
        'rates': sorted({str(i['rate']) for i in items}),
    }


def _outward(tenant, start, end, types, vq=None):
    qs = Voucher.objects.filter(tenant=tenant, voucher_type__in=types, status__in=[VoucherStatus.POSTED, VoucherStatus.CANCELLED],
                                reversal_of__isnull=True, voucher_date__gte=start, voucher_date__lte=end)
    if vq is not None:
        qs = qs.filter(vq)
    return qs.select_related('party_ledger', 'branch').prefetch_related('lines__ledger').order_by('voucher_date', 'voucher_number')


def _rate_items(doc, rate_key='rt'):
    by_rate = defaultdict(lambda: {'txval': ZERO, 'iamt': ZERO, 'camt': ZERO, 'samt': ZERO, 'csamt': ZERO})
    for i in doc['items']:
        r = by_rate[i['rate']]
        r['txval'] += i['taxable']
        r['iamt'] += i['igst']
        r['camt'] += i['cgst']
        r['samt'] += i['sgst']
        r['csamt'] += i['cess']
    return [{'num': n, 'itm_det': {'txval': f(v['txval']), rate_key: float(rate), 'iamt': f(v['iamt']),
                                   **({} if doc['inter_state'] else {'camt': f(v['camt']), 'samt': f(v['samt'])}), 'csamt': f(v['csamt'])}}
            for n, (rate, v) in enumerate(sorted(by_rate.items()), start=1)]


def _fmt(d):
    return d.strftime('%d-%m-%Y')


# ─────────────────────────────────────────────────────────────────────────────
# GSTR-1
# ─────────────────────────────────────────────────────────────────────────────

def gstr1(tenant, period, gstin=None):
    settings = _settings(tenant)
    gstin, vq, _, _ = gstin_scope(tenant, gstin)
    start, end = month_bounds(period)
    sales = [(v, document(v, settings)) for v in _outward(tenant, start, end, [VoucherType.SALES], vq)]
    notes = [(v, document(v, settings)) for v in _outward(tenant, start, end, [VoucherType.CREDIT_NOTE], vq)]
    warnings = []

    b2b, b2cl, b2cs = defaultdict(list), defaultdict(list), defaultdict(lambda: {'txval': ZERO, 'iamt': ZERO, 'camt': ZERO, 'samt': ZERO, 'csamt': ZERO})
    hsn = defaultdict(lambda: {'qty': ZERO, 'val': ZERO, 'txval': ZERO, 'iamt': ZERO, 'camt': ZERO, 'samt': ZERO, 'csamt': ZERO, 'b2b': True})
    table = []
    for v, d in sales:
        if v.status == VoucherStatus.CANCELLED:
            continue
        inv = {'inum': d['number'], 'idt': _fmt(d['date']), 'val': f(d['value']), 'pos': d['pos']}
        if d['registered']:
            b2b[d['gstin']].append({**inv, 'rchrg': 'N', 'inv_typ': 'R', 'itms': _rate_items(d)})
            section = 'B2B'
        elif d['inter_state'] and d['value'] > B2CL_LIMIT:
            b2cl[d['pos']].append({**inv, 'itms': _rate_items(d)})
            del inv['pos']
            section = 'B2CL'
        else:
            for i in d['items']:
                k = ('INTER' if d['inter_state'] else 'INTRA', d['pos'], i['rate'])
                b2cs[k]['txval'] += i['taxable']
                b2cs[k]['iamt'] += i['igst']
                b2cs[k]['camt'] += i['cgst']
                b2cs[k]['samt'] += i['sgst']
            section = 'B2CS'
        for i in d['items']:
            if not i['hsn']:
                warnings.append(f'{d["voucher_number"]}: an item has no HSN/SAC code.')
            h = hsn[(i['hsn'] or 'NA', i['unit'], i['rate'], d['registered'])]
            h['qty'] += i['qty']
            h['val'] += i['taxable'] + i['igst'] + i['cgst'] + i['sgst'] + i['cess']
            h['txval'] += i['taxable']
            h['iamt'] += i['igst']
            h['camt'] += i['cgst']
            h['samt'] += i['sgst']
            h['desc'] = i['description'][:30]
        if not d['pos']:
            warnings.append(f'{d["voucher_number"]}: customer state is missing — place of supply unknown.')
        table.append({'section': section, 'voucher_id': d['voucher_id'], 'voucher_number': d['voucher_number'], 'number': d['number'],
                      'date': d['date'], 'party': d['party'], 'gstin': d['gstin'], 'pos': d['pos'], 'taxable': d['taxable'],
                      'igst': d['igst'], 'cgst': d['cgst'], 'sgst': d['sgst'], 'value': d['value']})

    cdnr, cdnur = defaultdict(list), []
    for v, d in notes:
        if v.status == VoucherStatus.CANCELLED:
            continue
        nt = {'ntty': 'C', 'nt_num': d['number'], 'nt_dt': _fmt(d['date']), 'val': f(d['value']), 'pos': d['pos'],
              'rchrg': 'N', 'inv_typ': 'R', 'itms': _rate_items(d)}
        if d['registered']:
            cdnr[d['gstin']].append(nt)
            section = 'CDNR'
        elif d['inter_state'] and d['value'] > B2CL_LIMIT:
            cdnur.append({**{k: nt[k] for k in ('ntty', 'nt_num', 'nt_dt', 'val', 'pos', 'itms')}, 'typ': 'B2CL'})
            section = 'CDNUR'
        else:
            for i in d['items']:
                k = ('INTER' if d['inter_state'] else 'INTRA', d['pos'], i['rate'])
                b2cs[k]['txval'] -= i['taxable']
                b2cs[k]['iamt'] -= i['igst']
                b2cs[k]['camt'] -= i['cgst']
                b2cs[k]['samt'] -= i['sgst']
            section = 'B2CS (net of note)'
        table.append({'section': section, 'voucher_id': d['voucher_id'], 'voucher_number': d['voucher_number'], 'number': d['number'],
                      'date': d['date'], 'party': d['party'], 'gstin': d['gstin'], 'pos': d['pos'], 'taxable': -d['taxable'],
                      'igst': -d['igst'], 'cgst': -d['cgst'], 'sgst': -d['sgst'], 'value': -d['value']})

    # Documents issued: first / last invoice number and cancellations, per voucher type.
    doc_issue = []
    for n, (vt, label) in enumerate(((VoucherType.SALES, 1), (VoucherType.CREDIT_NOTE, 5)), start=1):
        docs = [v for v, _ in (sales if vt == VoucherType.SALES else notes)]
        if docs:
            nums = sorted((d.reference_number or d.voucher_number) for d in docs)
            cancelled = sum(1 for d in docs if d.status == VoucherStatus.CANCELLED)
            doc_issue.append({'doc_num': label, 'docs': [{'num': 1, 'from': nums[0], 'to': nums[-1], 'totnum': len(docs),
                                                          'cancel': cancelled, 'net_issue': len(docs) - cancelled}]})

    hsn_rows = [{'num': n, 'hsn_sc': k[0], 'desc': v.get('desc', ''), 'uqc': k[1], 'qty': float(v['qty']), 'rt': float(k[2]),
                 'txval': f(v['txval']), 'iamt': f(v['iamt']), 'camt': f(v['camt']), 'samt': f(v['samt']), 'csamt': f(v['csamt'])}
                for n, (k, v) in enumerate(sorted(hsn.items(), key=lambda x: (not x[0][3], x[0][0])), start=1)]
    payload = {
        'gstin': gstin, 'fp': period.strftime('%m%Y'),
        'b2b': [{'ctin': g, 'inv': invs} for g, invs in b2b.items()],
        'b2cl': [{'pos': p, 'inv': [{k: i[k] for k in ('inum', 'idt', 'val', 'itms')} for i in invs]} for p, invs in b2cl.items()],
        'b2cs': [{'sply_ty': k[0], 'pos': k[1], 'typ': 'OE', 'rt': float(k[2]), 'txval': f(v['txval']), 'iamt': f(v['iamt']),
                  **({'camt': f(v['camt']), 'samt': f(v['samt'])} if k[0] == 'INTRA' else {}), 'csamt': f(v['csamt'])}
                 for k, v in b2cs.items() if v['txval']],
        'cdnr': [{'ctin': g, 'nt': nts} for g, nts in cdnr.items()],
        'cdnur': cdnur,
        'hsn': {'data': hsn_rows},
        'doc_issue': {'doc_det': doc_issue},
    }
    payload = {k: v for k, v in payload.items() if v not in ([], {'data': []}, {'doc_det': []})}
    count = lambda sec: sum(1 for r in table if r['section'] == sec)
    summary = {
        'period': period.strftime('%b %Y'), 'documents': len(table),
        'sections': {s: count(s) for s in ('B2B', 'B2CL', 'B2CS', 'CDNR', 'CDNUR')},
        'taxable': sum((r['taxable'] for r in table), ZERO), 'igst': sum((r['igst'] for r in table), ZERO),
        'cgst': sum((r['cgst'] for r in table), ZERO), 'sgst': sum((r['sgst'] for r in table), ZERO),
        'hsn_lines': len(hsn_rows),
    }
    if not gstin:
        warnings.insert(0, 'Your company GSTIN is not set (Finance Settings → General).')
    summary['gstin'] = gstin
    return {'summary': summary, 'table': table, 'payload': payload, 'warnings': sorted(set(warnings))[:50]}


# ─────────────────────────────────────────────────────────────────────────────
# GSTR-3B
# ─────────────────────────────────────────────────────────────────────────────

def _movement(tenant, ledger_ids, start, end, eq=None):
    qs = LedgerEntry.objects.filter(tenant=tenant, ledger_id__in=[i for i in ledger_ids if i], entry_date__gte=start, entry_date__lte=end)
    if eq is not None:
        qs = qs.filter(eq)
    r = qs.aggregate(dr=Sum('debit'), cr=Sum('credit'))
    return (r['dr'] or ZERO), (r['cr'] or ZERO)


def set_off(liability, credit):
    """Rule 88A order: IGST credit first (IGST, then CGST, then SGST); then CGST → CGST, IGST; SGST → SGST, IGST."""
    L = dict(liability)
    C = dict(credit)
    used = defaultdict(lambda: ZERO)

    def use(src, dst):
        amt = min(C[src], L[dst])
        if amt > 0:
            C[src] -= amt
            L[dst] -= amt
            used[f'{src}->{dst}'] += amt

    use('igst', 'igst'); use('igst', 'cgst'); use('igst', 'sgst')
    use('cgst', 'cgst'); use('cgst', 'igst')
    use('sgst', 'sgst'); use('sgst', 'igst')
    return {'cash': {k: q(v) for k, v in L.items()}, 'credit_left': {k: q(v) for k, v in C.items()},
            'utilised': {k: q(v) for k, v in used.items()}}


def gstr3b(tenant, period, gstin=None):
    settings = _settings(tenant)
    gstin, vq, eq, _ = gstin_scope(tenant, gstin)
    start, end = month_bounds(period)
    out_docs = [document(v, settings) for v in _outward(tenant, start, end, [VoucherType.SALES], vq) if v.status == VoucherStatus.POSTED]
    notes = [document(v, settings) for v in _outward(tenant, start, end, [VoucherType.CREDIT_NOTE], vq) if v.status == VoucherStatus.POSTED]
    taxable = sum((i['taxable'] for d in out_docs for i in d['items'] if i['rate'] > 0), ZERO) \
        - sum((i['taxable'] for d in notes for i in d['items'] if i['rate'] > 0), ZERO)
    nil = sum((i['taxable'] for d in out_docs for i in d['items'] if i['rate'] == 0), ZERO)

    liability = {}
    for k in ('igst', 'cgst', 'sgst'):
        dr, cr = _movement(tenant, [getattr(settings, f'output_{k}_ledger_id')], start, end, eq)
        liability[k] = cr - dr
    itc = {}
    for k in ('igst', 'cgst', 'sgst'):
        dr, cr = _movement(tenant, [getattr(settings, f'input_{k}_ledger_id')], start, end, eq)
        itc[k] = dr - cr
    inward = (Voucher.objects.filter(tenant=tenant, voucher_type__in=[VoucherType.PURCHASE, VoucherType.EXPENSE],
                                     status=VoucherStatus.POSTED, reversal_of__isnull=True, voucher_date__gte=start, voucher_date__lte=end)
              .select_related('party_ledger', 'branch').prefetch_related('lines__ledger'))
    if vq is not None:
        inward = inward.filter(vq)
    exempt_in = {'inter': ZERO, 'intra': ZERO}
    for v in inward:
        d = document(v, settings, output=False)
        for i in d['items']:
            if i['rate'] == 0:
                exempt_in['inter' if d['inter_state'] else 'intra'] += i['taxable']

    so = set_off({k: max(v, ZERO) for k, v in liability.items()}, {k: max(v, ZERO) for k, v in itc.items()})
    payload = {
        'gstin': gstin, 'ret_period': period.strftime('%m%Y'),
        'sup_details': {
            'osup_det': {'txval': f(taxable), 'iamt': f(liability['igst']), 'camt': f(liability['cgst']), 'samt': f(liability['sgst']), 'csamt': 0},
            'osup_zero': {'txval': 0, 'iamt': 0, 'csamt': 0},
            'osup_nil_exmp': {'txval': f(nil)},
            'isup_rev': {'txval': 0, 'iamt': 0, 'camt': 0, 'samt': 0, 'csamt': 0},
            'osup_nongst': {'txval': 0},
        },
        'itc_elg': {
            'itc_avl': [{'ty': t, 'iamt': 0, 'camt': 0, 'samt': 0, 'csamt': 0} for t in ('IMPG', 'IMPS', 'ISRC', 'ISD')]
                       + [{'ty': 'OTH', 'iamt': f(itc['igst']), 'camt': f(itc['cgst']), 'samt': f(itc['sgst']), 'csamt': 0}],
            'itc_rev': [{'ty': t, 'iamt': 0, 'camt': 0, 'samt': 0, 'csamt': 0} for t in ('RUL', 'OTH')],
            'itc_net': {'iamt': f(itc['igst']), 'camt': f(itc['cgst']), 'samt': f(itc['sgst']), 'csamt': 0},
            'itc_inelg': [{'ty': t, 'iamt': 0, 'camt': 0, 'samt': 0, 'csamt': 0} for t in ('RUL', 'OTH')],
        },
        'inward_sup': {'isup_details': [{'ty': 'GST', 'inter': f(exempt_in['inter']), 'intra': f(exempt_in['intra'])},
                                        {'ty': 'NONGST', 'inter': 0, 'intra': 0}]},
    }
    summary = {
        'period': period.strftime('%b %Y'), 'gstin': gstin, 'outward_taxable': taxable, 'nil_exempt': nil,
        'liability': {k: q(v) for k, v in liability.items()}, 'itc': {k: q(v) for k, v in itc.items()},
        'cash_payable': so['cash'], 'credit_carried_forward': so['credit_left'], 'utilised': so['utilised'],
        'total_cash': sum(so['cash'].values(), ZERO), 'exempt_inward': exempt_in,
        'notes': ['Reverse-charge purchases, imports and ITC reversals are not tracked yet — enter them on the portal if you have any.'],
    }
    return {'summary': summary, 'payload': payload}


@transaction.atomic
def save_return(tenant, user, return_type, period, gstin=None):
    data = gstr1(tenant, period, gstin) if return_type == 'GSTR1' else gstr3b(tenant, period, gstin)
    enc = json.loads(json.dumps(data['summary'], default=str))
    key = '' if data['summary'].get('gstin') == (_settings(tenant).company_gstin or '') else data['summary'].get('gstin', '')
    obj, _ = GstReturn.objects.update_or_create(tenant=tenant, return_type=return_type, period=period, gstin=key,
                                                defaults={'summary': enc, 'payload': data['payload'], 'generated_by': user})
    return obj, data


# ─────────────────────────────────────────────────────────────────────────────
# GSTR-2B
# ─────────────────────────────────────────────────────────────────────────────

def _d(text):
    for fmt in ('%d-%m-%Y', '%d/%m/%Y', '%Y-%m-%d', '%d-%b-%Y', '%d-%b-%y'):
        try:
            return datetime.strptime(str(text).strip()[:11], fmt).date()
        except (ValueError, TypeError):
            continue
    if isinstance(text, datetime):
        return text.date()
    return text if isinstance(text, date) else None


def _dec(v):
    try:
        return q(str(v).replace(',', '') if v not in (None, '') else 0)
    except Exception:
        return ZERO


def parse_2b(uploaded):
    name = (getattr(uploaded, 'name', '') or '').lower()
    raw = uploaded.read()
    rows = []
    if name.endswith('.json'):
        data = json.loads(raw.decode('utf-8-sig'))
        docdata = (data.get('data') or data).get('docdata') or {}
        for sup in docdata.get('b2b', []):
            for inv in sup.get('inv', []):
                items = inv.get('items') or []
                rows.append({'supplier_gstin': sup.get('ctin', ''), 'supplier_name': sup.get('trdnm', ''), 'doc_type': 'INV',
                             'doc_number': inv.get('inum', ''), 'doc_date': _d(inv.get('dt')), 'invoice_value': _dec(inv.get('val')),
                             'taxable': sum((_dec(i.get('txval')) for i in items), ZERO), 'igst': sum((_dec(i.get('igst')) for i in items), ZERO),
                             'cgst': sum((_dec(i.get('cgst')) for i in items), ZERO), 'sgst': sum((_dec(i.get('sgst')) for i in items), ZERO),
                             'cess': sum((_dec(i.get('cess')) for i in items), ZERO), 'itc_available': inv.get('itcavl', 'Y') != 'N'})
        for sup in docdata.get('cdnr', []):
            for nt in sup.get('nt', []):
                items = nt.get('items') or []
                sign = -1 if nt.get('typ', 'C') == 'C' else 1
                rows.append({'supplier_gstin': sup.get('ctin', ''), 'supplier_name': sup.get('trdnm', ''), 'doc_type': 'CDN',
                             'doc_number': nt.get('ntnum', ''), 'doc_date': _d(nt.get('dt')), 'invoice_value': sign * _dec(nt.get('val')),
                             'taxable': sign * sum((_dec(i.get('txval')) for i in items), ZERO), 'igst': sign * sum((_dec(i.get('igst')) for i in items), ZERO),
                             'cgst': sign * sum((_dec(i.get('cgst')) for i in items), ZERO), 'sgst': sign * sum((_dec(i.get('sgst')) for i in items), ZERO),
                             'cess': sign * sum((_dec(i.get('cess')) for i in items), ZERO), 'itc_available': nt.get('itcavl', 'Y') != 'N'})
        return rows
    if name.endswith(('.xlsx', '.xlsm')):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        ws = next((s for s in wb.worksheets if s.title.strip().upper() == 'B2B'), wb.worksheets[0])
        data = [list(r) for r in ws.iter_rows(values_only=True)]
        head = next((i for i, r in enumerate(data[:15]) if any(str(c or '').lower().startswith('gstin of supplier') for c in r)), None)
        if head is None:
            raise ValueError('Could not find "GSTIN of supplier" in the B2B sheet. Download GSTR-2B as Excel from the portal.')
        labels = [' '.join(str(x or '') for x in pair).strip().lower() for pair in
                  zip(data[head], data[head + 1] if head + 1 < len(data) else [''] * len(data[head]))]
        col = lambda *keys: next((i for i, lab in enumerate(labels) if any(k in lab for k in keys)), None)
        c = {'gstin': col('gstin of supplier'), 'name': col('trade/legal name', 'trade name', 'legal name'),
             'num': col('invoice number', 'note number'), 'date': col('invoice date', 'note date'),
             'val': col('invoice value', 'note value'), 'txval': col('taxable value'), 'igst': col('integrated tax'),
             'cgst': col('central tax'), 'sgst': col('state/ut tax', 'state tax'), 'cess': col('cess'), 'itc': col('itc availability')}
        for r in data[head + 2:]:
            g = str(r[c['gstin']] or '').strip() if c['gstin'] is not None else ''
            if len(g) != 15:
                continue
            get = lambda k: r[c[k]] if c[k] is not None and c[k] < len(r) else None
            rows.append({'supplier_gstin': g, 'supplier_name': str(get('name') or ''), 'doc_type': 'INV',
                         'doc_number': str(get('num') or ''), 'doc_date': _d(get('date')), 'invoice_value': _dec(get('val')),
                         'taxable': _dec(get('txval')), 'igst': _dec(get('igst')), 'cgst': _dec(get('cgst')), 'sgst': _dec(get('sgst')),
                         'cess': _dec(get('cess')), 'itc_available': str(get('itc') or 'Yes').lower().startswith('y')})
        return rows
    raise ValueError('Upload the GSTR-2B JSON or Excel file downloaded from the GST portal.')


def _books_purchases(tenant, start, end, gstin=None):
    settings = _settings(tenant)
    input_ids = [settings.input_igst_ledger_id, settings.input_cgst_ledger_id, settings.input_sgst_ledger_id]
    qs = (Voucher.objects.filter(tenant=tenant, voucher_type__in=[VoucherType.PURCHASE, VoucherType.EXPENSE, VoucherType.DEBIT_NOTE],
                                 status=VoucherStatus.POSTED, reversal_of__isnull=True, voucher_date__gte=start, voucher_date__lte=end,
                                 party_ledger__isnull=False)
          .select_related('party_ledger').prefetch_related('lines'))
    if gstin is not None:
        vq = gstin_scope(tenant, gstin)[1]
        if vq is not None:
            qs = qs.filter(vq)
    out = []
    for v in qs:
        tax = sum((l.amount if l.side == Side.DR else -l.amount for l in v.lines.all() if l.ledger_id in input_ids), ZERO)
        if tax == 0:
            continue
        out.append({'voucher': v, 'gstin': (v.party_ledger.gstin or '').upper(), 'key': norm_doc(v.reference_number),
                    'tax': tax, 'value': v.amount, 'date': v.reference_date or v.voucher_date})
    return out


@transaction.atomic
def import_2b(tenant, user, period, uploaded, gstin=None):
    from .services import audit, fail
    try:
        rows = parse_2b(uploaded)
    except (ValueError, json.JSONDecodeError) as exc:
        fail(str(exc))
    if not rows:
        fail('No supplier invoices found in the file.')
    start, _ = month_bounds(period)
    home = (_settings(tenant).company_gstin or '').upper()
    key = '' if not gstin or gstin.upper() == home else gstin.upper()
    Gstr2bUpload.objects.filter(tenant=tenant, period=start, gstin=key).delete()
    upload = Gstr2bUpload.objects.create(tenant=tenant, period=start, file_name=getattr(uploaded, 'name', '')[:200], uploaded_by=user,
                                         gstin=key)
    Gstr2bLine.objects.bulk_create([Gstr2bLine(tenant=tenant, upload=upload, **r) for r in rows])
    match_2b(upload)
    audit(tenant, user, 'IMPORT', 'Gstr2bUpload', upload.id, f'GSTR-2B {start:%b %Y}: {len(rows)} documents')
    return upload


def match_2b(upload):
    """Pairs every 2B line with a purchase in our books (same supplier GSTIN + invoice number, else value and date)."""
    start = upload.period
    # Suppliers often invoice late in the month and we book early next month — look 2 months either side.
    books = _books_purchases(upload.tenant, start - timedelta(days=62), start + timedelta(days=92), upload.gstin or None)
    used = set()
    for line in upload.lines.all():
        tax_2b = line.igst + line.cgst + line.sgst + line.cess
        key = norm_doc(line.doc_number)
        cands = [b for b in books if b['gstin'] == line.supplier_gstin.upper() and b['voucher'].id not in used]
        hit = next((b for b in cands if b['key'] and b['key'] == key), None)
        if not hit:
            hit = next((b for b in cands if abs(b['value'] - abs(line.invoice_value)) <= 1
                        and line.doc_date and abs((b['date'] - line.doc_date).days) <= 5), None)
        if hit:
            used.add(hit['voucher'].id)
            line.voucher = hit['voucher']
            line.tax_difference = q(tax_2b - hit['tax'])
            line.match_status = 'MATCHED' if abs(line.tax_difference) <= 1 else 'MISMATCH'
        else:
            line.voucher, line.tax_difference, line.match_status = None, tax_2b, 'NOT_IN_BOOKS'
        line.save(update_fields=['voucher', 'tax_difference', 'match_status'])
    return upload


def report_2b(upload):
    lines = list(upload.lines.select_related('voucher'))
    start, end = month_bounds(upload.period)
    matched_ids = {l.voucher_id for l in lines if l.voucher_id}
    books_only = [b for b in _books_purchases(upload.tenant, start, end, upload.gstin or None)
                  if b['voucher'].id not in matched_ids and b['tax'] > 0]
    tax = lambda l: l.igst + l.cgst + l.sgst + l.cess
    groups = {s: [l for l in lines if l.match_status == s] for s in ('MATCHED', 'MISMATCH', 'NOT_IN_BOOKS')}
    row = lambda l: {'id': str(l.id), 'supplier_gstin': l.supplier_gstin, 'supplier_name': l.supplier_name, 'doc_type': l.doc_type,
                     'doc_number': l.doc_number, 'doc_date': l.doc_date, 'invoice_value': l.invoice_value, 'taxable': l.taxable,
                     'tax': tax(l), 'itc_available': l.itc_available, 'status': l.match_status, 'difference': l.tax_difference,
                     'voucher_id': str(l.voucher_id) if l.voucher_id else None,
                     'voucher_number': l.voucher.voucher_number if l.voucher else None}
    return {
        'upload': {'id': str(upload.id), 'period': upload.period, 'file_name': upload.file_name, 'uploaded_at': upload.uploaded_at},
        'summary': {
            'itc_as_per_2b': sum((tax(l) for l in lines if l.itc_available), ZERO),
            'itc_as_per_books': sum((b['tax'] for b in _books_purchases(upload.tenant, start, end)), ZERO),
            'matched': len(groups['MATCHED']), 'mismatch': len(groups['MISMATCH']), 'not_in_books': len(groups['NOT_IN_BOOKS']),
            'books_only': len(books_only), 'itc_at_risk': sum((b['tax'] for b in books_only), ZERO),
            'itc_not_booked': sum((tax(l) for l in groups['NOT_IN_BOOKS'] if l.itc_available), ZERO),
        },
        'lines': [row(l) for l in lines],
        'books_only': [{'voucher_id': str(b['voucher'].id), 'voucher_number': b['voucher'].voucher_number,
                        'supplier': b['voucher'].party_ledger.name, 'gstin': b['gstin'], 'bill_number': b['voucher'].reference_number,
                        'date': b['date'], 'value': b['value'], 'tax': b['tax']} for b in books_only],
    }


# ─────────────────────────────────────────────────────────────────────────────
# E-invoice and e-way bill
# ─────────────────────────────────────────────────────────────────────────────

def _seller(settings, tenant, branch=None):
    if branch is not None and branch.gstin:
        return {'Gstin': branch.gstin, 'LglNm': settings.legal_name or tenant.company_name, 'TrdNm': f'{tenant.company_name} — {branch.name}'[:100],
                'Addr1': branch.address_line1 or settings.address_line1 or '', 'Addr2': branch.address_line2 or None,
                'Loc': branch.city or '', 'Pin': int(branch.pincode) if branch.pincode.isdigit() else None,
                'Stcd': state_code(branch.gstin or branch.state), 'Ph': branch.phone or None, 'Em': branch.email or None}
    return {'Gstin': settings.company_gstin, 'LglNm': settings.legal_name or tenant.company_name, 'TrdNm': tenant.company_name,
            'Addr1': settings.address_line1 or '', 'Addr2': settings.address_line2 or None, 'Loc': settings.city or '',
            'Pin': int(settings.pincode) if settings.pincode.isdigit() else None, 'Stcd': state_code(settings.company_gstin or settings.company_state),
            'Ph': settings.phone or None, 'Em': settings.email or None}


# Our Debit Note is a return / claim sent to a supplier — not a GST document, so it is never e-invoiced.
# The supplier's credit note is the GST document for it.
EINVOICE_DOC_TYPES = {VoucherType.SALES: 'INV', VoucherType.CREDIT_NOTE: 'CRN'}
DOC_NO = re.compile(r'^[a-zA-Z1-9][a-zA-Z0-9/-]{0,15}$')      # IRP rule for document numbers


def einvoiceable(voucher):
    return voucher.voucher_type in EINVOICE_DOC_TYPES


def _preceding_invoices(voucher):
    """The original sales invoices a credit note is against (its Agst Ref bills), for RefDtls.PrecDocDtls."""
    refs = {l.bill_reference for l in voucher.lines.all()
            if l.ledger_id == voucher.party_ledger_id and l.bill_type == BillType.AGST_REF and l.bill_reference}
    if not refs:
        return []
    originals = (LedgerEntry.objects.filter(tenant=voucher.tenant, ledger_id=voucher.party_ledger_id, bill_reference__in=refs,
                                            bill_type=BillType.NEW_REF, voucher__voucher_type=VoucherType.SALES,
                                            voucher__status=VoucherStatus.POSTED, voucher__reversal_of__isnull=True)
                 .select_related('voucher').order_by('voucher__voucher_date', 'voucher__voucher_number'))
    out, seen = [], set()
    for e in originals:
        v = e.voucher
        no = (v.reference_number or v.voucher_number)[:16]
        if v.id in seen or not DOC_NO.match(no):
            continue
        seen.add(v.id)
        out.append({'InvNo': no, 'InvDt': (v.reference_date or v.voucher_date).strftime('%d/%m/%Y')})
    return out[:100]


def einvoice_json(voucher):
    settings = _settings(voucher.tenant)
    d = document(voucher, settings)
    party = voucher.party_ledger
    errors = []
    if voucher.voucher_type == VoucherType.DEBIT_NOTE:
        errors.append("A debit note to a supplier is not e-invoiced — the supplier's credit note is the GST document.")
    elif not einvoiceable(voucher):
        errors.append('E-invoices are made for Sales invoices and Credit Notes.')
    if not d['registered']:
        errors.append('The customer has no 15-character GSTIN — e-invoices are only for B2B supplies.')
    branch = voucher.branch if voucher.branch_id and voucher.branch.gstin else None
    if not (branch.gstin if branch else settings.company_gstin):
        errors.append('Set your company GSTIN in Finance Settings → Company details.')
    if branch and not (branch.address_line1 and branch.city and branch.pincode):
        errors.append(f'Fill the address, city and PIN code of branch {branch.name} in Finance Settings → Branches.')
    elif not branch and not (settings.address_line1 and settings.city and settings.pincode):
        errors.append('Fill your company address, city and PIN code in Finance Settings → Company details.')
    if party and not (party.address and party.pincode):
        errors.append(f'Add the address and PIN code of {party.name} on its ledger.')
    for i in d['items']:
        if not i['hsn']:
            errors.append(f'Item {i["sl"]} has no HSN/SAC code.')
    seller = _seller(settings, voucher.tenant, branch)
    buyer_addr = (party.address if party else '') or ''
    lines = [x.strip() for x in buyer_addr.splitlines() if x.strip()] or ['']
    round_off = voucher.amount - (d['taxable'] + d['igst'] + d['cgst'] + d['sgst'] + d['cess'])
    payload = {
        'Version': '1.1',
        'TranDtls': {'TaxSch': 'GST', 'SupTyp': 'B2B', 'RegRev': 'N', 'EcmGstin': None, 'IgstOnIntra': 'N'},
        'DocDtls': {'Typ': EINVOICE_DOC_TYPES.get(voucher.voucher_type, 'INV'),
                    'No': d['number'], 'Dt': d['date'].strftime('%d/%m/%Y')},
        'SellerDtls': seller,
        'BuyerDtls': {'Gstin': d['gstin'], 'LglNm': party.name if party else '', 'TrdNm': party.name if party else '', 'Pos': d['pos'],
                      'Addr1': lines[0][:100], 'Addr2': (lines[1][:100] if len(lines) > 1 else None),
                      'Loc': (party.state if party else '') or '', 'Pin': int(party.pincode) if party and party.pincode.isdigit() else None,
                      'Stcd': state_code(d['gstin']), 'Ph': (party.phone if party else None) or None, 'Em': (party.email if party else None) or None},
        'ItemList': [{
            'SlNo': str(n), 'PrdDesc': i['description'][:300] or 'Goods', 'IsServc': 'Y' if i['hsn'].startswith('99') else 'N',
            'HsnCd': i['hsn'], 'Qty': float(i['qty'] or 1), 'Unit': i['unit'] if not i['hsn'].startswith('99') else 'OTH',
            'UnitPrice': f(i['unit_price'] or i['taxable']), 'TotAmt': f(i['taxable']), 'Discount': 0, 'AssAmt': f(i['taxable']),
            'GstRt': float(i['rate']), 'IgstAmt': f(i['igst']), 'CgstAmt': f(i['cgst']), 'SgstAmt': f(i['sgst']),
            'CesRt': 0, 'CesAmt': f(i['cess']), 'TotItemVal': f(i['taxable'] + i['igst'] + i['cgst'] + i['sgst'] + i['cess']),
        } for n, i in enumerate(d['items'], start=1)],
        'ValDtls': {'AssVal': f(d['taxable']), 'CgstVal': f(d['cgst']), 'SgstVal': f(d['sgst']), 'IgstVal': f(d['igst']),
                    'CesVal': f(d['cess']), 'Discount': 0, 'OthChrg': 0, 'RndOffAmt': f(round_off), 'TotInvVal': f(voucher.amount)},
    }
    if voucher.voucher_type == VoucherType.CREDIT_NOTE:
        preceding = _preceding_invoices(voucher)
        if preceding:
            payload['RefDtls'] = {'PrecDocDtls': preceding}
    return payload, errors


def ewaybill_json(voucher, transport):
    settings = _settings(voucher.tenant)
    d = document(voucher, settings)
    party = voucher.party_ledger
    errors = []
    if not transport.get('distance_km'):
        errors.append('Enter the approximate distance in km.')
    if transport.get('transport_mode', '1') == '1' and not transport.get('vehicle_number') and not transport.get('transporter_id'):
        errors.append('Enter the vehicle number, or the transporter ID if they will add the vehicle later.')
    if d['value'] <= 50000:
        errors.append('Goods worth ₹50,000 or less usually do not need an e-way bill (check your state rules).')
    for i in d['items']:
        if not i['hsn']:
            errors.append(f'Item {i["sl"]} has no HSN code.')
    buyer_addr = [x.strip() for x in ((party.address if party else '') or '').splitlines() if x.strip()] or ['']
    sl = _seller(settings, voucher.tenant, voucher.branch if voucher.branch_id else None)
    bill = {
        'userGstin': sl['Gstin'], 'supplyType': 'O', 'subSupplyType': '1', 'docType': 'INV',
        'docNo': d['number'], 'docDate': d['date'].strftime('%d/%m/%Y'),
        'fromGstin': sl['Gstin'], 'fromTrdName': sl['LglNm'],
        'fromAddr1': sl['Addr1'], 'fromAddr2': sl['Addr2'] or '', 'fromPlace': sl['Loc'],
        'fromPincode': sl['Pin'],
        'fromStateCode': int(sl['Stcd'] or 0),
        'actFromStateCode': int(sl['Stcd'] or 0),
        'toGstin': d['gstin'] or 'URP', 'toTrdName': d['party'], 'toAddr1': buyer_addr[0][:120], 'toAddr2': '',
        'toPlace': (party.state if party else '') or '', 'toPincode': int(party.pincode) if party and party.pincode.isdigit() else None,
        'toStateCode': int(d['pos'] or 0), 'actToStateCode': int(d['pos'] or 0), 'transactionType': 1,
        'totalValue': f(d['taxable']), 'cgstValue': f(d['cgst']), 'sgstValue': f(d['sgst']), 'igstValue': f(d['igst']),
        'cessValue': f(d['cess']), 'totInvValue': f(voucher.amount),
        'transporterId': transport.get('transporter_id', ''), 'transporterName': transport.get('transporter_name', ''),
        'transDocNo': '', 'transMode': transport.get('transport_mode', '1'), 'transDistance': str(transport.get('distance_km') or 0),
        'vehicleNo': (transport.get('vehicle_number') or '').replace(' ', '').upper(), 'vehicleType': 'R',
        'itemList': [{'productName': i['description'][:100] or 'Goods', 'productDesc': i['description'][:100], 'hsnCode': int(i['hsn']) if i['hsn'].isdigit() else i['hsn'],
                      'quantity': float(i['qty'] or 1), 'qtyUnit': i['unit'], 'taxableAmount': f(i['taxable']),
                      'sgstRate': 0 if d['inter_state'] else float(i['rate']) / 2, 'cgstRate': 0 if d['inter_state'] else float(i['rate']) / 2,
                      'igstRate': float(i['rate']) if d['inter_state'] else 0, 'cessRate': 0} for i in d['items']],
    }
    return {'version': '1.0.0621', 'billLists': [bill]}, errors
