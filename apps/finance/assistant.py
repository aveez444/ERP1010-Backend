# apps/finance/assistant.py
"""
"Ask your books" — questions in plain English, answered from the live ledger.

Both engines use the same read-only tools below, so every figure comes from the books:

  Claude engine   (AI switched on)  Claude chooses and combines the tools, then writes the answer.
  Offline engine  (always there)    recognises the common questions — cash, who owes us, what we owe,
                                    profit / sales / spending for a period, spending on a ledger,
                                    GST, biggest payments, top customers, forecast, risks, why profit changed.

The assistant can only read. Every question and answer is logged (AssistantLog).
"""

import calendar
import difflib
import json
import re
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from .models import Ledger, LedgerKind, Nature, Voucher, VoucherStatus, VoucherType
from .models_p2 import AssistantLog

ZERO = Decimal('0')
VOUCHER_NO = re.compile(r'\b[A-Z]{3}/\d{2}-\d{2}/\d{3,6}\b')


def _s(v):
    if isinstance(v, Decimal):
        return str(v.quantize(Decimal('0.01')))
    return v


def _short(v):
    from .insights import _inr_short
    return _inr_short(Decimal(str(v)))


def _clean(obj):
    return json.loads(json.dumps(obj, default=lambda x: _s(x) if isinstance(x, Decimal) else str(x)))


def _fy_start(tenant, d=None):
    from .services import fy_start_for, get_financial_year
    d = d or timezone.localdate()
    fy = get_financial_year(tenant, d, required=False)
    return fy.start_date if fy else fy_start_for(d)


def _date(v, default):
    try:
        return date.fromisoformat(str(v)[:10]) if v else default
    except ValueError:
        return default


# ─────────────────────────────────────────────────────────────────────────────
# Tools (read-only)
# ─────────────────────────────────────────────────────────────────────────────

def find_ledger(tenant, name, kinds=None):
    if not name:
        return None
    qs = Ledger.objects.filter(tenant=tenant, is_active=True)
    if kinds:
        qs = qs.filter(kind__in=kinds)
    exact = qs.filter(Q(name__iexact=name) | Q(alias__iexact=name) | Q(code__iexact=name)).first()
    if exact:
        return exact
    contains = list(qs.filter(name__icontains=name)[:5])
    if len(contains) == 1:
        return contains[0]
    names = {l.name.lower(): l for l in (contains or qs)}
    best = difflib.get_close_matches(name.lower(), names.keys(), n=1, cutoff=0.6)
    return names[best[0]] if best else (contains[0] if contains else None)


def t_find_ledgers(tenant, query=''):
    from .services import compute_balances
    today = timezone.localdate()
    qs = Ledger.objects.filter(tenant=tenant, is_active=True).select_related('group')
    if query:
        qs = qs.filter(Q(name__icontains=query) | Q(group__name__icontains=query) | Q(alias__icontains=query))
    ls = list(qs[:12])
    bal = compute_balances(tenant, today, today, ls)
    return {'ledgers': [{'name': l.name, 'group': l.group.name, 'kind': l.kind, 'balance': bal[l.id]['closing'],
                         'side': 'Dr' if bal[l.id]['closing'] >= 0 else 'Cr'} for l in ls]}


def t_ledger_balance(tenant, ledger, as_of=None):
    from .services import compute_balances
    l = find_ledger(tenant, ledger)
    if not l:
        return {'error': f'No ledger like "{ledger}".'}
    as_of = _date(as_of, timezone.localdate())
    b = compute_balances(tenant, _fy_start(tenant, as_of), as_of, [l])[l.id]
    return {'ledger': l.name, 'group': l.group.name, 'as_of': as_of, 'closing': b['closing'],
            'closing_side': 'Dr' if b['closing'] >= 0 else 'Cr', 'opening_this_year': b['opening'],
            'debits_this_year': b['debit'], 'credits_this_year': b['credit']}


def t_ledger_movement(tenant, ledger, from_date=None, to_date=None):
    from .models import LedgerEntry
    l = find_ledger(tenant, ledger)
    if not l:
        return {'error': f'No ledger like "{ledger}".'}
    today = timezone.localdate()
    f, t = _date(from_date, _fy_start(tenant)), _date(to_date, today)
    qs = LedgerEntry.objects.filter(tenant=tenant, ledger=l, entry_date__gte=f, entry_date__lte=t)
    months = {}
    for e in qs.values('entry_date', 'debit', 'credit'):
        k = e['entry_date'].strftime('%b %Y')
        m = months.setdefault(k, {'month': k, 'debit': ZERO, 'credit': ZERO})
        m['debit'] += e['debit']
        m['credit'] += e['credit']
    top = (qs.select_related('voucher', 'voucher__party_ledger').order_by('-debit', '-credit')[:10])
    tot = qs.aggregate(dr=Sum('debit'), cr=Sum('credit'))
    net = (tot['dr'] or ZERO) - (tot['cr'] or ZERO)
    if l.nature == Nature.INCOME:
        net = -net
    return {'ledger': l.name, 'nature': l.nature, 'from': f, 'to': t, 'net': net, 'debits': tot['dr'] or ZERO,
            'credits': tot['cr'] or ZERO, 'by_month': list(months.values()),
            'largest_entries': [{'voucher': e.voucher.voucher_number, 'date': e.entry_date, 'debit': e.debit, 'credit': e.credit,
                                 'party': e.voucher.party_ledger.name if e.voucher.party_ledger else '',
                                 'narration': e.voucher.narration[:80]} for e in top]}


def t_profit_and_loss(tenant, from_date=None, to_date=None):
    from .services import compute_balances
    today = timezone.localdate()
    f, t = _date(from_date, _fy_start(tenant)), _date(to_date, today)
    ledgers = list(Ledger.objects.filter(tenant=tenant, nature__in=[Nature.INCOME, Nature.EXPENSE]).select_related('group'))
    bal = compute_balances(tenant, f, t, ledgers)
    inc = [(l, bal[l.id]['credit'] - bal[l.id]['debit']) for l in ledgers if l.nature == Nature.INCOME]
    exp = [(l, bal[l.id]['debit'] - bal[l.id]['credit']) for l in ledgers if l.nature == Nature.EXPENSE]
    ti, te = sum((a for _, a in inc), ZERO), sum((a for _, a in exp), ZERO)
    gp = (sum((a for l, a in inc if l.group.affects_gross_profit), ZERO) - sum((a for l, a in exp if l.group.affects_gross_profit), ZERO))
    return {'from': f, 'to': t, 'income': ti, 'expenses': te, 'gross_profit': gp, 'net_profit': ti - te,
            'net_margin_pct': round(float((ti - te) / ti * 100), 1) if ti else None,
            'income_heads': [{'ledger': l.name, 'amount': a} for l, a in sorted(inc, key=lambda x: -x[1]) if a][:8],
            'expense_heads': [{'ledger': l.name, 'amount': a} for l, a in sorted(exp, key=lambda x: -x[1]) if a][:10]}


def t_cash_position(tenant):
    from .services import compute_balances
    today = timezone.localdate()
    ls = list(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK], is_active=True))
    bal = compute_balances(tenant, today, today, ls)
    rows = [{'account': l.name, 'kind': l.kind, 'balance': bal[l.id]['closing']} for l in ls]
    return {'as_of': today, 'accounts': sorted(rows, key=lambda r: -r['balance']), 'total': sum((r['balance'] for r in rows), ZERO)}


def t_outstanding(tenant, kind='receivable', party=None):
    from . import reports
    kind = 'payable' if str(kind).lower().startswith('pay') else 'receivable'
    pid = find_ledger(tenant, party, [LedgerKind.CUSTOMER, LedgerKind.VENDOR]).id if party and find_ledger(tenant, party) else None
    r = reports.outstanding(tenant, kind, timezone.localdate(), pid)
    return {'kind': kind, 'summary': r['summary'],
            'parties': [{'name': p['name'], 'total': p['total'], 'overdue': p['overdue'],
                         'oldest_days_overdue': max((b['days_overdue'] for b in p['bills']), default=0),
                         'bills': [{'bill': b['bill_reference'], 'date': b['bill_date'], 'pending': b['pending'],
                                    'days_overdue': b['days_overdue']} for b in p['bills'][:6]]} for p in r['parties'][:12]]}


def t_search_vouchers(tenant, text=None, party=None, voucher_type=None, from_date=None, to_date=None,
                      min_amount=None, max_amount=None, order='latest', limit=15):
    qs = Voucher.objects.filter(tenant=tenant, status__in=[VoucherStatus.POSTED, VoucherStatus.PENDING_APPROVAL],
                                reversal_of__isnull=True).select_related('party_ledger')
    if text:
        qs = qs.filter(Q(narration__icontains=text) | Q(reference_number__icontains=text) | Q(voucher_number__icontains=text)
                       | Q(lines__ledger__name__icontains=text)).distinct()
    if party:
        qs = qs.filter(party_ledger__name__icontains=party)
    if voucher_type:
        vt = str(voucher_type).upper().replace(' ', '_')
        if vt in VoucherType.values:
            qs = qs.filter(voucher_type=vt)
    if from_date:
        qs = qs.filter(voucher_date__gte=_date(from_date, None))
    if to_date:
        qs = qs.filter(voucher_date__lte=_date(to_date, None))
    if min_amount not in (None, ''):
        qs = qs.filter(amount__gte=Decimal(str(min_amount)))
    if max_amount not in (None, ''):
        qs = qs.filter(amount__lte=Decimal(str(max_amount)))
    qs = qs.order_by('-amount') if order == 'largest' else qs.order_by('-voucher_date', '-created_at')
    limit = max(1, min(int(limit or 15), 40))
    return {'count': qs.count(), 'vouchers': [{
        'number': v.voucher_number or '(awaiting approval)', 'type': v.get_voucher_type_display(), 'date': v.voucher_date,
        'amount': v.amount, 'party': v.party_ledger.name if v.party_ledger else '', 'narration': v.narration[:100],
        'status': v.get_status_display()} for v in qs[:limit]]}


def t_compare_months(tenant, month=None, compare='previous'):
    from .variance import explain
    today = timezone.localdate()
    m = _date(f'{month}-01' if month and len(str(month)) == 7 else month, today.replace(day=1)).replace(day=1)
    r = explain(tenant, m, compare if compare in ('previous', 'last_year', 'budget') else 'previous')
    return {'period': r['period']['label'], 'compared_with': r['compare']['label'], 'totals': r['totals'], 'summary': r['summary'],
            'heads': [{'ledger': h['ledger'], 'current': h['current'], 'compare': h['compare'], 'difference': h['difference'],
                       'why': h['notes']} for h in r['heads'][:8]]}


def t_gst_summary(tenant, month=None):
    from .insights import _gst_ledger_ids, _movement
    from .itc import at_risk
    today = timezone.localdate()
    start = _date(f'{month}-01' if month and len(str(month)) == 7 else month, (today.replace(day=1) - timedelta(days=1)).replace(day=1)).replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    ledgers = list(Ledger.objects.filter(tenant=tenant, kind=LedgerKind.TAX))
    out_ids, in_ids = _gst_ledger_ids(tenant, ledgers)
    o_dr, o_cr = _movement(tenant, out_ids, start, end)
    i_dr, i_cr = _movement(tenant, in_ids, start, end)
    risk = at_risk(tenant)
    return {'month': start.strftime('%B %Y'), 'output_gst': o_cr - o_dr, 'input_gst': i_dr - i_cr,
            'net_payable': (o_cr - o_dr) - (i_dr - i_cr), 'due_date': (end + timedelta(days=20)),
            'itc_at_risk_total': risk['total_at_risk'], 'last_2b_imported': risk['last_2b_period'],
            'suppliers_with_itc_at_risk': [{'name': s['name'], 'at_risk': s['at_risk']} for s in risk['suppliers'][:5]]}


def t_health_and_alerts(tenant):
    from .guardian import run
    from .insights import command_centre
    g = run(tenant)
    d = command_centre(tenant)
    return {'books_health_score': d['health']['score'], 'grade': d['health']['grade'],
            'failed_checks': [c['detail'] for c in d['health']['checks'] if not c['ok']],
            'guardian_open': g['counts'],
            'top_findings': [{'severity': f['severity'], 'title': f['title'], 'detail': f['detail'], 'voucher': f['voucher_number']}
                             for f in g['findings'] if f['open']][:8],
            'upcoming_due_dates': [{'date': c['date'], 'what': c['title'], 'amount': c['amount']} for c in d['compliance'][:5]]}


def t_cash_forecast(tenant):
    from .forecast import learning_forecast
    f = learning_forecast(tenant, save_snapshot=False)
    b = f['base']
    return {'opening_cash': b['opening'], 'ending_cash_in_13_weeks': b['ending'], 'lowest': b['lowest'],
            'lowest_week': b['lowest_week']['label'] if b['lowest_week'] else None, 'goes_negative': b['shortfall'],
            'weeks': [{'week_of': w['label'], 'in': w['inflow'], 'out': w['outflow'], 'closing': w['closing']} for w in b['weeks']],
            'learned': {k: f['learned'][k] for k in ('weekly_spend', 'weekly_sales', 'collect_days', 'pay_days')},
            'forecast_accuracy_pct': f['accuracy']['accuracy_pct']}


def t_top_parties(tenant, kind='customers', from_date=None, to_date=None, n=10):
    today = timezone.localdate()
    f, t = _date(from_date, _fy_start(tenant)), _date(to_date, today)
    vt = VoucherType.PURCHASE if str(kind).lower().startswith(('sup', 'ven', 'cred')) else VoucherType.SALES
    rows = (Voucher.objects.filter(tenant=tenant, voucher_type=vt, status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                   voucher_date__gte=f, voucher_date__lte=t, party_ledger__isnull=False)
            .values('party_ledger__name').annotate(total=Sum('amount')).order_by('-total'))
    total = sum((r['total'] for r in rows), ZERO)
    n = max(1, min(int(n or 10), 25))
    return {'kind': 'suppliers' if vt == VoucherType.PURCHASE else 'customers', 'from': f, 'to': t, 'total': total,
            'parties': [{'name': r['party_ledger__name'], 'amount': r['total'],
                         'share_pct': round(float(r['total'] / total * 100), 1) if total else None} for r in rows[:n]]}


DATE_P = {'type': 'string', 'description': 'YYYY-MM-DD'}
TOOLS = [
    ('find_ledgers', t_find_ledgers, 'List ledgers (accounts) whose name or group matches a word, with today\'s balances.',
     {'query': {'type': 'string'}}, []),
    ('ledger_balance', t_ledger_balance, 'Balance of one ledger (by name, fuzzy-matched) on a date, plus this year\'s totals.',
     {'ledger': {'type': 'string'}, 'as_of': DATE_P}, ['ledger']),
    ('ledger_movement', t_ledger_movement, 'Month-by-month movement of one ledger between two dates and its largest entries — '
     'use for "how much did we spend on X".', {'ledger': {'type': 'string'}, 'from_date': DATE_P, 'to_date': DATE_P}, ['ledger']),
    ('profit_and_loss', t_profit_and_loss, 'Income, expenses, gross and net profit between two dates with the top heads. '
     'Defaults to this financial year to date.', {'from_date': DATE_P, 'to_date': DATE_P}, []),
    ('cash_position', t_cash_position, 'Balance of every cash and bank account today.', {}, []),
    ('outstanding', t_outstanding, 'Receivables (customers owe us) or payables (we owe suppliers) with ageing and overdue bills.',
     {'kind': {'type': 'string', 'enum': ['receivable', 'payable']}, 'party': {'type': 'string'}}, ['kind']),
    ('search_vouchers', t_search_vouchers, 'Find vouchers by words in narration / bill number / ledger, party, type, dates and amount. '
     'order "largest" sorts by amount.', {
         'text': {'type': 'string'}, 'party': {'type': 'string'},
         'voucher_type': {'type': 'string', 'enum': [v for v in VoucherType.values]},
         'from_date': DATE_P, 'to_date': DATE_P, 'min_amount': {'type': 'number'}, 'max_amount': {'type': 'number'},
         'order': {'type': 'string', 'enum': ['latest', 'largest']}, 'limit': {'type': 'integer'}}, []),
    ('compare_months', t_compare_months, 'Why income, expenses and profit changed in a month versus the previous month, the '
     'same month last year, or the budget — with the causes per head.', {
         'month': {'type': 'string', 'description': 'YYYY-MM'}, 'compare': {'type': 'string', 'enum': ['previous', 'last_year', 'budget']}}, []),
    ('gst_summary', t_gst_summary, 'Output GST, input GST and net GST payable for a month, and input credit at risk (GSTR-2B).',
     {'month': {'type': 'string', 'description': 'YYYY-MM'}}, []),
    ('health_and_alerts', t_health_and_alerts, 'Books-health score, open Guardian (fraud / error) findings and upcoming tax due dates.', {}, []),
    ('cash_forecast', t_cash_forecast, 'The learning 13-week cash forecast: weekly inflows, outflows and closing cash.', {}, []),
    ('top_parties', t_top_parties, 'Biggest customers (by sales) or suppliers (by purchases) between two dates.', {
        'kind': {'type': 'string', 'enum': ['customers', 'suppliers']}, 'from_date': DATE_P, 'to_date': DATE_P, 'n': {'type': 'integer'}}, []),
]
TOOL_FNS = {name: fn for name, fn, *_ in TOOLS}


def claude_tools():
    return [{'name': name, 'description': desc,
             'input_schema': {'type': 'object', 'properties': props, 'required': req, 'additionalProperties': False}}
            for name, _, desc, props, req in TOOLS]


def run_tool(tenant, name, args):
    fn = TOOL_FNS.get(name)
    if not fn:
        return {'error': f'Unknown tool {name}'}
    allowed = next(props for n, _, _, props, _ in TOOLS if n == name)
    clean = {k: v for k, v in (args or {}).items() if k in allowed and v not in (None, '')}
    try:
        return _clean(fn(tenant, **clean))
    except Exception as exc:                                # a bad argument must not end the conversation
        return {'error': f'Could not run {name}: {exc}'}


# ─────────────────────────────────────────────────────────────────────────────
# Claude engine
# ─────────────────────────────────────────────────────────────────────────────

def _system(tenant):
    from .services import get_settings
    s = get_settings(tenant)
    today = timezone.localdate()
    return (
        f'You are the finance assistant inside ApoCorp Finance for {s.legal_name or tenant.company_name}, an Indian company. '
        f'Today is {today:%A %d %B %Y}. The financial year runs April to March. Amounts are rupees; write large ones in '
        'lakh / crore (₹4.25 L, ₹1.2 Cr).\n'
        'Get every figure from the tools — never estimate or invent numbers. If the tools cannot answer, say what is missing. '
        'Lead with the answer in one sentence, then the few details that matter. Use a short markdown table when listing more '
        'than three items. Mention voucher numbers exactly as the tools give them. Write for a business owner, not an accountant. '
        'You can only read the books; if asked to change anything, explain where in the app to do it.'
    )


def ask_claude(tenant, question, history):
    from .ai import create, text_of
    messages = []
    for turn in (history or [])[-8:]:
        if turn.get('role') in ('user', 'assistant') and turn.get('text'):
            messages.append({'role': turn['role'], 'content': str(turn['text'])[:4000]})
    messages.append({'role': 'user', 'content': question[:2000]})
    used = []
    for _ in range(8):
        response = create(tenant, system=_system(tenant), tools=claude_tools(), messages=messages,
                          output_config={'effort': 'medium'})
        if response.stop_reason != 'tool_use':
            return text_of(response), used
        messages.append({'role': 'assistant', 'content': response.content})
        results = []
        for block in response.content:
            if block.type == 'tool_use':
                used.append({'tool': block.name, 'input': block.input})
                results.append({'type': 'tool_result', 'tool_use_id': block.id,
                                'content': json.dumps(run_tool(tenant, block.name, block.input))[:60000]})
        messages.append({'role': 'user', 'content': results})
    return 'That needed too many steps. Try asking a narrower question.', used


# ─────────────────────────────────────────────────────────────────────────────
# Offline engine
# ─────────────────────────────────────────────────────────────────────────────

MONTH_NAMES = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTH_NAMES.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})


def parse_period(tenant, q):
    """(from, to, label) from words like 'this month', 'last quarter', 'in August', 'last year'. Default: this FY."""
    today = timezone.localdate()
    fy = _fy_start(tenant)
    ql = q.lower()
    first = today.replace(day=1)
    prev_end = first - timedelta(days=1)
    qs = date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
    if 'today' in ql:
        return today, today, 'today'
    if 'yesterday' in ql:
        y = today - timedelta(days=1)
        return y, y, 'yesterday'
    if 'this week' in ql:
        return today - timedelta(days=today.weekday()), today, 'this week'
    if 'last week' in ql:
        s = today - timedelta(days=today.weekday() + 7)
        return s, s + timedelta(days=6), 'last week'
    if 'this month' in ql or 'mtd' in ql:
        return first, today, 'this month'
    if 'last month' in ql or 'previous month' in ql:
        return prev_end.replace(day=1), prev_end, prev_end.strftime('%B %Y')
    if 'this quarter' in ql:
        return qs, today, 'this quarter'
    if 'last quarter' in ql:
        e = qs - timedelta(days=1)
        return date(e.year, e.month - 2, 1), e, 'last quarter'
    if re.search(r'last (financial )?year|previous year|last fy', ql):
        s = date(fy.year - 1, fy.month, 1)
        return s, fy - timedelta(days=1), f'FY {s.year}-{str(s.year + 1)[2:]}'
    m = re.search(r'\b(' + '|'.join(sorted(MONTH_NAMES, key=len, reverse=True)) + r')\b\.?\s*(\d{4})?', ql)
    if m:
        mon = MONTH_NAMES[m.group(1)]
        year = int(m.group(2)) if m.group(2) else (today.year if mon <= today.month else today.year - 1)
        s = date(year, mon, 1)
        return s, date(year, mon, calendar.monthrange(year, mon)[1]), s.strftime('%B %Y')
    return fy, today, 'this financial year'


def _table(headers, rows):
    out = ['| ' + ' | '.join(headers) + ' |', '|' + '---|' * len(headers)]
    out += ['| ' + ' | '.join(str(c) for c in r) + ' |' for r in rows]
    return '\n'.join(out)


def ask_offline(tenant, question):
    q = question.strip()
    ql = q.lower()
    used = []

    def call(name, **kw):
        used.append({'tool': name, 'input': kw})
        return _clean(TOOL_FNS[name](tenant, **kw))

    f, t, label = parse_period(tenant, q)
    iso = lambda d: d.isoformat()

    if re.search(r'forecast|runway|run out|next \d+ weeks|cash (flow )?projection', ql):
        r = call('cash_forecast')
        head = (f'Cash is forecast to go **negative** in the week of {r["lowest_week"]} (low of {_short(r["lowest"])}).'
                if r['goes_negative'] else f'Cash stays positive for 13 weeks: from {_short(r["opening_cash"])} to '
                f'{_short(r["ending_cash_in_13_weeks"])}, lowest {_short(r["lowest"])} (week of {r["lowest_week"]}).')
        return head + '\n\n' + _table(['Week of', 'In', 'Out', 'Closing'],
                                      [[w['week_of'], _short(w['in']), _short(w['out']), _short(w['closing'])] for w in r['weeks'][:8]]), used
    if re.search(r'\b(cash|bank)\b.*\b(balance|position|have|hand|available)\b|how much (cash|money)|bank balance', ql):
        r = call('cash_position')
        return (f'You have **{_short(r["total"])}** across cash and bank today.\n\n'
                + _table(['Account', 'Balance'], [[a['account'], _short(a['balance'])] for a in r['accounts']])), used
    if re.search(r'who owes|owe us|receivable|debtor|customers? (owe|overdue|pending)|to collect|outstanding from', ql):
        r = call('outstanding', kind='receivable')
        s = r['summary']
        overdue = sum(Decimal(s[k]) for k in ('d0_30', 'd31_60', 'd61_90', 'd90_plus'))
        return (f'Customers owe **{_short(s["total"])}**, of which {_short(overdue)} is overdue '
                f'({_short(s["d90_plus"])} for more than 90 days).\n\n'
                + _table(['Customer', 'Owes', 'Overdue', 'Oldest'], [[p['name'], _short(p['total']), _short(p['overdue']),
                                                                      f'{p["oldest_days_overdue"]} days'] for p in r['parties'][:8]])), used
    if re.search(r'we owe|payable|creditor|suppliers? (to pay|dues|owe)|to pay|outstanding to', ql) and not re.search(r'\bgst|\btds\b|\btax', ql):
        r = call('outstanding', kind='payable')
        s = r['summary']
        return (f'You owe suppliers **{_short(s["total"])}**.\n\n'
                + _table(['Supplier', 'We owe', 'Overdue'], [[p['name'], _short(p['total']), _short(p['overdue'])] for p in r['parties'][:8]])), used
    if re.search(r'\bwhy\b|compare|variance|\bvs\b|versus|what changed', ql):
        month = f.strftime('%Y-%m') if label not in ('this financial year',) else timezone.localdate().strftime('%Y-%m')
        mode = 'last_year' if 'last year' in ql else 'budget' if 'budget' in ql else 'previous'
        r = call('compare_months', month=month, compare=mode)
        lines = '\n'.join(f'- {x}' for x in r['summary'])
        return f'**{r["period"]} vs {r["compared_with"]}**\n\n{lines}', used
    if re.search(r'\bgst\b|gstr|input credit|\bitc\b', ql):
        month = f.strftime('%Y-%m') if label != 'this financial year' else None
        r = call('gst_summary', month=month) if month else call('gst_summary')
        return (f'GST for **{r["month"]}**: output {_short(r["output_gst"])}, input credit {_short(r["input_gst"])}, '
                f'net payable **{_short(max(Decimal(r["net_payable"]), ZERO))}** by {date.fromisoformat(r["due_date"]):%d %b %Y}.'
                + (f'\n\nInput credit at risk (missing from GSTR-2B): {_short(r["itc_at_risk_total"])}.' if Decimal(r['itc_at_risk_total']) else '')), used
    if re.search(r'health|risk|fraud|guardian|alert|problem|issue|red flag', ql):
        r = call('health_and_alerts')
        items = '\n'.join(f'- **{x["title"]}** — {x["detail"]}' for x in r['top_findings'][:5]) or '- Nothing open.'
        return f'Books health is **{r["books_health_score"]}/100 ({r["grade"]})**.\n\n{items}', used
    if re.search(r'(top|biggest|largest|main)\s+(\d+\s+)?(customer|client|buyer)', ql):
        r = call('top_parties', kind='customers', from_date=iso(f), to_date=iso(t))
        return (f'Top customers for {label} (total sales {_short(r["total"])}):\n\n'
                + _table(['Customer', 'Sales', 'Share'], [[p['name'], _short(p['amount']), f'{p["share_pct"]}%'] for p in r['parties'][:10]])), used
    if re.search(r'(top|biggest|largest|main)\s+(\d+\s+)?(supplier|vendor)', ql):
        r = call('top_parties', kind='suppliers', from_date=iso(f), to_date=iso(t))
        return (f'Top suppliers for {label} (total purchases {_short(r["total"])}):\n\n'
                + _table(['Supplier', 'Purchases', 'Share'], [[p['name'], _short(p['amount']), f'{p["share_pct"]}%'] for p in r['parties'][:10]])), used
    if re.search(r'(biggest|largest|highest|top)\s+(\d+\s+)?(payment|voucher|bill|expense|receipt|transaction)', ql):
        vt = next((v for k, v in (('payment', 'PAYMENT'), ('receipt', 'RECEIPT'), ('expense', 'EXPENSE'), ('bill', 'PURCHASE')) if k in ql), None)
        r = call('search_vouchers', voucher_type=vt, from_date=iso(f), to_date=iso(t), order='largest', limit=10)
        return (f'Largest {("" if not vt else vt.lower() + " ")}vouchers for {label}:\n\n'
                + _table(['Voucher', 'Date', 'Party', 'Amount'], [[v['number'], v['date'], v['party'] or '—', _short(v['amount'])] for v in r['vouchers']])), used
    m = re.search(r'(?:spen[dt]|spending|expenses?|cost|paid|pay)\s+(?:on|for|towards)\s+([a-z0-9 &\-]+?)(?:\s+(?:this|last|in|during|for)\b|\?|$)', ql)
    if m:
        l = find_ledger(tenant, m.group(1).strip())
        if l:
            r = call('ledger_movement', ledger=l.name, from_date=iso(f), to_date=iso(t))
            body = _table(['Month', 'Amount'], [[x['month'], _short(Decimal(x['debit']) - Decimal(x['credit']))] for x in r['by_month']])
            return f'**{l.name}** for {label}: {_short(r["net"])}.\n\n{body}', used
    if re.search(r'profit|loss|p\s*&\s*l|margin|bottom line|earn', ql):
        r = call('profit_and_loss', from_date=iso(f), to_date=iso(t))
        word = 'profit' if Decimal(r['net_profit']) >= 0 else 'loss'
        return (f'Net {word} for {label} is **{_short(abs(Decimal(r["net_profit"])))}** on income of {_short(r["income"])}'
                + (f' ({r["net_margin_pct"]}% margin).' if r['net_margin_pct'] is not None else '.')
                + '\n\nBiggest expenses:\n\n' + _table(['Head', 'Amount'], [[x['ledger'], _short(x['amount'])] for x in r['expense_heads'][:6]])), used
    if re.search(r'sales|revenue|turnover|income', ql):
        r = call('profit_and_loss', from_date=iso(f), to_date=iso(t))
        return (f'Income for {label} is **{_short(r["income"])}**.\n\n'
                + _table(['Head', 'Amount'], [[x['ledger'], _short(x['amount'])] for x in r['income_heads']])), used
    if re.search(r'expense|spend|spent|cost', ql):
        r = call('profit_and_loss', from_date=iso(f), to_date=iso(t))
        return (f'Expenses for {label} are **{_short(r["expenses"])}**.\n\n'
                + _table(['Head', 'Amount'], [[x['ledger'], _short(x['amount'])] for x in r['expense_heads']])), used
    m = re.search(r'(?:balance of|balance for|how much is in|what is)\s+(.+?)(?:\s+balance)?\??$', ql) or re.search(r'^(.+?)\s+balance\??$', ql)
    name = m.group(1).strip() if m else ''
    l = find_ledger(tenant, name) if name else None
    if not l:
        words = [w for w in re.findall(r'[a-z0-9&]+', ql) if len(w) > 3]
        for w in words:
            l = find_ledger(tenant, w)
            if l and w in l.name.lower():
                break
            l = None
    if l:
        r = call('ledger_balance', ledger=l.name)
        overdrawn = ' (overdrawn)' if l.kind == LedgerKind.BANK and Decimal(r['closing']) < 0 else ''
        return (f'**{r["ledger"]}** ({r["group"]}) balance today: **{_short(abs(Decimal(r["closing"])))} {r["closing_side"]}**{overdrawn}. '
                f'This year: debits {_short(r["debits_this_year"])}, credits {_short(r["credits_this_year"])}.'), used
    if re.search(r'find|show|search|list', ql):
        text = re.sub(r'^(find|show|search|list)( me)?( all)?( the)?', '', ql).strip(' ?')
        r = call('search_vouchers', text=text or None, from_date=iso(f), to_date=iso(t))
        return (f'{r["count"]} voucher(s) found.\n\n' + _table(['Voucher', 'Date', 'Party', 'Amount'],
                [[v['number'], v['date'], v['party'] or '—', _short(v['amount'])] for v in r['vouchers'][:10]])), used
    return ('I can show you how to do any job step by step - try "How do I make a payment voucher?" or '
            '"How do I create a ledger?".\n\nI can also answer questions like:\n- How much cash do we have?\n- Who owes us the most?\n- What is our profit this month?\n'
            '- How much did we spend on rent last quarter?\n- Why did profit change last month?\n- Biggest payments this year\n'
            '- GST payable for August\n- Cash forecast for the next 13 weeks\n- Any risks or red flags?\n\n'
            'Turn on AI in Finance Settings to ask anything in your own words.'), used


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def ask(tenant, user, question, history=None, guide=None):
    from . import howto
    from .ai import AIUnavailable, status
    question = (question or '').strip()
    if not question:
        from .services import fail
        fail('Type a question.')
    engine, note, actions = 'offline', '', []
    # "How do I ..." - step-by-step guides written for these screens (exact labels), with buttons to open the page.
    g = howto.by_key(guide) if guide else howto.match(question)
    if g or howto.is_overview(question):
        answer, actions = howto.answer(g) if g else (howto.overview(), [])
        AssistantLog.objects.create(tenant=tenant, question=question[:2000], answer=answer[:8000], engine='guide',
                                    tools_used=[{'tool': 'how_to', 'input': {'guide': g[0] if g else 'overview'}}], user=user)
        return {'answer': answer, 'engine': 'guide', 'note': '', 'tools_used': [], 'voucher_links': {}, 'actions': actions}
    if status(tenant)['ready']:
        try:
            answer, used = ask_claude(tenant, question, history)
            engine = 'claude'
        except AIUnavailable as exc:
            answer, used = ask_offline(tenant, question)
            note = f'AI was unavailable ({exc}) — answered offline.'
    else:
        answer, used = ask_offline(tenant, question)
    numbers = sorted(set(VOUCHER_NO.findall(answer)))
    links = {v.voucher_number: str(v.id) for v in Voucher.objects.filter(tenant=tenant, voucher_number__in=numbers)}
    AssistantLog.objects.create(tenant=tenant, question=question[:2000], answer=answer[:8000], engine=engine,
                                tools_used=_clean(used)[:20], user=user)
    return {'answer': answer, 'engine': engine, 'note': note, 'tools_used': [u['tool'] for u in used], 'voucher_links': links,
            'actions': actions}
