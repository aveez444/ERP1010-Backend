# apps/finance/banking.py
"""
Bank reconciliation.

  import_statement()  read a CSV / Excel statement from any Indian bank (columns are detected
                      by their headings), skip rows already imported
  auto_match()        pair statement lines with book entries: same amount, close dates,
                      cheque/UTR numbers — highest-confidence pairs first
  match / unmatch / set_bank_date / ignore   manual tools
  create_voucher_from_line()  book bank charges, interest etc. straight from the statement,
                      using BankRule suggestions
  brs()               Bank Reconciliation Statement as on a date

Book entries are never changed: the "bank date" lives in BankClearing.
"""

import csv
import hashlib
import io
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import LedgerEntry, LedgerKind, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_ext import BankClearing, BankRule, BankStatement, BankStatementLine, StatementLineStatus

ZERO = Decimal('0.00')

HEADERS = {
    'date': ['transaction date', 'txn date', 'tran date', 'trans date', 'posting date', 'date'],
    'value_date': ['value date', 'value dt', 'val date'],
    'description': ['narration', 'description', 'particulars', 'transaction details', 'transaction remarks',
                    'remarks', 'details'],
    'reference': ['chq/ref', 'chq / ref', 'cheque no', 'chq no', 'chq.no', 'ref no', 'reference', 'utr', 'instrument'],
    'withdrawal': ['withdrawal amt', 'withdrawal amount', 'withdrawals', 'withdrawal', 'debit amount', 'debit amt',
                   'debit', 'dr amount', 'paid out', 'dr'],
    'deposit': ['deposit amt', 'deposit amount', 'deposits', 'deposit', 'credit amount', 'credit amt', 'credit',
                'cr amount', 'paid in', 'cr'],
    'amount': ['transaction amount', 'amount'],
    'drcr': ['dr/cr', 'cr/dr', 'debit/credit', 'type'],
    'balance': ['closing balance', 'available balance', 'balance amt', 'balance'],
}

DATE_FORMATS = ['%d/%m/%Y', '%d/%m/%y', '%d-%m-%Y', '%d-%m-%y', '%d-%b-%Y', '%d-%b-%y', '%d %b %Y', '%d %b %y',
                '%Y-%m-%d', '%d.%m.%Y', '%d.%m.%y', '%d-%B-%Y', '%d %B %Y', '%Y/%m/%d']


# ─────────────────────────────────────────────────────────────────────────────
# Parsing
# ─────────────────────────────────────────────────────────────────────────────

def parse_date(value):
    if value in (None, ''):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip().split(' ')[0] if re.match(r'^\d{4}-\d{2}-\d{2} ', str(value)) else str(value).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(value):
    """'1,23,456.00', '₹ 500', '(250.00)', '500 Cr', '' → Decimal or None."""
    if value in (None, ''):
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value)).quantize(Decimal('0.01'))
    text = str(value).strip().replace(',', '').replace('₹', '').replace('INR', '').replace('Rs.', '').strip()
    negative = text.startswith('(') and text.endswith(')')
    text = text.strip('()').strip()
    suffix = ''
    m = re.match(r'^(-?[\d.]+)\s*(cr|dr)?\.?$', text, re.I)
    if not m:
        return None
    text, suffix = m.group(1), (m.group(2) or '').lower()
    try:
        amount = Decimal(text).quantize(Decimal('0.01'))
    except InvalidOperation:
        return None
    if negative or suffix == 'dr':
        amount = -abs(amount)
    return amount


def ref_text(value):
    """Cheque / UTR numbers: Excel turns 004512 into 4512.0 — undo the .0, keep everything else as typed."""
    if value in (None, ''):
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()[:100]


def _rows_from_file(uploaded):
    name = (getattr(uploaded, 'name', '') or '').lower()
    data = uploaded.read()
    if name.endswith(('.xlsx', '.xlsm')):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        return [[c for c in row] for row in ws.iter_rows(values_only=True)]
    if name.endswith('.xls'):
        raise ValueError('Old .xls files cannot be read. Open it in Excel and "Save As" .xlsx or .csv, then upload again.')
    text = None
    for enc in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t|')
    except csv.Error:
        dialect = csv.excel
    return list(csv.reader(io.StringIO(text), dialect))


def _norm(cell):
    return re.sub(r'\s+', ' ', str(cell or '').strip().lower().replace('.', '').replace('_', ' '))


def detect_columns(rows):
    """Finds the heading row and maps our fields to column numbers. Returns (header_index, {field: col})."""
    for idx, row in enumerate(rows[:40]):
        cells = [_norm(c) for c in row]
        if not any(cells):
            continue
        found = {}
        for field, names in HEADERS.items():
            for name in names:                                   # most specific name first
                hits = [i for i, c in enumerate(cells) if c == name or (len(name) > 3 and c.startswith(name))]
                hits = [i for i in hits if i not in found.values()]
                if hits:
                    found[field] = hits[0]
                    break
        has_money = ('withdrawal' in found and 'deposit' in found) or 'amount' in found
        if 'date' in found and has_money:
            if found.get('value_date') == found.get('date'):
                found.pop('value_date')
            return idx, found
    raise ValueError('Could not find the column headings (Date, Narration, Withdrawal/Debit, Deposit/Credit, Balance). '
                     'Check the file is a bank statement and try the CSV or Excel download.')


def parse_statement(uploaded, password=''):
    from .feeds import NamedBytes, parse_special
    name = getattr(uploaded, 'name', '') or ''
    data = uploaded.read()
    special = parse_special(name, data, password)          # MT940, CAMT.053 or PDF
    if special is not None:
        if not special:
            raise ValueError('No transactions found in this statement file.')
        return {'lines': special, 'columns': {}, 'skipped': 0}
    rows = _rows_from_file(NamedBytes(data, name))
    header_idx, cols = detect_columns(rows)
    parsed, skipped = [], 0
    get = lambda row, f: row[cols[f]] if f in cols and cols[f] < len(row) else None
    for row in rows[header_idx + 1:]:
        if not row or not any(str(c or '').strip() for c in row):
            continue
        d = parse_date(get(row, 'date'))
        if not d:
            skipped += 1
            continue
        if 'withdrawal' in cols:
            wd = abs(parse_amount(get(row, 'withdrawal')) or ZERO)
            dep = abs(parse_amount(get(row, 'deposit')) or ZERO)
        else:
            amt = parse_amount(get(row, 'amount')) or ZERO
            flag = _norm(get(row, 'drcr'))
            if flag.startswith('d') or (not flag and amt < 0):
                wd, dep = abs(amt), ZERO
            else:
                wd, dep = ZERO, abs(amt)
        if wd == ZERO and dep == ZERO:
            skipped += 1
            continue
        bal = parse_amount(get(row, 'balance'))
        parsed.append({
            'txn_date': d, 'value_date': parse_date(get(row, 'value_date')),
            'description': str(get(row, 'description') or '').strip()[:300],
            'reference': ref_text(get(row, 'reference')),
            'withdrawal': wd, 'deposit': dep, 'balance': bal,
        })
    if not parsed:
        raise ValueError('No transactions found under the headings. Is this the right file?')
    return {'lines': parsed, 'columns': cols, 'skipped': skipped}


# ─────────────────────────────────────────────────────────────────────────────
# Import
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def import_statement(tenant, bank_ledger, uploaded, user, password=''):
    from .services import audit, fail
    if bank_ledger.kind != LedgerKind.BANK:
        fail(f'"{bank_ledger.name}" is not a bank ledger.')
    try:
        result = parse_statement(uploaded, password)
    except ValueError as exc:
        fail(str(exc))
    lines = result['lines']
    seen = {}
    existing = set(BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank_ledger).values_list('row_hash', flat=True))
    stmt = BankStatement.objects.create(
        tenant=tenant, bank_ledger=bank_ledger, file_name=getattr(uploaded, 'name', '')[:200], uploaded_by=user,
        period_from=min(l['txn_date'] for l in lines), period_to=max(l['txn_date'] for l in lines),
    )
    new, dup = [], 0
    for n, l in enumerate(lines, start=1):
        key = f"{l['txn_date']}|{l['description']}|{l['reference']}|{l['withdrawal']}|{l['deposit']}|{l['balance']}"
        seen[key] = seen.get(key, 0) + 1
        h = hashlib.sha256(f'{key}|{seen[key]}'.encode()).hexdigest()
        if h in existing:
            dup += 1
            continue
        existing.add(h)
        new.append(BankStatementLine(tenant=tenant, statement=stmt, bank_ledger=bank_ledger, line_no=n, row_hash=h, **l))
    BankStatementLine.objects.bulk_create(new)
    ordered = sorted(lines, key=lambda l: l['txn_date'])
    first_bal = next((l for l in ordered if l['balance'] is not None), None)
    last_bal = next((l for l in reversed(ordered) if l['balance'] is not None), None)
    stmt.line_count, stmt.duplicates_skipped = len(new), dup
    if first_bal:
        stmt.opening_balance = first_bal['balance'] - first_bal['deposit'] + first_bal['withdrawal']
    if last_bal:
        stmt.closing_balance = last_bal['balance']
    stmt.save()
    audit(tenant, user, 'IMPORT', 'BankStatement', stmt.id, f'{bank_ledger.name}: {len(new)} lines', skipped=dup)
    matched = auto_match(tenant, bank_ledger, user)
    from .webhooks import emit
    emit(tenant, 'bank.statement_imported', bank=bank_ledger.name, statement_id=str(stmt.id), lines=len(new), matched=matched)
    return stmt, matched


# ─────────────────────────────────────────────────────────────────────────────
# Matching
# ─────────────────────────────────────────────────────────────────────────────

def uncleared_entries(tenant, bank_ledger, upto=None):
    """Book entries of the bank ledger without a bank date. Cancelled vouchers and their reversals cancel out and are left out."""
    qs = (LedgerEntry.objects.filter(tenant=tenant, ledger=bank_ledger, clearing__isnull=True)
          .exclude(voucher__status=VoucherStatus.CANCELLED)
          .exclude(voucher__reversal_of__isnull=False)
          .select_related('voucher', 'voucher__party_ledger').order_by('entry_date', 'created_at'))
    if upto:
        qs = qs.filter(entry_date__lte=upto)
    return qs


def _tokens(text):
    return {t for t in re.split(r'[^a-z0-9]+', (text or '').lower()) if len(t) >= 4}


def score(line, entry):
    """0–130. Amount must match exactly; closer dates and matching cheque/UTR/party names score higher."""
    if line.deposit and entry.debit != line.deposit:
        return 0
    if line.withdrawal and entry.credit != line.withdrawal:
        return 0
    lag = (line.txn_date - entry.entry_date).days
    if lag < -5 or lag > 60:
        return 0
    s = 100 - min(abs(lag), 40) * 1.5
    v = entry.voucher
    hay = f'{line.description} {line.reference}'.lower()
    refs = [x for x in (v.instrument_number, v.reference_number) if x and len(x) >= 4]
    if any(r.lower() in hay for r in refs):
        s += 25
    if v.party_ledger and (_tokens(v.party_ledger.name) & _tokens(hay)):
        s += 10
    return round(s)


def suggestions(tenant, line, limit=5):
    cands = [(score(line, e), e) for e in uncleared_entries(tenant, line.bank_ledger)]
    cands = sorted((c for c in cands if c[0] > 0), key=lambda c: -c[0])[:limit]
    return [{'entry_id': str(e.id), 'score': sc, 'date': e.entry_date, 'voucher_id': str(e.voucher_id),
             'voucher_number': e.voucher.voucher_number, 'voucher_type': e.voucher.voucher_type,
             'party': e.voucher.party_ledger.name if e.voucher.party_ledger else '',
             'narration': e.voucher.narration, 'debit': e.debit, 'credit': e.credit,
             'instrument': e.voucher.instrument_number} for sc, e in cands]


@transaction.atomic
def auto_match(tenant, bank_ledger, user=None, threshold=60):
    lines = list(BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank_ledger, status=StatementLineStatus.UNMATCHED))
    entries = list(uncleared_entries(tenant, bank_ledger))
    pairs = []
    for line in lines:
        for e in entries:
            sc = score(line, e)
            if sc >= threshold:
                pairs.append((sc, line, e))
    pairs.sort(key=lambda p: (-p[0], abs((p[1].txn_date - p[2].entry_date).days)))
    used_lines, used_entries, made = set(), set(), 0
    for sc, line, e in pairs:
        if line.id in used_lines or e.id in used_entries:
            continue
        BankClearing.objects.create(tenant=tenant, ledger_entry=e, bank_date=line.txn_date, statement_line=line,
                                    method='AUTO', confidence=min(sc, 100), cleared_by=user)
        line.status = StatementLineStatus.MATCHED
        line.save(update_fields=['status'])
        used_lines.add(line.id)
        used_entries.add(e.id)
        made += 1
    return made


@transaction.atomic
def match(tenant, line, entry_ids, user):
    from .services import audit, fail
    if line.status == StatementLineStatus.MATCHED:
        fail('This statement line is already matched. Unmatch it first.')
    entries = list(uncleared_entries(tenant, line.bank_ledger).filter(id__in=entry_ids))
    if len(entries) != len(set(entry_ids)):
        fail('Some of the chosen book entries are already reconciled or belong to another bank.')
    total = sum((e.debit - e.credit for e in entries), ZERO)
    if total != line.amount:
        fail(f'The chosen entries add up to ₹{abs(total):,.2f} {"in" if total > 0 else "out"}; '
             f'the bank line is ₹{abs(line.amount):,.2f} {"in" if line.amount > 0 else "out"}.')
    for e in entries:
        BankClearing.objects.create(tenant=tenant, ledger_entry=e, bank_date=line.txn_date, statement_line=line,
                                    method='MANUAL', cleared_by=user)
    line.status = StatementLineStatus.MATCHED
    line.save(update_fields=['status'])
    audit(tenant, user, 'RECONCILE', 'BankStatementLine', line.id, f'{line.txn_date} {line.description[:60]}',
          entries=[str(e.id) for e in entries])
    return line


@transaction.atomic
def unmatch(tenant, line, user):
    from .services import audit
    BankClearing.objects.filter(tenant=tenant, statement_line=line).delete()
    line.status = StatementLineStatus.UNMATCHED
    line.save(update_fields=['status'])
    audit(tenant, user, 'UNRECONCILE', 'BankStatementLine', line.id, f'{line.txn_date} {line.description[:60]}')
    return line


@transaction.atomic
def set_bank_date(tenant, entry, bank_date, user):
    """Tally-style: type the date the bank cleared an entry, without a statement. None clears it."""
    from .services import audit, fail
    if entry.ledger.kind != LedgerKind.BANK:
        fail('Bank dates can only be set on bank ledger entries.')
    existing = BankClearing.objects.filter(ledger_entry=entry).first()
    if existing and existing.statement_line_id:
        fail('This entry is matched to a statement line. Unmatch the line instead.')
    if existing:
        existing.delete()
    if bank_date:
        if bank_date < entry.entry_date - timedelta(days=5):
            fail('The bank date cannot be before the voucher date.')
        BankClearing.objects.create(tenant=tenant, ledger_entry=entry, bank_date=bank_date, method='DATE', cleared_by=user)
    audit(tenant, user, 'RECONCILE', 'LedgerEntry', entry.id, entry.voucher.voucher_number, bank_date=str(bank_date or ''))


def ignore_line(tenant, line, user, ignore=True):
    line.status = StatementLineStatus.IGNORED if ignore else StatementLineStatus.UNMATCHED
    line.save(update_fields=['status'])
    return line


# ─────────────────────────────────────────────────────────────────────────────
# Book a statement line (bank charges, interest, direct credits)
# ─────────────────────────────────────────────────────────────────────────────

def rule_for(tenant, line):
    text = f'{line.description} {line.reference}'.lower()
    direction = 'IN' if line.amount > 0 else 'OUT'
    for rule in BankRule.objects.filter(tenant=tenant, is_active=True).filter(
            Q(bank_ledger__isnull=True) | Q(bank_ledger=line.bank_ledger)).select_related('ledger'):
        if rule.direction in ('ANY', direction) and rule.contains.lower() in text:
            return rule
    return None


@transaction.atomic
def create_voucher_from_line(tenant, line, ledger, user, narration='', bill_reference=''):
    from .services import audit, fail, submit_voucher
    if line.status != StatementLineStatus.UNMATCHED:
        fail('Only unmatched statement lines can be booked.')
    if ledger.id == line.bank_ledger_id:
        fail('Choose the other side of the entry (expense, customer, supplier …), not the bank itself.')
    money_in = line.amount > 0
    amount = abs(line.amount)
    if ledger.kind in (LedgerKind.BANK, LedgerKind.CASH):
        vtype = VoucherType.CONTRA
    else:
        vtype = VoucherType.RECEIPT if money_in else VoucherType.PAYMENT
    v = Voucher.objects.create(
        tenant=tenant, voucher_type=vtype, voucher_date=line.txn_date, created_by=user,
        narration=narration or line.description[:250], reference_number=line.reference[:100],
        instrument_number=line.reference[:50], instrument_date=line.txn_date, entry_mode='account',
        payment_mode='OTHER',
    )
    bill = {}
    if ledger.is_bill_wise:
        bill = {'bill_type': 'AGST_REF' if bill_reference else 'ON_ACCOUNT', 'bill_reference': bill_reference}
    VoucherLine.objects.create(voucher=v, line_no=1, ledger=ledger, side=Side.CR if money_in else Side.DR, amount=amount, **bill)
    VoucherLine.objects.create(voucher=v, line_no=2, ledger=line.bank_ledger, side=Side.DR if money_in else Side.CR, amount=amount)
    v = submit_voucher(v, user)
    line.created_voucher = v
    line.save(update_fields=['created_voucher'])
    rule = rule_for(tenant, line)
    if rule and rule.ledger_id == ledger.id:
        BankRule.objects.filter(pk=rule.pk).update(times_used=rule.times_used + 1)
    if v.status == VoucherStatus.POSTED:
        entry = LedgerEntry.objects.get(voucher=v, ledger=line.bank_ledger)
        BankClearing.objects.create(tenant=tenant, ledger_entry=entry, bank_date=line.txn_date, statement_line=line,
                                    method='MANUAL', cleared_by=user)
        line.status = StatementLineStatus.MATCHED
        line.save(update_fields=['status'])
    audit(tenant, user, 'CREATE', 'Voucher', v.id, f'From bank statement: {line.description[:60]}')
    return v


# ─────────────────────────────────────────────────────────────────────────────
# Bank Reconciliation Statement
# ─────────────────────────────────────────────────────────────────────────────

def brs(tenant, bank_ledger, as_of):
    from .services import ledger_balance
    books = ledger_balance(bank_ledger, as_of)
    open_entries = (LedgerEntry.objects.filter(tenant=tenant, ledger=bank_ledger, entry_date__lte=as_of)
                    .exclude(voucher__status=VoucherStatus.CANCELLED).exclude(voucher__reversal_of__isnull=False)
                    .filter(Q(clearing__isnull=True) | Q(clearing__bank_date__gt=as_of))
                    .select_related('voucher', 'voucher__party_ledger').order_by('entry_date'))
    row = lambda e: {'entry_id': str(e.id), 'date': e.entry_date, 'voucher_id': str(e.voucher_id),
                     'voucher_number': e.voucher.voucher_number, 'party': e.voucher.party_ledger.name if e.voucher.party_ledger else '',
                     'instrument': e.voucher.instrument_number, 'narration': e.voucher.narration[:120],
                     'amount': e.debit or e.credit, 'days': (as_of - e.entry_date).days}
    deposits_not_credited = [row(e) for e in open_entries if e.debit]
    cheques_not_presented = [row(e) for e in open_entries if e.credit]
    # Cancelled vouchers whose reversal posted after as_of would distort the view; they are excluded above.
    bank_only = list(BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank_ledger, txn_date__lte=as_of,
                                                      status=StatementLineStatus.UNMATCHED).order_by('txn_date'))
    credits_in_bank = [{'line_id': str(l.id), 'date': l.txn_date, 'description': l.description, 'reference': l.reference,
                        'amount': l.deposit} for l in bank_only if l.deposit]
    debits_in_bank = [{'line_id': str(l.id), 'date': l.txn_date, 'description': l.description, 'reference': l.reference,
                       'amount': l.withdrawal} for l in bank_only if l.withdrawal]
    t = lambda rows: sum((Decimal(r['amount']) for r in rows), ZERO)
    as_per_bank = books - t(deposits_not_credited) + t(cheques_not_presented) + t(credits_in_bank) - t(debits_in_bank)
    last_line = (BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank_ledger, txn_date__lte=as_of,
                                                  balance__isnull=False).order_by('-txn_date', '-line_no').first())
    statement_balance = last_line.balance if last_line else None
    reconciled_upto = (BankClearing.objects.filter(tenant=tenant, ledger_entry__ledger=bank_ledger)
                       .order_by('-bank_date').values_list('bank_date', flat=True).first())
    return {
        'bank_ledger': {'id': str(bank_ledger.id), 'name': bank_ledger.name, 'account_number': bank_ledger.account_number},
        'as_of': as_of, 'balance_as_per_books': books,
        'deposits_not_credited': deposits_not_credited, 'total_deposits_not_credited': t(deposits_not_credited),
        'cheques_not_presented': cheques_not_presented, 'total_cheques_not_presented': t(cheques_not_presented),
        'credits_in_bank_only': credits_in_bank, 'total_credits_in_bank_only': t(credits_in_bank),
        'debits_in_bank_only': debits_in_bank, 'total_debits_in_bank_only': t(debits_in_bank),
        'balance_as_per_bank': as_per_bank,
        'statement_balance': statement_balance, 'statement_balance_date': last_line.txn_date if last_line else None,
        'difference': (as_per_bank - statement_balance) if statement_balance is not None else None,
        'reconciled_upto': reconciled_upto,
    }


def summary(tenant):
    """Per bank account: unmatched lines, uncleared entries and last reconciled date — for the list and dashboard."""
    from .models import Ledger
    out = []
    for bank in Ledger.objects.filter(tenant=tenant, kind=LedgerKind.BANK, is_active=True).order_by('name'):
        unmatched = BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank, status=StatementLineStatus.UNMATCHED)
        out.append({
            'id': str(bank.id), 'name': bank.name, 'account_number': bank.account_number,
            'unmatched_lines': unmatched.count(),
            'uncleared_entries': uncleared_entries(tenant, bank).count(),
            'last_statement_date': (BankStatementLine.objects.filter(tenant=tenant, bank_ledger=bank)
                                    .order_by('-txn_date').values_list('txn_date', flat=True).first()),
            'reconciled_upto': (BankClearing.objects.filter(tenant=tenant, ledger_entry__ledger=bank)
                                .order_by('-bank_date').values_list('bank_date', flat=True).first()),
        })
    return out
