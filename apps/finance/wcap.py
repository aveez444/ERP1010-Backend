# apps/finance/wcap.py
"""
Working-capital optimiser.

Measures the cash conversion cycle (days sales outstanding + days inventory − days payables)
over the last 90 days, then ranks concrete actions by the cash each one frees:

  collect overdue       customers past their terms, biggest first
  bring DSO to terms    what collecting on terms would release
  stop paying early     suppliers we pay well before the due date (never MSME past 45 days)
  pay MSME first        dues older than 45 days — the tax cost of not paying (section 43B(h))
  use idle cash on OD   money sitting in a current account while an overdraft charges interest
  tighten long terms    customers on much longer credit than everyone else
  too much stock        inventory days above two months
  missing credit limits big customers with no limit set
"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from . import reports
from .behaviour import payment_behaviour
from .models import Ledger, LedgerEntry, LedgerKind, Nature, Voucher, VoucherStatus, VoucherType

ZERO = Decimal('0')
OD_RATE = Decimal('0.10')          # typical overdraft interest a year
TAX_RATE = Decimal('0.2517')       # company tax incl. surcharge & cess (new regime)


def _m(v):
    return Decimal(v).quantize(Decimal('0.01'))


def _days(balance, flow_90):
    return round(float(balance) / (float(flow_90) / 90)) if flow_90 and flow_90 > 0 else None


def optimiser(tenant):
    from .insights import _group_codes
    from .services import compute_balances
    today = timezone.localdate()
    since = today - timedelta(days=90)
    ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    bal = compute_balances(tenant, today, today, ledgers)
    codes = _group_codes(tenant)

    def vsum(vtype):
        return (Voucher.objects.filter(tenant=tenant, voucher_type=vtype, status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                       voucher_date__gt=since, voucher_date__lte=today).aggregate(s=Sum('amount'))['s'] or ZERO)

    sales_90, purchases_90 = vsum(VoucherType.SALES), vsum(VoucherType.PURCHASE)
    cogs_ids = [l.id for l in ledgers if l.nature == Nature.EXPENSE and l.group.affects_gross_profit]
    c = LedgerEntry.objects.filter(tenant=tenant, ledger_id__in=cogs_ids, entry_date__gt=since, entry_date__lte=today).aggregate(
        dr=Sum('debit'), cr=Sum('credit'))
    cogs_90 = (c['dr'] or ZERO) - (c['cr'] or ZERO)
    receivable = sum((bal[l.id]['closing'] for l in ledgers if l.kind == LedgerKind.CUSTOMER and bal[l.id]['closing'] > 0), ZERO)
    payable = -sum((bal[l.id]['closing'] for l in ledgers if l.kind == LedgerKind.VENDOR and bal[l.id]['closing'] < 0), ZERO)
    stock = sum((bal[l.id]['closing'] for l in ledgers if 'STOCK_IN_HAND' in codes.get(l.group_id, set())), ZERO)
    dso, dpo, dio = _days(receivable, sales_90), _days(payable, purchases_90), _days(stock, cogs_90)
    ccc = (dso or 0) + (dio or 0) - (dpo or 0) if dso is not None or dpo is not None else None
    daily_sales = sales_90 / 90
    daily_purchases = purchases_90 / 90

    customers = [l for l in ledgers if l.kind == LedgerKind.CUSTOMER and bal[l.id]['closing'] > 0]
    weighted_terms = (sum((Decimal(l.credit_days) * bal[l.id]['closing'] for l in customers), ZERO) / receivable) if receivable else ZERO
    terms_c = round(float(weighted_terms)) if receivable else 30
    vendors = [l for l in ledgers if l.kind == LedgerKind.VENDOR and bal[l.id]['closing'] < 0]
    terms_v = round(float(sum((Decimal(l.credit_days) * -bal[l.id]['closing'] for l in vendors), ZERO) / payable)) if payable else 30

    actions = []

    def act(kind, title, detail, impact, priority, **extra):
        actions.append({'kind': kind, 'title': title, 'detail': detail, 'impact': _m(impact), 'priority': priority, **extra})

    recv = reports.outstanding(tenant, 'receivable', today)
    overdue = [(p, Decimal(p['overdue'])) for p in recv['parties'] if Decimal(p['overdue']) > 0]
    overdue.sort(key=lambda x: -x[1])
    if overdue:
        top = overdue[:5]
        act('collect', f'Collect {sum((o for _, o in overdue), ZERO):,.0f} of overdue customer money',
            'Biggest: ' + ', '.join(f'{p["name"]} (₹{o:,.0f})' for p, o in top) + '. Send reminders from Collections.',
            sum((o for _, o in overdue), ZERO), 1, path='collections', parties=[p['ledger_id'] for p, _ in top])
    if dso is not None and dso > terms_c + 5 and daily_sales > 0:
        release = Decimal(dso - terms_c) * daily_sales
        act('dso', f'Bring collection time from {dso} to {terms_c} days',
            f'Customers take {dso} days on average against {terms_c}-day terms. Collecting on terms frees this much cash for good.',
            release, 2)

    pay_b = payment_behaviour(tenant, 'payable')
    names = {l.id: l for l in vendors + [l for l in ledgers if l.kind == LedgerKind.VENDOR]}
    early = [(names[k], v) for k, v in pay_b.items() if k != '_all' and k in names and v['avg_delay'] < -3 and not names[k].is_msme]
    if early:
        early.sort(key=lambda x: x[1]['avg_delay'])
        kept = sum((Decimal(str(-b['avg_delay'])) * b['settled'] / Decimal(365) for _, b in early), ZERO)
        act('pay_on_due', 'Pay suppliers on the due date, not early',
            'You pay ' + ', '.join(f'{l.name} {-b["avg_delay"]:.0f} days early' for l, b in early[:4])
            + '. Paying on the due date keeps this much more cash in the bank on an average day.', kept, 3,
            parties=[str(l.id) for l, _ in early[:4]])

    pay = reports.outstanding(tenant, 'payable', today)
    msme_ids = {str(l.id) for l in ledgers if l.is_msme}
    msme_late = sum((b['pending'] for p in pay['parties'] if p['ledger_id'] in msme_ids for b in p['bills']
                     if (today - (b['bill_date'] or today)).days > 45), ZERO)
    if msme_late:
        act('msme', f'Pay MSME suppliers ₹{msme_late:,.0f} older than 45 days',
            'Unpaid MSME bills past 45 days are not allowed as an expense this year (section 43B(h)); the tax cost is shown. '
            'Pay these before anything else.', msme_late * TAX_RATE, 0, path='reports/outstanding?kind=payable')

    od = [l for l in ledgers if l.kind == LedgerKind.BANK and 'BANK_OD' in codes.get(l.group_id, set()) and bal[l.id]['closing'] < 0]
    positive = sum((bal[l.id]['closing'] for l in ledgers if l.kind in (LedgerKind.BANK, LedgerKind.CASH)
                    and 'BANK_OD' not in codes.get(l.group_id, set()) and bal[l.id]['closing'] > 0), ZERO)
    if od:
        od_used = -sum((bal[l.id]['closing'] for l in od), ZERO)
        buffer = (purchases_90 / 3) * Decimal('0.5')       # keep half a month of purchases as a cushion
        idle = min(max(positive - buffer, ZERO), od_used)
        if idle > 10000:
            act('od', f'Move ₹{idle:,.0f} of idle cash into the overdraft',
                f'{", ".join(l.name for l in od)} is drawn ₹{od_used:,.0f} while current accounts hold ₹{positive:,.0f}. '
                'Parking the spare cash in the OD saves interest (about 10% a year, shown per year).', idle * OD_RATE, 4)

    long_terms = sorted((l for l in customers if l.credit_days > terms_c + 15 and bal[l.id]['closing'] > receivable * Decimal('0.05')),
                        key=lambda l: -bal[l.id]['closing'])
    if long_terms and daily_sales > 0:
        gain = sum((Decimal(l.credit_days - terms_c) * bal[l.id]['closing'] / Decimal(max(l.credit_days, 1)) for l in long_terms[:4]), ZERO)
        act('terms', 'Shorten the longest customer credit terms',
            ', '.join(f'{l.name} ({l.credit_days} days)' for l in long_terms[:4]) + f' get far more credit than the usual {terms_c} days.',
            gain, 5, parties=[str(l.id) for l in long_terms[:4]])

    if dio and dio > 60 and cogs_90 > 0:
        act('stock', f'Stock covers {dio} days of sales',
            'Holding more than two months of stock ties up cash. Target 45 days.', Decimal(dio - 45) * cogs_90 / 90, 6)

    no_limit = sorted((l for l in customers if l.credit_limit is None and bal[l.id]['closing'] > receivable * Decimal('0.1')),
                      key=lambda l: -bal[l.id]['closing'])
    if no_limit:
        act('limits', f'Set credit limits for {len(no_limit)} big customer(s)',
            ', '.join(l.name for l in no_limit[:4]) + ' owe the most and have no limit. A limit stops the balance growing unnoticed.',
            ZERO, 7, path='collections', parties=[str(l.id) for l in no_limit[:4]])

    actions.sort(key=lambda a: (a['priority'], -a['impact']))
    points, m = [], today.replace(day=1)
    for _ in range(5):
        points.insert(0, m - timedelta(days=1))           # the last five month-ends …
        m = (m - timedelta(days=1)).replace(day=1)
    points.append(today)                                  # … and today
    all_customers = [l for l in ledgers if l.kind == LedgerKind.CUSTOMER]
    trend = []
    for d in points:
        s90 = (Voucher.objects.filter(tenant=tenant, voucher_type=VoucherType.SALES, status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                      voucher_date__gt=d - timedelta(days=90), voucher_date__lte=d).aggregate(s=Sum('amount'))['s'] or ZERO)
        pb = compute_balances(tenant, d, d, all_customers)
        r = sum((b['closing'] for b in pb.values() if b['closing'] > 0), ZERO)
        trend.append({'month': d.strftime('%b %y') if d != today else 'Today', 'date': d, 'dso': _days(r, s90)})
    impact = {a['kind']: a['impact'] for a in actions}
    # collecting overdue and bringing DSO to terms overlap, so count the larger of the two once
    total = max(impact.get('collect', ZERO), impact.get('dso', ZERO)) + impact.get('pay_on_due', ZERO)
    return {
        'as_of': today, 'dso': dso, 'dpo': dpo, 'dio': dio, 'ccc': ccc, 'customer_terms': terms_c, 'supplier_terms': terms_v,
        'receivable': _m(receivable), 'payable': _m(payable), 'stock': _m(stock),
        'working_capital': _m(receivable + stock - payable),
        'daily_sales': _m(daily_sales), 'daily_purchases': _m(daily_purchases), 'daily_cogs': _m(cogs_90 / 90),
        'actions': actions, 'total_impact': _m(total),
        'dso_trend': trend,
    }
