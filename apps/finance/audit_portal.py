# apps/finance/audit_portal.py
"""
Auditor portal.

An engagement gives named auditors read-only access to a period, until a date. Inside it they:
  • build samples reproducibly (the seed is saved, so the same sample can be re-drawn):
      RANDOM, MUS (monetary-unit / value-weighted), TOP (largest), STRATIFIED (by amount band),
      GUARDIAN (vouchers Guardian flagged); with journal-entry-testing filters — voucher types,
      minimum amount, weekend-dated, round amounts, posted after the period ended, entered by one person
  • tick each sampled voucher Verified / Exception with a note
  • raise queries the finance team answers in the app
  • download the working paper (Excel) and the ledger-seal certificate
"""

import math
import random
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import Voucher, VoucherStatus
from .models_p2 import AuditEngagement, AuditQuery, AuditSample, AuditSampleItem

ZERO = Decimal('0')
CONFIDENCE_FACTORS = {'90': Decimal('2.31'), '95': Decimal('3.00'), '99': Decimal('4.61')}


def visible_engagements(tenant, user, can_manage):
    qs = AuditEngagement.objects.filter(tenant=tenant).prefetch_related('auditors')
    if can_manage:
        return qs
    today = timezone.localdate()
    return qs.filter(auditors=user).filter(Q(access_until__isnull=True) | Q(access_until__gte=today))


def population(engagement, filters=None):
    f = filters or {}
    qs = (Voucher.objects.filter(tenant=engagement.tenant, status__in=[VoucherStatus.POSTED, VoucherStatus.CANCELLED],
                                 reversal_of__isnull=True, voucher_date__gte=engagement.period_from,
                                 voucher_date__lte=engagement.period_to)
          .select_related('party_ledger', 'created_by'))
    if f.get('types'):
        qs = qs.filter(voucher_type__in=f['types'])
    if f.get('min_amount'):
        qs = qs.filter(amount__gte=Decimal(str(f['min_amount'])))
    if f.get('user'):
        qs = qs.filter(created_by_id=f['user'])
    items = list(qs.order_by('voucher_date', 'voucher_number'))
    if f.get('weekend'):
        items = [v for v in items if v.voucher_date.weekday() >= 5]
    if f.get('round'):
        items = [v for v in items if v.amount >= 10000 and v.amount % 1000 == 0]
    if f.get('posted_after_period'):
        items = [v for v in items if v.posted_at and timezone.localtime(v.posted_at).date() > _month_end(v.voucher_date)]
    return items


def _month_end(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def suggested_size(pop_value, materiality, confidence='95', expected_error_pct=0):
    """Monetary-unit sample size: population ÷ (materiality ÷ confidence factor), trimmed for expected error."""
    if not materiality or materiality <= 0:
        return None
    tolerable = Decimal(materiality) * (1 - Decimal(str(expected_error_pct or 0)) / 100)
    if tolerable <= 0:
        return None
    return max(1, math.ceil(Decimal(pop_value) * CONFIDENCE_FACTORS.get(str(confidence), Decimal('3')) / tolerable))


def draw(engagement, method, size, seed, filters=None, strata=4):
    items = population(engagement, filters)
    rng = random.Random(seed)
    size = max(1, min(int(size), len(items))) if items else 0
    reasons = {}
    picked = []
    if not items:
        return [], items, {}
    if method == 'RANDOM':
        picked = rng.sample(items, size)
        reasons = {v.id: 'Random pick' for v in picked}
    elif method == 'TOP':
        picked = sorted(items, key=lambda v: -v.amount)[:size]
        reasons = {v.id: f'Among the {size} largest' for v in picked}
    elif method == 'MUS':
        total = sum((v.amount for v in items), ZERO)
        interval = total / size if size else total
        start = Decimal(str(rng.random())) * interval
        hits, cum, target = [], ZERO, start
        for v in items:
            cum += v.amount
            while target <= cum:
                if not hits or hits[-1] is not v:
                    hits.append(v)
                    reasons[v.id] = ('Above the sampling interval — always tested' if v.amount >= interval
                                     else f'Value-weighted pick (interval ₹{interval:,.0f})')
                target += interval
        picked = hits
    elif method == 'STRATIFIED':
        ordered = sorted(items, key=lambda v: v.amount)
        n = max(1, min(strata, len(ordered)))
        per = max(1, size // n)
        for s in range(n):
            band = ordered[s * len(ordered) // n:(s + 1) * len(ordered) // n]
            if not band:
                continue
            chosen = rng.sample(band, min(per, len(band)))
            for v in chosen:
                reasons[v.id] = f'Band {s + 1} of {n} (₹{band[0].amount:,.0f} – ₹{band[-1].amount:,.0f})'
            picked += chosen
    elif method == 'GUARDIAN':
        from .guardian import run
        flagged = {}
        for f in run(engagement.tenant)['findings']:
            if f.get('voucher_id') and f.get('open'):
                flagged.setdefault(f['voucher_id'], f['title'])
        picked = [v for v in items if str(v.id) in flagged][:size]
        reasons = {v.id: f'Guardian: {flagged[str(v.id)]}' for v in picked}
    return picked, items, reasons


@transaction.atomic
def create_sample(engagement, user, method, size, seed=None, filters=None, name=''):
    from .services import audit, fail
    if method not in dict(AuditSample.METHODS):
        fail('Choose a sampling method.')
    seed = int(seed) if seed not in (None, '') else random.SystemRandom().randint(1, 999999)
    picked, pop, reasons = draw(engagement, method, size, seed, filters)
    if not picked:
        fail('No vouchers in the population with these filters.')
    sample = AuditSample.objects.create(
        tenant=engagement.tenant, engagement=engagement, method=method, seed=seed, params={'size': int(size), 'filters': filters or {}},
        name=name or f'{dict(AuditSample.METHODS)[method]} — {len(picked)} items',
        population_count=len(pop), population_value=sum((v.amount for v in pop), ZERO), created_by=user)
    AuditSampleItem.objects.bulk_create([AuditSampleItem(sample=sample, voucher=v, reason=reasons.get(v.id, '')[:200])
                                         for v in picked])
    audit(engagement.tenant, user, 'SAMPLE', 'AuditEngagement', engagement.id, sample.name, seed=seed, method=method)
    return sample


def sample_rows(sample):
    return [{
        'id': it.id, 'voucher_id': str(it.voucher_id), 'voucher_number': it.voucher.voucher_number,
        'voucher_type': it.voucher.voucher_type, 'voucher_date': it.voucher.voucher_date, 'amount': it.voucher.amount,
        'party': it.voucher.party_ledger.name if it.voucher.party_ledger else '', 'narration': it.voucher.narration,
        'has_attachment': bool(it.voucher.attachment), 'voucher_status': it.voucher.status,
        'reason': it.reason, 'status': it.status, 'note': it.note,
        'reviewed_by': (it.reviewed_by.get_full_name() or it.reviewed_by.username) if it.reviewed_by else None,
        'reviewed_at': it.reviewed_at,
    } for it in sample.items.select_related('voucher', 'voucher__party_ledger', 'reviewed_by')]


def engagement_summary(e):
    items = AuditSampleItem.objects.filter(sample__engagement=e)
    return {
        'id': str(e.id), 'name': e.name, 'period_from': e.period_from, 'period_to': e.period_to, 'access_until': e.access_until,
        'materiality': e.materiality, 'status': e.status, 'notes': e.notes,
        'auditors': [{'id': u.id, 'username': u.username, 'name': u.get_full_name() or u.username} for u in e.auditors.all()],
        'samples': e.samples.count(), 'items': items.count(),
        'verified': items.filter(status='VERIFIED').count(), 'exceptions': items.filter(status='EXCEPTION').count(),
        'open_queries': e.queries.filter(status='OPEN').count(),
        'access_expired': bool(e.access_until and timezone.localdate() > e.access_until),
    }


def working_paper(engagement):
    """Excel: summary, every sample with ticks, queries, and the ledger-seal certificate."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    from .chain import verify
    wb = Workbook()
    ws = wb.active
    ws.title = 'Summary'
    head = Font(bold=True, color='FFFFFF')
    fill = PatternFill('solid', fgColor='122C41')
    s = engagement_summary(engagement)
    for row in [['Engagement', engagement.name], ['Period', f'{engagement.period_from:%d %b %Y} to {engagement.period_to:%d %b %Y}'],
                ['Materiality', float(engagement.materiality)], ['Samples', s['samples']], ['Items tested', s['items']],
                ['Verified', s['verified']], ['Exceptions', s['exceptions']], ['Open queries', s['open_queries']],
                ['Generated', timezone.localtime().strftime('%d %b %Y %H:%M')]]:
        ws.append(row)
    ws.column_dimensions['A'].width = 18
    ws.column_dimensions['B'].width = 50
    for sample in engagement.samples.all():
        sh = wb.create_sheet(f'{sample.method}-{str(sample.id)[:4]}'[:31])
        sh.append([sample.name, f'seed {sample.seed}', f'population {sample.population_count} vouchers / ₹{sample.population_value:,.2f}'])
        sh.append([])
        cols = ['Voucher', 'Date', 'Type', 'Party', 'Amount', 'Why picked', 'Result', 'Note', 'Checked by', 'Attachment']
        sh.append(cols)
        for c in sh[sh.max_row]:
            c.font, c.fill = head, fill
        for r in sample_rows(sample):
            sh.append([r['voucher_number'], r['voucher_date'], r['voucher_type'], r['party'], float(r['amount']), r['reason'],
                       r['status'], r['note'], r['reviewed_by'] or '', 'Yes' if r['has_attachment'] else 'No'])
        for col, w in zip('ABCDEFGHIJ', (18, 12, 12, 28, 14, 36, 11, 40, 16, 11)):
            sh.column_dimensions[col].width = w
    q = wb.create_sheet('Queries')
    q.append(['Subject', 'Voucher', 'Question', 'Status', 'Answer', 'Raised by', 'Answered by'])
    for c in q[1]:
        c.font, c.fill = head, fill
    for x in engagement.queries.select_related('voucher', 'raised_by', 'answered_by'):
        q.append([x.subject, x.voucher.voucher_number if x.voucher else '', x.question, x.get_status_display(), x.answer,
                  x.raised_by.username if x.raised_by else '', x.answered_by.username if x.answered_by else ''])
    for col, w in zip('ABCDEFG', (28, 18, 50, 16, 50, 14, 14)):
        q.column_dimensions[col].width = w
    v = verify(engagement.tenant)
    c = wb.create_sheet('Ledger seal')
    for row in [['Ledger seal certificate'], ['Checked at', timezone.localtime(v['checked_at']).strftime('%d %b %Y %H:%M:%S')],
                ['Result', 'Chain verifies — no posted entry has been changed, removed or slipped in' if v['ok'] else 'PROBLEMS FOUND'],
                ['Entries in ledger', v['entries']], ['Entries sealed', v['sealed']], ['Latest seal number', v['head']['seq']],
                ['Latest fingerprint (SHA-256)', v['head']['hash']]] + [['Problem', p['text']] for p in v['problems']]:
        c.append(row)
    c['A1'].font = Font(bold=True, size=13)
    c.column_dimensions['A'].width = 28
    c.column_dimensions['B'].width = 80
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
