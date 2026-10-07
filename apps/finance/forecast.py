# apps/finance/forecast.py
"""
Learning 13-week cash forecast with what-if scenarios.

Unlike the dashboard's quick forecast (fixed collection odds), this one learns from the books:

  customer bills      expected on due date + that customer's own average delay (behaviour.py);
                      the chance of collecting falls the longer a bill runs past its usual date
  supplier bills      paid on due date + how late we usually pay; MSME suppliers never past 45 days
  new business        this quarter's weekly sales / purchases, collected / paid after the usual lag
  regular spending    median weekly cash spend not tied to a bill (salary, rent, charges …)
  scheduled entries   recurring payments on their real dates
  taxes               GST (20th) and TDS (7th) from the books
  self-correction     every Monday's forecast is saved; once real weeks have passed, collections are
                      scaled by how optimistic past forecasts turned out to be

A scenario ({collect_faster_days, delay_payables_days, sales_change_pct, spend_change_pct,
hire_monthly, one_offs:[{date, amount, label}]}) is applied on top and compared with the base case.
"""

import math
import statistics
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

from . import reports
from .behaviour import payment_behaviour
from .models import Ledger, LedgerEntry, LedgerKind, TaxType, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_p2 import ForecastSnapshot

ZERO = Decimal('0')
WEEKS = 13
COMPONENTS = ('collections', 'new_sales', 'other_in', 'supplier_bills', 'new_purchases', 'regular_spend',
              'scheduled', 'taxes', 'other_out')


def _m(v):
    return Decimal(v).quantize(Decimal('0.01'))


def _monday(d):
    return d - timedelta(days=d.weekday())


def _weekly_series(pairs, start, weeks=13):
    """[(date, amount)] → list of weekly totals for `weeks` weeks from `start` (a Monday)."""
    out = [ZERO] * weeks
    for d, amt in pairs:
        i = (d - start).days // 7
        if 0 <= i < weeks:
            out[i] += amt
    return out


def _median(values):
    return Decimal(str(statistics.median([float(v) for v in values]))) if values else ZERO


# ─────────────────────────────────────────────────────────────────────────────
# What the books teach us
# ─────────────────────────────────────────────────────────────────────────────

def learn(tenant, today=None):
    today = today or timezone.localdate()
    this_monday = _monday(today)
    hist_start = this_monday - timedelta(weeks=13)
    cash_ids = list(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK]).values_list('id', flat=True))

    # Regular spend: cash out that is not a bill payment, a transfer, a tax deposit or a recurring entry
    tax_vouchers = set(VoucherLine.objects.filter(voucher__tenant=tenant, side='DR', ledger__kind=LedgerKind.TAX,
                                                  voucher__voucher_date__gte=hist_start).values_list('voucher_id', flat=True))
    spend = []
    for d, amt, vid, vtype, party, rec in (LedgerEntry.objects.filter(
            tenant=tenant, ledger_id__in=cash_ids, credit__gt=0, entry_date__gte=hist_start, entry_date__lt=this_monday,
            voucher__status=VoucherStatus.POSTED, voucher__reversal_of__isnull=True)
            .exclude(voucher__voucher_type=VoucherType.CONTRA)
            .values_list('entry_date', 'credit', 'voucher_id', 'voucher__voucher_type', 'voucher__party_ledger_id', 'voucher__recurring_id')):
        if vid in tax_vouchers or rec or (party and vtype != VoucherType.EXPENSE):
            continue
        spend.append((d, amt))
    weekly_spend = _median(_weekly_series(spend, hist_start))

    def weekly(vtype):
        rows = (Voucher.objects.filter(tenant=tenant, voucher_type=vtype, status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                       voucher_date__gte=hist_start, voucher_date__lt=this_monday, party_ledger__isnull=False)
                .values_list('voucher_date', 'amount'))
        series = _weekly_series(list(rows), hist_start)
        # Mean, not median: invoicing is lumpy (a few big bills a month) and the median would read zero
        return sum(series, ZERO) / len(series)

    recv_b = payment_behaviour(tenant, 'receivable')
    pay_b = payment_behaviour(tenant, 'payable')
    avg_credit = (Ledger.objects.filter(tenant=tenant, kind=LedgerKind.CUSTOMER, credit_days__gt=0)
                  .values_list('credit_days', flat=True))
    default_collect_days = statistics.mean(avg_credit) if avg_credit else 30
    return {
        'weekly_spend': _m(weekly_spend), 'weekly_sales': _m(weekly(VoucherType.SALES)),
        'weekly_purchases': _m(weekly(VoucherType.PURCHASE)),
        'receivable_behaviour': recv_b, 'payable_behaviour': pay_b,
        'collect_days': (recv_b.get('_all') or {}).get('avg_days_to_pay') or default_collect_days,
        'pay_days': (pay_b.get('_all') or {}).get('avg_days_to_pay') or 30,
        'history_from': hist_start,
    }


def _collect_probability(days_past_usual, on_time_pct):
    if days_past_usual <= 0:
        return Decimal(str(min(0.98, 0.7 + 0.3 * (on_time_pct or 50) / 100)))
    if days_past_usual <= 30:
        return Decimal('0.75')
    if days_past_usual <= 60:
        return Decimal('0.5')
    if days_past_usual <= 90:
        return Decimal('0.3')
    return Decimal('0.12')


# ─────────────────────────────────────────────────────────────────────────────
# Accuracy of earlier forecasts (and the correction it teaches)
# ─────────────────────────────────────────────────────────────────────────────

def _actual_weeks(tenant, start, weeks):
    cash_ids = list(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK]).values_list('id', flat=True))
    rows = (LedgerEntry.objects.filter(tenant=tenant, ledger_id__in=cash_ids, entry_date__gte=start,
                                       entry_date__lt=start + timedelta(weeks=weeks))
            .exclude(voucher__voucher_type=VoucherType.CONTRA).values_list('entry_date', 'debit', 'credit'))
    ins = _weekly_series([(d, dr) for d, dr, _ in rows], start, weeks)
    outs = _weekly_series([(d, cr) for d, _, cr in rows], start, weeks)
    return ins, outs


def accuracy(tenant, today=None, lookback=12):
    today = today or timezone.localdate()
    this_monday = _monday(today)
    measured = []
    for snap in ForecastSnapshot.objects.filter(tenant=tenant, week_start__lt=this_monday)[:lookback]:
        done = min(4, (this_monday - snap.week_start).days // 7)
        if done <= 0:
            continue
        ins, outs = _actual_weeks(tenant, snap.week_start, done)
        for i in range(done):
            p = snap.weeks[i] if i < len(snap.weeks) else None
            if not p:
                continue
            measured.append({'snapshot': snap.week_start, 'week_start': snap.week_start + timedelta(weeks=i), 'ahead': i + 1,
                             'pred_in': Decimal(str(p['inflow'])), 'pred_out': Decimal(str(p['outflow'])),
                             'act_in': ins[i], 'act_out': outs[i]})
    if not measured:
        return {'weeks_measured': 0, 'accuracy_pct': None, 'collection_bias': None, 'factor': Decimal('1'), 'rows': []}
    err = sum((abs((m['pred_in'] - m['pred_out']) - (m['act_in'] - m['act_out'])) for m in measured), ZERO)
    scale = sum((m['act_in'] + m['act_out'] for m in measured), ZERO) or Decimal('1')
    acc = max(0, min(100, round(100 - float(err / scale) * 100)))
    pred_in = sum((m['pred_in'] for m in measured), ZERO)
    act_in = sum((m['act_in'] for m in measured), ZERO)
    bias = (act_in / pred_in) if pred_in else None
    factor = Decimal('1')
    if bias is not None and len(measured) >= 3:
        factor = min(Decimal('1.15'), max(Decimal('0.6'), bias)).quantize(Decimal('0.01'))
    rows = sorted(measured, key=lambda m: (m['week_start'], m['ahead']))[-16:]
    return {'weeks_measured': len(measured), 'accuracy_pct': acc,
            'collection_bias': round(float(bias) * 100) if bias is not None else None, 'factor': factor,
            'rows': [{**m, 'pred_net': _m(m['pred_in'] - m['pred_out']), 'act_net': _m(m['act_in'] - m['act_out'])} for m in rows]}


# ─────────────────────────────────────────────────────────────────────────────
# The forecast
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_SCENARIO = {'collect_faster_days': 0, 'delay_payables_days': 0, 'sales_change_pct': 0, 'spend_change_pct': 0,
                    'hire_monthly': 0, 'one_offs': []}


def _scheduled_outflows(tenant, start, end):
    from .models_ext import RecurringVoucher
    from .schedules import next_date
    cash = set(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK]).values_list('id', flat=True))
    out = []
    for s in RecurringVoucher.objects.filter(tenant=tenant, is_active=True, auto_post=True):
        amt = sum((Decimal(str(l['amount'])) for l in s.lines if l.get('side') == 'CR' and _uuid_in(l.get('ledger'), cash)), ZERO)
        if not amt:
            continue
        d, guard = s.next_run_date, 0
        while d <= end and guard < 60 and (not s.end_date or d <= s.end_date):
            if d >= start:
                out.append((d, amt, s.name))
            d, guard = next_date(s, d), guard + 1
    return out


def _uuid_in(value, ids):
    return any(str(value) == str(i) for i in ids)


def _tax_outflows(tenant, today, end):
    from .insights import _gst_ledger_ids, _month_start, _movement, _next_month
    from .tds import pending_by_month
    ledgers = list(Ledger.objects.filter(tenant=tenant, kind=LedgerKind.TAX))
    out_ids, in_ids = _gst_ledger_ids(tenant, ledgers)
    items = []
    cursor = _month_start(today, 1)
    while cursor <= end:
        due = _next_month(cursor).replace(day=20)
        if today <= due <= end:
            o_dr, o_cr = _movement(tenant, out_ids, cursor, _next_month(cursor) - timedelta(days=1))
            i_dr, i_cr = _movement(tenant, in_ids, cursor, _next_month(cursor) - timedelta(days=1))
            net = (o_cr - o_dr) - (i_dr - i_cr)
            if net > 0:
                items.append((due, net, f'GST for {cursor:%b %Y}'))
        cursor = _next_month(cursor)
    for m in pending_by_month(tenant):
        due = max(m['due_date'], today)
        if due <= end and m['tax'] > 0:
            items.append((due, m['tax'] + m['interest_if_paid_today'], f'TDS for {m["label"]}'))
    return items


def _build(tenant, today, L, recv, pay, opening, sc, factor, tax_items, scheduled, msme_ids, weeks=WEEKS):
    week0 = _monday(today)
    end = week0 + timedelta(weeks=weeks) - timedelta(days=1)
    slots = [{k: ZERO for k in COMPONENTS} for _ in range(weeks)]
    notes = defaultdict(list)

    def put(d, comp, amount, note=None):
        i = max(0, (d - week0).days // 7)
        if i < weeks and amount:
            slots[i][comp] += amount
            if note and len(notes[i]) < 8:
                notes[i].append(note)

    rb, pb = L['receivable_behaviour'], L['payable_behaviour']
    all_r = rb.get('_all') or {}
    for p in recv['parties']:
        beh = rb.get(_uuid(p['ledger_id'])) or all_r
        delay = max(-10, min(120, beh.get('avg_delay', 0) or 0)) - sc['collect_faster_days']
        for b in p['bills']:
            due = b['due_date'] or b['bill_date']
            expected = due + timedelta(days=round(delay))
            past = (today - expected).days
            prob = _collect_probability(past, beh.get('on_time_pct'))
            when = expected if past <= 0 else today + timedelta(days=7 if past <= 30 else 14)
            put(when, 'collections', b['pending'] * prob * factor)

    all_p = pb.get('_all') or {}
    for p in pay['parties']:
        beh = pb.get(_uuid(p['ledger_id'])) or all_p
        delay = max(-15, min(90, beh.get('avg_delay', 0) or 0)) + sc['delay_payables_days']
        is_msme = _uuid(p['ledger_id']) in msme_ids
        for b in p['bills']:
            due = b['due_date'] or b['bill_date']
            when = due + timedelta(days=round(delay))
            if is_msme:
                when = min(when, (b['bill_date'] or due) + timedelta(days=45))
            if when >= today:
                put(when, 'supplier_bills', b['pending'])
            else:                      # already later than we usually pay: assume it goes out over the next four weeks
                for k in range(4):
                    put(today + timedelta(weeks=k), 'supplier_bills', b['pending'] / 4)

    sales = L['weekly_sales'] * (1 + Decimal(str(sc['sales_change_pct'])) / 100)
    purchases = L['weekly_purchases'] * (1 + Decimal(str(sc['sales_change_pct'])) / 100)
    lag_in = math.ceil(max(L['collect_days'] - sc['collect_faster_days'], 0) / 7)
    lag_out = math.ceil((L['pay_days'] + sc['delay_payables_days']) / 7)
    rate_in = Decimal(str(min(0.95, 0.6 + 0.35 * (all_r.get('on_time_pct', 60) or 60) / 100)))
    for w in range(1, weeks):
        if w + lag_in < weeks:
            slots[w + lag_in]['new_sales'] += sales * rate_in * factor
        if w + lag_out < weeks:
            slots[w + lag_out]['new_purchases'] += purchases

    spend = L['weekly_spend'] * (1 + Decimal(str(sc['spend_change_pct'])) / 100)
    hire = Decimal(str(sc['hire_monthly'] or 0)) * 12 / 52
    for i in range(weeks):
        slots[i]['regular_spend'] += spend + hire

    for d, amt, label in scheduled:
        put(d, 'scheduled', amt, label)
    for d, amt, label in tax_items:
        put(d, 'taxes', amt, label)
    for o in sc['one_offs']:
        try:
            d, amt = date.fromisoformat(str(o['date'])), Decimal(str(o['amount']))
        except (KeyError, ValueError, ArithmeticError):
            continue
        if week0 <= d <= end:
            put(d, 'other_in' if amt > 0 else 'other_out', abs(amt), o.get('label') or ('One-off receipt' if amt > 0 else 'One-off payment'))

    running, low, low_i = opening, opening, None
    out = []
    for i, s in enumerate(slots):
        inflow = s['collections'] + s['new_sales'] + s['other_in']
        outflow = s['supplier_bills'] + s['new_purchases'] + s['regular_spend'] + s['scheduled'] + s['taxes'] + s['other_out']
        running += inflow - outflow
        if running < low:
            low, low_i = running, i
        ws = week0 + timedelta(weeks=i)
        out.append({'week': i + 1, 'week_start': ws, 'label': ws.strftime('%d %b'), 'inflow': _m(inflow), 'outflow': _m(outflow),
                    'closing': _m(running), **{k: _m(v) for k, v in s.items()}, 'notes': notes.get(i, [])})
    return {'opening': _m(opening), 'weeks': out, 'ending': _m(running), 'lowest': _m(low),
            'lowest_week': out[low_i] if low_i is not None else None, 'shortfall': low < 0,
            'total_in': _m(sum((w['inflow'] for w in out), ZERO)), 'total_out': _m(sum((w['outflow'] for w in out), ZERO))}


def _uuid(v):
    import uuid
    try:
        return uuid.UUID(str(v))
    except ValueError:
        return v


def clean_scenario(raw):
    sc = dict(DEFAULT_SCENARIO)
    raw = raw or {}
    for k in ('collect_faster_days', 'delay_payables_days'):
        sc[k] = max(-60, min(90, int(float(raw.get(k) or 0))))
    for k in ('sales_change_pct', 'spend_change_pct'):
        sc[k] = max(-90, min(300, float(raw.get(k) or 0)))
    sc['hire_monthly'] = max(0, float(raw.get('hire_monthly') or 0))
    sc['one_offs'] = [o for o in (raw.get('one_offs') or []) if isinstance(o, dict)][:20]
    return sc


def learning_forecast(tenant, scenario=None, save_snapshot=True):
    today = timezone.localdate()
    week0 = _monday(today)
    end = week0 + timedelta(weeks=WEEKS) - timedelta(days=1)
    cash = Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK], is_active=True)
    from .services import compute_balances
    bal = compute_balances(tenant, today, today, list(cash))
    opening = sum((b['closing'] for b in bal.values()), ZERO)
    L = learn(tenant, today)
    recv = reports.outstanding(tenant, 'receivable', today)
    pay = reports.outstanding(tenant, 'payable', today)
    acc = accuracy(tenant, today)
    tax_items = _tax_outflows(tenant, today, end)
    scheduled = _scheduled_outflows(tenant, today, end)
    msme_ids = set(Ledger.objects.filter(tenant=tenant, is_msme=True).values_list('id', flat=True))

    base = _build(tenant, today, L, recv, pay, opening, DEFAULT_SCENARIO, acc['factor'], tax_items, scheduled, msme_ids)
    sc = clean_scenario(scenario)
    what_if = None
    if sc != DEFAULT_SCENARIO:
        what_if = _build(tenant, today, L, recv, pay, opening, sc, acc['factor'], tax_items, scheduled, msme_ids)
        what_if['difference_at_end'] = _m(what_if['ending'] - base['ending'])
        what_if['difference_at_low'] = _m(what_if['lowest'] - base['lowest'])

    if save_snapshot and not ForecastSnapshot.objects.filter(tenant=tenant, week_start=week0).exists():
        ForecastSnapshot.objects.create(tenant=tenant, week_start=week0, opening=_m(opening),
                                        weeks=[{'week_start': str(w['week_start']), 'inflow': str(w['inflow']),
                                                'outflow': str(w['outflow'])} for w in base['weeks']])

    rb = L['receivable_behaviour']
    names = dict(Ledger.objects.filter(tenant=tenant, id__in=[k for k in rb if k != '_all']).values_list('id', 'name'))
    slow = sorted(({'name': names.get(k, ''), **v} for k, v in rb.items() if k != '_all' and v['bills'] >= 2),
                  key=lambda x: -x['avg_delay'])[:6]
    return {
        'as_of': today, 'base': base, 'scenario': what_if, 'scenario_input': sc,
        'learned': {
            'weekly_spend': L['weekly_spend'], 'weekly_sales': L['weekly_sales'], 'weekly_purchases': L['weekly_purchases'],
            'collect_days': round(L['collect_days']), 'pay_days': round(L['pay_days']),
            'customers_all': rb.get('_all'), 'suppliers_all': L['payable_behaviour'].get('_all'),
            'slow_payers': slow, 'history_from': L['history_from'],
        },
        'accuracy': {**acc, 'factor': str(acc['factor'])},
        'taxes': [{'date': d, 'amount': _m(a), 'label': l} for d, a, l in tax_items],
        'scheduled': [{'date': d, 'amount': _m(a), 'label': l} for d, a, l in scheduled],
    }
