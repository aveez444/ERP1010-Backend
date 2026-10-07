# apps/finance/reports.py
"""
Read-side queries for finance reports. Nothing here writes data.
All amounts come back as Decimal; serializers/JSONRenderer turn them into strings.
"""

from collections import defaultdict
from datetime import date, timedelta

from django.db.models import Max, Min, Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from .models import (
    AccountGroup, BillType, Ledger, LedgerEntry, LedgerKind, Nature, Voucher, VoucherStatus,
)
from .services import (
    PL_NATURES, ZERO, compute_balances, fy_start_for, get_financial_year, get_settings, money,
)

AMOUNT_KEYS = ('opening', 'debit', 'credit', 'closing')


# ─────────────────────────────────────────────────────────────────────────────
# Group tree builder (shared by Trial Balance, P&L, Balance Sheet)
# ─────────────────────────────────────────────────────────────────────────────

def _tree(tenant, ledger_values, keys, root_filter=None, include_zero=False):
    """
    ledger_values: {ledger_id: {key: Decimal}}. Returns nested group nodes with
    totals rolled up, each node: {id, type, name, depth, <keys>, children}.
    """
    groups = list(AccountGroup.objects.filter(tenant=tenant))
    ledgers = list(Ledger.objects.filter(tenant=tenant).only('id', 'name', 'group_id', 'kind', 'nature', 'code'))
    child_groups, group_ledgers = defaultdict(list), defaultdict(list)
    for g in groups:
        child_groups[g.parent_id].append(g)
    for l in ledgers:
        group_ledgers[l.group_id].append(l)

    def build(group, depth):
        node = {'id': str(group.id), 'type': 'group', 'name': group.name, 'nature': group.nature,
                'affects_gross_profit': group.affects_gross_profit, 'depth': depth, 'children': []}
        totals = {k: ZERO for k in keys}
        for child in sorted(child_groups[group.id], key=lambda g: (g.sequence, g.name)):
            child_node = build(child, depth + 1)
            if child_node:
                node['children'].append(child_node)
                for k in keys:
                    totals[k] += child_node[k]
        for l in sorted(group_ledgers[group.id], key=lambda x: x.name):
            values = ledger_values.get(l.id, {k: ZERO for k in keys})
            if not include_zero and all(values.get(k, ZERO) == ZERO for k in keys):
                continue
            node['children'].append({
                'id': str(l.id), 'type': 'ledger', 'name': l.name, 'code': l.code, 'kind': l.kind,
                'nature': l.nature, 'depth': depth + 1, 'children': [],
                **{k: money(values.get(k, ZERO)) for k in keys},
            })
            for k in keys:
                totals[k] += values.get(k, ZERO)
        node.update({k: money(v) for k, v in totals.items()})
        if not include_zero and not node['children'] and all(v == ZERO for v in totals.values()):
            return None
        return node

    roots = [g for g in child_groups[None] if (root_filter is None or root_filter(g))]
    return [n for n in (build(g, 0) for g in sorted(roots, key=lambda g: (g.sequence, g.name))) if n]


# ─────────────────────────────────────────────────────────────────────────────
# Trial Balance
# ─────────────────────────────────────────────────────────────────────────────

def trial_balance(tenant, from_date, to_date, include_zero=False, entry_q=None, openings=True):
    balances = compute_balances(tenant, from_date, to_date, entry_q=entry_q, openings=openings)
    rows = _tree(tenant, balances, AMOUNT_KEYS, include_zero=include_zero)

    totals = {'opening_dr': ZERO, 'opening_cr': ZERO, 'debit': ZERO, 'credit': ZERO, 'closing_dr': ZERO, 'closing_cr': ZERO}
    for b in balances.values():
        totals['opening_dr' if b['opening'] > 0 else 'opening_cr'] += abs(b['opening'])
        totals['debit'] += b['debit']
        totals['credit'] += b['credit']
        totals['closing_dr' if b['closing'] > 0 else 'closing_cr'] += abs(b['closing'])
    totals = {k: money(v) for k, v in totals.items()}
    return {
        'from_date': from_date, 'to_date': to_date, 'rows': rows, 'totals': totals,
        'opening_difference': money(totals['closing_dr'] - totals['closing_cr']),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Profit & Loss
# ─────────────────────────────────────────────────────────────────────────────

def profit_and_loss(tenant, from_date, to_date, entry_q=None, openings=True):
    balances = compute_balances(tenant, from_date, to_date, entry_q=entry_q, openings=openings)
    # Positive = income for INCOME ledgers, expense for EXPENSE ledgers.
    values = {}
    for ledger in Ledger.objects.filter(tenant=tenant, nature__in=PL_NATURES).only('id', 'nature'):
        b = balances.get(ledger.id)
        if not b:
            continue
        movement = b['debit'] - b['credit']
        values[ledger.id] = {'amount': money(-movement if ledger.nature == Nature.INCOME else movement)}

    def section(nature, gross):
        return _tree(tenant, values, ('amount',),
                     root_filter=lambda g: g.nature == nature and g.affects_gross_profit == gross)

    trading_income = section(Nature.INCOME, True)
    trading_expense = section(Nature.EXPENSE, True)
    indirect_income = section(Nature.INCOME, False)
    indirect_expense = section(Nature.EXPENSE, False)
    total = lambda nodes: money(sum((n['amount'] for n in nodes), ZERO))

    gross_profit = total(trading_income) - total(trading_expense)
    net_profit = gross_profit + total(indirect_income) - total(indirect_expense)
    return {
        'from_date': from_date, 'to_date': to_date,
        'trading_income': trading_income, 'trading_expense': trading_expense,
        'indirect_income': indirect_income, 'indirect_expense': indirect_expense,
        'total_trading_income': total(trading_income), 'total_trading_expense': total(trading_expense),
        'total_indirect_income': total(indirect_income), 'total_indirect_expense': total(indirect_expense),
        'gross_profit': money(gross_profit), 'net_profit': money(net_profit),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Balance Sheet
# ─────────────────────────────────────────────────────────────────────────────

def balance_sheet(tenant, as_of, entry_q=None, openings=True):
    fy = get_financial_year(tenant, as_of, required=False)
    fy_start = fy.start_date if fy else fy_start_for(as_of)
    balances = compute_balances(tenant, fy_start, as_of, entry_q=entry_q, openings=openings)

    values = {}
    current_result = ZERO
    for ledger in Ledger.objects.filter(tenant=tenant).only('id', 'nature'):
        closing = balances[ledger.id]['closing']
        if ledger.nature in PL_NATURES:
            current_result += closing
        elif ledger.nature == Nature.LIABILITY:
            values[ledger.id] = {'amount': money(-closing)}
        else:
            values[ledger.id] = {'amount': money(closing)}

    liabilities = _tree(tenant, values, ('amount',), root_filter=lambda g: g.nature == Nature.LIABILITY)
    assets = _tree(tenant, values, ('amount',), root_filter=lambda g: g.nature == Nature.ASSET)
    current_profit = money(-current_result)
    total_liabilities = money(sum((n['amount'] for n in liabilities), ZERO) + current_profit)
    total_assets = money(sum((n['amount'] for n in assets), ZERO))
    return {
        'as_of': as_of, 'financial_year': fy.name if fy else '',
        'liabilities': liabilities, 'assets': assets,
        'current_period_profit': current_profit,
        'total_liabilities': total_liabilities, 'total_assets': total_assets,
        'opening_difference': money(total_assets - total_liabilities),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Ledger statement
# ─────────────────────────────────────────────────────────────────────────────

def ledger_statement(ledger, from_date, to_date):
    opening = compute_balances(ledger.tenant, from_date, to_date, [ledger])[ledger.id]['opening']
    entries = list(
        LedgerEntry.objects.filter(tenant=ledger.tenant, ledger=ledger, entry_date__gte=from_date, entry_date__lte=to_date)
        .select_related('voucher').order_by('entry_date', 'created_at')
    )
    voucher_ids = {e.voucher_id for e in entries}
    others = defaultdict(list)
    for e in (LedgerEntry.objects.filter(voucher_id__in=voucher_ids).exclude(ledger=ledger)
              .select_related('ledger').order_by('debit')):
        name = e.ledger.name
        if name not in others[e.voucher_id]:
            others[e.voucher_id].append(name)

    rows, running = [], opening
    total_dr = total_cr = ZERO
    for e in entries:
        running += e.debit - e.credit
        total_dr += e.debit
        total_cr += e.credit
        names = others.get(e.voucher_id, [])
        particulars = names[0] if len(names) == 1 else (f'{names[0]} (+{len(names) - 1} more)' if names else '')
        rows.append({
            'entry_id': str(e.id), 'date': e.entry_date, 'voucher_id': str(e.voucher_id),
            'voucher_number': e.voucher.voucher_number, 'voucher_type': e.voucher.voucher_type,
            'particulars': particulars, 'narration': e.narration or e.voucher.narration,
            'bill_reference': e.bill_reference, 'debit': e.debit, 'credit': e.credit, 'balance': money(running),
        })
    return {
        'ledger': {'id': str(ledger.id), 'name': ledger.name, 'code': ledger.code, 'group': ledger.group.name,
                   'kind': ledger.kind, 'nature': ledger.nature},
        'from_date': from_date, 'to_date': to_date, 'opening': opening, 'rows': rows,
        'total_debit': money(total_dr), 'total_credit': money(total_cr), 'closing': money(running),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Outstanding (receivables / payables) with ageing
# ─────────────────────────────────────────────────────────────────────────────

BUCKETS = ('not_due', 'd0_30', 'd31_60', 'd61_90', 'd90_plus')


def _bucket(days_overdue):
    if days_overdue <= 0:
        return 'not_due'
    if days_overdue <= 30:
        return 'd0_30'
    if days_overdue <= 60:
        return 'd31_60'
    if days_overdue <= 90:
        return 'd61_90'
    return 'd90_plus'


def outstanding(tenant, kind='receivable', as_of=None, ledger_id=None):
    as_of = as_of or timezone.localdate()
    receivable = kind == 'receivable'
    sign = 1 if receivable else -1

    parties = Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CUSTOMER, LedgerKind.VENDOR])
    if ledger_id:
        parties = parties.filter(id=ledger_id)
    parties = list(parties.select_related('group'))
    closing = compute_balances(tenant, as_of, as_of, parties)

    new_types = [BillType.NEW_REF, BillType.ADVANCE]
    rows = (LedgerEntry.objects.filter(tenant=tenant, ledger__in=parties, entry_date__lte=as_of)
            .exclude(bill_reference='')
            .values('ledger_id', 'bill_reference')
            .annotate(dr=Sum('debit'), cr=Sum('credit'),
                      orig_dr=Sum('debit', filter=Q(bill_type__in=new_types)),
                      orig_cr=Sum('credit', filter=Q(bill_type__in=new_types)),
                      bill_date=Min('entry_date', filter=Q(bill_type__in=new_types)),
                      first_date=Min('entry_date'), due_date=Max('bill_due_date')))
    bills_by_party = defaultdict(list)
    for r in rows:
        pending = money((r['dr'] or ZERO) - (r['cr'] or ZERO))
        if pending == ZERO:
            continue
        bills_by_party[r['ledger_id']].append((r, pending))

    summary = {b: ZERO for b in BUCKETS}
    summary['total'] = ZERO
    result = []
    for party in parties:
        signed_bills = ZERO
        bills = []
        for r, pending in bills_by_party.get(party.id, []):
            signed_bills += pending
            if pending * sign <= 0:
                continue
            amount = abs(pending)
            bill_date = r['bill_date'] or r['first_date']
            due = r['due_date'] or bill_date
            overdue = (as_of - due).days
            bucket = _bucket(overdue)
            summary[bucket] += amount
            bills.append({
                'bill_reference': r['bill_reference'], 'bill_date': bill_date, 'due_date': r['due_date'],
                'original': money((r['orig_dr'] or ZERO) + (r['orig_cr'] or ZERO)) or amount,
                'pending': amount, 'days_overdue': max(overdue, 0), 'bucket': bucket,
            })
        on_account = money((closing[party.id]['closing'] - signed_bills) * sign)
        if on_account > 0:
            summary['not_due'] += on_account
        party_total = money(sum((b['pending'] for b in bills), ZERO) + max(on_account, ZERO))
        if party_total <= 0:
            continue
        summary['total'] += party_total
        bills.sort(key=lambda b: (b['due_date'] or b['bill_date'] or as_of))
        result.append({
            'ledger_id': str(party.id), 'name': party.name, 'group': party.group.name, 'phone': party.phone,
            'email': party.email, 'credit_days': party.credit_days, 'total': party_total,
            'on_account': max(on_account, ZERO), 'overdue': money(sum((b['pending'] for b in bills if b['days_overdue'] > 0), ZERO)),
            'bills': bills,
        })
    result.sort(key=lambda p: -p['total'])
    return {'as_of': as_of, 'kind': kind, 'summary': {k: money(v) for k, v in summary.items()}, 'parties': result}


# ─────────────────────────────────────────────────────────────────────────────
# Dashboard
# ─────────────────────────────────────────────────────────────────────────────

def dashboard(tenant):
    today = timezone.localdate()
    fy = get_financial_year(tenant, today, required=False)
    fy_start = fy.start_date if fy else fy_start_for(today)
    ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    balances = compute_balances(tenant, fy_start, today, ledgers)

    cash_bank, receivable, payable, income, expense = [], ZERO, ZERO, ZERO, ZERO
    for l in ledgers:
        b = balances[l.id]
        if l.kind in (LedgerKind.CASH, LedgerKind.BANK) and l.is_active:
            cash_bank.append({'id': str(l.id), 'name': l.name, 'kind': l.kind, 'balance': b['closing']})
        elif l.kind in (LedgerKind.CUSTOMER, LedgerKind.VENDOR):
            if b['closing'] > 0:
                receivable += b['closing']
            else:
                payable += -b['closing']
        if l.nature == Nature.INCOME:
            income += b['credit'] - b['debit']
        elif l.nature == Nature.EXPENSE:
            expense += b['debit'] - b['credit']

    six_months_ago = date(today.year, today.month, 1)
    for _ in range(5):
        six_months_ago = (six_months_ago - timedelta(days=1)).replace(day=1)
    monthly = (LedgerEntry.objects.filter(tenant=tenant, entry_date__gte=six_months_ago, entry_date__lte=today,
                                          ledger__nature__in=PL_NATURES)
               .annotate(month=TruncMonth('entry_date')).values('month', 'ledger__nature')
               .annotate(dr=Sum('debit'), cr=Sum('credit')))
    trend = defaultdict(lambda: {'income': ZERO, 'expense': ZERO})
    for r in monthly:
        key = r['month'].strftime('%Y-%m')
        if r['ledger__nature'] == Nature.INCOME:
            trend[key]['income'] += (r['cr'] or ZERO) - (r['dr'] or ZERO)
        else:
            trend[key]['expense'] += (r['dr'] or ZERO) - (r['cr'] or ZERO)
    months, cursor = [], six_months_ago
    while cursor <= today:
        key = cursor.strftime('%Y-%m')
        months.append({'month': cursor.strftime('%b %y'), 'income': money(trend[key]['income']),
                       'expense': money(trend[key]['expense'])})
        cursor = (cursor + timedelta(days=32)).replace(day=1)

    vouchers = Voucher.objects.filter(tenant=tenant)
    recent = (vouchers.filter(status__in=[VoucherStatus.POSTED, VoucherStatus.CANCELLED])
              .select_related('party_ledger').order_by('-posted_at', '-created_at')[:8])
    settings = get_settings(tenant)
    return {
        'is_initialized': settings.is_initialized,
        'financial_year': fy.name if fy else None,
        'as_of': today,
        'cash_bank': sorted(cash_bank, key=lambda x: (x['kind'], x['name'])),
        'total_cash_bank': money(sum((c['balance'] for c in cash_bank), ZERO)),
        'receivable': money(receivable), 'payable': money(payable),
        'income': money(income), 'expense': money(expense), 'net_profit': money(income - expense),
        'pending_approvals': vouchers.filter(status=VoucherStatus.PENDING_APPROVAL).count(),
        'drafts': vouchers.filter(status__in=[VoucherStatus.DRAFT, VoucherStatus.REJECTED]).count(),
        'posted_this_month': vouchers.filter(status=VoucherStatus.POSTED, voucher_date__gte=today.replace(day=1)).count(),
        'monthly_trend': months,
        'recent_vouchers': [{
            'id': str(v.id), 'voucher_number': v.voucher_number, 'voucher_type': v.voucher_type,
            'voucher_date': v.voucher_date, 'amount': v.amount, 'status': v.status,
            'party': v.party_ledger.name if v.party_ledger else '', 'narration': v.narration,
        } for v in recent],
    }
