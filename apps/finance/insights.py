# apps/finance/insights.py
"""
Finance Command Centre — everything the dashboard shows, computed live from the
posted ledger. Read-only: nothing here writes data.

On top of the plain balances in reports.dashboard() it adds the things most
accounting systems leave to spreadsheets:

  • ratios        working capital, current / quick ratio, DSO, DPO, margins, cash runway
  • cash forecast 13 weeks ahead from bill due dates, weighted by how likely an
                  overdue bill is to be collected, plus the recurring spend run-rate
  • guardian      forensic checks on every posted voucher: duplicates, repeated
                  supplier bill numbers, outliers, Sunday/back-dated postings,
                  round-sum payments, wrong-side party balances, Benford's law
  • books health  a close-readiness score built from checks a CA would run
  • compliance    upcoming Indian statutory due dates with the amounts from the books
  • briefing      a short plain-English summary of what needs attention
"""

import math
import statistics
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import (
    AccountGroup, AccountingPeriod, FinanceAuditLog, Ledger, LedgerEntry, LedgerKind, Nature,
    PeriodStatus, TaxType, Voucher, VoucherLine, VoucherStatus, VoucherType,
)
from . import reports
from .services import PL_NATURES, ZERO, compute_balances, fy_start_for, get_financial_year, get_settings, money

CASH_BANK = (LedgerKind.CASH, LedgerKind.BANK)
PARTY = (LedgerKind.CUSTOMER, LedgerKind.VENDOR)

# Chance an unpaid bill is actually collected, by how late it already is.
COLLECTION_PROBABILITY = {
    'not_due': Decimal('0.95'), 'd0_30': Decimal('0.85'), 'd31_60': Decimal('0.70'),
    'd61_90': Decimal('0.50'), 'd90_plus': Decimal('0.25'),
}

SEVERITY_ORDER = {'critical': 0, 'serious': 1, 'warning': 2, 'info': 3}


def _f(value):
    """Decimal → float for ratios (JSON-friendly, never used for money)."""
    return float(value) if value is not None else None


def _pct(part, whole):
    return round(_f(part) / _f(whole) * 100, 1) if whole else None


def _month_start(d, back=0):
    y, m = d.year, d.month - back
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, 1)


def _next_month(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def _user(u):
    return (u.get_full_name() or u.username) if u else 'System'


# ─────────────────────────────────────────────────────────────────────────────
# Group ancestry — which reserved groups a ledger sits under
# ─────────────────────────────────────────────────────────────────────────────

def _group_codes(tenant):
    """{group_id: set of system_codes on the path to the root}."""
    groups = {g.id: g for g in AccountGroup.objects.filter(tenant=tenant)}
    cache = {}

    def codes(gid, guard=0):
        if gid in cache:
            return cache[gid]
        g = groups.get(gid)
        if not g or guard > 20:
            return set()
        out = ({g.system_code} if g.system_code else set()) | codes(g.parent_id, guard + 1)
        cache[gid] = out
        return out

    return {gid: codes(gid) for gid in groups}


# ─────────────────────────────────────────────────────────────────────────────
# Main entry
# ─────────────────────────────────────────────────────────────────────────────

def _safe(fn, default=None):
    try:
        return fn()
    except Exception:                                    # a side panel must never break the dashboard
        return default


def budgets_summary(tenant):
    from .budgets import dashboard_summary
    return dashboard_summary(tenant)


def schedules_upcoming(tenant, days):
    from .schedules import upcoming
    return upcoming(tenant, days)


def bank_status(tenant):
    from .banking import summary
    return summary(tenant)


def guardian2_enhance(tenant, guardian, today, fy_start):
    from .guardian import enhance
    return enhance(tenant, guardian, today, fy_start)


def command_centre(tenant):
    base = reports.dashboard(tenant)
    if not base['is_initialized']:
        return base

    today = timezone.localdate()
    fy = get_financial_year(tenant, today, required=False)
    fy_start = fy.start_date if fy else fy_start_for(today)
    days_elapsed = (today - fy_start).days + 1

    ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    by_id = {l.id: l for l in ledgers}
    codes = _group_codes(tenant)
    bal = compute_balances(tenant, fy_start, today, ledgers)
    cash_ids = [l.id for l in ledgers if l.kind in CASH_BANK]

    def closing(pred):
        return sum((bal[l.id]['closing'] for l in ledgers if pred(l)), ZERO)

    def under(code):
        return lambda l: code in codes.get(l.group_id, set())

    # ── profitability ────────────────────────────────────────────────────────
    def pl_amount(l):
        b = bal[l.id]
        return (b['credit'] - b['debit']) if l.nature == Nature.INCOME else (b['debit'] - b['credit'])

    trading_income = sum((pl_amount(l) for l in ledgers if l.nature == Nature.INCOME and l.group.affects_gross_profit), ZERO)
    trading_expense = sum((pl_amount(l) for l in ledgers if l.nature == Nature.EXPENSE and l.group.affects_gross_profit), ZERO)
    income = Decimal(base['income'])
    net_profit = Decimal(base['net_profit'])
    gross_profit = trading_income - trading_expense

    # ── liquidity ────────────────────────────────────────────────────────────
    current_assets = closing(under('CURRENT_ASSETS'))
    stock = closing(under('STOCK_IN_HAND'))
    current_liabilities = -closing(lambda l: under('CURRENT_LIABILITIES')(l) or under('BANK_OD')(l))
    receivable, payable = Decimal(base['receivable']), Decimal(base['payable'])
    total_cash = Decimal(base['total_cash_bank'])

    dso = round(_f(receivable) / (_f(trading_income) / days_elapsed)) if trading_income > 0 else None
    dpo = round(_f(payable) / (_f(trading_expense) / days_elapsed)) if trading_expense > 0 else None

    # ── cash movement (excluding transfers between our own cash/bank accounts) ─
    cash_entries = LedgerEntry.objects.filter(tenant=tenant, ledger_id__in=cash_ids).exclude(voucher__voucher_type=VoucherType.CONTRA)
    burn_from = _month_start(today, 3)
    burn_to = _month_start(today) - timedelta(days=1)
    last3 = cash_entries.filter(entry_date__gte=burn_from, entry_date__lte=burn_to).aggregate(i=Sum('debit'), o=Sum('credit'))
    avg_out = (last3['o'] or ZERO) / 3
    avg_net = ((last3['i'] or ZERO) - (last3['o'] or ZERO)) / 3
    runway = round(_f(total_cash / -avg_net), 1) if avg_net < 0 and total_cash > 0 else None
    mtd = cash_entries.filter(entry_date__gte=today.replace(day=1), entry_date__lte=today).aggregate(i=Sum('debit'), o=Sum('credit'))

    ratios = {
        'gross_profit': money(gross_profit), 'trading_income': money(trading_income),
        'gross_margin': _pct(gross_profit, trading_income), 'net_margin': _pct(net_profit, income),
        'current_assets': money(current_assets), 'current_liabilities': money(current_liabilities),
        'working_capital': money(current_assets - current_liabilities),
        'current_ratio': round(_f(current_assets / current_liabilities), 2) if current_liabilities > 0 else None,
        'quick_ratio': round(_f((current_assets - stock) / current_liabilities), 2) if current_liabilities > 0 else None,
        'dso': dso, 'dpo': dpo,
        'avg_monthly_outflow': money(avg_out), 'avg_monthly_net': money(avg_net), 'runway_months': runway,
        'cash_in_mtd': money(mtd['i'] or ZERO), 'cash_out_mtd': money(mtd['o'] or ZERO),
    }

    trend = _monthly_trend(tenant, today)
    comparisons = _comparisons(tenant, today, ledgers, trend)
    cash_series = _cash_series(tenant, today, [by_id[i] for i in cash_ids])
    recv = reports.outstanding(tenant, 'receivable', today)
    pay = reports.outstanding(tenant, 'payable', today)
    forecast = _forecast(tenant, today, total_cash, recv, pay, cash_ids)
    guardian = _guardian(tenant, today, fy_start, ledgers, bal, codes)
    guardian = _safe(lambda: guardian2_enhance(tenant, guardian, today, fy_start), guardian)
    health = _health(tenant, today, ledgers, bal, codes, recv, guardian)
    compliance = _compliance(tenant, today, ledgers, bal)

    data = {
        **base,
        'company_state': get_settings(tenant).company_state,
        'fy_start': fy_start, 'days_elapsed': days_elapsed,
        'ratios': ratios,
        'comparisons': comparisons,
        'monthly_trend_12': trend,
        'cash_series': cash_series,
        'forecast': forecast,
        'ageing': {
            'receivable': {'summary': recv['summary'], 'top': _top_parties(recv)},
            'payable': {'summary': pay['summary'], 'top': _top_parties(pay)},
        },
        'expense_mix': _expense_mix(ledgers, bal),
        'income_mix': _income_mix(ledgers, bal),
        'concentration': _concentration(tenant, fy_start, today),
        'guardian': guardian,
        'health': health,
        'compliance': compliance,
        'pipeline': _pipeline(tenant, today),
        'transactions': _transactions(tenant),
        'activity': _activity(tenant),
        'heatmap': _heatmap(tenant, today),
        'budget': _safe(lambda: budgets_summary(tenant)),
        'upcoming_schedules': _safe(lambda: schedules_upcoming(tenant, 30)[:6], []),
        'banks': _safe(lambda: bank_status(tenant), []),
    }
    data['briefing'] = _briefing(data)
    return data


# ─────────────────────────────────────────────────────────────────────────────
# Trends & comparisons
# ─────────────────────────────────────────────────────────────────────────────

def _monthly_trend(tenant, today, months=12):
    start = _month_start(today, months - 1)
    rows = (LedgerEntry.objects.filter(tenant=tenant, entry_date__gte=start, entry_date__lte=today, ledger__nature__in=PL_NATURES)
            .values('entry_date__year', 'entry_date__month', 'ledger__nature')
            .annotate(dr=Sum('debit'), cr=Sum('credit')))
    buckets = defaultdict(lambda: {'income': ZERO, 'expense': ZERO})
    for r in rows:
        key = (r['entry_date__year'], r['entry_date__month'])
        if r['ledger__nature'] == Nature.INCOME:
            buckets[key]['income'] += (r['cr'] or ZERO) - (r['dr'] or ZERO)
        else:
            buckets[key]['expense'] += (r['dr'] or ZERO) - (r['cr'] or ZERO)
    out, cursor = [], start
    while cursor <= today:
        b = buckets[(cursor.year, cursor.month)]
        out.append({'key': cursor.strftime('%Y-%m'), 'month': cursor.strftime('%b %y'),
                    'income': money(b['income']), 'expense': money(b['expense']),
                    'profit': money(b['income'] - b['expense'])})
        cursor = _next_month(cursor)
    return out


def _pl_between(tenant, start, end):
    rows = (LedgerEntry.objects.filter(tenant=tenant, entry_date__gte=start, entry_date__lte=end, ledger__nature__in=PL_NATURES)
            .values('ledger__nature').annotate(dr=Sum('debit'), cr=Sum('credit')))
    out = {'income': ZERO, 'expense': ZERO}
    for r in rows:
        if r['ledger__nature'] == Nature.INCOME:
            out['income'] += (r['cr'] or ZERO) - (r['dr'] or ZERO)
        else:
            out['expense'] += (r['dr'] or ZERO) - (r['cr'] or ZERO)
    return out


def _comparisons(tenant, today, ledgers, trend):
    """Month-to-date vs the same number of days last month, and balances vs 30 days ago."""
    this_start = today.replace(day=1)
    last_start = _month_start(today, 1)
    last_end_full = this_start - timedelta(days=1)
    last_same_day = min(last_start + timedelta(days=today.day - 1), last_end_full)
    now = _pl_between(tenant, this_start, today)
    before = _pl_between(tenant, last_start, last_same_day)

    d30 = today - timedelta(days=30)
    watched = [l for l in ledgers if l.kind in CASH_BANK + PARTY]
    then = compute_balances(tenant, d30, d30, watched)
    cash_then = sum((then[l.id]['closing'] for l in watched if l.kind in CASH_BANK), ZERO)
    recv_then = sum((then[l.id]['closing'] for l in watched if l.kind in PARTY and then[l.id]['closing'] > 0), ZERO)
    pay_then = -sum((then[l.id]['closing'] for l in watched if l.kind in PARTY and then[l.id]['closing'] < 0), ZERO)

    def change(a, b):
        return round((_f(a) - _f(b)) / abs(_f(b)) * 100, 1) if b else None

    return {
        'mtd_income': money(now['income']), 'mtd_expense': money(now['expense']),
        'mtd_profit': money(now['income'] - now['expense']),
        'prev_mtd_income': money(before['income']), 'prev_mtd_expense': money(before['expense']),
        'income_change': change(now['income'], before['income']),
        'expense_change': change(now['expense'], before['expense']),
        'cash_30d_ago': money(cash_then), 'receivable_30d_ago': money(recv_then), 'payable_30d_ago': money(pay_then),
    }


def _cash_series(tenant, today, cash_ledgers, days=90):
    """Daily combined cash + bank balance for the last `days` days."""
    if not cash_ledgers:
        return []
    start = today - timedelta(days=days - 1)
    opening = sum((b['opening'] for b in compute_balances(tenant, start, start, cash_ledgers).values()), ZERO)
    daily = dict(LedgerEntry.objects.filter(tenant=tenant, ledger__in=cash_ledgers, entry_date__gte=start, entry_date__lte=today)
                 .values_list('entry_date').annotate(net=Sum('debit') - Sum('credit')))
    out, running = [], opening
    for i in range(days):
        d = start + timedelta(days=i)
        running += daily.get(d) or ZERO
        out.append({'date': d, 'balance': money(running)})
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 13-week probability-weighted cash forecast
# ─────────────────────────────────────────────────────────────────────────────

def _forecast(tenant, today, opening_cash, recv, pay, cash_ids, weeks=13):
    week0 = today - timedelta(days=today.weekday())  # Monday of this week
    slots = [{'week_start': week0 + timedelta(weeks=i), 'inflow': ZERO, 'outflow': ZERO, 'recurring': ZERO,
              'overdue_in': ZERO, 'overdue_out': ZERO} for i in range(weeks)]

    def slot_for(due):
        idx = (due - week0).days // 7 if due else 0
        return max(0, idx)

    for party in recv['parties']:
        for bill in party['bills']:
            due = bill['due_date'] or bill['bill_date']
            idx = slot_for(due)
            if idx >= weeks:
                continue
            expected = bill['pending'] * COLLECTION_PROBABILITY[bill['bucket']]
            slots[idx]['inflow'] += expected
            if bill['days_overdue'] > 0:
                slots[idx]['overdue_in'] += expected
    for party in pay['parties']:
        for bill in party['bills']:
            due = bill['due_date'] or bill['bill_date']
            idx = slot_for(due)
            if idx >= weeks:
                continue
            slots[idx]['outflow'] += bill['pending']
            if bill['days_overdue'] > 0:
                slots[idx]['overdue_out'] += bill['pending']

    # Recurring spend not tied to a supplier bill (salary, rent, bank charges …): last 90 days' average per week.
    since = today - timedelta(days=90)
    recurring_total = (LedgerEntry.objects.filter(
        tenant=tenant, ledger_id__in=cash_ids, entry_date__gt=since, entry_date__lte=today, credit__gt=0,
        voucher__voucher_type__in=[VoucherType.PAYMENT, VoucherType.EXPENSE], voucher__reversal_of__isnull=True,
        voucher__status=VoucherStatus.POSTED,
    ).filter(Q(voucher__party_ledger__isnull=True) | Q(voucher__voucher_type=VoucherType.EXPENSE))
        .aggregate(s=Sum('credit'))['s'] or ZERO)
    weekly_recurring = money(recurring_total / Decimal('12.86'))  # 90 days ≈ 12.86 weeks

    running, low, low_week = opening_cash, opening_cash, None
    out = []
    for i, s in enumerate(slots):
        s['recurring'] = weekly_recurring
        running += s['inflow'] - s['outflow'] - s['recurring']
        if running < low:
            low, low_week = running, i
        out.append({
            'week': i + 1, 'week_start': s['week_start'], 'label': s['week_start'].strftime('%d %b'),
            'inflow': money(s['inflow']), 'outflow': money(s['outflow'] + s['recurring']),
            'bills_out': money(s['outflow']), 'recurring': money(s['recurring']),
            'overdue_in': money(s['overdue_in']), 'overdue_out': money(s['overdue_out']),
            'closing': money(running),
        })
    return {
        'opening': money(opening_cash), 'weeks': out, 'weekly_recurring': weekly_recurring,
        'total_in': money(sum((Decimal(w['inflow']) for w in out), ZERO)),
        'total_out': money(sum((Decimal(w['outflow']) for w in out), ZERO)),
        'ending': money(running), 'lowest': money(low),
        'lowest_week': out[low_week] if low_week is not None else None,
        'shortfall': low < 0,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Party ageing, concentration, mixes
# ─────────────────────────────────────────────────────────────────────────────

def _top_parties(report, n=5):
    return [{'ledger_id': p['ledger_id'], 'name': p['name'], 'total': p['total'], 'overdue': p['overdue'],
             'oldest_days': max((b['days_overdue'] for b in p['bills']), default=0)}
            for p in report['parties'][:n]]


def _mix(rows, n=6):
    rows = sorted((r for r in rows if r['amount'] > 0), key=lambda r: -r['amount'])
    head, tail = rows[:n], rows[n:]
    if tail:
        head.append({'id': None, 'name': f'Other ({len(tail)})', 'amount': sum((r['amount'] for r in tail), ZERO)})
    total = sum((r['amount'] for r in head), ZERO)
    return [{**r, 'amount': money(r['amount']), 'share': _pct(r['amount'], total)} for r in head]


def _expense_mix(ledgers, bal):
    return _mix([{'id': str(l.id), 'name': l.name, 'amount': bal[l.id]['debit'] - bal[l.id]['credit']}
                 for l in ledgers if l.nature == Nature.EXPENSE])


def _income_mix(ledgers, bal):
    return _mix([{'id': str(l.id), 'name': l.name, 'amount': bal[l.id]['credit'] - bal[l.id]['debit']}
                 for l in ledgers if l.nature == Nature.INCOME], n=4)


def _concentration(tenant, fy_start, today):
    """How dependent sales are on a few customers (share of this year's sales invoices)."""
    rows = list(Voucher.objects.filter(tenant=tenant, voucher_type=VoucherType.SALES, status=VoucherStatus.POSTED,
                                       voucher_date__gte=fy_start, voucher_date__lte=today, party_ledger__isnull=False)
                .values('party_ledger_id', 'party_ledger__name').annotate(total=Sum('amount')).order_by('-total'))
    total = sum((r['total'] for r in rows), ZERO)
    top = [{'ledger_id': str(r['party_ledger_id']), 'name': r['party_ledger__name'], 'amount': money(r['total']),
            'share': _pct(r['total'], total)} for r in rows[:5]]
    top3 = sum((r['total'] for r in rows[:3]), ZERO)
    return {'customers': len(rows), 'total_sales': money(total), 'top': top, 'top3_share': _pct(top3, total)}


# ─────────────────────────────────────────────────────────────────────────────
# Guardian — forensic checks on posted vouchers
# ─────────────────────────────────────────────────────────────────────────────

BENFORD = [math.log10(1 + 1 / d) for d in range(1, 10)]


def _benford(amounts):
    digits = [int(str(a).lstrip('0.')[0]) for a in amounts if a >= 10]
    n = len(digits)
    counts = Counter(digits)
    actual = [counts.get(d, 0) / n if n else 0 for d in range(1, 10)]
    mad = sum(abs(a - e) for a, e in zip(actual, BENFORD)) / 9 if n else None
    # Nigrini's first-digit thresholds
    if mad is None:
        verdict = 'none'
    elif mad < 0.006:
        verdict = 'close'
    elif mad < 0.012:
        verdict = 'acceptable'
    elif mad < 0.015:
        verdict = 'marginal'
    else:
        verdict = 'nonconforming'
    return {
        'sample': n, 'mad': round(mad, 4) if mad is not None else None, 'verdict': verdict,
        'reliable': n >= 100,
        'digits': [{'digit': d, 'actual': round(actual[d - 1] * 100, 1), 'expected': round(BENFORD[d - 1] * 100, 1)} for d in range(1, 10)],
    }


def _guardian(tenant, today, fy_start, ledgers, bal, codes):
    findings = []

    def add(severity, kind, title, detail, voucher=None, ledger=None):
        findings.append({
            'severity': severity, 'kind': kind, 'title': title, 'detail': detail,
            'voucher_id': str(voucher.id) if voucher else None,
            'voucher_number': voucher.voucher_number if voucher else None,
            'ledger_id': str(ledger.id) if ledger else None,
        })

    vouchers = list(Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                           voucher_date__gte=fy_start, voucher_date__lte=today)
                    .select_related('party_ledger').order_by('voucher_date', 'posted_at'))

    # 1. Possible duplicates: same type, party and amount within 7 days.
    seen = defaultdict(list)
    for v in vouchers:
        if v.party_ledger_id and v.amount > 0:
            key = (v.voucher_type, v.party_ledger_id, v.amount)
            for prev in seen[key]:
                if (v.voucher_date - prev.voucher_date).days <= 7:
                    add('serious', 'duplicate', f'Possible duplicate {v.get_voucher_type_display().lower()}',
                        f'{v.voucher_number} and {prev.voucher_number}: same party ({v.party_ledger.name}) and same amount '
                        f'₹{v.amount:,.2f} within {(v.voucher_date - prev.voucher_date).days} day(s).', v)
                    break
            seen[key].append(v)

    # 2. Same supplier bill number booked twice.
    bills = defaultdict(list)
    for v in vouchers:
        if v.voucher_type in (VoucherType.PURCHASE, VoucherType.EXPENSE) and v.reference_number and v.party_ledger_id:
            bills[(v.party_ledger_id, v.reference_number.strip().lower())].append(v)
    for group in bills.values():
        if len(group) > 1:
            v = group[-1]
            add('critical', 'duplicate_bill', 'Supplier bill booked twice',
                f'Bill "{v.reference_number}" from {v.party_ledger.name} appears in '
                f'{", ".join(x.voucher_number for x in group)}.', v)

    # 3. Statistical outliers per voucher type (robust: median + MAD).
    by_type = defaultdict(list)
    for v in vouchers:
        by_type[v.voucher_type].append(v)
    for vtype, items in by_type.items():
        amounts = [float(v.amount) for v in items]
        if len(amounts) < 8:
            continue
        med = statistics.median(amounts)
        mad = statistics.median(abs(a - med) for a in amounts) * 1.4826
        if med <= 0 or mad <= 0:
            continue
        outliers = sorted((v for v in items if float(v.amount) > med + 6 * mad and float(v.amount) > 3 * med),
                          key=lambda v: -v.amount)[:3]
        for v in outliers:
            add('warning', 'outlier', f'Unusually large {v.get_voucher_type_display().lower()}',
                f'{v.voucher_number} for ₹{v.amount:,.2f} is {float(v.amount) / med:.0f}× the usual '
                f'{v.get_voucher_type_display().lower()} (median ₹{med:,.0f}). Check it is genuine.', v)

    # 4. Back-dated postings (entered more than 30 days after the voucher date).
    lag = lambda v: (timezone.localtime(v.posted_at).date() - v.voucher_date).days
    backdated = sorted((v for v in vouchers if v.posted_at and lag(v) > 30), key=lambda v: -lag(v))
    if backdated:
        worst = backdated[0]
        add('warning', 'backdated', f'{len(backdated)} back-dated entr{"ies" if len(backdated) != 1 else "y"}',
            f'Posted more than 30 days after their voucher date — the worst is {worst.voucher_number}, dated '
            f'{worst.voucher_date:%d %b %Y} and posted {lag(worst)} days later. Lock finished months to stop this.', worst)

    # 5. Sunday postings.
    sundays = [v for v in vouchers if v.voucher_date.weekday() == 6]
    if sundays:
        add('info', 'sunday', f'{len(sundays)} voucher{"s" if len(sundays) != 1 else ""} dated on a Sunday',
            'Worth a glance — ' + ', '.join(v.voucher_number for v in sundays[:4]) + ('…' if len(sundays) > 4 else '') + '.', sundays[0])

    # 6. Large round-sum payments (a classic audit red flag).
    rounds = [v for v in vouchers if v.voucher_type == VoucherType.PAYMENT and v.amount >= 100000 and v.amount % 10000 == 0]
    if rounds:
        add('info', 'round_sum', f'{len(rounds)} large round-sum payment{"s" if len(rounds) != 1 else ""}',
            'Payments like ' + ', '.join(f'{v.voucher_number} (₹{v.amount:,.0f})' for v in rounds[:3])
            + ' — make sure each has a bill or agreement behind it.', rounds[0])

    # 7. Party balances on the wrong side.
    for l in ledgers:
        c = bal[l.id]['closing']
        if l.kind == LedgerKind.CUSTOMER and c < -1:
            add('warning', 'wrong_side', 'Customer with a credit balance',
                f'{l.name} shows ₹{-c:,.2f} Cr — an advance or over-payment. Adjust it against the next invoice or refund it.', ledger=l)
        elif l.kind == LedgerKind.VENDOR and c > 1:
            add('warning', 'wrong_side', 'Supplier with a debit balance',
                f'{l.name} shows ₹{c:,.2f} Dr — an advance paid or an extra payment. Adjust it against the next bill.', ledger=l)
        elif l.kind == LedgerKind.CASH and c < 0:
            add('critical', 'negative_cash', 'Cash balance is negative', f'{l.name} is ₹{-c:,.2f} below zero — physically impossible.', ledger=l)

    # 8. Suspense account not cleared.
    for l in ledgers:
        if 'SUSPENSE' in codes.get(l.group_id, set()) and bal[l.id]['closing'] != 0:
            add('serious', 'suspense', 'Suspense account not cleared',
                f'{l.name} holds ₹{abs(bal[l.id]["closing"]):,.2f}. Move it to the right ledger before closing the month.', ledger=l)

    findings.sort(key=lambda f: SEVERITY_ORDER[f['severity']])
    counts = Counter(f['severity'] for f in findings)
    return {
        'scanned': len(vouchers),
        'counts': {k: counts.get(k, 0) for k in SEVERITY_ORDER},
        'findings': findings,
        'benford': _benford([v.amount for v in vouchers]),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Books health / close readiness
# ─────────────────────────────────────────────────────────────────────────────

def _health(tenant, today, ledgers, bal, codes, recv, guardian):
    checks = []

    def check(key, label, ok, weight, detail, partial=None):
        score = weight if ok else (round(weight * partial) if partial is not None else 0)
        checks.append({'key': key, 'label': label, 'ok': ok, 'weight': weight, 'score': score, 'detail': detail})

    diff = sum((b['closing'] for b in bal.values()), ZERO)
    check('tb', 'Trial balance tallies', abs(diff) < 1, 15,
          'Debits equal credits.' if abs(diff) < 1 else f'Out by ₹{abs(diff):,.2f} — usually an opening balance mismatch.')

    suspense = sum((abs(bal[l.id]['closing']) for l in ledgers if 'SUSPENSE' in codes.get(l.group_id, set())), ZERO)
    check('suspense', 'Suspense account is clear', suspense == 0, 10,
          'Nothing parked in Suspense.' if suspense == 0 else f'₹{suspense:,.2f} still parked in Suspense.')

    pending = Voucher.objects.filter(tenant=tenant, status=VoucherStatus.PENDING_APPROVAL).count()
    check('approvals', 'No vouchers waiting for approval', pending == 0, 10,
          'Approval queue is empty.' if pending == 0 else f'{pending} voucher(s) waiting for a manager.', partial=0.4 if pending <= 3 else 0)

    stale = Voucher.objects.filter(tenant=tenant, status__in=[VoucherStatus.DRAFT, VoucherStatus.REJECTED],
                                   created_at__date__lt=today - timedelta(days=7)).count()
    check('drafts', 'No stale drafts (older than 7 days)', stale == 0, 5,
          'All drafts are recent.' if stale == 0 else f'{stale} draft/rejected voucher(s) older than a week — post or delete them.')

    open_old = AccountingPeriod.objects.filter(financial_year__tenant=tenant, status=PeriodStatus.OPEN,
                                               end_date__lt=today - timedelta(days=10)).count()
    check('periods', 'Past months are locked', open_old == 0, 15,
          'Every finished month is closed.' if open_old == 0 else f'{open_old} finished month(s) still open to back-dated changes.',
          partial=0.5 if open_old <= 1 else 0)

    parties = [l for l in ledgers if l.kind in PARTY and l.is_active and (bal[l.id]['debit'] or bal[l.id]['credit'])]
    complete = [l for l in parties if l.gstin or l.pan]
    ratio = len(complete) / len(parties) if parties else 1
    check('kyc', 'Active parties have GSTIN / PAN', ratio >= 0.95, 10,
          f'{len(complete)} of {len(parties)} active parties have a GSTIN or PAN.', partial=ratio)

    total = Decimal(recv['summary']['total'])
    old = Decimal(recv['summary']['d90_plus'])
    share = _f(old / total) if total else 0
    check('ageing', 'Less than 10% of receivables over 90 days', share < 0.10, 15,
          f'{share * 100:.0f}% of receivables are more than 90 days overdue.', partial=max(0, 1 - share * 2))

    crit = guardian['counts']['critical'] + guardian['counts']['serious']
    check('guardian', 'No critical or serious Guardian findings', crit == 0, 10,
          'Guardian found nothing serious.' if crit == 0 else f'{crit} serious finding(s) to review.')

    from .banking import summary as bank_summary
    banks = [b for b in bank_summary(tenant) if b['uncleared_entries'] or b['reconciled_upto']]
    stale_banks = [b for b in banks if not b['reconciled_upto'] or (today - b['reconciled_upto']).days > 45]
    ratio_banks = 1 - len(stale_banks) / len(banks) if banks else 1
    check('bank', 'Bank accounts reconciled in the last 45 days', not stale_banks, 10,
          'Every bank account is reconciled.' if not stale_banks else
          f'{", ".join(b["name"] for b in stale_banks[:3])} not reconciled recently — import the statement.', partial=ratio_banks)

    score = sum(c['score'] for c in checks)
    grade = 'Excellent' if score >= 90 else 'Good' if score >= 75 else 'Needs attention' if score >= 55 else 'At risk'
    return {'score': score, 'grade': grade, 'checks': checks}


# ─────────────────────────────────────────────────────────────────────────────
# Compliance calendar (India)
# ─────────────────────────────────────────────────────────────────────────────

def _gst_ledger_ids(tenant, ledgers):
    """(output_ids, input_ids). Output (sales) GST ledgers carry a credit balance, input (purchase) ones a debit."""
    st = get_settings(tenant)
    out_ids = {st.output_cgst_ledger_id, st.output_sgst_ledger_id, st.output_igst_ledger_id} - {None}
    in_ids = {st.input_cgst_ledger_id, st.input_sgst_ledger_id, st.input_igst_ledger_id} - {None}
    gst = (TaxType.CGST, TaxType.SGST, TaxType.IGST, TaxType.CESS)
    for l in ledgers:
        if l.kind == LedgerKind.TAX and l.tax_type in gst and l.id not in out_ids | in_ids:
            (out_ids if 'output' in l.name.lower() else in_ids if 'input' in l.name.lower() else set()).add(l.id)
    return list(out_ids), list(in_ids)


def _movement(tenant, ids, start, end):
    r = LedgerEntry.objects.filter(tenant=tenant, ledger_id__in=ids, entry_date__gte=start, entry_date__lte=end).aggregate(dr=Sum('debit'), cr=Sum('credit'))
    return (r['dr'] or ZERO), (r['cr'] or ZERO)


def _compliance(tenant, today, ledgers, bal, horizon=75):
    out_ids, in_ids = _gst_ledger_ids(tenant, ledgers)
    tds_ids = [l.id for l in ledgers if l.kind == LedgerKind.TAX and l.tax_type == TaxType.TDS and l.nature == Nature.LIABILITY]

    items = []
    cursor = _month_start(today, 1)
    end = today + timedelta(days=horizon)
    while cursor <= end:
        period_start = cursor                              # the month the return is for
        period_end = _next_month(cursor) - timedelta(days=1)
        nxt = _next_month(cursor)
        label = cursor.strftime('%b %Y')

        out_dr, out_cr = _movement(tenant, out_ids, period_start, period_end)
        in_dr, in_cr = _movement(tenant, in_ids, period_start, period_end)
        output_tax = out_cr - out_dr
        input_tax = in_dr - in_cr
        net_gst = output_tax - input_tax
        tds_dr, tds_cr = _movement(tenant, tds_ids, period_start, period_end)

        tds_due = date(nxt.year, 4, 30) if cursor.month == 3 else nxt.replace(day=7)
        items += [
            {'date': tds_due, 'title': f'TDS deposit — {label}', 'form': 'Challan 281', 'category': 'TDS',
             'amount': money(max(tds_cr - tds_dr, ZERO)), 'note': 'TDS deducted during the month'},
            {'date': nxt.replace(day=11), 'title': f'GSTR-1 — {label}', 'form': 'GSTR-1', 'category': 'GST',
             'amount': money(output_tax), 'note': 'Sales return — output GST shown in the books'},
            {'date': nxt.replace(day=20), 'title': f'GSTR-3B & GST payment — {label}', 'form': 'GSTR-3B', 'category': 'GST',
             'amount': money(max(net_gst, ZERO)),
             'note': (f'Output ₹{output_tax:,.0f} − input credit ₹{input_tax:,.0f}' if net_gst >= 0
                      else f'Input credit exceeds output by ₹{-net_gst:,.0f} — carried forward')},
        ]
        cursor = nxt

    for y in (today.year, today.year + 1):
        for m, share in ((6, 15), (9, 45), (12, 75), (3, 100)):
            items.append({'date': date(y, m, 15), 'title': f'Advance tax — {share}% instalment', 'form': 'Challan 280',
                          'category': 'Income tax', 'amount': None, 'note': f'Cumulative {share}% of the year\'s estimated tax'})
        for m, d, q in ((7, 31, 'Q1'), (10, 31, 'Q2'), (1, 31, 'Q3'), (5, 31, 'Q4')):
            items.append({'date': date(y, m, d), 'title': f'TDS return — {q}', 'form': '24Q / 26Q', 'category': 'TDS',
                          'amount': None, 'note': 'Quarterly TDS statement'})

    upcoming = sorted((i for i in items if today - timedelta(days=5) <= i['date'] <= end), key=lambda i: i['date'])
    for i in upcoming:
        i['days_left'] = (i['date'] - today).days
    return upcoming[:8]


# ─────────────────────────────────────────────────────────────────────────────
# Workflow, transactions, activity
# ─────────────────────────────────────────────────────────────────────────────

def _pipeline(tenant, today):
    qs = Voucher.objects.filter(tenant=tenant)
    by_status = dict(qs.values_list('status').annotate(n=Count('id')))
    month = (qs.filter(status=VoucherStatus.POSTED, voucher_date__gte=today.replace(day=1), voucher_date__lte=today,
                       reversal_of__isnull=True)
             .values('voucher_type').annotate(n=Count('id'), total=Sum('amount')).order_by('-total'))
    oldest = qs.filter(status=VoucherStatus.PENDING_APPROVAL).order_by('submitted_at').first()
    return {
        'by_status': {s: by_status.get(s, 0) for s, _ in VoucherStatus.choices},
        'this_month': [{'voucher_type': r['voucher_type'], 'count': r['n'], 'amount': money(r['total'] or ZERO)} for r in month],
        'cancelled_this_month': qs.filter(status=VoucherStatus.CANCELLED, cancelled_at__date__gte=today.replace(day=1)).count(),
        'oldest_pending_days': (today - timezone.localtime(oldest.submitted_at).date()).days if oldest and oldest.submitted_at else None,
    }


def _transactions(tenant, n=25):
    vouchers = list(Voucher.objects.filter(tenant=tenant).exclude(status=VoucherStatus.DRAFT)
                    .select_related('party_ledger', 'created_by').order_by('-updated_at')[:n])
    lines = defaultdict(lambda: {'DR': [], 'CR': []})
    for vid, side, name in (VoucherLine.objects.filter(voucher__in=vouchers)
                            .order_by('line_no').values_list('voucher_id', 'side', 'ledger__name')):
        if name not in lines[vid][side]:
            lines[vid][side].append(name)

    def summary(names):
        return names[0] + (f' +{len(names) - 1}' if len(names) > 1 else '') if names else ''

    return [{
        'id': str(v.id), 'voucher_number': v.voucher_number or 'Unnumbered', 'voucher_type': v.voucher_type,
        'voucher_date': v.voucher_date, 'amount': v.amount, 'status': v.status,
        'party': v.party_ledger.name if v.party_ledger else '', 'narration': v.narration,
        'debit': summary(lines[v.id]['DR']), 'credit': summary(lines[v.id]['CR']),
        'by': _user(v.created_by), 'updated_at': v.updated_at, 'is_reversal': bool(v.reversal_of_id),
    } for v in vouchers]


def _activity(tenant, n=12):
    return [{
        'id': str(a.id), 'action': a.action, 'entity_type': a.entity_type, 'entity_id': a.entity_id,
        'label': a.entity_label, 'user': _user(a.user), 'at': a.created_at, 'details': a.details,
    } for a in FinanceAuditLog.objects.filter(tenant=tenant).select_related('user')[:n]]


def _heatmap(tenant, today, weeks=17):
    """Posted vouchers per day for the last `weeks` weeks (Monday-aligned)."""
    start = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    counts = dict(Voucher.objects.filter(tenant=tenant, status__in=[VoucherStatus.POSTED, VoucherStatus.CANCELLED],
                                         voucher_date__gte=start, voucher_date__lte=today)
                  .values_list('voucher_date').annotate(n=Count('id')))
    return {'start': start, 'days': [{'date': start + timedelta(days=i), 'count': counts.get(start + timedelta(days=i), 0)}
                                     for i in range((today - start).days + 1)]}


# ─────────────────────────────────────────────────────────────────────────────
# Plain-English briefing
# ─────────────────────────────────────────────────────────────────────────────

def _inr_short(v):
    v = Decimal(v)
    a = abs(v)
    s = '−' if v < 0 else ''
    if a >= 10_000_000:
        return f'{s}₹{a / 10_000_000:.2f} Cr'
    if a >= 100_000:
        return f'{s}₹{a / 100_000:.2f} L'
    return f'{s}₹{a:,.0f}'


def _briefing(d):
    out = []
    r, c, f, g = d['ratios'], d['comparisons'], d['forecast'], d['guardian']
    np_ = Decimal(d['net_profit'])

    if np_ >= 0:
        out.append({'tone': 'good', 'topic': 'profit', 'text': f'Profit this year is {_inr_short(np_)}'
                    + (f' — a {r["net_margin"]}% net margin.' if r['net_margin'] is not None else '.')})
    else:
        out.append({'tone': 'bad', 'topic': 'profit', 'text': f'The year is running at a loss of {_inr_short(-np_)}. '
                    'Check the biggest expense heads below.'})

    if c['income_change'] is not None:
        up = c['income_change'] >= 0
        out.append({'tone': 'good' if up else 'warn', 'topic': 'revenue',
                    'text': f'Income this month is {"up" if up else "down"} {abs(c["income_change"])}% on the same days last month '
                            f'({_inr_short(c["mtd_income"])} vs {_inr_short(c["prev_mtd_income"])}).'})

    if f['shortfall'] and f['lowest_week']:
        out.append({'tone': 'bad', 'topic': 'forecast', 'text': f'Cash is forecast to go negative in the week of '
                    f'{f["lowest_week"]["label"]} (low of {_inr_short(f["lowest"])}). Chase collections or delay payments now.'})
    else:
        out.append({'tone': 'good', 'topic': 'forecast', 'text': f'Cash stays positive for the next 13 weeks; forecast low is '
                    f'{_inr_short(f["lowest"])}.'})

    recv = d['ageing']['receivable']
    overdue = sum((Decimal(recv['summary'][k]) for k in ('d0_30', 'd31_60', 'd61_90', 'd90_plus')), ZERO)
    if overdue > 0:
        top = recv['top'][0] if recv['top'] else None
        out.append({'tone': 'warn', 'topic': 'receivables', 'text': f'{_inr_short(overdue)} of customer money is overdue'
                    + (f'; the largest balance is {top["name"]} at {_inr_short(top["total"])}.' if top else '.')})

    serious = g['counts']['critical'] + g['counts']['serious']
    open_findings = [x for x in g['findings'] if x.get('open', True)] or g['findings']
    if serious:
        first = open_findings[0]
        out.append({'tone': 'bad', 'topic': 'guardian', 'text': f'Guardian flagged {serious} serious item(s) — first: {first["title"].lower()}.'})
    elif g['counts']['warning']:
        first = open_findings[0]
        ref = f' ({first["voucher_number"]})' if first.get('voucher_number') else ''
        out.append({'tone': 'warn', 'topic': 'guardian', 'text': f'Guardian has {g["counts"]["warning"]} item(s) worth a second look — '
                    f'top one: {first["title"].lower()}{ref}.'})

    if d['expense_mix'] and d['expense_mix'][0]['share'] and d['expense_mix'][0]['share'] >= 40:
        top = d['expense_mix'][0]
        out.append({'tone': 'info', 'topic': 'profit', 'text': f'{top["name"]} is {top["share"]}% of all spending this year ({_inr_short(top["amount"])}).'})

    conc = d['concentration']
    if conc['top3_share'] and conc['top3_share'] > 60 and conc['top']:
        out.append({'tone': 'warn', 'topic': 'concentration', 'text': f'{conc["top3_share"]}% of sales come from just three customers; '
                    f'{conc["top"][0]["name"]} alone is {conc["top"][0]["share"]}%.'})

    open_months = next((c for c in d['health']['checks'] if c['key'] == 'periods' and not c['ok']), None)
    if open_months:
        out.append({'tone': 'warn', 'topic': 'health', 'text': f'{open_months["detail"]} Lock them in Finance Settings so nobody can back-date entries.'})

    soon = [i for i in d['compliance'] if 0 <= i['days_left'] <= 10]
    if soon:
        i = soon[0]
        amt = f' ({_inr_short(i["amount"])})' if i['amount'] and Decimal(i['amount']) > 0 else ''
        out.append({'tone': 'warn', 'topic': 'compliance', 'text': f'{i["title"]}{amt} is due in {i["days_left"]} day(s).'})

    b = d.get('budget')
    if b and b.get('over'):
        worst = b['over'][0]
        out.append({'tone': 'warn', 'topic': 'budget', 'text': f'{worst["ledger"]} is {_inr_short(worst["over_by"])} over budget so far this year'
                    + (f' — and {len(b["over"]) - 1} more head(s) are over.' if len(b['over']) > 1 else '.')})
    unmatched = sum(x['unmatched_lines'] for x in d.get('banks') or [])
    if unmatched:
        out.append({'tone': 'info', 'topic': 'bank', 'text': f'{unmatched} bank statement line(s) are waiting to be matched in Bank Reconciliation.'})

    if d['pending_approvals']:
        out.append({'tone': 'info', 'topic': 'approvals', 'text': f'{d["pending_approvals"]} voucher(s) are waiting for approval.'})
    rank = {'bad': 0, 'warn': 1, 'info': 2, 'good': 3}
    return sorted(out, key=lambda b: rank[b['tone']])[:8]
