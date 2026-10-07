# apps/finance/budgets.py
"""
Budgets and budget-vs-actual.

A Budget belongs to a financial year (and optionally one cost centre) and holds, per ledger,
twelve monthly amounts from April to March. Actuals come from the posted ledger with the
natural sign of the ledger: spending for expense ledgers, earnings for income ledgers,
the debit movement for asset (capex) ledgers.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import FinancialYear, Ledger, LedgerEntry, Nature
from .models_ext import Budget, BudgetLine

ZERO = Decimal('0.00')


def month_starts(fy):
    out, d = [], fy.start_date
    while d <= fy.end_date and len(out) < 12:
        out.append(d)
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def _amounts(line):
    vals = [Decimal(str(a or 0)) for a in (line.amounts or [])][:12]
    return vals + [ZERO] * (12 - len(vals))


def actuals(tenant, fy, ledger_ids, cost_centre=None):
    """{ledger_id: [12 monthly Decimal]} with the ledger's natural sign."""
    months = month_starts(fy)
    qs = LedgerEntry.objects.filter(tenant=tenant, ledger_id__in=ledger_ids,
                                    entry_date__gte=fy.start_date, entry_date__lte=fy.end_date)
    if cost_centre:
        qs = qs.filter(cost_centre=cost_centre)
    rows = qs.values('ledger_id', 'ledger__nature', 'entry_date__year', 'entry_date__month').annotate(dr=Sum('debit'), cr=Sum('credit'))
    index = {(m.year, m.month): i for i, m in enumerate(months)}
    out = defaultdict(lambda: [ZERO] * 12)
    for r in rows:
        i = index.get((r['entry_date__year'], r['entry_date__month']))
        if i is None:
            continue
        dr, cr = r['dr'] or ZERO, r['cr'] or ZERO
        out[r['ledger_id']][i] += (cr - dr) if r['ledger__nature'] == Nature.INCOME else (dr - cr)
    return out


def report(budget, upto_month=None):
    """
    Budget vs actual for months 0..upto_month (defaults to the current month, or all 12 for past years).
    Rows per ledger with monthly figures, year-to-date and full-year totals, grouped by account group.
    """
    fy = budget.financial_year
    months = month_starts(fy)
    today = timezone.localdate()
    if upto_month is None:
        upto_month = max((i for i, m in enumerate(months) if m <= today), default=11) if fy.start_date <= today <= fy.end_date else 11
    lines = list(budget.lines.select_related('ledger__group'))
    act = actuals(budget.tenant, fy, [l.ledger_id for l in lines], budget.cost_centre)
    rows, groups = [], defaultdict(lambda: {'budget_ytd': ZERO, 'actual_ytd': ZERO, 'budget_year': ZERO})
    tot = {'budget_ytd': ZERO, 'actual_ytd': ZERO, 'budget_year': ZERO, 'actual_year': ZERO}
    for line in lines:
        b = _amounts(line)
        a = act.get(line.ledger_id, [ZERO] * 12)
        b_ytd, a_ytd = sum(b[:upto_month + 1], ZERO), sum(a[:upto_month + 1], ZERO)
        income = line.ledger.nature == Nature.INCOME
        variance = (a_ytd - b_ytd) if income else (b_ytd - a_ytd)   # positive = favourable
        rows.append({
            'ledger_id': str(line.ledger_id), 'ledger': line.ledger.name, 'group': line.ledger.group.name,
            'nature': line.ledger.nature, 'budget': [str(x) for x in b], 'actual': [str(x) for x in a],
            'budget_ytd': b_ytd, 'actual_ytd': a_ytd, 'budget_year': sum(b, ZERO), 'actual_year': sum(a, ZERO),
            'variance_ytd': variance, 'used_pct': round(float(a_ytd / b_ytd * 100), 1) if b_ytd else None,
            'status': 'no_budget' if not b_ytd else ('favourable' if variance >= 0 else (
                ('short' if income else 'over') if abs(variance) > b_ytd * Decimal('0.1') else ('short_watch' if income else 'watch'))),
        })
        g = groups[line.ledger.group.name]
        sign = 1 if income else -1
        g['budget_ytd'] += b_ytd * sign
        g['actual_ytd'] += a_ytd * sign
        g['budget_year'] += sum(b, ZERO) * sign
        for k, v in (('budget_ytd', b_ytd), ('actual_ytd', a_ytd), ('budget_year', sum(b, ZERO)), ('actual_year', sum(a, ZERO))):
            tot[k] += v * sign
    rows.sort(key=lambda r: (r['nature'] != 'INCOME', r['group'], r['ledger']))
    return {
        'budget': {'id': str(budget.id), 'name': budget.name, 'financial_year': fy.name,
                   'cost_centre': budget.cost_centre.name if budget.cost_centre else None},
        'months': [m.strftime('%b %y') for m in months], 'upto_month': upto_month,
        'upto_label': months[upto_month].strftime('%b %Y') if months else '',
        'rows': rows,
        'groups': [{'group': k, **v} for k, v in groups.items()],
        'net': tot,
        'over_budget': [r for r in rows if r['status'] == 'over'],
    }


@transaction.atomic
def save_lines(budget, lines):
    """lines: [{'ledger': id, 'amounts': [12 numbers]}]. Replaces the budget's lines."""
    from .services import fail
    ids = [str(l['ledger']) for l in lines]
    ledgers = {str(l.id): l for l in Ledger.objects.filter(tenant=budget.tenant, id__in=ids)}
    if len(ledgers) != len(set(ids)):
        fail('One of the ledgers does not exist.')
    budget.lines.all().delete()
    BudgetLine.objects.bulk_create([
        BudgetLine(budget=budget, ledger=ledgers[str(l['ledger'])],
                   amounts=[str(Decimal(str(a or 0)).quantize(Decimal('0.01'))) for a in (list(l.get('amounts') or []) + [0] * 12)[:12]])
        for l in lines if any(Decimal(str(a or 0)) for a in (l.get('amounts') or []))
    ])
    budget.save(update_fields=['updated_at'])
    return budget


def from_last_year(budget, uplift_pct=0):
    """Suggested lines: last year's actual per month for every income/expense ledger, plus uplift_pct %."""
    fy = budget.financial_year
    prev = FinancialYear.objects.filter(tenant=budget.tenant, end_date=fy.start_date - timedelta(days=1)).first()
    if not prev:
        from .services import fail
        fail('There is no previous financial year to copy from.')
    ledgers = list(Ledger.objects.filter(tenant=budget.tenant, nature__in=[Nature.INCOME, Nature.EXPENSE]).values_list('id', flat=True))
    act = actuals(budget.tenant, prev, ledgers, budget.cost_centre)
    factor = 1 + Decimal(str(uplift_pct or 0)) / 100
    return [{'ledger': str(lid), 'amounts': [str((max(a, ZERO) * factor).quantize(Decimal('1'))) for a in months]}
            for lid, months in act.items() if any(months)]


def dashboard_summary(tenant):
    """Current-year company-wide budget: YTD spend vs budget and the worst overspends."""
    today = timezone.localdate()
    budget = (Budget.objects.filter(tenant=tenant, is_active=True, cost_centre__isnull=True,
                                    financial_year__start_date__lte=today, financial_year__end_date__gte=today)
              .select_related('financial_year').first())
    if not budget or not budget.lines.exists():
        return None
    r = report(budget)
    exp = [x for x in r['rows'] if x['nature'] == Nature.EXPENSE]
    b = sum((x['budget_ytd'] for x in exp), ZERO)
    a = sum((x['actual_ytd'] for x in exp), ZERO)
    return {'budget_id': r['budget']['id'], 'name': r['budget']['name'], 'upto': r['upto_label'],
            'expense_budget_ytd': b, 'expense_actual_ytd': a, 'used_pct': round(float(a / b * 100), 1) if b else None,
            'over': sorted(({'ledger': x['ledger'], 'ledger_id': x['ledger_id'], 'budget': x['budget_ytd'], 'actual': x['actual_ytd'],
                             'over_by': x['actual_ytd'] - x['budget_ytd']} for x in r['over_budget'] if x['nature'] == Nature.EXPENSE),
                            key=lambda x: -x['over_by'])[:5]}
