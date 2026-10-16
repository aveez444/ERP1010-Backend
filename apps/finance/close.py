# apps/finance/close.py
"""
Continuous month-end close.

Every month gets a checklist the system keeps ticking by itself as work is done — bank
reconciled, depreciation run, returns generated, approvals cleared — plus the company's own
steps (CloseTask). "Critical" items must be done (or signed off with a reason) before the month
can be locked. Anything automatic can be overridden with a sign-off, which is logged.
"""

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import AccountingPeriod, Ledger, LedgerKind, PeriodStatus, Voucher, VoucherStatus
from .models_ext import (
    BankStatementLine, DepreciationRun, FixedAsset, GstReturn, Gstr2bUpload, RecurringVoucher, StatementLineStatus,
)
from .models_p2 import CloseSignoff, CloseTask

ZERO = Decimal('0')


def _item(key, label, category, ok, detail, critical=False, path=None, na=False):
    return {'key': key, 'label': label, 'category': category, 'auto': True, 'critical': critical,
            'state': 'na' if na else ('done' if ok else 'todo'), 'detail': detail, 'path': path}


def _auto_items(tenant, period, shared):
    from . import banking, forex
    from .services import compute_balances, get_settings
    from .tds import pending_by_month
    start, end = period.start_date, period.end_date
    items = []
    in_month = Voucher.objects.filter(tenant=tenant, voucher_date__gte=start, voucher_date__lte=end)

    pending = in_month.filter(status=VoucherStatus.PENDING_APPROVAL).count()
    items.append(_item('approvals', 'No vouchers waiting for approval', 'Vouchers', pending == 0,
                       'Approval queue for the month is empty.' if not pending else f'{pending} voucher(s) still waiting for approval.',
                       critical=True, path='vouchers?status=PENDING_APPROVAL'))
    drafts = in_month.filter(status__in=[VoucherStatus.DRAFT, VoucherStatus.REJECTED]).count()
    items.append(_item('drafts', 'No unfinished drafts dated in the month', 'Vouchers', drafts == 0,
                       'No drafts.' if not drafts else f'{drafts} draft / rejected voucher(s) — post or delete them.',
                       path='vouchers?status=DRAFT,REJECTED'))

    rec = RecurringVoucher.objects.filter(tenant=tenant, is_active=True, next_run_date__lte=end).count()
    from .schedules import due_reversals
    rev = due_reversals(tenant, end).count()
    items.append(_item('recurring', 'Recurring entries and reversals created', 'Vouchers', rec == 0 and rev == 0,
                       'All scheduled entries for the month are in.' if rec == 0 and rev == 0 else
                       f'{rec} recurring entr{"ies" if rec != 1 else "y"} and {rev} reversal(s) still due — press "Run now".',
                       critical=True, path='recurring'))

    banks = []
    for bank in Ledger.objects.filter(tenant=tenant, kind=LedgerKind.BANK, is_active=True):
        if not bank.entries.filter(entry_date__lte=end).exists():
            continue
        lines = BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank)
        covered = lines.filter(txn_date__gte=end - timedelta(days=3)).exists()
        unmatched = lines.filter(txn_date__lte=end, status=StatementLineStatus.UNMATCHED).count()
        if not covered or unmatched:
            banks.append(f'{bank.name}: ' + ('no statement up to month-end' if not covered else f'{unmatched} unmatched line(s)'))
    has_banks = Ledger.objects.filter(tenant=tenant, kind=LedgerKind.BANK, is_active=True).exists()
    items.append(_item('bank', 'Bank accounts reconciled to month-end', 'Banking', not banks,
                       'Every bank statement is imported and matched to month-end.' if not banks else '; '.join(banks[:3]),
                       critical=True, path='banking', na=not has_banks))

    assets = FixedAsset.objects.filter(tenant=tenant, status='ACTIVE', put_to_use_date__lte=end).exists()
    dep = DepreciationRun.objects.filter(tenant=tenant, period_end=end).exists()
    items.append(_item('depreciation', 'Depreciation posted', 'Assets', dep,
                       'Depreciation for the month is posted.' if dep else 'Run depreciation for the month in Fixed Assets.',
                       critical=True, path='assets', na=not assets))

    from .inventory import needs_valuation
    stock = needs_valuation(tenant, end)
    items.append(_item('stock', 'Closing stock valued and booked', 'Assets', bool(stock and not stock['difference']),
                       ('The Stock-in-Hand ledger matches the stock value at month-end.' if stock and not stock['difference'] else
                        f'Stock is worth {stock["stock_value"]:,.2f} but the books show {stock["book_value"]:,.2f} — post the stock valuation in Inventory.')
                       if stock else 'Inventory is not switched on.', critical=True, path='inventory?tab=valuation', na=not stock))

    fc = [b for b in forex.balances_fc(tenant, end) if b['fc_balance']]
    reval = Voucher.objects.filter(tenant=tenant, reference_number=f'FXREVAL-{end:%Y%m%d}', status=VoucherStatus.POSTED).exists()
    items.append(_item('forex', 'Foreign-currency balances revalued', 'Assets', reval,
                       'Revalued at the closing rate.' if reval else f'{len(fc)} foreign-currency balance(s) to revalue at the month-end rate.',
                       path='settings?tab=currencies', na=not fc))

    s = get_settings(tenant)
    gst_on = bool(s.company_gstin)
    b2 = Gstr2bUpload.objects.filter(tenant=tenant, period=start).exists()
    items.append(_item('gstr2b', 'GSTR-2B imported and matched', 'GST', b2,
                       'GSTR-2B matched with purchases.' if b2 else 'Download GSTR-2B from the portal (after the 14th) and import it.',
                       path='tax/gst?tab=2b', na=not gst_on))
    for rtype, label, due_day in (('GSTR1', 'GSTR-1 filed', 11), ('GSTR3B', 'GSTR-3B filed and GST paid', 20)):
        r = GstReturn.objects.filter(tenant=tenant, return_type=rtype, period=start).first()
        items.append(_item(rtype.lower(), label, 'GST', bool(r and r.is_filed),
                           f'Filed{f" — ARN {r.arn}" if r.arn else ""}.' if r and r.is_filed else
                           ('Generated — mark it filed after uploading.' if r else f'Due on the {due_day}th of next month.'),
                           critical=True, path='tax/gst', na=not gst_on))

    tds_due = [m for m in pending_by_month(tenant) if m['month'] == start]
    items.append(_item('tds', 'TDS for the month deposited', 'TDS', not tds_due,
                       'All TDS deducted in the month is deposited.' if not tds_due else
                       f'{tds_due[0]["tax"]} still to deposit (due {tds_due[0]["due_date"]:%d %b}).',
                       critical=True, path='tax/tds'))

    ledgers = shared['ledgers']
    bal = compute_balances(tenant, end, end, ledgers)
    codes = shared['codes']
    suspense = sum((abs(bal[l.id]['closing']) for l in ledgers if 'SUSPENSE' in codes.get(l.group_id, set())), ZERO)
    items.append(_item('suspense', 'Suspense account is clear', 'Books', suspense == 0,
                       'Nothing parked in Suspense.' if suspense == 0 else f'₹{suspense:,.2f} in Suspense at month-end.',
                       critical=True, path='ledgers'))
    diff = sum((b['closing'] for b in bal.values()), ZERO)
    items.append(_item('tb', 'Trial balance tallies', 'Books', abs(diff) < 1,
                       'Debits equal credits at month-end.' if abs(diff) < 1 else f'Out by ₹{abs(diff):,.2f}.',
                       critical=True, path='reports/trial-balance'))
    g = shared['guardian']
    items.append(_item('guardian', 'Guardian findings reviewed', 'Controls', g == 0,
                       'No open serious findings.' if g == 0 else f'{g} serious or critical finding(s) not reviewed yet.',
                       path='guardian'))
    ch = shared['chain']
    items.append(_item('chain', 'Ledger seal intact', 'Controls', ch['ok'],
                       f'{ch["sealed"]:,} entries sealed; the chain verifies.' if ch['ok'] else ch['problems'][0]['text'],
                       critical=True, path='audit?tab=integrity'))
    return items


def _shared(tenant):
    from .chain import seal_pending, verify
    from .insights import _group_codes
    seal_pending(tenant)
    try:
        from .guardian import run
        g = run(tenant)
        open_serious = g['counts']['critical'] + g['counts']['serious']
    except Exception:                                      # a Guardian problem must not block closing
        open_serious = 0
    return {'ledgers': list(Ledger.objects.filter(tenant=tenant).select_related('group')), 'codes': _group_codes(tenant),
            'guardian': open_serious, 'chain': verify(tenant, limit_problems=3)}


def checklist(tenant, period, shared=None):
    shared = shared or _shared(tenant)
    items = _auto_items(tenant, period, shared)
    for t in CloseTask.objects.filter(tenant=tenant, is_active=True).select_related('owner'):
        items.append({'key': f'task:{t.id}', 'label': t.title, 'category': 'Our steps', 'auto': False, 'critical': False,
                      'state': 'todo', 'detail': t.description or '', 'path': None,
                      'owner': (t.owner.get_full_name() or t.owner.username) if t.owner else None,
                      'due': period.end_date + timedelta(days=t.due_day)})
    signoffs = {s.item_key: s for s in CloseSignoff.objects.filter(period=period).select_related('by')}
    for it in items:
        s = signoffs.get(it['key'])
        it['signoff'] = ({'status': s.status, 'note': s.note, 'at': s.at, 'by': (s.by.get_full_name() or s.by.username) if s.by else ''}
                         if s else None)
        if s and it['state'] == 'todo':
            it['state'] = 'signed'
    relevant = [i for i in items if i['state'] != 'na']
    done = [i for i in relevant if i['state'] in ('done', 'signed')]
    blockers = [i for i in relevant if i['critical'] and i['state'] == 'todo']
    return {
        'period': {'id': period.id, 'name': period.name, 'start_date': period.start_date, 'end_date': period.end_date,
                   'status': period.status, 'closed_at': period.closed_at,
                   'closed_by': (period.closed_by.get_full_name() or period.closed_by.username) if period.closed_by else None},
        'items': items, 'done': len(done), 'total': len(relevant),
        'score': round(len(done) / len(relevant) * 100) if relevant else 100,
        'blockers': len(blockers), 'ready_to_lock': not blockers,
    }


def year_overview(tenant, fy):
    """Light summary of every finished (or current) month of the year."""
    today = timezone.localdate()
    shared = _shared(tenant)
    out = []
    for p in fy.periods.select_related('closed_by').order_by('start_date'):
        if p.start_date > today:
            break
        c = checklist(tenant, p, shared)
        out.append({**c['period'], 'score': c['score'], 'done': c['done'], 'total': c['total'], 'blockers': c['blockers'],
                    'is_current': p.start_date <= today <= p.end_date,
                    'target_date': p.end_date + timedelta(days=7), 'overdue': p.status == PeriodStatus.OPEN and today > p.end_date + timedelta(days=7)})
    return out


def sign_off(tenant, user, period, key, status='DONE', note=''):
    from .services import audit, fail
    if status not in dict(CloseSignoff.STATUS):
        fail('Choose DONE or NOT_NEEDED.')
    if not key.startswith('task:') and not (note or '').strip():
        fail('Say why you are ticking an automatic check by hand.')
    s, _ = CloseSignoff.objects.update_or_create(tenant=tenant, period=period, item_key=key[:60],
                                                 defaults={'status': status, 'note': (note or '').strip()[:300], 'by': user})
    audit(tenant, user, 'SIGNOFF', 'AccountingPeriod', period.id, f'{period.name}: {key}', status=status, note=note)
    return s


def undo_sign_off(tenant, user, period, key):
    from .services import audit
    CloseSignoff.objects.filter(tenant=tenant, period=period, item_key=key).delete()
    audit(tenant, user, 'UNSIGN', 'AccountingPeriod', period.id, f'{period.name}: {key}')


@transaction.atomic
def lock(tenant, user, period, force_note=''):
    from .services import audit, close_period, fail
    c = checklist(tenant, period)
    if not c['ready_to_lock'] and not (force_note or '').strip():
        todo = [i['label'] for i in c['items'] if i['critical'] and i['state'] == 'todo']
        fail(f'{len(todo)} critical step(s) are not done: {", ".join(todo[:4])}. Finish them, sign them off, or give a reason to lock anyway.')
    if not c['ready_to_lock']:
        audit(tenant, user, 'FORCE_CLOSE', 'AccountingPeriod', period.id, period.name, reason=force_note)
    return close_period(period, user)


def default_tasks(tenant):
    """A starter set of human steps most Indian companies follow."""
    if CloseTask.objects.filter(tenant=tenant).exists():
        return
    for i, (title, desc, day) in enumerate([
        ('Petty cash counted and matched', 'Count cash in hand; post any difference.', 1),
        ('Stock / inventory valuation received', 'Closing stock figure from stores for the month.', 3),
        ('Salary and statutory dues (PF / ESI / PT) booked', 'Payroll journal and challans for the month.', 3),
        ('Provisions for expenses not yet billed', 'Audit fee, electricity, rent, interest — book as auto-reversing entries.', 4),
        ('Management accounts reviewed and signed', 'P&L, balance sheet and cash flow reviewed by the Finance Manager.', 7),
    ], start=1):
        CloseTask.objects.create(tenant=tenant, title=title, description=desc, due_day=day, sequence=i * 10)
