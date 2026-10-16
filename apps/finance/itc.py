# apps/finance/itc.py
"""
ITC-at-risk supplier payment hold.

Input GST we book on a supplier's bill can only be claimed if the supplier reports that bill
in their GSTR-1 — it then shows in our GSTR-2B. If we pay the supplier in full and they never
report it, the credit is lost and is hard to recover. So before paying a supplier we hold back
the GST on their bills that are missing (or short) in the 2B files we have imported.

  at_risk(tenant)          every supplier with credit at risk, bill by bill
  payment_check(...)       what is safe to pay one supplier now (used by the payment screen and,
                           in HOLD mode, enforced when the payment is posted)
"""

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .models import Ledger, LedgerKind
from .models_ext import Gstr2bLine, Gstr2bUpload

ZERO = Decimal('0.00')


def _q(v):
    return Decimal(v).quantize(Decimal('0.01'))


def at_risk(tenant, party_id=None, since_days=400):
    """
    {'suppliers': [{ledger_id, name, gstin, at_risk, not_checked, bills: [...]}], 'total_at_risk',
     'total_not_checked', 'last_2b_period', 'mode'}
    A bill is 'missing' when a 2B for its month (or a later month) has been imported and it is not in any of them,
    'short' when it is in 2B with less tax than we booked, 'not_checked' when no 2B covering it has been imported yet.
    """
    from .gst import _books_purchases
    from .services import get_settings, ledger_balance

    today = timezone.localdate()
    periods = sorted(Gstr2bUpload.objects.filter(tenant=tenant).values_list('period', flat=True).distinct())
    last_period = periods[-1] if periods else None
    books = [b for b in _books_purchases(tenant, today - timedelta(days=since_days), today) if b['tax'] > 0]
    if party_id:
        books = [b for b in books if str(b['voucher'].party_ledger_id) == str(party_id)]
    matched = {}
    for vid, status, diff in (Gstr2bLine.objects.filter(tenant=tenant, voucher__isnull=False)
                              .values_list('voucher_id', 'match_status', 'tax_difference')):
        matched[vid] = (status, diff)

    by_party = {}
    for b in books:
        v = b['voucher']
        month = b['date'].replace(day=1)
        state, risk = 'ok', ZERO
        if v.id in matched:
            status, diff = matched[v.id]
            if status == 'MISMATCH' and diff < 0:
                state, risk = 'short', -diff
        elif last_period and last_period >= month:
            state, risk = 'missing', b['tax']
        else:
            state = 'not_checked'
        if not b['gstin']:
            state, risk = 'no_gstin', b['tax']
        if state == 'ok':
            continue
        p = by_party.setdefault(v.party_ledger_id, {
            'ledger_id': str(v.party_ledger_id), 'name': v.party_ledger.name, 'gstin': v.party_ledger.gstin,
            'at_risk': ZERO, 'not_checked': ZERO, 'bills': []})
        if state == 'not_checked':
            p['not_checked'] += b['tax']
        else:
            p['at_risk'] += risk
        p['bills'].append({'voucher_id': str(v.id), 'voucher_number': v.voucher_number, 'bill_number': v.reference_number,
                           'date': b['date'], 'value': b['value'], 'tax': b['tax'], 'at_risk': _q(risk), 'state': state})

    suppliers = []
    for p in by_party.values():
        payable = -ledger_balance(Ledger.objects.get(pk=p['ledger_id']), today)
        p['payable'] = _q(max(payable, ZERO))
        p['suggested_hold'] = _q(min(p['at_risk'], p['payable']))
        p['at_risk'], p['not_checked'] = _q(p['at_risk']), _q(p['not_checked'])
        p['bills'].sort(key=lambda x: x['date'])
        suppliers.append(p)
    suppliers.sort(key=lambda p: (-p['at_risk'], -p['not_checked']))
    return {
        'suppliers': suppliers,
        'total_at_risk': _q(sum((p['at_risk'] for p in suppliers), ZERO)),
        'total_hold': _q(sum((p['suggested_hold'] for p in suppliers), ZERO)),
        'total_not_checked': _q(sum((p['not_checked'] for p in suppliers), ZERO)),
        'last_2b_period': last_period, 'mode': get_settings(tenant).itc_hold_mode,
    }


def payment_check(tenant, party, amount, on_date=None):
    """
    {'payable', 'at_risk', 'safe_to_pay', 'hold', 'mode', 'blocked', 'warning', 'message', 'bills'}
    blocked is True only in HOLD mode when this payment would eat into the held-back GST.
    """
    from .services import get_settings, inr, ledger_balance, money

    mode = get_settings(tenant).itc_hold_mode
    amount = money(amount)
    empty = {'payable': ZERO, 'at_risk': ZERO, 'safe_to_pay': ZERO, 'hold': ZERO, 'mode': mode,
             'blocked': False, 'warning': False, 'message': '', 'bills': []}
    if mode == 'OFF' or party.kind != LedgerKind.VENDOR:
        return empty
    info = at_risk(tenant, party_id=party.id)
    row = info['suppliers'][0] if info['suppliers'] else None
    if not row or row['at_risk'] <= 0:
        return {**empty, 'payable': max(-ledger_balance(party, on_date), ZERO)}
    payable = row['payable']
    hold = row['suggested_hold']
    safe = _q(max(payable - hold, ZERO))
    over = amount > safe and hold > 0
    missing = [b for b in row['bills'] if b['state'] in ('missing', 'short', 'no_gstin')]
    msg = ''
    if over:
        msg = (f'{party.name} has {inr(row["at_risk"])} of GST credit at risk — {len(missing)} bill(s) are missing or short '
               f'in GSTR-2B. Safe to pay now: {inr(safe)}; hold back {inr(hold)} until the supplier files.')
    return {'payable': payable, 'at_risk': row['at_risk'], 'safe_to_pay': safe, 'hold': hold, 'mode': mode,
            'blocked': over and mode == 'HOLD', 'warning': over, 'message': msg, 'bills': missing[:10]}
