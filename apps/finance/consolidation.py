# apps/finance/consolidation.py
"""
Group consolidation (parent + subsidiaries, all in this installation).

Joining a group needs consent: an administrator of the subsidiary makes a one-time link code
(Settings → Group link code) and gives it to the parent, who enters it with the ownership %.

consolidate() builds the group Balance Sheet and Profit & Loss by account group, company by company:
  1. Adds every company's figures line by line (all companies use the same Tally-style groups).
  2. Removes intercompany balances and intercompany income / expenses — every ledger marked as
     "intercompany" in any member company. Whatever does not cancel out is shown as a difference
     to investigate (usually one side booked and the other not yet).
  3. For each subsidiary, replaces its equity and the parent's investment with
       goodwill (or capital reserve) = investment − parent's share of equity on the acquisition date
       non-controlling interest      = minority share of today's equity
       group share of post-acquisition reserves = parent's share of the growth in equity since then
  The Balance Sheet always balances; the checks list says what to look at.

Limits (said plainly on the screen): every company in rupees and on an April–March year; subsidiaries
are consolidated in full (associates under the equity method are not handled); unrealised profit on
stock sold within the group is not removed.
"""

import hashlib
import secrets
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import AccountGroup, FinanceSettings, Ledger, Nature
from .models_p3 import ConsolidationGroup, ConsolidationMember, GroupLinkCode, IntercompanyLedger

ZERO = Decimal('0.00')
P = Decimal('0.01')
EQUITY_ROOT = 'Capital Account'
PROFIT_LINE = 'Profit for the period'


def q(v):
    return Decimal(v).quantize(P)


def _hash(code):
    return hashlib.sha256(code.strip().upper().replace(' ', '').encode()).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# Membership
# ─────────────────────────────────────────────────────────────────────────────

def make_link_code(tenant, user):
    raw = f'GRP-{secrets.token_hex(3).upper()}-{secrets.token_hex(3).upper()}'
    GroupLinkCode.objects.filter(tenant=tenant, used_by__isnull=True).delete()
    GroupLinkCode.objects.create(tenant=tenant, code_hash=_hash(raw), hint=raw[-4:], created_by=user,
                                 expires_at=timezone.now() + timedelta(days=7))
    from .services import audit
    audit(tenant, user, 'CREATE', 'GroupLinkCode', tenant.id, f'Group link code …{raw[-4:]}')
    return raw


@transaction.atomic
def add_member(group, code, ownership_pct, acquired_on=None, investment_ledger=None, user=None):
    from .services import audit, fail
    link = GroupLinkCode.objects.select_for_update().filter(code_hash=_hash(code or ''), used_by__isnull=True,
                                                            expires_at__gt=timezone.now()).select_related('tenant').first()
    if not link:
        fail('That link code is wrong, used or older than 7 days. Ask the other company to make a new one.')
    company = link.tenant
    if company.id == group.tenant_id:
        fail('A company cannot join its own group as a subsidiary.')
    if ConsolidationMember.objects.filter(group=group, company=company).exists():
        fail(f'{company.company_name} is already in this group.')
    pct = Decimal(str(ownership_pct or 0))
    if not (0 < pct <= 100):
        fail('Ownership must be more than 0% and at most 100%.')
    if investment_ledger and investment_ledger.tenant_id != group.tenant_id:
        fail('The investment ledger must be one of your own ledgers.')
    m = ConsolidationMember.objects.create(group=group, company=company, ownership_pct=pct, acquired_on=acquired_on,
                                           investment_ledger=investment_ledger)
    link.used_by = group
    link.save(update_fields=['used_by'])
    audit(group.tenant, user, 'ADD', 'ConsolidationMember', m.id, f'{company.company_name} → {group.name}', ownership=str(pct))
    return m


def companies(group):
    """Parent first (100%), then the subsidiaries."""
    out = [{'company': group.tenant, 'ownership': Decimal('100'), 'member': None, 'is_parent': True}]
    for m in group.members.select_related('company', 'investment_ledger'):
        out.append({'company': m.company, 'ownership': m.ownership_pct, 'member': m, 'is_parent': False})
    return out


def groups_for(tenant):
    return ConsolidationGroup.objects.filter(tenant=tenant)


# ─────────────────────────────────────────────────────────────────────────────
# Figures per company
# ─────────────────────────────────────────────────────────────────────────────

def _group_paths(company):
    groups = {g.id: g for g in AccountGroup.objects.filter(tenant=company)}
    paths = {}
    for gid, g in groups.items():
        chain, node = [], g
        while node is not None and len(chain) < 20:
            chain.append(node.name)
            node = groups.get(node.parent_id)
        chain.reverse()
        paths[gid] = (chain[0], chain[1] if len(chain) > 1 else None)
    return paths


def _fy_start(d):
    from datetime import date
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def company_bs(company, as_of, ic_ids=()):
    """{(side, root, sub): amount} — liabilities/equity credit-positive, assets debit-positive; plus ic part."""
    from .services import compute_balances
    paths = _group_paths(company)
    ledgers = list(Ledger.objects.filter(tenant=company))
    bal = compute_balances(company, _fy_start(as_of), as_of, ledgers)
    out, ic = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    profit = ZERO
    for l in ledgers:
        closing = bal[l.id]['closing']
        if l.nature in (Nature.INCOME, Nature.EXPENSE):
            profit -= closing
            continue
        root, sub = paths[l.group_id]
        key = ('L', root, sub) if l.nature == Nature.LIABILITY else ('A', root, sub)
        amt = -closing if l.nature == Nature.LIABILITY else closing
        out[key] += amt
        if l.id in ic_ids:
            ic[key] += amt
    out[('L', EQUITY_ROOT, PROFIT_LINE)] += profit
    return out, ic, profit


def company_pl(company, start, end, ic_ids=()):
    from .services import compute_balances
    paths = _group_paths(company)
    ledgers = list(Ledger.objects.filter(tenant=company, nature__in=[Nature.INCOME, Nature.EXPENSE]))
    bal = compute_balances(company, start, end, ledgers)
    out, ic = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for l in ledgers:
        b = bal[l.id]
        mv = b['debit'] - b['credit']
        amt = -mv if l.nature == Nature.INCOME else mv
        root, sub = paths[l.group_id]
        key = (l.nature, root, sub)
        out[key] += amt
        if l.id in ic_ids:
            ic[key] += amt
    return out, ic


def _equity(bs):
    return sum((v for (side, root, _), v in bs.items() if side == 'L' and root == EQUITY_ROOT), ZERO)


def _profit(pl):
    return sum((v if k[0] == Nature.INCOME else -v for k, v in pl.items()), ZERO)


# ─────────────────────────────────────────────────────────────────────────────
# Consolidation
# ─────────────────────────────────────────────────────────────────────────────

def consolidate(group, from_date, to_date):
    as_of = to_date
    cos = companies(group)
    ic_ids = set(IntercompanyLedger.objects.filter(group=group).values_list('ledger_id', flat=True))
    cols = [{'id': str(c['company'].id), 'name': c['company'].company_name, 'ownership': c['ownership'], 'is_parent': c['is_parent']}
            for c in cos]
    bs_by, pl_by = {}, {}
    elim_bs, elim_pl = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    checks, notes = [], []
    ic_bs_total = {'A': ZERO, 'L': ZERO}
    ic_pl_total = {Nature.INCOME: ZERO, Nature.EXPENSE: ZERO}
    nci_profit = ZERO

    for c in cos:
        co = c['company']
        bs, ic_bs, _ = company_bs(co, as_of, ic_ids)
        pl, ic_pl = company_pl(co, from_date, to_date, ic_ids)
        bs_by[co.id], pl_by[co.id] = bs, pl
        for k, v in ic_bs.items():
            elim_bs[k] -= v
            ic_bs_total[k[0]] += v
        for k, v in ic_pl.items():
            elim_pl[k] -= v
            ic_pl_total[k[0]] += v

    # Intercompany income / expense removed from the P&L also changes "profit for the period" on the Balance Sheet.
    pl_elim_effect = -ic_pl_total[Nature.INCOME] + ic_pl_total[Nature.EXPENSE]
    elim_bs[('L', EQUITY_ROOT, PROFIT_LINE)] += pl_elim_effect

    parent = cos[0]['company']
    for c in cos[1:]:
        m, co = c['member'], c['company']
        p = c['ownership'] / Decimal('100')
        e_now = _equity(bs_by[co.id])
        acq = m.acquired_on
        if not acq:
            s = FinanceSettings.objects.filter(tenant=co).first()
            acq = (s.books_beginning - timedelta(days=1)) if s and s.books_beginning else None
            notes.append(f'{co.company_name}: no acquisition date — equity at the start of its books is used.')
        e_acq = _equity(company_bs(co, acq)[0]) if acq else ZERO
        investment = ZERO
        if m.investment_ledger_id:
            inv_bs, inv_part, _ = company_bs(parent, as_of, {m.investment_ledger_id})
            for k, v in inv_part.items():
                elim_bs[k] -= v
                investment += v
        else:
            checks.append({'ok': False, 'text': f"Choose the parent's 'Investment in {co.company_name}' ledger so goodwill can be worked out."})
        for k, v in bs_by[co.id].items():
            if k[0] == 'L' and k[1] == EQUITY_ROOT:
                elim_bs[k] -= v
        goodwill = q(investment - p * e_acq)
        if goodwill >= 0:
            elim_bs[('A', 'Goodwill on consolidation', None)] += goodwill
        else:
            elim_bs[('L', EQUITY_ROOT, 'Capital reserve on consolidation')] += -goodwill
        elim_bs[('L', 'Non-controlling interest', None)] += q((1 - p) * e_now)
        elim_bs[('L', EQUITY_ROOT, 'Group share of post-acquisition reserves')] += q(p * (e_now - e_acq))
        start = max(from_date, m.acquired_on) if m.acquired_on else from_date
        sub_profit = _profit(company_pl(co, start, to_date)[0]) if start <= to_date else ZERO
        nci_profit += q((1 - p) * sub_profit)
        if c['ownership'] <= 50:
            notes.append(f'{co.company_name} is owned {c["ownership"]}% — consolidated in full here; an associate would normally use the equity method.')

    keys_bs = set(elim_bs)
    for bs in bs_by.values():
        keys_bs |= set(bs)
    totals = {'A': ZERO, 'L': ZERO}
    for k in keys_bs:
        totals[k[0]] += sum((bs.get(k, ZERO) for bs in bs_by.values()), ZERO) + elim_bs.get(k, ZERO)
    diff = q(totals['A'] - totals['L'])
    if diff:
        elim_bs[('L', 'Current Liabilities', 'Intercompany difference')] += diff
        keys_bs.add(('L', 'Current Liabilities', 'Intercompany difference'))
        checks.append({'ok': False, 'text': f'Intercompany balances do not cancel out by {abs(diff):,.2f}. One company has booked a '
                                            'transaction the other has not, or a ledger is not marked as intercompany.'})
    else:
        checks.append({'ok': True, 'text': 'Intercompany balances cancel out.'})
    if ic_pl_total[Nature.INCOME] != ic_pl_total[Nature.EXPENSE]:
        checks.append({'ok': False, 'text': f'Intercompany income {ic_pl_total[Nature.INCOME]:,.2f} and expenses '
                                            f'{ic_pl_total[Nature.EXPENSE]:,.2f} differ — check both companies booked the same invoices.'})
    if not ic_ids:
        checks.append({'ok': False, 'text': 'No ledgers are marked as intercompany yet — balances between group companies are counted twice.'})

    def rows(keys, by, elim, order):
        out = []
        for k in sorted(keys, key=lambda k: (order.get(k[0], 9), order.get(k[1], 50), k[1], k[2] is not None, k[2] or '')):
            vals = {str(cid): q(v.get(k, ZERO)) for cid, v in by.items()}
            e = q(elim.get(k, ZERO))
            total = q(sum(vals.values(), ZERO) + e)
            if not any(vals.values()) and not e:
                continue
            out.append({'side': k[0], 'group': k[1], 'sub': k[2], 'label': k[2] or k[1], 'depth': 1 if k[2] else 0,
                        'values': vals, 'elimination': e, 'total': total})
        return out

    order = {'L': 0, 'A': 1, EQUITY_ROOT: 0, 'Non-controlling interest': 1, 'Goodwill on consolidation': 0, Nature.INCOME: 0, Nature.EXPENSE: 1}
    bs_rows = rows(keys_bs, bs_by, elim_bs, order)
    keys_pl = set(elim_pl)
    for pl in pl_by.values():
        keys_pl |= set(pl)
    pl_rows = rows(keys_pl, pl_by, elim_pl, order)
    profit_by = {str(cid): q(_profit(pl)) for cid, pl in pl_by.items()}
    group_profit = q(sum(profit_by.values(), ZERO) + pl_elim_effect)
    return {
        'group': {'id': str(group.id), 'name': group.name}, 'from_date': from_date, 'to_date': to_date, 'companies': cols,
        'balance_sheet': {'rows': bs_rows, 'total_liabilities': q(sum((r['total'] for r in bs_rows if r['side'] == 'L'), ZERO)),
                          'total_assets': q(sum((r['total'] for r in bs_rows if r['side'] == 'A'), ZERO))},
        'profit_loss': {'rows': pl_rows, 'profit_by_company': profit_by, 'elimination': q(pl_elim_effect),
                        'net_profit': group_profit, 'non_controlling_share': q(nci_profit), 'owners_share': q(group_profit - nci_profit)},
        'checks': checks, 'notes': notes,
        'limits': ['All companies in rupees with an April–March year.', 'Subsidiaries are consolidated in full.',
                   'Unrealised profit on stock sold inside the group is not removed.'],
    }


def to_rows_for_excel(data):
    cols = [{'key': 'label', 'label': 'Particulars'}] + [{'key': c['id'], 'label': c['name'], 'type': 'amount'} for c in data['companies']] + \
        [{'key': 'elimination', 'label': 'Eliminations', 'type': 'amount'}, {'key': 'total', 'label': 'Group', 'type': 'amount'}]
    out = []
    for title, side in (('LIABILITIES & EQUITY', 'L'), ('ASSETS', 'A')):
        out.append({'label': title, '_bold': True})
        for r in data['balance_sheet']['rows']:
            if r['side'] == side:
                out.append({'label': ('    ' if r['depth'] else '') + r['label'], '_bold': not r['depth'], **r['values'],
                            'elimination': r['elimination'], 'total': r['total']})
    out.append({'label': ''})
    out.append({'label': 'PROFIT & LOSS', '_bold': True})
    for r in data['profit_loss']['rows']:
        out.append({'label': ('    ' if r['depth'] else '') + r['label'] + (' (income)' if r['side'] == Nature.INCOME and not r['depth'] else ''),
                    **r['values'], 'elimination': r['elimination'], 'total': r['total']})
    out.append({'label': 'Net profit', '_bold': True, **data['profit_loss']['profit_by_company'],
                'elimination': data['profit_loss']['elimination'], 'total': data['profit_loss']['net_profit']})
    out.append({'label': 'of which non-controlling interest', 'total': data['profit_loss']['non_controlling_share']})
    return cols, out
