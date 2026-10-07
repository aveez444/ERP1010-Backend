# apps/finance/behaviour.py
"""
How each party really pays, learned from settled bills.

For every bill that was settled (an "Agst Ref" entry against a "New Ref" bill) we measure how many
days after its due date the money moved, weighted by amount. The learning forecast, smart
collections and the working-capital optimiser all use the result instead of fixed guesses.
"""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .models import BillType, Ledger, LedgerEntry, LedgerKind, VoucherStatus

ZERO = Decimal('0')


def payment_behaviour(tenant, kind='receivable', days=365):
    """
    {party_id: {'avg_delay', 'on_time_pct', 'bills', 'settled', 'avg_days_to_pay'}, '_all': {...}}
    avg_delay: amount-weighted days after the due date (negative = early).
    avg_days_to_pay: amount-weighted days from bill date to payment.
    """
    today = timezone.localdate()
    since = today - timedelta(days=days)
    party_kind = LedgerKind.CUSTOMER if kind == 'receivable' else LedgerKind.VENDOR
    credit_days = dict(Ledger.objects.filter(tenant=tenant, kind=party_kind).values_list('id', 'credit_days'))
    base = LedgerEntry.objects.filter(tenant=tenant, ledger__kind=party_kind, voucher__status=VoucherStatus.POSTED,
                                      voucher__reversal_of__isnull=True).exclude(bill_reference='')
    bills = {}
    for lid, ref, d, due in (base.filter(bill_type=BillType.NEW_REF, entry_date__gte=since - timedelta(days=180))
                             .values_list('ledger_id', 'bill_reference', 'entry_date', 'bill_due_date')):
        bills[(lid, ref)] = (d, due or d + timedelta(days=credit_days.get(lid) or 0))

    acc = defaultdict(lambda: {'w': ZERO, 'delay': ZERO, 'age': ZERO, 'on_time': ZERO, 'refs': set()})
    settle = base.filter(bill_type=BillType.AGST_REF, entry_date__gte=since)
    field = 'credit' if kind == 'receivable' else 'debit'
    for lid, ref, d, amt in settle.values_list('ledger_id', 'bill_reference', 'entry_date', field):
        if not amt or (lid, ref) not in bills:
            continue
        bill_date, due = bills[(lid, ref)]
        for key in (lid, '_all'):
            a = acc[key]
            a['w'] += amt
            a['delay'] += amt * (d - due).days
            a['age'] += amt * (d - bill_date).days
            a['on_time'] += amt if d <= due else ZERO
            a['refs'].add((lid, ref))

    out = {}
    for key, a in acc.items():
        if not a['w']:
            continue
        out[key] = {'avg_delay': round(float(a['delay'] / a['w']), 1), 'avg_days_to_pay': round(float(a['age'] / a['w']), 1),
                    'on_time_pct': round(float(a['on_time'] / a['w']) * 100), 'bills': len(a['refs']),
                    'settled': a['w']}
    return out


def describe(b):
    """'usually pays 12 days late (8 bills)' — for screens and messages."""
    if not b:
        return 'no payment history yet'
    d = b['avg_delay']
    when = 'on time' if abs(d) < 2 else f'{abs(d):.0f} days {"late" if d > 0 else "early"}'
    return f'usually pays {when} ({b["bills"]} bill{"s" if b["bills"] != 1 else ""})'
