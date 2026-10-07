# apps/finance/statements.py
"""
Statutory statements.

  schedule3()   Balance Sheet and Statement of Profit & Loss in the Companies Act Schedule III
                (Division I) layout, with previous-year figures.
  cash_flow()   Cash Flow Statement, indirect method (AS 3 / Ind AS 7), with a built-in check
                that the net change equals the change in cash & cash equivalents.

Every ledger is placed on a Schedule III line automatically from its group (and, for expenses,
from its name — salaries, interest, depreciation). The automatic choice can be overridden per
group or per ledger with schedule3_head.
"""

import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from .models import AccountGroup, FinancialYear, Ledger, LedgerKind, Nature
from .models_ext import AssetCategory
from .services import compute_balances, fy_start_for, get_financial_year, get_settings

ZERO = Decimal('0.00')

BS_HEADS = [
    # (key, label, side, section)
    ('SHARE_CAPITAL', 'Share capital', 'EL', "Shareholders' funds"),
    ('OTHER_EQUITY', 'Reserves and surplus', 'EL', "Shareholders' funds"),
    ('LONG_TERM_BORROWINGS', 'Long-term borrowings', 'EL', 'Non-current liabilities'),
    ('LONG_TERM_PROVISIONS', 'Long-term provisions', 'EL', 'Non-current liabilities'),
    ('SHORT_TERM_BORROWINGS', 'Short-term borrowings', 'EL', 'Current liabilities'),
    ('TRADE_PAYABLES', 'Trade payables', 'EL', 'Current liabilities'),
    ('OTHER_CURRENT_LIABILITIES', 'Other current liabilities', 'EL', 'Current liabilities'),
    ('SHORT_TERM_PROVISIONS', 'Short-term provisions', 'EL', 'Current liabilities'),
    ('PPE', 'Property, plant and equipment (net)', 'A', 'Non-current assets'),
    ('NON_CURRENT_INVESTMENTS', 'Non-current investments', 'A', 'Non-current assets'),
    ('LONG_TERM_LOANS_ADVANCES', 'Long-term loans and advances', 'A', 'Non-current assets'),
    ('INVENTORIES', 'Inventories', 'A', 'Current assets'),
    ('TRADE_RECEIVABLES', 'Trade receivables', 'A', 'Current assets'),
    ('CASH', 'Cash and cash equivalents', 'A', 'Current assets'),
    ('SHORT_TERM_LOANS_ADVANCES', 'Short-term loans and advances', 'A', 'Current assets'),
    ('OTHER_CURRENT_ASSETS', 'Other current assets', 'A', 'Current assets'),
]
PL_HEADS = [
    ('REVENUE', 'Revenue from operations', 'I'),
    ('OTHER_INCOME', 'Other income', 'I'),
    ('MATERIALS', 'Cost of materials consumed / purchases of stock-in-trade', 'E'),
    ('EMPLOYEE', 'Employee benefits expense', 'E'),
    ('FINANCE', 'Finance costs', 'E'),
    ('DEPRECIATION', 'Depreciation and amortisation expense', 'E'),
    ('OTHER_EXPENSES', 'Other expenses', 'E'),
    ('TAX', 'Tax expense', 'E'),
]
HEAD_LABEL = {k: v[1] for k, *v in [(h[0], *h) for h in BS_HEADS + PL_HEADS]}

CODE_HEAD = {
    'CAPITAL': 'SHARE_CAPITAL', 'RESERVES_SURPLUS': 'OTHER_EQUITY',
    'SECURED_LOANS': 'LONG_TERM_BORROWINGS', 'UNSECURED_LOANS': 'LONG_TERM_BORROWINGS', 'LOANS_LIABILITY': 'LONG_TERM_BORROWINGS',
    'BANK_OD': 'SHORT_TERM_BORROWINGS', 'SUNDRY_CREDITORS': 'TRADE_PAYABLES', 'PROVISIONS': 'SHORT_TERM_PROVISIONS',
    'DUTIES_TAXES': 'OTHER_CURRENT_LIABILITIES', 'SUSPENSE': 'OTHER_CURRENT_LIABILITIES', 'BRANCH_DIVISIONS': 'OTHER_CURRENT_LIABILITIES',
    'CURRENT_LIABILITIES': 'OTHER_CURRENT_LIABILITIES',
    'FIXED_ASSETS': 'PPE', 'INVESTMENTS': 'NON_CURRENT_INVESTMENTS', 'STOCK_IN_HAND': 'INVENTORIES',
    'SUNDRY_DEBTORS': 'TRADE_RECEIVABLES', 'BANK_ACCOUNTS': 'CASH', 'CASH_IN_HAND': 'CASH',
    'LOANS_ADVANCES_ASSET': 'SHORT_TERM_LOANS_ADVANCES', 'DEPOSITS_ASSET': 'SHORT_TERM_LOANS_ADVANCES',
    'CURRENT_ASSETS': 'OTHER_CURRENT_ASSETS', 'MISC_EXPENSES_ASSET': 'OTHER_CURRENT_ASSETS',
    'SALES_ACCOUNTS': 'REVENUE', 'DIRECT_INCOMES': 'REVENUE', 'INDIRECT_INCOMES': 'OTHER_INCOME',
    'PURCHASE_ACCOUNTS': 'MATERIALS', 'DIRECT_EXPENSES': 'OTHER_EXPENSES', 'INDIRECT_EXPENSES': 'OTHER_EXPENSES',
}
NAME_RULES = [
    (r'depreciation|amorti[sz]ation', 'DEPRECIATION'),
    (r'salar|wage|bonus|provident|\bpf\b|\besi\b|gratuity|staff welfare|employee|stipend|leave encash', 'EMPLOYEE'),
    (r'interest(?! received| income)|loan processing|finance charge', 'FINANCE'),
    (r'income.?tax|current tax|deferred tax', 'TAX'),
]


class Classifier:
    def __init__(self, tenant):
        self.groups = {g.id: g for g in AccountGroup.objects.filter(tenant=tenant)}
        self.dep_ledgers = set(AssetCategory.objects.filter(tenant=tenant).values_list('dep_expense_ledger_id', flat=True))

    def _codes(self, gid):
        node, out, guard = self.groups.get(gid), [], 0
        while node and guard < 20:
            out.append(node)
            node, guard = self.groups.get(node.parent_id), guard + 1
        return out

    def head(self, ledger):
        if ledger.schedule3_head:
            return ledger.schedule3_head
        chain = self._codes(ledger.group_id)
        for g in chain:
            if g.schedule3_head:
                return g.schedule3_head
        if ledger.nature == Nature.EXPENSE:
            if ledger.id in self.dep_ledgers:
                return 'DEPRECIATION'
            for pattern, head in NAME_RULES:
                if re.search(pattern, ledger.name.lower()):
                    return head
        for g in chain:
            if g.system_code in CODE_HEAD:
                return CODE_HEAD[g.system_code]
        return {'ASSET': 'OTHER_CURRENT_ASSETS', 'LIABILITY': 'OTHER_CURRENT_LIABILITIES',
                'INCOME': 'OTHER_INCOME', 'EXPENSE': 'OTHER_EXPENSES'}[ledger.nature]

    def bs_head(self, ledger, balance):
        """Balance-sheet line for a balance, moving wrong-side party and bank balances to the right side."""
        h = self.head(ledger)
        if ledger.kind == LedgerKind.CUSTOMER and balance < 0:
            return 'OTHER_CURRENT_LIABILITIES'           # advances from customers
        if ledger.kind == LedgerKind.VENDOR and balance > 0:
            return 'SHORT_TERM_LOANS_ADVANCES'           # advances to suppliers
        if ledger.kind == LedgerKind.BANK:
            return 'SHORT_TERM_BORROWINGS' if balance < 0 else 'CASH'   # overdrawn account is a borrowing; cash credit in debit is cash
        if h in ('SHARE_CAPITAL', 'OTHER_EQUITY', 'PPE'):  # equity may be negative; PPE nets accumulated depreciation
            return h
        side = next((x[2] for x in BS_HEADS if x[0] == h), None)
        if side == 'A' and balance < 0:
            return 'OTHER_CURRENT_LIABILITIES'           # e.g. a deposit received booked under an asset group
        if side == 'EL' and balance > 0:
            return 'OTHER_CURRENT_ASSETS'                # e.g. a tax ledger with more input credit than output
        return h


def _prev_fy_end(tenant, as_of):
    fy = get_financial_year(tenant, as_of, required=False)
    start = fy.start_date if fy else fy_start_for(as_of)
    return start - timedelta(days=1), start


def _bs_values(tenant, as_of, clf, ledgers):
    fy = get_financial_year(tenant, as_of, required=False)
    start = fy.start_date if fy else fy_start_for(as_of)
    bal = compute_balances(tenant, start, as_of, ledgers)
    heads = defaultdict(lambda: ZERO)
    detail = defaultdict(list)
    profit = ZERO
    for l in ledgers:
        c = bal[l.id]['closing']
        if l.nature in (Nature.INCOME, Nature.EXPENSE):
            profit -= c
            continue
        if c == 0:
            continue
        h = clf.bs_head(l, c)
        side = next((x[2] for x in BS_HEADS if x[0] == h), 'A' if l.nature == Nature.ASSET else 'EL')
        amount = c if side == 'A' else -c
        heads[h] += amount
        detail[h].append({'ledger_id': str(l.id), 'ledger': l.name, 'amount': amount})
    heads['OTHER_EQUITY'] += profit
    if profit:
        detail['OTHER_EQUITY'].append({'ledger_id': None, 'ledger': 'Surplus in Statement of Profit & Loss (current year)', 'amount': profit})
    return heads, detail, profit


def _pl_values(tenant, start, end, clf, ledgers):
    bal = compute_balances(tenant, start, end, ledgers)
    heads = defaultdict(lambda: ZERO)
    detail = defaultdict(list)
    for l in ledgers:
        if l.nature not in (Nature.INCOME, Nature.EXPENSE):
            continue
        b = bal[l.id]
        amt = (b['credit'] - b['debit']) if l.nature == Nature.INCOME else (b['debit'] - b['credit'])
        if amt == 0:
            continue
        h = clf.head(l)
        heads[h] += amt
        detail[h].append({'ledger_id': str(l.id), 'ledger': l.name, 'amount': amt})
    return heads, detail


def schedule3(tenant, as_of):
    clf = Classifier(tenant)
    ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    prev_end, fy_start = _prev_fy_end(tenant, as_of)
    cur, cur_detail, _ = _bs_values(tenant, as_of, clf, ledgers)
    prev, _, _ = _bs_values(tenant, prev_end, clf, ledgers)
    bs_rows = []
    for key, label, side, section in BS_HEADS:
        if cur[key] or prev[key]:
            bs_rows.append({'key': key, 'label': label, 'side': side, 'section': section, 'current': cur[key], 'previous': prev[key],
                            'ledgers': sorted(cur_detail[key], key=lambda x: -abs(x['amount']))})
    tot = lambda vals, side: sum((vals[k] for k, _, s, _ in BS_HEADS if s == side), ZERO)

    pl_cur, pl_detail = _pl_values(tenant, fy_start, as_of, clf, ledgers)
    prev_start = fy_start_for(prev_end)
    pl_prev, _ = _pl_values(tenant, prev_start, prev_end, clf, ledgers)
    pl_rows = [{'key': k, 'label': lbl, 'type': t, 'current': pl_cur[k], 'previous': pl_prev[k],
                'ledgers': sorted(pl_detail[k], key=lambda x: -abs(x['amount']))}
               for k, lbl, t in PL_HEADS if pl_cur[k] or pl_prev[k]]
    inc = lambda v: v['REVENUE'] + v['OTHER_INCOME']
    exp = lambda v: sum((v[k] for k, _, t in PL_HEADS if t == 'E' and k != 'TAX'), ZERO)
    fy = get_financial_year(tenant, as_of, required=False)
    return {
        'as_of': as_of, 'previous_as_of': prev_end, 'financial_year': fy.name if fy else '',
        'balance_sheet': {'rows': bs_rows,
                          'total_equity_liabilities': {'current': tot(cur, 'EL'), 'previous': tot(prev, 'EL')},
                          'total_assets': {'current': tot(cur, 'A'), 'previous': tot(prev, 'A')},
                          'difference': tot(cur, 'A') - tot(cur, 'EL')},
        'profit_loss': {'rows': pl_rows,
                        'total_income': {'current': inc(pl_cur), 'previous': inc(pl_prev)},
                        'total_expenses': {'current': exp(pl_cur), 'previous': exp(pl_prev)},
                        'profit_before_tax': {'current': inc(pl_cur) - exp(pl_cur), 'previous': inc(pl_prev) - exp(pl_prev)},
                        'tax': {'current': pl_cur['TAX'], 'previous': pl_prev['TAX']},
                        'profit_after_tax': {'current': inc(pl_cur) - exp(pl_cur) - pl_cur['TAX'],
                                             'previous': inc(pl_prev) - exp(pl_prev) - pl_prev['TAX']}},
        'heads': [{'key': k, 'label': lbl} for k, lbl, *_ in BS_HEADS] + [{'key': k, 'label': lbl} for k, lbl, _ in PL_HEADS],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Cash flow (indirect)
# ─────────────────────────────────────────────────────────────────────────────

def cash_flow(tenant, from_date, to_date):
    clf = Classifier(tenant)
    ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    period = compute_balances(tenant, from_date, to_date, ledgers)
    open_bal = {l.id: period[l.id]['opening'] for l in ledgers}
    close_bal = {l.id: period[l.id]['closing'] for l in ledgers}
    accum_ids = set(AssetCategory.objects.filter(tenant=tenant).values_list('accum_dep_ledger_id', flat=True))

    pl = defaultdict(lambda: ZERO)
    pl_names = defaultdict(lambda: ZERO)
    for l in ledgers:
        if l.nature not in (Nature.INCOME, Nature.EXPENSE):
            continue
        b = period[l.id]
        amt = (b['credit'] - b['debit']) if l.nature == Nature.INCOME else (b['debit'] - b['credit'])
        pl[clf.head(l)] += amt
        pl_names[l.name.lower()] += amt
    income = pl['REVENUE'] + pl['OTHER_INCOME']
    expenses = sum((pl[k] for k, _, t in PL_HEADS if t == 'E' and k != 'TAX'), ZERO)
    pbt = income - expenses
    interest_income = sum((v for n, v in pl_names.items() if 'interest' in n and any(
        l.nature == Nature.INCOME and l.name.lower() == n for l in ledgers)), ZERO)
    profit_on_sale = sum((v for n, v in pl_names.items() if 'profit on sale' in n), ZERO)
    loss_on_sale = sum((v for n, v in pl_names.items() if 'loss on sale' in n), ZERO)

    # Balance-sheet movements by head (static head, no side switching, so opening and closing compare like with like)
    delta = defaultdict(lambda: ZERO)        # increase in the head's natural balance
    ppe_purchases = ZERO
    for l in ledgers:
        if l.nature not in (Nature.ASSET, Nature.LIABILITY):
            continue
        h = clf.head(l)
        change = close_bal[l.id] - open_bal[l.id]         # debit-positive
        side = next((x[2] for x in BS_HEADS if x[0] == h), 'A')
        delta[h] += change if side == 'A' else -change
        if h == 'PPE' and l.id not in accum_ids:
            ppe_purchases += period[l.id]['debit']
    pl_ledger = get_settings(tenant).profit_loss_ledger_id
    other_equity_change = sum(((close_bal[l.id] - open_bal[l.id]) * -1 for l in ledgers
                               if clf.head(l) == 'OTHER_EQUITY' and l.id != pl_ledger), ZERO)

    op = [
        ('Net profit before tax', pbt),
        ('Add: Depreciation and amortisation', pl['DEPRECIATION']),
        ('Add: Finance costs', pl['FINANCE']),
        ('Less: Interest income', -interest_income),
        ('Less: Profit on sale of fixed assets', -profit_on_sale),
        ('Add: Loss on sale of fixed assets', loss_on_sale),
    ]
    op_before_wc = sum((v for _, v in op), ZERO)
    wc = [
        ('(Increase) / decrease in trade receivables', -delta['TRADE_RECEIVABLES']),
        ('(Increase) / decrease in inventories', -delta['INVENTORIES']),
        ('(Increase) / decrease in loans and advances', -(delta['SHORT_TERM_LOANS_ADVANCES'] + delta['LONG_TERM_LOANS_ADVANCES'])),
        ('(Increase) / decrease in other current assets', -delta['OTHER_CURRENT_ASSETS']),
        ('Increase / (decrease) in trade payables', delta['TRADE_PAYABLES']),
        ('Increase / (decrease) in other current liabilities', delta['OTHER_CURRENT_LIABILITIES']),
        ('Increase / (decrease) in provisions', delta['SHORT_TERM_PROVISIONS'] + delta['LONG_TERM_PROVISIONS']),
    ]
    cash_from_ops = op_before_wc + sum((v for _, v in wc), ZERO)
    tax_paid = -pl['TAX']
    net_operating = cash_from_ops + tax_paid

    ppe_net_cash = -(delta['PPE'] + pl['DEPRECIATION']) + profit_on_sale - loss_on_sale
    sale_proceeds = ppe_net_cash + ppe_purchases
    investing = [
        ('Purchase of property, plant and equipment', -ppe_purchases),
        ('Proceeds from sale of fixed assets', sale_proceeds),
        ('(Purchase) / sale of investments', -delta['NON_CURRENT_INVESTMENTS']),
        ('Interest received', interest_income),
    ]
    net_investing = sum((v for _, v in investing), ZERO)
    financing = [
        ('Proceeds from / (repayment of) share capital', delta['SHARE_CAPITAL']),
        ('Other movements in reserves', other_equity_change),
        ('Proceeds from / (repayment of) long-term borrowings', delta['LONG_TERM_BORROWINGS']),
        ('Proceeds from / (repayment of) short-term borrowings', delta['SHORT_TERM_BORROWINGS']),
        ('Finance costs paid', -pl['FINANCE']),
    ]
    net_financing = sum((v for _, v in financing), ZERO)
    net_change = net_operating + net_investing + net_financing
    cash_ids = [l.id for l in ledgers if clf.head(l) == 'CASH']
    opening_cash = sum((open_bal[i] for i in cash_ids), ZERO)
    closing_cash = sum((close_bal[i] for i in cash_ids), ZERO)
    clean = lambda rows: [{'label': a, 'amount': b} for a, b in rows if b]
    return {
        'from_date': from_date, 'to_date': to_date,
        'operating': {'adjustments': clean(op), 'profit_before_wc': op_before_wc, 'working_capital': clean(wc),
                      'cash_generated': cash_from_ops, 'tax_paid': tax_paid, 'net': net_operating},
        'investing': {'rows': clean(investing), 'net': net_investing},
        'financing': {'rows': clean(financing), 'net': net_financing},
        'net_change': net_change, 'opening_cash': opening_cash, 'closing_cash': closing_cash,
        'difference': net_change - (closing_cash - opening_cash),
    }
