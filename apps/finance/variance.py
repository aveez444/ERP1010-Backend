# apps/finance/variance.py
"""
Variance explanations: why did each income / expense head move between two periods?

For every head that moved materially we look at the vouchers behind it and say, in plain English:
  • which parties drove the change (billed more / less, new, missing)
  • volume vs rate — more bills, or bigger bills
  • one-off items — a single voucher that explains most of the change
  • timing — a monthly item booked twice this month, or not yet booked
Compare with the previous month, the same month last year, or the budget.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Sum

from .models import Ledger, LedgerEntry, Nature, VoucherStatus

ZERO = Decimal('0')


def _inr(v):
    from .insights import _inr_short
    return _inr_short(v)


def month_bounds(d):
    start = d.replace(day=1)
    return start, (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def _shift_month(d, n):
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _rows(tenant, start, end):
    """[{ledger_id, nature, amount (signed so income and expense are positive), voucher_id, number, party}]"""
    out = []
    qs = (LedgerEntry.objects.filter(tenant=tenant, entry_date__gte=start, entry_date__lte=end,
                                     ledger__nature__in=[Nature.INCOME, Nature.EXPENSE])
          .values('ledger_id', 'ledger__nature', 'voucher_id', 'voucher__voucher_number', 'voucher__party_ledger__name',
                  'voucher__reversal_of_id', 'voucher__narration', 'voucher__recurring_id', 'debit', 'credit'))
    for r in qs:
        amt = (r['credit'] - r['debit']) if r['ledger__nature'] == Nature.INCOME else (r['debit'] - r['credit'])
        out.append({'ledger_id': r['ledger_id'], 'nature': r['ledger__nature'], 'amount': amt, 'voucher_id': r['voucher_id'],
                    'number': r['voucher__voucher_number'], 'party': r['voucher__party_ledger__name'] or '',
                    'reversal': bool(r['voucher__reversal_of_id']), 'recurring': bool(r['voucher__recurring_id']),
                    'narration': r['voucher__narration'] or ''})
    return out


def _budget_amounts(tenant, start):
    from .models_ext import Budget
    from .services import get_financial_year
    fy = get_financial_year(tenant, start, required=False)
    if not fy:
        return None, None
    budget = Budget.objects.filter(tenant=tenant, financial_year=fy, cost_centre__isnull=True, is_active=True).first()
    if not budget:
        return None, None
    idx = (start.year - fy.start_date.year) * 12 + start.month - fy.start_date.month
    out = {}
    for line in budget.lines.all():
        vals = line.amounts or []
        if 0 <= idx < len(vals):
            out[line.ledger_id] = Decimal(str(vals[idx] or 0))
    return out, budget.name


def _explain_head(name, nature, a_rows, b_rows, diff, label_b):
    notes = []
    up = diff > 0
    word = ('higher' if up else 'lower')
    if b_rows and not a_rows:
        was = sum((r['amount'] for r in b_rows), ZERO)
        return [f'Nothing booked this period (was {_inr(was)}{label_b}) — not entered yet, or genuinely stopped?']
    if a_rows and not b_rows and label_b != ' budgeted':
        return [f'New this period — nothing was booked{label_b}.']
    # by party
    pa, pb = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for r in a_rows:
        pa[r['party'] or '(no party)'] += r['amount']
    for r in b_rows:
        pb[r['party'] or '(no party)'] += r['amount']
    changes = sorted(((p, pa.get(p, ZERO) - pb.get(p, ZERO)) for p in set(pa) | set(pb)), key=lambda x: -abs(x[1]))
    drivers = [(p, c) for p, c in changes if abs(c) >= abs(diff) * Decimal('0.15') and c != 0][:3]
    for p, c in drivers:
        if p == '(no party)':
            continue
        if pb.get(p, ZERO) == 0:
            notes.append(f'{p} is new this period ({_inr(c)}).')
        elif pa.get(p, ZERO) == 0:
            notes.append(f'Nothing from {p} this period (was {_inr(pb[p])}{label_b}).')
        else:
            notes.append(f'{p}: {_inr(pa[p])} vs {_inr(pb[p])} ({"+" if c > 0 else "−"}{_inr(abs(c))}).')

    # volume vs rate
    va = {r['voucher_id'] for r in a_rows if not r['reversal']}
    vb = {r['voucher_id'] for r in b_rows if not r['reversal']}
    ta, tb = sum((r['amount'] for r in a_rows), ZERO), sum((r['amount'] for r in b_rows), ZERO)
    if va and vb:
        avg_a, avg_b = ta / len(va), tb / len(vb)
        vol = (len(va) - len(vb)) * avg_b
        rate = (avg_a - avg_b) * len(va)
        if abs(vol) > abs(rate) * 2 and len(va) != len(vb):
            notes.append(f'Mostly volume: {len(va)} entries vs {len(vb)}, at a similar average of {_inr(avg_a)}.')
        elif abs(rate) > abs(vol) * 2 and abs(avg_a - avg_b) > 0:
            notes.append(f'Mostly price / size: the average entry is {_inr(avg_a)} vs {_inr(avg_b)} ({len(va)} vs {len(vb)} entries).')

    # one-off
    biggest = max(a_rows, key=lambda r: r['amount'], default=None) if up else None
    if biggest and diff and biggest['amount'] >= abs(diff) * Decimal('0.5') and len(va) > 1:
        notes.append(f'One entry explains most of it: {biggest["number"]} for {_inr(biggest["amount"])}'
                     + (f' ({biggest["party"]})' if biggest['party'] else '') + '.')

    # timing: party usually once, now twice / missing
    count_a = defaultdict(int)
    for r in a_rows:
        if not r['reversal'] and r['party']:
            count_a[r['party']] += 1
    count_b = defaultdict(int)
    for r in b_rows:
        if not r['reversal'] and r['party']:
            count_b[r['party']] += 1
    for p, n in count_a.items():
        if n >= 2 and count_b.get(p) == 1 and nature == Nature.EXPENSE:
            notes.append(f'{p} appears {n} times this period but once before — check one entry does not belong to another month.')
            break
    rec_b = {r['party'] or r['narration'][:40] for r in b_rows if r['recurring']}
    rec_a = {r['party'] or r['narration'][:40] for r in a_rows if r['recurring']}
    missing = [x for x in rec_b - rec_a if x]
    if missing and not up:
        notes.append(f'Recurring entry not booked this period: {missing[0]}.')
    rev = [r for r in a_rows if r['reversal']]
    if rev:
        notes.append(f'{len(rev)} cancellation(s) reduced it by {_inr(-sum((r["amount"] for r in rev), ZERO))}.')
    if not notes:
        notes.append(f'{name} is {word} across many small entries — no single cause.')
    return notes


def explain(tenant, month, compare='previous', min_share=Decimal('0.01')):
    a_start, a_end = month_bounds(month)
    if compare == 'last_year':
        b_start, b_end = month_bounds(date(a_start.year - 1, a_start.month, 1))
        label_b = f' in {b_start:%b %Y}'
    elif compare == 'budget':
        b_start, b_end = a_start, a_end
        label_b = ' budgeted'
    else:
        b_start, b_end = month_bounds(_shift_month(a_start, -1))
        label_b = f' in {b_start:%b %Y}'

    a = _rows(tenant, a_start, a_end)
    budget, budget_name = (None, None)
    if compare == 'budget':
        budget, budget_name = _budget_amounts(tenant, a_start)
        b = []
    else:
        b = _rows(tenant, b_start, b_end)

    ledgers = {l.id: l for l in Ledger.objects.filter(tenant=tenant, nature__in=[Nature.INCOME, Nature.EXPENSE]).select_related('group')}
    by_a, by_b = defaultdict(list), defaultdict(list)
    for r in a:
        by_a[r['ledger_id']].append(r)
    for r in b:
        by_b[r['ledger_id']].append(r)
    ids = set(by_a) | set(by_b) | set(budget or {})
    total_scale = sum((abs(r['amount']) for r in a), ZERO) or Decimal(1)
    heads = []
    for lid in ids:
        l = ledgers.get(lid)
        if not l:
            continue
        amt_a = sum((r['amount'] for r in by_a.get(lid, [])), ZERO)
        amt_b = (budget or {}).get(lid, ZERO) if compare == 'budget' else sum((r['amount'] for r in by_b.get(lid, [])), ZERO)
        diff = amt_a - amt_b
        if abs(diff) < max(Decimal('1000'), total_scale * min_share):
            continue
        good = (diff > 0) if l.nature == Nature.INCOME else (diff < 0)
        if compare == 'budget':
            notes = [f'Budget {_inr(amt_b)}, actual {_inr(amt_a)}.'] + (
                _explain_head(l.name, l.nature, by_a.get(lid, []), [], diff, label_b)[:2] if by_a.get(lid) else ['Nothing booked yet this month.'])
        else:
            notes = _explain_head(l.name, l.nature, by_a.get(lid, []), by_b.get(lid, []), diff, label_b)
        heads.append({'ledger_id': str(lid), 'ledger': l.name, 'group': l.group.name, 'nature': l.nature,
                      'current': amt_a, 'compare': amt_b, 'difference': diff,
                      'pct': round(float(diff / amt_b) * 100, 1) if amt_b else None,
                      'favourable': good, 'notes': notes})
    heads.sort(key=lambda h: -abs(h['difference']))

    def total(rows_by, nature, use_budget=False):
        if use_budget:
            return sum((v for k, v in (budget or {}).items() if ledgers.get(k) and ledgers[k].nature == nature), ZERO)
        return sum((r['amount'] for rs in rows_by.values() for r in rs if r['nature'] == nature), ZERO)

    inc_a, exp_a = total(by_a, Nature.INCOME), total(by_a, Nature.EXPENSE)
    inc_b, exp_b = total(by_b, Nature.INCOME, compare == 'budget'), total(by_b, Nature.EXPENSE, compare == 'budget')
    profit_a, profit_b = inc_a - exp_a, inc_b - exp_b
    summary = []
    if compare != 'budget' and not b:
        summary.append(f'There are no entries for {b_start:%B %Y} in the books, so there is nothing to compare with.')
        heads = []
    pd = profit_a - profit_b
    vs = 'budget' if compare == 'budget' else f'{b_start:%B %Y}'
    if b or compare == 'budget':
        summary.append(f'Profit for {a_start:%B %Y} is {_inr(profit_a)}, {"up" if pd >= 0 else "down"} {_inr(abs(pd))} on {vs} ({_inr(profit_b)}).')
    for h in heads[:3]:
        verb = 'helped' if h['favourable'] else 'hurt'
        summary.append(f'{h["ledger"]} {verb} by {_inr(abs(h["difference"]))} — {h["notes"][0]}')
    from django.utils import timezone
    if a_start <= timezone.localdate() <= a_end:
        summary.append(f'{a_start:%B} is not finished yet — compare again after month-end for a fair picture.')
    return {
        'period': {'from': a_start, 'to': a_end, 'label': a_start.strftime('%B %Y')},
        'compare': {'mode': compare, 'from': b_start, 'to': b_end,
                    'label': f'Budget ({budget_name})' if compare == 'budget' else b_start.strftime('%B %Y'),
                    'has_budget': budget is not None},
        'totals': {'income': inc_a, 'expense': exp_a, 'profit': profit_a, 'income_compare': inc_b, 'expense_compare': exp_b,
                   'profit_compare': profit_b},
        'summary': summary, 'heads': heads,
    }


def narrate(tenant, result):
    """A short management commentary written by Claude from the computed variances (AI must be on)."""
    import json
    from .ai import create, text_of
    facts = {'period': result['period']['label'], 'compared_with': result['compare']['label'],
             'totals': {k: str(v) for k, v in result['totals'].items()},
             'heads': [{'ledger': h['ledger'], 'current': str(h['current']), 'compare': str(h['compare']),
                        'difference': str(h['difference']), 'favourable': h['favourable'], 'drivers': h['notes']} for h in result['heads'][:12]]}
    response = create(tenant, max_tokens=4000, output_config={'effort': 'low'}, messages=[{'role': 'user', 'content': (
        'Write the variance commentary for a monthly management report of an Indian company. Use only these computed facts '
        '(amounts in rupees; use lakh/crore). 4–7 short sentences in plain English, most important first; end with one or two '
        'actions. No headings, no bullet points, no figures that are not in the facts.\n\n' + json.dumps(facts))}])
    return text_of(response)
