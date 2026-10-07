# apps/finance/chain.py
"""
Tamper-evident ledger.

Every posted LedgerEntry is sealed into a per-company hash chain:

    hash(n) = SHA-256( hash(n-1) | seq | every field of entry n )

services._post() calls seal_pending() in the same transaction as the posting, so an entry
and its seal are written together. verify() recomputes the whole chain and reports the first
entry that no longer matches — an amount edited in the database, a row deleted, a row
slipped in without going through the posting service, or a seal rewritten.

A chain can be rebuilt by someone with database access, so the latest fingerprint is also
saved as a ChainAnchor. Printing or e-mailing that fingerprint (the auditor portal does this)
means any later rewrite no longer matches a copy the company does not control.
"""

import hashlib
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from .models import FinanceSettings, LedgerEntry
from .models_p2 import ChainAnchor, LedgerSeal

GENESIS = '0' * 64


def _canonical(entry, seq, prev_hash):
    def d(v):
        return f'{v:.2f}' if v is not None else ''
    parts = [
        prev_hash, str(seq), str(entry.id), str(entry.voucher_id), str(entry.ledger_id), str(entry.financial_year_id),
        entry.entry_date.isoformat(), d(entry.debit), d(entry.credit), str(entry.cost_centre_id or ''),
        entry.bill_type or '', entry.bill_reference or '', entry.bill_due_date.isoformat() if entry.bill_due_date else '',
        entry.narration or '', str(entry.currency_id or ''), d(entry.fc_amount),
        entry.created_at.astimezone(dt_timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f'),
    ]
    # Phase 3 fields join the seal only when used, so entries sealed before Phase 3 still verify.
    if entry.branch_id or entry.tags:
        parts += [str(entry.branch_id or ''), '&'.join(f'{k}={v}' for k, v in sorted((entry.tags or {}).items()))]
    return '|'.join(parts)


def compute_hash(entry, seq, prev_hash):
    return hashlib.sha256(_canonical(entry, seq, prev_hash).encode('utf-8')).hexdigest()


def head(tenant):
    last = LedgerSeal.objects.filter(tenant=tenant).order_by('-seq').first()
    return (last.seq, last.hash) if last else (0, GENESIS)


@transaction.atomic
def seal_pending(tenant):
    """Seals every entry of this company that has no seal yet, in posting order. Returns how many were sealed."""
    # One writer at a time per company: lock the settings row while extending the chain.
    FinanceSettings.objects.select_for_update().filter(tenant=tenant).first()
    pending = list(LedgerEntry.objects.filter(tenant=tenant, seal__isnull=True).order_by('created_at', 'id'))
    if not pending:
        return 0
    seq, prev = head(tenant)
    seals = []
    for entry in pending:
        seq += 1
        h = compute_hash(entry, seq, prev)
        seals.append(LedgerSeal(tenant=tenant, seq=seq, entry=entry, prev_hash=prev, hash=h))
        prev = h
    LedgerSeal.objects.bulk_create(seals, batch_size=500)
    return len(seals)


def verify(tenant, limit_problems=20):
    """
    Recomputes the chain. {'ok', 'entries', 'sealed', 'unsealed', 'head', 'problems': [...],
    'anchors': [{..., 'ok'}], 'checked_at'}
    """
    problems = []
    prev, expected_seq, count = GENESIS, 1, 0
    seals = (LedgerSeal.objects.filter(tenant=tenant).order_by('seq')
             .select_related('entry', 'entry__voucher', 'entry__ledger'))
    hashes = {}
    for s in seals.iterator(chunk_size=1000):
        count += 1
        e = s.entry
        where = {'seq': s.seq, 'voucher_id': str(e.voucher_id), 'voucher_number': e.voucher.voucher_number,
                 'ledger': e.ledger.name, 'entry_date': e.entry_date}
        if s.seq != expected_seq:
            problems.append({**where, 'kind': 'gap', 'text': f'Seal numbers jump from {expected_seq - 1} to {s.seq} — '
                             'sealed entries are missing (deleted from the database).'})
        if s.prev_hash != prev:
            problems.append({**where, 'kind': 'link', 'text': f'Seal {s.seq} does not point to the seal before it — '
                             'the chain was cut or rewritten here.'})
        actual = compute_hash(e, s.seq, s.prev_hash)
        if actual != s.hash:
            problems.append({**where, 'kind': 'changed', 'text': f'Entry {e.voucher.voucher_number} · {e.ledger.name} '
                             f'(seal {s.seq}) was changed after it was posted.'})
        hashes[s.seq] = s.hash
        prev, expected_seq = s.hash, s.seq + 1
        if len(problems) >= limit_problems:
            break

    unsealed = LedgerEntry.objects.filter(tenant=tenant, seal__isnull=True)
    unsealed_count = unsealed.count()
    last_sealed = LedgerSeal.objects.filter(tenant=tenant).order_by('-seq').select_related('entry').first()
    if unsealed_count and last_sealed:
        slipped = unsealed.filter(created_at__lt=last_sealed.entry.created_at).count()
        if slipped:
            problems.append({'kind': 'inserted', 'text': f'{slipped} entr{"ies" if slipped != 1 else "y"} appeared in the '
                             'ledger without a seal, dated before the latest sealed posting — added outside the posting service.'})

    anchors = []
    for a in ChainAnchor.objects.filter(tenant=tenant)[:10]:
        ok = hashes.get(a.seq) == a.hash if a.seq in hashes else None
        if ok is False:
            problems.append({'kind': 'anchor', 'text': f'The fingerprint saved on {timezone.localtime(a.created_at):%d %b %Y %H:%M} '
                             f'no longer matches seal {a.seq} — the chain was rebuilt after that date.'})
        anchors.append({'id': str(a.id), 'seq': a.seq, 'hash': a.hash, 'entries': a.entries, 'note': a.note,
                        'created_at': a.created_at, 'by': (a.created_by.get_full_name() or a.created_by.username) if a.created_by else 'System',
                        'ok': ok})
    seq, h = head(tenant)
    return {
        'ok': not problems, 'entries': LedgerEntry.objects.filter(tenant=tenant).count(), 'sealed': count,
        'unsealed': unsealed_count, 'head': {'seq': seq, 'hash': h}, 'problems': problems, 'anchors': anchors,
        'checked_at': timezone.now(),
    }


def anchor(tenant, user=None, note=''):
    """Seals anything pending and saves today's fingerprint."""
    seal_pending(tenant)
    seq, h = head(tenant)
    return ChainAnchor.objects.create(tenant=tenant, seq=seq, hash=h, note=note[:200], created_by=user,
                                      entries=LedgerSeal.objects.filter(tenant=tenant).count())


def maybe_anchor(tenant):
    """One automatic fingerprint a day (called by the hourly housekeeping)."""
    today = timezone.localdate()
    if not ChainAnchor.objects.filter(tenant=tenant, created_at__date=today).exists():
        return anchor(tenant, note='Daily automatic fingerprint')
    return None
