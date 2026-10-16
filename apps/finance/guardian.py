# apps/finance/guardian.py
"""
Guardian 2.0 — forensic checks on top of the dashboard's Guardian (insights._guardian), plus a
review workflow: every finding has a stable key, and a person can mark it "checked — fine",
"false alarm" or "escalated" with a note. Reviewed findings stop counting against the books-health score.

New checks
  split_approval      several same-day vouchers to one party, each just under the approval limit
  near_limit          one person keeps entering amounts just under the approval limit
  master_change_pay   a party's bank account / GSTIN / PAN was changed, then it was paid within 30 days
  new_vendor_pay      a new supplier paid ₹1 lakh+ within a week of being created
  duplicate_master    two parties share a GSTIN, PAN, bank account or phone number
  invalid_id          GSTIN fails its check digit, or PAN is malformed
  msme_45             MSME supplier bills unpaid after 45 days (expense disallowed, section 43B(h))
  cash_40a3           cash paid to one party over ₹10,000 in a day (expense disallowed, section 40A(3))
  cutoff              credit notes early in a month reversing sales booked at the end of the last one
  dormant_party       a party silent for 6 months suddenly receives a large payment
  after_hours         postings made late at night or on national holidays
  self_approval       entered and approved by the same person
"""

import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from .models import (
    ApprovalRule, FinanceAuditLog, Ledger, LedgerEntry, LedgerKind, Voucher, VoucherStatus, VoucherType,
)
from .models_p2 import GuardianReview

SEVERITY_ORDER = {'critical': 0, 'serious': 1, 'warning': 2, 'info': 3}
GST_CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ'
PAN_RE = re.compile(r'^[A-Z]{5}[0-9]{4}[A-Z]$')
GSTIN_RE = re.compile(r'^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$')
HOLIDAYS = {(1, 26): 'Republic Day', (8, 15): 'Independence Day', (10, 2): 'Gandhi Jayanti'}

CHECKS = {
    'duplicate': 'Possible duplicate vouchers', 'duplicate_bill': 'Supplier bill booked twice',
    'outlier': 'Unusually large amounts', 'backdated': 'Back-dated postings', 'sunday': 'Sunday-dated vouchers',
    'round_sum': 'Large round-sum payments', 'wrong_side': 'Party balances on the wrong side',
    'negative_cash': 'Negative cash', 'suspense': 'Suspense not cleared',
    'split_approval': 'Payments split to stay under the approval limit', 'near_limit': 'Amounts kept just under the limit',
    'master_change_pay': 'Bank / GSTIN changed, then paid', 'new_vendor_pay': 'New supplier paid quickly',
    'duplicate_master': 'Duplicate party masters', 'invalid_id': 'Invalid GSTIN / PAN',
    'msme_45': 'MSME dues past 45 days — 43B(h)', 'cash_40a3': 'Cash over ₹10,000 a day — 40A(3)',
    'cutoff': 'Revenue cut-off', 'dormant_party': 'Dormant party paid', 'after_hours': 'Late-night / holiday postings',
    'self_approval': 'Entered and approved by the same person',
}


def gstin_valid(gstin):
    g = (gstin or '').upper().strip()
    if not GSTIN_RE.match(g):
        return False
    total = 0
    for i, ch in enumerate(g[:14]):
        product = GST_CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += product // 36 + product % 36
    return GST_CHARS[(36 - total % 36) % 36] == g[14]


def pan_valid(pan):
    return bool(PAN_RE.match((pan or '').upper().strip()))


def finding_key(f):
    ref = f.get('voucher_id') or f.get('ledger_id') or re.sub(r'\W+', '', f.get('title', ''))[:30]
    return f'{f["kind"]}:{ref}'[:80]


def _inr(v):
    from .services import inr
    return inr(v)


def extra_checks(tenant, today, fy_start):
    out = []

    def add(severity, kind, title, detail, voucher=None, ledger=None):
        out.append({'severity': severity, 'kind': kind, 'title': title, 'detail': detail,
                    'voucher_id': str(voucher.id) if voucher else None,
                    'voucher_number': voucher.voucher_number if voucher else None,
                    'ledger_id': str(ledger.id) if ledger else None})

    vouchers = list(Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                           voucher_date__gte=fy_start, voucher_date__lte=today)
                    .select_related('party_ledger', 'created_by', 'approved_by'))

    # ── approval-limit games ─────────────────────────────────────────────────
    rules = {r.voucher_type: r.min_amount for r in ApprovalRule.objects.filter(tenant=tenant, is_active=True, min_amount__gt=0)}
    groups = defaultdict(list)
    for v in vouchers:
        if v.voucher_type in rules and v.party_ledger_id and v.amount < rules[v.voucher_type]:
            groups[(v.voucher_type, v.party_ledger_id, v.voucher_date)].append(v)
    for (vtype, _, d), items in groups.items():
        limit = rules[vtype]
        total = sum((v.amount for v in items), Decimal(0))
        if len(items) >= 2 and total >= limit:
            v = items[-1]
            add('serious', 'split_approval', 'Possible split to avoid approval',
                f'{len(items)} {v.get_voucher_type_display().lower()}s to {v.party_ledger.name} on {d:%d %b} '
                f'({", ".join(x.voucher_number for x in items[:4])}) total {_inr(total)} — each is under the '
                f'{_inr(limit)} approval limit, together they are not.', v)
    near = defaultdict(list)
    for v in vouchers:
        limit = rules.get(v.voucher_type)
        if limit and limit * Decimal('0.9') <= v.amount < limit and v.created_by_id:
            near[v.created_by].append(v)
    for user, items in near.items():
        if len(items) >= 3:
            add('warning', 'near_limit', f'{user.get_full_name() or user.username} often enters amounts just under the limit',
                f'{len(items)} vouchers between 90% and 100% of the approval limit this year, e.g. '
                + ', '.join(f'{x.voucher_number} ({_inr(x.amount)})' for x in items[:3]) + '.', items[0])

    # ── self approval ────────────────────────────────────────────────────────
    for v in vouchers:
        if v.approved_by_id and v.approved_by_id == v.created_by_id:
            add('serious', 'self_approval', 'Entered and approved by the same person',
                f'{v.voucher_number} ({_inr(v.amount)}) was entered and approved by {v.created_by.username}.', v)

    # ── party masters ────────────────────────────────────────────────────────
    parties = list(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CUSTOMER, LedgerKind.VENDOR], is_active=True))
    by_attr = defaultdict(list)
    for l in parties:
        for attr, label in (('gstin', 'GSTIN'), ('pan', 'PAN'), ('account_number', 'bank account'), ('phone', 'phone number')):
            val = re.sub(r'\s', '', getattr(l, attr) or '').upper()
            if len(val) >= 6:
                by_attr[(label, l.kind, val)].append(l)
    for (label, kind, val), ls in by_attr.items():
        if len(ls) > 1:
            sev = 'critical' if label == 'bank account' and kind == LedgerKind.VENDOR else 'warning'
            add(sev, 'duplicate_master', f'{len(ls)} {"suppliers" if kind == LedgerKind.VENDOR else "customers"} share one {label}',
                f'{", ".join(l.name for l in ls[:4])} have the same {label} ({val}). Merge duplicates — '
                'two supplier masters with one bank account is a classic way to divert payments.', ledger=ls[0])
    bad = [l for l in parties if (l.gstin and not gstin_valid(l.gstin)) or (l.pan and not pan_valid(l.pan))]
    if bad:
        add('warning', 'invalid_id', f'{len(bad)} part{"ies" if len(bad) != 1 else "y"} with an invalid GSTIN or PAN',
            'Check-digit or format fails for ' + ', '.join(f'{l.name} ({l.gstin or l.pan})' for l in bad[:4])
            + ('…' if len(bad) > 4 else '') + '. Invoices to a wrong GSTIN lose the customer their credit.', ledger=bad[0])

    payments = [v for v in vouchers if v.voucher_type == VoucherType.PAYMENT and v.party_ledger_id]
    changes = (FinanceAuditLog.objects.filter(tenant=tenant, entity_type='Ledger', action='UPDATE',
                                              created_at__date__gte=fy_start - timedelta(days=30)).select_related('user'))
    sensitive = {'account_number', 'ifsc', 'bank_name', 'gstin', 'pan'}
    flagged = set()
    for c in changes:
        details = c.details or {}
        fields = set(details['changed'] if 'changed' in details else details.get('fields') or [])
        if not fields & sensitive:
            continue
        when = timezone.localtime(c.created_at).date()
        for v in payments:
            if str(v.party_ledger_id) == c.entity_id and when <= v.voucher_date <= when + timedelta(days=30) and v.id not in flagged:
                flagged.add(v.id)
                add('serious', 'master_change_pay', 'Paid soon after bank / tax details changed',
                    f'{c.entity_label}: {", ".join(sorted(fields & sensitive))} changed on {when:%d %b} by '
                    f'{c.user.username if c.user else "someone"}; {v.voucher_number} paid {_inr(v.amount)} '
                    f'{(v.voucher_date - when).days} day(s) later. Confirm the new details with the supplier by phone.', v)
    first_pay = {}
    for v in sorted(payments, key=lambda v: v.voucher_date):
        first_pay.setdefault(v.party_ledger_id, v)
    for pid, v in first_pay.items():
        l = v.party_ledger
        created = timezone.localtime(l.created_at).date()
        if l.kind == LedgerKind.VENDOR and v.amount >= 100000 and 0 <= (v.voucher_date - created).days <= 7:
            add('warning', 'new_vendor_pay', 'New supplier paid within a week',
                f'{l.name} was created on {created:%d %b} and paid {_inr(v.amount)} on {v.voucher_date:%d %b} ({v.voucher_number}).', v)

    # dormant party suddenly paid
    for v in payments:
        if v.amount < 50000:
            continue
        last = (LedgerEntry.objects.filter(tenant=tenant, ledger_id=v.party_ledger_id, entry_date__lt=v.voucher_date)
                .order_by('-entry_date').values_list('entry_date', flat=True).first())
        if last and (v.voucher_date - last).days > 180:
            add('warning', 'dormant_party', 'Dormant party suddenly paid',
                f'{v.party_ledger.name} had no transactions for {(v.voucher_date - last).days} days before '
                f'{v.voucher_number} paid it {_inr(v.amount)}.', v)

    # ── tax disallowances ────────────────────────────────────────────────────
    from . import reports
    pay = reports.outstanding(tenant, 'payable', today)
    msme = {str(i) for i in Ledger.objects.filter(tenant=tenant, is_msme=True).values_list('id', flat=True)}
    late_total, late_names = Decimal(0), []
    for p in pay['parties']:
        if p['ledger_id'] not in msme:
            continue
        old = sum((b['pending'] for b in p['bills'] if (today - (b['bill_date'] or today)).days > 45), Decimal(0))
        if old > 0:
            late_total += old
            late_names.append(p['name'])
    if late_total:
        add('serious', 'msme_45', 'MSME suppliers unpaid after 45 days',
            f'{_inr(late_total)} owed to {", ".join(late_names[:3])}{"…" if len(late_names) > 3 else ""} is older than 45 days. '
            'Under section 43B(h) it is not allowed as an expense this year unless paid — and MSMED Act interest applies.')

    cash_days = defaultdict(Decimal)
    cash_v = {}
    for pid, d, amt, vid in (LedgerEntry.objects.filter(tenant=tenant, ledger__kind=LedgerKind.CASH, credit__gt=0,
                                                         entry_date__gte=fy_start, voucher__status=VoucherStatus.POSTED,
                                                         voucher__reversal_of__isnull=True,
                                                         voucher__voucher_type__in=[VoucherType.PAYMENT, VoucherType.EXPENSE],
                                                         voucher__party_ledger__isnull=False)
                             .values_list('voucher__party_ledger_id', 'entry_date', 'credit', 'voucher_id')):
        cash_days[(pid, d)] += amt
        cash_v[(pid, d)] = vid
    over = [(k, v) for k, v in cash_days.items() if v > 10000]
    if over:
        (pid, d), amt = max(over, key=lambda x: x[1])
        v = next((x for x in vouchers if x.id == cash_v[(pid, d)]), None)
        add('warning', 'cash_40a3', f'{len(over)} day(s) with cash over ₹10,000 to one party',
            f'Largest: {_inr(amt)} on {d:%d %b}' + (f' to {v.party_ledger.name}' if v and v.party_ledger else '')
            + '. Cash expenses above ₹10,000 a day to one person are disallowed under section 40A(3).', v)

    # ── revenue cut-off ──────────────────────────────────────────────────────
    sales = defaultdict(Decimal)
    for v in vouchers:
        if v.voucher_type == VoucherType.SALES and v.party_ledger_id:
            month_end = (v.voucher_date.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
            if (month_end - v.voucher_date).days <= 4:
                sales[(v.party_ledger_id, month_end)] += v.amount
    for v in vouchers:
        if v.voucher_type == VoucherType.CREDIT_NOTE and v.party_ledger_id and v.voucher_date.day <= 10:
            prev_end = v.voucher_date.replace(day=1) - timedelta(days=1)
            s = sales.get((v.party_ledger_id, prev_end))
            if s and v.amount >= s * Decimal('0.5') and v.amount >= 50000:
                add('warning', 'cutoff', 'Sales at month-end reversed early next month',
                    f'{v.voucher_number} ({_inr(v.amount)}) on {v.voucher_date:%d %b} credits {v.party_ledger.name}, who was billed '
                    f'{_inr(s)} in the last days of {prev_end:%B}. Check the sale really happened in {prev_end:%B}.', v)

    # ── when entries were made ───────────────────────────────────────────────
    late = [v for v in vouchers if v.posted_at and (timezone.localtime(v.posted_at).hour >= 22 or timezone.localtime(v.posted_at).hour < 6)]
    if late:
        add('info', 'after_hours', f'{len(late)} voucher(s) posted between 10 pm and 6 am',
            'For example ' + ', '.join(f'{v.voucher_number} ({timezone.localtime(v.posted_at):%d %b %H:%M})' for v in late[:3]) + '.', late[0])
    hol = [v for v in vouchers if (v.voucher_date.month, v.voucher_date.day) in HOLIDAYS]
    if hol:
        add('info', 'after_hours', f'{len(hol)} voucher(s) dated on a national holiday',
            ', '.join(f'{v.voucher_number} ({HOLIDAYS[(v.voucher_date.month, v.voucher_date.day)]})' for v in hol[:4]) + '.', hol[0])
    return out


def enhance(tenant, guardian, today, fy_start):
    """Adds Guardian 2.0 findings and review status to the dashboard's Guardian result (in place)."""
    findings = guardian['findings'] + extra_checks(tenant, today, fy_start)
    reviews = {r.key: r for r in GuardianReview.objects.filter(tenant=tenant).select_related('reviewed_by')}
    seen = set()
    unique = []
    for f in findings:
        f['key'] = finding_key(f)
        if f['key'] in seen:
            continue
        seen.add(f['key'])
        r = reviews.get(f['key'])
        f['review'] = ({'status': r.status, 'label': r.get_status_display(), 'note': r.note, 'at': r.reviewed_at,
                        'by': (r.reviewed_by.get_full_name() or r.reviewed_by.username) if r.reviewed_by else ''} if r else None)
        f['open'] = not r or r.status == 'ESCALATED'
        unique.append(f)
    unique.sort(key=lambda f: (not f['open'], SEVERITY_ORDER[f['severity']]))
    counts = Counter(f['severity'] for f in unique if f['open'])
    guardian['findings'] = unique
    guardian['counts'] = {k: counts.get(k, 0) for k in SEVERITY_ORDER}
    guardian['reviewed'] = sum(1 for f in unique if not f['open'])
    return guardian


def run(tenant):
    """Full Guardian report for the Guardian page."""
    from .insights import _group_codes, _guardian
    from .services import compute_balances, fy_start_for, get_financial_year
    today = timezone.localdate()
    fy = get_financial_year(tenant, today, required=False)
    fy_start = fy.start_date if fy else fy_start_for(today)
    ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    bal = compute_balances(tenant, fy_start, today, ledgers)
    g = enhance(tenant, _guardian(tenant, today, fy_start, ledgers, bal, _group_codes(tenant)), today, fy_start)
    hits = Counter(f['kind'] for f in g['findings'] if f['open'])
    g['checks'] = [{'kind': k, 'label': label, 'open': hits.get(k, 0)} for k, label in CHECKS.items()]
    by_user = Counter()
    vids = [f['voucher_id'] for f in g['findings'] if f['open'] and f['voucher_id']]
    for v in Voucher.objects.filter(tenant=tenant, id__in=vids).select_related('created_by'):
        by_user[(v.created_by.get_full_name() or v.created_by.username) if v.created_by else 'System'] += 1
    g['by_user'] = [{'user': u, 'findings': n} for u, n in by_user.most_common(8)]
    g['fy_start'] = fy_start
    return g


def review(tenant, user, key, status, note='', kind='', title=''):
    from .services import audit, fail
    if status not in dict(GuardianReview.STATUS):
        fail('Choose OK, FALSE_ALARM or ESCALATED.')
    if status in ('FALSE_ALARM', 'ESCALATED') and not (note or '').strip():
        fail('Add a short note saying why.')
    r, _ = GuardianReview.objects.update_or_create(
        tenant=tenant, key=key[:80], defaults={'status': status, 'note': (note or '').strip(), 'kind': kind[:30],
                                               'title': title[:200], 'reviewed_by': user})
    audit(tenant, user, 'REVIEW', 'GuardianFinding', key[:64], title[:150], status=status, note=note)
    return r
