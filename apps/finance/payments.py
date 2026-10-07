# apps/finance/payments.py
"""
Supplier payment runs and bank upload files.

  payable_bills()  every supplier bill still to pay, with the supplier's bank details, MSME due date
                   and any GST credit on hold — the list a payment run is picked from
  create_batch()   a draft run: which bills, how much
  make_vouchers()  one Payment voucher per supplier (settling the chosen bills); approval rules apply
  bank_file()      the bulk-upload file for net banking (column layout set per bank)

The column layouts are starting points. Banks change their formats, so check the first file with your
bank's corporate-banking team and adjust the columns in Cheques & bank files → Bank file layout.
"""

import csv
import io
import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import Ledger, LedgerKind, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_p3 import BankFileFormat, PaymentBatch, PaymentBatchLine

ZERO = Decimal('0.00')
IFSC_RE = re.compile(r'^[A-Z]{4}0[A-Z0-9]{6}$')

FIELDS = {
    'txn_type': 'Payment type (N / R / I)', 'txn_mode': 'Payment mode (NEFT / RTGS / IMPS)',
    'beneficiary_code': 'Beneficiary code (ledger code)', 'beneficiary_name': 'Beneficiary name',
    'account_number': 'Beneficiary account number', 'ifsc': 'IFSC', 'bank_name': 'Beneficiary bank',
    'amount': 'Amount', 'payment_date': 'Payment date', 'debit_account': 'Our account number',
    'reference': 'Our reference (voucher no.)', 'bill_reference': 'Bills paid', 'narration': 'Narration',
    'email': 'Beneficiary e-mail', 'phone': 'Beneficiary mobile', 'blank': '(empty column)',
}
PRESETS = {
    'GENERIC': {'label': 'Generic CSV with headings', 'header': True, 'delimiter': ',',
                'columns': ['txn_mode', 'beneficiary_name', 'account_number', 'ifsc', 'amount', 'payment_date',
                            'reference', 'bill_reference', 'email']},
    'COMPACT': {'label': 'Compact — type, code, account, amount, name, date, IFSC (no headings)', 'header': False, 'delimiter': ',',
                'columns': ['txn_type', 'beneficiary_code', 'account_number', 'amount', 'beneficiary_name', 'blank', 'blank',
                            'blank', 'blank', 'blank', 'blank', 'blank', 'blank', 'reference', 'payment_date', 'ifsc', 'bank_name', 'email']},
    'DETAILED': {'label': 'Detailed — with our account and narration', 'header': True, 'delimiter': ',',
                 'columns': ['debit_account', 'txn_mode', 'amount', 'payment_date', 'beneficiary_name', 'account_number',
                             'ifsc', 'bank_name', 'reference', 'narration', 'email', 'phone']},
}


def file_format(bank_ledger):
    f = BankFileFormat.objects.filter(bank_ledger=bank_ledger).first()
    if f:
        return {'preset': f.preset, 'columns': f.columns, 'delimiter': f.delimiter, 'header_row': f.header_row,
                'date_format': f.date_format, 'extension': f.extension, 'saved': True}
    p = PRESETS['GENERIC']
    return {'preset': 'GENERIC', 'columns': p['columns'], 'delimiter': p['delimiter'], 'header_row': p['header'],
            'date_format': '%d/%m/%Y', 'extension': 'csv', 'saved': False}


def save_format(tenant, bank_ledger, data):
    from .services import fail
    cols = [c for c in (data.get('columns') or []) if c in FIELDS]
    if not cols:
        fail('Choose at least one column.')
    delim = data.get('delimiter') or ','
    if delim not in (',', ';', '|', '\t', '~'):
        fail('Use comma, semicolon, pipe, tilde or tab as the separator.')
    f, _ = BankFileFormat.objects.get_or_create(tenant=tenant, bank_ledger=bank_ledger)
    f.preset = (data.get('preset') or 'CUSTOM')[:20]
    f.columns, f.delimiter = cols, delim
    f.header_row = bool(data.get('header_row', True))
    f.date_format = data.get('date_format') if data.get('date_format') in ('%d/%m/%Y', '%d-%m-%Y', '%Y-%m-%d', '%d%m%Y', '%d-%b-%Y') else '%d/%m/%Y'
    f.extension = data.get('extension') if data.get('extension') in ('csv', 'txt') else 'csv'
    f.save()
    return file_format(bank_ledger)


def bank_problems(party):
    probs = []
    if not (party.account_number or '').strip():
        probs.append('no bank account number')
    if not IFSC_RE.match((party.ifsc or '').strip().upper()):
        probs.append('IFSC missing or wrong' if party.ifsc else 'no IFSC')
    return probs


# ─────────────────────────────────────────────────────────────────────────────
# Bills to pay
# ─────────────────────────────────────────────────────────────────────────────

def payable_bills(tenant, due_by=None):
    from .reports import outstanding
    from .services import get_settings
    due_by = due_by or timezone.localdate() + timedelta(days=7)
    data = outstanding(tenant, 'payable')
    vendors = {str(l.id): l for l in Ledger.objects.filter(tenant=tenant, kind=LedgerKind.VENDOR)}
    hold_mode = get_settings(tenant).itc_hold_mode
    holds = {}
    if hold_mode != 'OFF':
        from .itc import at_risk
        try:
            for s in at_risk(tenant)['suppliers']:
                holds[str(s['ledger_id'])] = Decimal(str(s['suggested_hold']))
        except Exception:
            holds = {}
    in_batches = defaultdict(lambda: ZERO)
    for l in PaymentBatchLine.objects.filter(batch__tenant=tenant, batch__status='DRAFT'):
        in_batches[(str(l.party_id), l.bill_reference)] += l.amount
    parties = []
    for p in data['parties']:
        v = vendors.get(p['ledger_id'])
        if not v:
            continue
        bills = []
        for b in p['bills']:
            bill_date = b['bill_date']
            msme_due = bill_date + timedelta(days=45) if v.is_msme and bill_date else None
            due = b['due_date'] or bill_date
            bills.append({**b, 'msme_due': msme_due, 'due': due, 'is_due': bool(due and due <= due_by),
                          'msme_late': bool(msme_due and msme_due < timezone.localdate()),
                          'in_draft_batch': in_batches.get((p['ledger_id'], b['bill_reference']), ZERO)})
        parties.append({'ledger_id': p['ledger_id'], 'name': v.name, 'is_msme': v.is_msme, 'total': p['total'],
                        'on_account': p['on_account'], 'bills': bills, 'bank_name': v.bank_name, 'account_number': v.account_number,
                        'ifsc': v.ifsc, 'bank_problems': bank_problems(v), 'gst_hold': holds.get(p['ledger_id'], ZERO),
                        'due_total': sum((b['pending'] for b in bills if b['is_due']), ZERO)})
    parties.sort(key=lambda x: (-(x['due_total'] > 0), x['name']))
    return {'due_by': due_by, 'parties': parties, 'hold_mode': hold_mode}


# ─────────────────────────────────────────────────────────────────────────────
# Batches
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def create_batch(tenant, user, bank_ledger, payment_date, mode, items, note=''):
    from .services import audit, bill_outstanding, fail, money
    if bank_ledger.kind != LedgerKind.BANK:
        fail('Pay from a bank ledger.')
    if mode not in ('NEFT', 'RTGS', 'IMPS'):
        fail('Choose NEFT, RTGS or IMPS.')
    if not items:
        fail('Tick at least one bill to pay.')
    count = PaymentBatch.objects.filter(tenant=tenant).count() + 1
    batch = PaymentBatch.objects.create(tenant=tenant, number=f'PAY-{count:04d}', bank_ledger=bank_ledger,
                                        payment_date=payment_date, mode=mode, note=note[:200], created_by=user)
    total = ZERO
    for n, it in enumerate(items, start=1):
        party = Ledger.objects.filter(tenant=tenant, pk=it.get('party'), kind=LedgerKind.VENDOR).first()
        if not party:
            fail(f'Line {n}: choose a supplier.')
        amount = money(it.get('amount'))
        if amount <= 0:
            fail(f'Line {n}: amount must be above zero.')
        ref = (it.get('bill_reference') or '').strip()
        if ref:
            pending = -bill_outstanding(tenant, party).get(ref, {}).get('pending', ZERO)
            if amount > pending:
                fail(f'{party.name}: bill {ref} has only {pending:,.2f} to pay.')
        if mode == 'RTGS' and amount < Decimal('200000'):
            fail(f'{party.name}: RTGS is for ₹2 lakh or more. Use NEFT for {amount:,.2f}.')
        probs = bank_problems(party)
        PaymentBatchLine.objects.create(batch=batch, party=party, bill_reference=ref, amount=amount,
                                        beneficiary=party.name[:150], account_number=party.account_number,
                                        ifsc=(party.ifsc or '').upper(), status='PROBLEM' if probs else 'READY',
                                        message='; '.join(probs))
        total += amount
    batch.total = total
    batch.save(update_fields=['total'])
    audit(tenant, user, 'CREATE', 'PaymentBatch', batch.id, f'{batch.number} {total:,.2f}', lines=len(items))
    return batch


def make_vouchers(batch, user):
    """
    One Payment voucher per supplier (all its chosen bills). Each is submitted on its own, so one
    supplier's problem (approval limit, GST hold, closed month) does not stop the others.
    """
    from .services import refresh_totals, submit_voucher
    from rest_framework.exceptions import APIException
    if batch.status != 'DRAFT':
        from .services import fail
        fail('Vouchers are already made for this batch.')
    by_party = defaultdict(list)
    for l in batch.lines.select_related('party').filter(voucher__isnull=True):
        by_party[l.party].append(l)
    for party, lines in by_party.items():
        if any(l.status == 'PROBLEM' for l in lines):
            continue
        try:
            with transaction.atomic():
                bills = ', '.join(l.bill_reference for l in lines if l.bill_reference) or 'on account'
                v = Voucher.objects.create(
                    tenant=batch.tenant, voucher_type=VoucherType.PAYMENT, voucher_date=batch.payment_date,
                    payment_mode=batch.mode, created_by=user, entry_mode='account', reference_number=batch.number,
                    narration=f'{batch.mode} to {party.name} — bills {bills} ({batch.number})'[:500],
                    entry_meta={'mode': 'account', 'batch': str(batch.id)},
                )
                n = 1
                for l in lines:
                    VoucherLine.objects.create(voucher=v, line_no=n, ledger=party, side=Side.DR, amount=l.amount,
                                               bill_type='AGST_REF' if l.bill_reference else 'ON_ACCOUNT',
                                               bill_reference=l.bill_reference)
                    n += 1
                VoucherLine.objects.create(voucher=v, line_no=n, ledger=batch.bank_ledger, side=Side.CR,
                                           amount=sum((l.amount for l in lines), ZERO))
                refresh_totals(v)
                v = submit_voucher(v, user)
                for l in lines:
                    l.voucher, l.status, l.message = v, v.status, ''
                    l.save(update_fields=['voucher', 'status', 'message'])
        except APIException as exc:
            detail = exc.detail.get('detail') if isinstance(exc.detail, dict) else exc.detail
            for l in lines:
                l.status, l.message = 'ERROR', str(detail)[:300]
                l.save(update_fields=['status', 'message'])
    batch.status = 'CREATED'
    batch.save(update_fields=['status'])
    from .webhooks import emit
    emit(batch.tenant, 'payment_batch.created', batch={'id': str(batch.id), 'number': batch.number, 'total': str(batch.total)})
    return batch


def refresh_lines(batch):
    for l in batch.lines.select_related('voucher').filter(voucher__isnull=False):
        if l.status != l.voucher.status:
            l.status = l.voucher.status
            l.save(update_fields=['status'])


def bank_file(batch, user):
    """(content, filename, skipped) — only payments that are actually posted go into the file."""
    from .services import audit, fail
    refresh_lines(batch)
    fmt = file_format(batch.bank_ledger)
    lines = [l for l in batch.lines.select_related('party', 'voucher') if l.voucher and l.voucher.status == VoucherStatus.POSTED]
    skipped = [l for l in batch.lines.all() if l not in lines]
    if not lines:
        fail('No posted payments in this batch yet. Payments waiting for approval go into the file once approved.')
    grouped = defaultdict(list)
    for l in lines:
        grouped[l.voucher].append(l)
    codes = {'NEFT': 'N', 'RTGS': 'R', 'IMPS': 'I'}
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=fmt['delimiter'], lineterminator='\r\n')
    if fmt['header_row']:
        w.writerow([FIELDS[c] if c != 'blank' else '' for c in fmt['columns']])
    for v, ls in grouped.items():
        party = ls[0].party
        values = {
            'txn_type': codes[batch.mode], 'txn_mode': batch.mode, 'beneficiary_code': party.code,
            'beneficiary_name': re.sub(r'[^A-Za-z0-9 .&-]', ' ', ls[0].beneficiary)[:35].strip(),
            'account_number': ls[0].account_number, 'ifsc': ls[0].ifsc, 'bank_name': party.bank_name,
            'amount': f'{sum((l.amount for l in ls), ZERO):.2f}', 'payment_date': batch.payment_date.strftime(fmt['date_format']),
            'debit_account': batch.bank_ledger.account_number, 'reference': v.voucher_number,
            'bill_reference': ' '.join(l.bill_reference for l in ls if l.bill_reference)[:60],
            'narration': f'Payment {v.voucher_number}'[:30], 'email': party.email, 'phone': party.phone, 'blank': '',
        }
        w.writerow([values[c] for c in fmt['columns']])
    batch.status, batch.exported_at = 'EXPORTED', timezone.now()
    batch.save(update_fields=['status', 'exported_at'])
    audit(batch.tenant, user, 'EXPORT', 'PaymentBatch', batch.id, batch.number, payments=len(grouped))
    return buf.getvalue(), f'{batch.number}_{batch.bank_ledger.name[:20]}.{fmt["extension"]}'.replace(' ', '_'), len(skipped)


def batch_row(b):
    lines = list(b.lines.select_related('party', 'voucher'))
    return {
        'id': str(b.id), 'number': b.number, 'bank': b.bank_ledger.name, 'bank_id': str(b.bank_ledger_id),
        'payment_date': b.payment_date, 'mode': b.mode, 'status': b.status, 'status_label': b.get_status_display(),
        'total': b.total, 'note': b.note, 'created_at': b.created_at, 'exported_at': b.exported_at,
        'lines': [{'id': l.id, 'party': l.party.name, 'party_id': str(l.party_id), 'bill_reference': l.bill_reference,
                   'amount': l.amount, 'account_number': l.account_number, 'ifsc': l.ifsc, 'status': l.status, 'message': l.message,
                   'voucher_id': str(l.voucher_id) if l.voucher_id else None,
                   'voucher_number': l.voucher.voucher_number if l.voucher else ''} for l in lines],
        'posted': sum(1 for l in lines if l.voucher and l.voucher.status == VoucherStatus.POSTED),
        'problems': sum(1 for l in lines if l.status in ('PROBLEM', 'ERROR')),
    }
