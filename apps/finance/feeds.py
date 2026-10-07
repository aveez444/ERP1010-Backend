# apps/finance/feeds.py
"""
Live bank feeds — statements arrive and are reconciled without anyone uploading them.

Formats read (on top of the CSV / Excel reader in banking.py):
  MT940      the SWIFT statement banks deliver over host-to-host (H2H / SFTP) links
  CAMT.053   the ISO 20022 XML statement
  PDF        e-mailed or downloaded statements, including password-protected ones

Sources (BankFeed):
  FOLDER     a folder the bank's H2H link, an SFTP sync tool or net-banking downloads write to
  IMAP       an e-mail inbox the bank sends statements to (attachments are read, mails marked read)

poll_all() runs in the hourly housekeeping; every new file is imported, de-duplicated line by line
and auto-matched exactly like a hand upload. Passwords stay in backend/.env, never in the database.
"""

import email
import hashlib
import imaplib
import io
import os
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.utils import timezone

ZERO = Decimal('0.00')
FEED_EXTENSIONS = ('.csv', '.xlsx', '.xlsm', '.pdf', '.sta', '.mt940', '.940', '.txt', '.xml')


class NamedBytes(io.BytesIO):
    """A file-like object with a .name, as banking.import_statement expects."""
    def __init__(self, data, name):
        super().__init__(data)
        self.name = name


def _dec(text):
    try:
        return Decimal(str(text).replace(',', '.') if str(text).count(',') == 1 and '.' not in str(text) else str(text).replace(',', ''))
    except InvalidOperation:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# MT940
# ─────────────────────────────────────────────────────────────────────────────

LINE61 = re.compile(r'^(?P<vd>\d{6})(?P<ed>\d{4})?(?P<dc>R?[CD])(?P<fund>[A-Z])?(?P<amt>[\d,\.]+)(?P<rest>.*)$')


def _yymmdd(s):
    return date(2000 + int(s[:2]), int(s[2:4]), int(s[4:6]))


def looks_like_mt940(text):
    return ':20:' in text and ':61:' in text


def parse_mt940(text):
    """→ (lines, opening_balance, closing_balance). Each :61: + following :86: is one transaction."""
    fields, cur = [], None
    for raw in text.replace('\r', '').split('\n'):
        m = re.match(r'^:(\d{2}[A-Z]?):(.*)$', raw)
        if m:
            cur = [m.group(1), m.group(2)]
            fields.append(cur)
        elif cur is not None and raw.strip() not in ('-', '-}'):
            cur[1] += '\n' + raw
    lines, opening, closing, last = [], None, None, None
    for tag, value in fields:
        if tag in ('60F', '60M') and opening is None:
            opening = _bal(value)
        elif tag in ('62F', '62M'):
            closing = _bal(value)
        elif tag == '61':
            first = value.split('\n')[0]
            m = LINE61.match(first)
            if not m:
                continue
            vd = _yymmdd(m.group('vd'))
            entry = vd
            if m.group('ed'):
                entry = date(vd.year, int(m.group('ed')[:2]), int(m.group('ed')[2:]))
                if (entry - vd).days > 200:
                    entry = date(vd.year - 1, entry.month, entry.day)
                elif (vd - entry).days > 200:
                    entry = date(vd.year + 1, entry.month, entry.day)
            amount = _dec(m.group('amt')) or ZERO
            debit = m.group('dc') in ('D', 'RC')
            rest = m.group('rest')
            ref = rest[4:].split('//')[0].strip() if len(rest) > 4 else ''
            if ref.upper() == 'NONREF':
                ref = ''
            last = {'txn_date': entry, 'value_date': vd, 'description': ' '.join(value.split('\n')[1:]).strip(),
                    'reference': ref[:100], 'withdrawal': amount if debit else ZERO, 'deposit': ZERO if debit else amount,
                    'balance': None}
            lines.append(last)
        elif tag == '86' and last is not None:
            text86 = re.sub(r'\?\d{2}', ' ', value.replace('\n', ' '))
            last['description'] = (' '.join([last['description'], text86]).strip())[:300]
            last = None
    if opening is not None:
        bal = opening
        for l in lines:
            bal = bal + l['deposit'] - l['withdrawal']
            l['balance'] = bal
    return lines, opening, closing


def _bal(value):
    m = re.match(r'^([CD])(\d{6})([A-Z]{3})([\d,\.]+)', value.strip())
    if not m:
        return None
    amt = _dec(m.group(4)) or ZERO
    return amt if m.group(1) == 'C' else -amt


# ─────────────────────────────────────────────────────────────────────────────
# CAMT.053 (ISO 20022)
# ─────────────────────────────────────────────────────────────────────────────

def looks_like_camt(data):
    head = data[:2000].decode('utf-8', 'ignore')
    return 'camt.053' in head or '<BkToCstmrStmt' in head


def parse_camt053(data):
    root = ET.fromstring(data)
    ns = {'c': root.tag.split('}')[0].strip('{')} if root.tag.startswith('{') else {}
    p = (lambda t: f'c:{t}') if ns else (lambda t: t)

    def find(el, path):
        return el.find('/'.join(p(x) for x in path.split('/')), ns)

    def text(el, path):
        x = find(el, path)
        return (x.text or '').strip() if x is not None and x.text else ''

    lines = []
    for ntry in root.iter(('{%s}Ntry' % ns['c']) if ns else 'Ntry'):
        amt = _dec(text(ntry, 'Amt')) or ZERO
        debit = text(ntry, 'CdtDbtInd') == 'DBIT'
        booked = text(ntry, 'BookgDt/Dt') or text(ntry, 'BookgDt/DtTm')[:10]
        value = text(ntry, 'ValDt/Dt') or booked
        tx = find(ntry, 'NtryDtls/TxDtls')
        desc = ' '.join(filter(None, [
            text(tx, 'RmtInf/Ustrd') if tx is not None else '', text(ntry, 'AddtlNtryInf'),
            text(tx, 'RltdPties/Dbtr/Nm') if tx is not None else '', text(tx, 'RltdPties/Cdtr/Nm') if tx is not None else ''])) or ''
        ref = (text(tx, 'Refs/EndToEndId') if tx is not None else '') or text(ntry, 'AcctSvcrRef')
        if ref == 'NOTPROVIDED':
            ref = ''
        try:
            d = date.fromisoformat(booked)
        except ValueError:
            continue
        lines.append({'txn_date': d, 'value_date': date.fromisoformat(value) if value else None, 'description': desc[:300],
                      'reference': ref[:100], 'withdrawal': amt if debit else ZERO, 'deposit': ZERO if debit else amt, 'balance': None})
    opening = closing = None
    for bal in root.iter(('{%s}Bal' % ns['c']) if ns else 'Bal'):
        code = text(bal, 'Tp/CdOrPrtry/Cd')
        amt = _dec(text(bal, 'Amt')) or ZERO
        amt = -amt if text(bal, 'CdtDbtInd') == 'DBIT' else amt
        if code in ('OPBD', 'PRCD') and opening is None:
            opening = amt
        elif code == 'CLBD':
            closing = amt
    if opening is not None:
        b = opening
        for l in lines:
            b = b + l['deposit'] - l['withdrawal']
            l['balance'] = b
    return lines, opening, closing


# ─────────────────────────────────────────────────────────────────────────────
# PDF statements
# ─────────────────────────────────────────────────────────────────────────────

DATE_AT_START = re.compile(r'^\s*(\d{1,2}[/\-. ](?:\d{1,2}|[A-Za-z]{3})[/\-. ]\d{2,4})\s+(.*)$')
AMOUNT = re.compile(r'(?<![\w/])(\d{1,3}(?:,\d{2,3})*(?:\.\d{2})|\d+\.\d{2})(?:\s*(Cr|Dr|CR|DR))?(?![\w/])')


def pdf_text(data, password=''):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        if not password or not reader.decrypt(password):
            raise ValueError('This PDF statement is password-protected. Put the password in backend\\.env and name that line on the bank feed.')
    return '\n'.join((page.extract_text() or '') for page in reader.pages)


def parse_pdf(data, password=''):
    """
    Reads statement rows that start with a date and end with amounts. When a running balance is printed
    (most Indian banks), each transaction's direction comes from how the balance moved.
    """
    from .banking import parse_date
    text = pdf_text(data, password)
    rows, prev_bal = [], None
    for raw in text.split('\n'):
        m = DATE_AT_START.match(raw)
        if not m:
            if rows and raw.strip() and not AMOUNT.search(raw) and len(rows[-1]['description']) < 250:
                rows[-1]['description'] = (rows[-1]['description'] + ' ' + raw.strip())[:300]
            continue
        d = parse_date(m.group(1).replace('.', '/').replace(' ', '-'))
        if not d:
            continue
        rest = m.group(2)
        amounts = list(AMOUNT.finditer(rest))
        if not amounts:
            continue
        vals = [(Decimal(a.group(1).replace(',', '')), (a.group(2) or '').upper()) for a in amounts]
        desc = rest[:amounts[0].start()].strip()
        desc = DATE_AT_START.sub(r'\2', desc)        # a value-date column right after the date
        balance = None
        if len(vals) >= 2:
            balance = vals[-1][0] if vals[-1][1] != 'DR' else -vals[-1][0]
            amt, flag = vals[-2]
        else:
            amt, flag = vals[0]
        if prev_bal is not None and balance is not None:
            deposit = balance - prev_bal > 0
        elif flag in ('CR', 'DR'):
            deposit = flag == 'CR'
        else:
            deposit = bool(re.search(r'\b(by|cr|credit|deposit|neft cr|imps cr|interest)\b', desc, re.I))
        ref = ''
        mref = re.search(r'\b(?:chq|cheque|utr|ref)[\s.:no]*([A-Z0-9]{5,22})', desc, re.I)
        if mref:
            ref = mref.group(1)
        rows.append({'txn_date': d, 'value_date': None, 'description': desc[:300], 'reference': ref[:100],
                     'withdrawal': ZERO if deposit else amt, 'deposit': amt if deposit else ZERO, 'balance': balance})
        if balance is not None:
            prev_bal = balance
    if not rows:
        raise ValueError('No transactions could be read from this PDF. Download the statement as Excel or CSV instead.')
    return rows, None, None


# ─────────────────────────────────────────────────────────────────────────────
# Dispatcher used by banking.parse_statement
# ─────────────────────────────────────────────────────────────────────────────

def parse_special(name, data, password=''):
    """Lines for MT940 / CAMT / PDF files, or None when the file is CSV / Excel (handled by banking.py)."""
    name = (name or '').lower()
    if name.endswith('.pdf') or data[:5] == b'%PDF-':
        return parse_pdf(data, password)[0]
    if name.endswith('.xml') or (data[:100].lstrip().startswith(b'<') and looks_like_camt(data)):
        if looks_like_camt(data):
            return parse_camt053(data)[0]
        raise ValueError('This XML file is not a CAMT.053 bank statement.')
    if name.endswith(('.sta', '.mt940', '.940', '.txt')):
        text = data.decode('utf-8', 'ignore') if not data.startswith(b'\xff\xfe') else data.decode('utf-16')
        if looks_like_mt940(text):
            return parse_mt940(text)[0]
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Polling
# ─────────────────────────────────────────────────────────────────────────────

def _import_file(feed, name, data):
    from .banking import import_statement
    from .models_p3 import BankFeedFile
    h = hashlib.sha256(data).hexdigest()
    if BankFeedFile.objects.filter(feed=feed, file_hash=h).exists():
        return None
    password = os.environ.get(feed.pdf_password_env, '') if feed.pdf_password_env else ''
    try:
        stmt, matched = import_statement(feed.tenant, feed.bank_ledger, NamedBytes(data, name), None, password=password)
        return BankFeedFile.objects.create(tenant=feed.tenant, feed=feed, file_name=name[:200], file_hash=h, statement=stmt,
                                           new_lines=stmt.line_count, matched=matched, status='IMPORTED',
                                           message=f'{stmt.line_count} new lines, {stmt.duplicates_skipped} already imported, {matched} matched')
    except Exception as exc:
        detail = getattr(exc, 'detail', None)
        msg = (detail.get('detail') if isinstance(detail, dict) else None) or str(exc)
        return BankFeedFile.objects.create(tenant=feed.tenant, feed=feed, file_name=name[:200], file_hash=h,
                                           status='FAILED', message=str(msg)[:300])


def poll_folder(feed):
    folder = Path(feed.folder_path or '')
    if not feed.folder_path or not folder.is_dir():
        raise ValueError(f'Folder not found: {feed.folder_path or "(blank)"}')
    results = []
    cutoff = timezone.now().timestamp() - 60 * 24 * 3600          # files from the last 60 days
    for f in sorted(folder.iterdir(), key=lambda p: p.stat().st_mtime):
        if not f.is_file() or f.suffix.lower() not in FEED_EXTENSIONS or f.stat().st_mtime < cutoff:
            continue
        if f.stat().st_size > 15 * 1024 * 1024:
            continue
        r = _import_file(feed, f.name, f.read_bytes())
        if r:
            results.append(r)
    return results


def poll_imap(feed, connect=None):
    password = os.environ.get(feed.imap_password_env or '', '')
    if not (feed.imap_host and feed.imap_user and password):
        raise ValueError('Fill the mail server and user, and put the password in backend\\.env (the line named on this feed).')
    box = connect() if connect else imaplib.IMAP4_SSL(feed.imap_host, timeout=30)
    results = []
    try:
        box.login(feed.imap_user, password)
        box.select(feed.imap_folder or 'INBOX')
        since = (timezone.localdate() - timedelta(days=14)).strftime('%d-%b-%Y')
        criteria = ['UNSEEN', 'SINCE', since] + (['FROM', f'"{feed.sender_filter}"'] if feed.sender_filter else [])
        typ, data = box.search(None, *criteria)
        for num in (data[0].split() if data and data[0] else [])[:50]:
            typ, msg_data = box.fetch(num, '(RFC822)')
            msg = email.message_from_bytes(msg_data[0][1])
            for part in msg.walk():
                fname = part.get_filename()
                if not fname or not fname.lower().endswith(FEED_EXTENSIONS):
                    continue
                payload = part.get_payload(decode=True) or b''
                r = _import_file(feed, fname, payload)
                if r:
                    results.append(r)
            box.store(num, '+FLAGS', '\\Seen')
    finally:
        try:
            box.logout()
        except Exception:
            pass
    return results


def poll(feed):
    try:
        results = poll_folder(feed) if feed.source == 'FOLDER' else poll_imap(feed)
        ok = [r for r in results if r.status == 'IMPORTED']
        bad = [r for r in results if r.status != 'IMPORTED']
        lines = sum(r.new_lines for r in ok)
        feed.last_status = (f'{len(ok)} file(s), {lines} new lines' if results else 'No new statements') + \
            (f'; {len(bad)} could not be read' if bad else '')
    except Exception as exc:
        results = []
        feed.last_status = f'Problem: {exc}'[:300]
    feed.last_checked = timezone.now()
    feed.save(update_fields=['last_checked', 'last_status'])
    return results


def poll_all(tenant):
    from .models_p3 import BankFeed
    out = []
    for feed in BankFeed.objects.filter(tenant=tenant, is_active=True).select_related('bank_ledger'):
        out += poll(feed)
    return out
