# apps/finance/forex.py
"""
Foreign currency.

Books stay in rupees. A voucher may carry a currency and rate; each of its lines then keeps
the foreign amount too (VoucherLine.fc_amount → LedgerEntry.fc_amount). From that we get:

  balances_fc()     foreign-currency balance of every party / bank ledger kept in a currency
  revalue()         month-end: restate those balances at the closing rate, gain or loss to the
                    Foreign Exchange Gain / Loss ledger, reversed automatically on the 1st
  settlement_gain() realised gain or loss when an invoice is paid at a different rate
"""

from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum

from .models import AccountGroup, Ledger, LedgerEntry, Side, Voucher, VoucherLine, VoucherType
from .models_ext import Currency, ExchangeRate

ZERO = Decimal('0.00')
DEFAULT = [('INR', 'Indian Rupee', '₹', True), ('USD', 'US Dollar', '$', False), ('EUR', 'Euro', '€', False),
           ('GBP', 'Pound Sterling', '£', False), ('AED', 'UAE Dirham', 'AED', False), ('SGD', 'Singapore Dollar', 'S$', False),
           ('JPY', 'Japanese Yen', '¥', False), ('CNY', 'Chinese Yuan', 'CN¥', False)]


def q(v):
    return Decimal(v).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def ensure_currencies(tenant):
    have = set(Currency.objects.filter(tenant=tenant).values_list('code', flat=True))
    for code, name, sym, base in DEFAULT:
        if code not in have:
            Currency.objects.create(tenant=tenant, code=code, name=name, symbol=sym, is_base=base,
                                    decimals=0 if code == 'JPY' else 2)


def rate_on(currency, on_date):
    r = ExchangeRate.objects.filter(currency=currency, rate_date__lte=on_date).order_by('-rate_date').first()
    return (r.rate, r.rate_date) if r else (None, None)


def gain_loss_ledger(tenant):
    from .services import get_settings
    s = get_settings(tenant)
    if s.forex_gain_loss_ledger_id:
        return s.forex_gain_loss_ledger
    ledger = Ledger.objects.filter(tenant=tenant, name='Foreign Exchange Gain / Loss').first()
    if not ledger:
        ledger = Ledger.objects.create(tenant=tenant, name='Foreign Exchange Gain / Loss',
                                       group=AccountGroup.objects.get(tenant=tenant, system_code='INDIRECT_EXPENSES'))
    s.forex_gain_loss_ledger = ledger
    s.save(update_fields=['forex_gain_loss_ledger'])
    return ledger


def balances_fc(tenant, as_of):
    """[{ledger, currency, fc_balance, inr_balance, book_rate}] for ledgers kept in a foreign currency."""
    from .services import ledger_balance
    out = []
    for l in Ledger.objects.filter(tenant=tenant, currency__isnull=False).exclude(currency__is_base=True).select_related('currency'):
        fc = (LedgerEntry.objects.filter(tenant=tenant, ledger=l, entry_date__lte=as_of, currency=l.currency)
              .aggregate(s=Sum('fc_amount'))['s'] or ZERO)
        inr = ledger_balance(l, as_of)
        out.append({'ledger': l, 'currency': l.currency, 'fc_balance': q(fc), 'inr_balance': inr,
                    'book_rate': (inr / fc).quantize(Decimal('0.0001')) if fc else None})
    return out


def revaluation_preview(tenant, as_of, rates=None):
    rows = []
    for b in balances_fc(tenant, as_of):
        code = b['currency'].code
        rate = Decimal(str(rates[code])) if rates and rates.get(code) else rate_on(b['currency'], as_of)[0]
        if rate is None or not b['fc_balance']:
            rows.append({'ledger_id': str(b['ledger'].id), 'ledger': b['ledger'].name, 'currency': code,
                         'fc_balance': b['fc_balance'], 'inr_balance': b['inr_balance'], 'rate': rate, 'revalued': None,
                         'difference': ZERO, 'note': 'No closing rate entered' if rate is None else 'Nothing outstanding'})
            continue
        revalued = q(b['fc_balance'] * rate)
        rows.append({'ledger_id': str(b['ledger'].id), 'ledger': b['ledger'].name, 'currency': code, 'fc_balance': b['fc_balance'],
                     'inr_balance': b['inr_balance'], 'rate': rate, 'revalued': revalued, 'difference': revalued - b['inr_balance'],
                     'note': ''})
    return {'as_of': as_of, 'rows': rows, 'net_gain': sum((r['difference'] for r in rows), ZERO)}


@transaction.atomic
def revalue(tenant, as_of, user, rates=None):
    """Posts one journal restating foreign balances at the closing rate; it reverses itself the next day."""
    from .services import _post, audit, fail, refresh_totals, validate_voucher
    pv = revaluation_preview(tenant, as_of, rates)
    rows = [r for r in pv['rows'] if r['difference']]
    if not rows:
        fail('Nothing to revalue — balances already match the closing rates, or no rates were entered.')
    gl = gain_loss_ledger(tenant)
    v = Voucher.objects.create(tenant=tenant, voucher_type=VoucherType.JOURNAL, voucher_date=as_of, created_by=user,
                               narration=f'Foreign currency revaluation as on {as_of:%d %b %Y} (reverses on {as_of + timedelta(days=1):%d %b})',
                               reference_number=f'FXREVAL-{as_of:%Y%m%d}', entry_mode='journal',
                               auto_reverse_date=as_of + timedelta(days=1))
    n, net = 1, ZERO
    for r in rows:
        ledger = Ledger.objects.get(pk=r['ledger_id'])
        diff = r['difference']
        bill = {'bill_type': 'ON_ACCOUNT'} if ledger.is_bill_wise else {}
        VoucherLine.objects.create(voucher=v, line_no=n, ledger=ledger, side=Side.DR if diff > 0 else Side.CR, amount=abs(diff),
                                   narration=f'{r["currency"]} {r["fc_balance"]} @ {r["rate"]}', **bill)
        net += diff
        n += 1
    VoucherLine.objects.create(voucher=v, line_no=n, ledger=gl, side=Side.CR if net > 0 else Side.DR, amount=abs(net),
                               narration='Unrealised exchange ' + ('gain' if net > 0 else 'loss'))
    refresh_totals(v)
    validate_voucher(v, business_rules=False)
    _post(v, user)
    audit(tenant, user, 'REVALUE', 'Voucher', v.id, v.voucher_number, net=str(net))
    return v, pv


def settlement_gain(party, bill_reference, fc_amount, rate):
    """
    Paying / receiving fc_amount against a foreign-currency bill at `rate`:
    INR value at the bill's own rate vs INR actually received or paid. Positive = gain.
    """
    entries = LedgerEntry.objects.filter(ledger=party, bill_reference=bill_reference, fc_amount__isnull=False)
    fc = entries.aggregate(s=Sum('fc_amount'))['s'] or ZERO
    inr = sum((e.debit - e.credit for e in entries), ZERO)
    if not fc:
        return None
    book_rate = inr / fc
    fc_amount = Decimal(str(fc_amount))
    at_book = q(fc_amount * book_rate)
    at_today = q(fc_amount * Decimal(str(rate)))
    receivable = fc > 0
    gain = (at_today - at_book) if receivable else (at_book - at_today)
    return {'book_rate': book_rate.quantize(Decimal('0.0001')), 'inr_at_book_rate': at_book, 'inr_at_rate': at_today,
            'gain': gain, 'pending_fc': q(fc), 'pending_inr': q(inr)}
