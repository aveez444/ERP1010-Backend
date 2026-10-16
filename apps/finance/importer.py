# apps/finance/importer.py
"""
Bring data in from Tally or Excel.

  Tally XML:  Display → Export (or Gateway → Export → Masters / Day Book) with format XML.
              Groups, ledgers (opening balance, GSTIN, PAN, state, address, bill-wise) and
              accounting vouchers (Payment, Receipt, Contra, Journal, Sales, Purchase,
              Credit Note, Debit Note — including custom types based on them) with bill allocations.
  Excel:      two templates — Ledgers and Vouchers — downloadable from the Import screen.

Every import first runs as a preview (nothing saved) listing what will be created and every
problem found. Commit then saves masters, and posts each voucher on its own: one bad voucher
is reported and skipped, the rest go in. Imported vouchers bypass approvals (they were approved
in the old system) but still must balance and fall in an open period.
"""

import io
import re
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from django.db import transaction
from django.utils import timezone

from .models import AccountGroup, BillType, CostCentre, FinancialYear, Ledger, Side, Voucher, VoucherLine, VoucherType

ZERO = Decimal('0.00')
BASE_TYPES = {
    'payment': VoucherType.PAYMENT, 'receipt': VoucherType.RECEIPT, 'contra': VoucherType.CONTRA,
    'journal': VoucherType.JOURNAL, 'sales': VoucherType.SALES, 'purchase': VoucherType.PURCHASE,
    'credit note': VoucherType.CREDIT_NOTE, 'debit note': VoucherType.DEBIT_NOTE, 'expense': VoucherType.EXPENSE,
}
BILL_TYPES = {'new ref': BillType.NEW_REF, 'agst ref': BillType.AGST_REF, 'advance': BillType.ADVANCE,
              'on account': BillType.ON_ACCOUNT}
GROUP_ALIASES = {'misc. expenses (asset)': 'Misc. Expenses (Asset)', 'bank od a/c': 'Bank OD A/c',
                 'bank occ a/c': 'Bank OD A/c', 'profit & loss a/c': None, 'primary': None}


def dec(v):
    if v in (None, ''):
        return ZERO
    try:
        return Decimal(str(v).replace(',', '').strip()).quantize(Decimal('0.01'))
    except InvalidOperation:
        return ZERO


def _date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or '').strip()
    for fmt in ('%Y%m%d', '%d-%m-%Y', '%d/%m/%Y', '%Y-%m-%d', '%d-%b-%Y', '%d-%b-%y', '%d.%m.%Y'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Tally XML → neutral structure
# ─────────────────────────────────────────────────────────────────────────────

def _xml_root(raw):
    for enc in ('utf-16', 'utf-8-sig', 'utf-8', 'cp1252'):
        try:
            text = raw.decode(enc)
            if '<' in text[:200]:
                break
        except UnicodeDecodeError:
            continue
    text = re.sub(r'&#(?:[0-8]|1[124-9]|2\d|3[01]);', '', text)          # Tally writes control characters
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', text)
    return ET.fromstring(text)


def _t(el, tag, default=''):
    x = el.find(tag)
    return (x.text or '').strip() if x is not None and x.text else default


def parse_tally(raw):
    root = _xml_root(raw)
    groups, ledgers, vtypes, vouchers = OrderedDict(), OrderedDict(), {}, []
    for g in root.iter('GROUP'):
        name = g.get('NAME') or _t(g, 'NAME')
        if name:
            groups[name] = {'name': name, 'parent': _t(g, 'PARENT')}
    for vt in root.iter('VOUCHERTYPE'):
        name = vt.get('NAME') or _t(vt, 'NAME')
        if name:
            vtypes[name.lower()] = _t(vt, 'PARENT').lower()
    for l in root.iter('LEDGER'):
        name = l.get('NAME') or _t(l, 'NAME')
        if not name:
            continue
        addr = [(a.text or '').strip() for a in l.iter('ADDRESS') if a.text]
        opening = dec(_t(l, 'OPENINGBALANCE'))
        ledgers[name] = {
            'name': name, 'group': _t(l, 'PARENT'), 'opening': abs(opening), 'side': 'DR' if opening < 0 else 'CR',
            'gstin': _t(l, 'PARTYGSTIN') or _t(l, 'GSTIN'), 'pan': _t(l, 'INCOMETAXNUMBER'),
            'state': _t(l, 'LEDSTATENAME') or _t(l, 'STATENAME'), 'pincode': _t(l, 'PINCODE')[:6],
            'email': _t(l, 'EMAIL'), 'phone': _t(l, 'LEDGERPHONE') or _t(l, 'LEDGERMOBILE'),
            'address': '\n'.join(addr), 'bill_wise': _t(l, 'ISBILLWISEON').lower() == 'yes',
            'credit_days': int(re.sub(r'\D', '', _t(l, 'BILLCREDITPERIOD')) or 0),
        }
    for v in root.iter('VOUCHER'):
        if _t(v, 'ISCANCELLED').lower() == 'yes' or _t(v, 'ISOPTIONAL').lower() == 'yes':
            continue
        tname = (_t(v, 'VOUCHERTYPENAME') or v.get('VCHTYPE') or '').strip()
        lines = []
        entry_tags = ('ALLLEDGERENTRIES.LIST', 'LEDGERENTRIES.LIST', 'ACCOUNTINGALLOCATIONS.LIST')
        for tag in entry_tags:
            for e in v.iter(tag):
                ledger = _t(e, 'LEDGERNAME')
                amount = dec(_t(e, 'AMOUNT'))
                if not ledger or not amount:
                    continue
                side = 'DR' if amount < 0 else 'CR'
                bills = [{'ref': _t(b, 'NAME'), 'type': BILL_TYPES.get(_t(b, 'BILLTYPE').lower(), BillType.ON_ACCOUNT),
                          'amount': abs(dec(_t(b, 'AMOUNT'))), 'due': _date(_t(b, 'BILLCREDITPERIOD')[:8]) if _t(b, 'BILLCREDITPERIOD')[:1].isdigit() else None}
                         for b in e.findall('BILLALLOCATIONS.LIST') if _t(b, 'NAME') or _t(b, 'BILLTYPE')]
                lines.append({'ledger': ledger, 'side': side, 'amount': abs(amount), 'bills': bills,
                              'cost_centre': next((_t(c, 'NAME') for c in e.iter('COSTCENTREALLOCATIONS.LIST')), '')})
        vouchers.append({'type_name': tname, 'date': _date(_t(v, 'DATE')), 'number': _t(v, 'VOUCHERNUMBER'),
                         'narration': _t(v, 'NARRATION'), 'reference': _t(v, 'REFERENCE'), 'guid': _t(v, 'GUID'),
                         'party': _t(v, 'PARTYLEDGERNAME'), 'lines': lines})
    for v in vouchers:
        name = v['type_name'].lower()
        base = name if name in BASE_TYPES else vtypes.get(name, '')
        guard = 0
        while base and base not in BASE_TYPES and guard < 5:
            base, guard = vtypes.get(base, ''), guard + 1
        v['type'] = BASE_TYPES.get(base)
    return {'groups': list(groups.values()), 'ledgers': list(ledgers.values()), 'vouchers': vouchers}


# ─────────────────────────────────────────────────────────────────────────────
# Excel templates → neutral structure
# ─────────────────────────────────────────────────────────────────────────────

LEDGER_COLS = ['Name', 'Group', 'Opening balance', 'Dr/Cr', 'GSTIN', 'PAN', 'State', 'PIN code', 'Email', 'Phone',
               'Address', 'Credit days', 'Bill-wise (Yes/No)', 'Bank name', 'Account number', 'IFSC']
VOUCHER_COLS = ['Voucher no', 'Date', 'Type', 'Ledger', 'Debit', 'Credit', 'Narration', 'Reference',
                'Bill ref', 'Bill type', 'Due date', 'Cost centre']


def template(kind):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    wb = Workbook()
    ws = wb.active
    if kind == 'ledgers':
        ws.title = 'Ledgers'
        ws.append(LEDGER_COLS)
        ws.append(['Bharat Fertilisers Ltd', 'Sundry Debtors', 250000, 'Dr', '27AABCB1234C1Z5', 'AABCB1234C', 'Maharashtra', '400001',
                   'accounts@bharat.example', '9820000000', 'Plot 12, MIDC\nMumbai', 45, 'Yes', '', '', ''])
        ws.append(['HDFC Bank Current A/c', 'Bank Accounts', 1500000, 'Dr', '', '', '', '', '', '', '', '', 'No', 'HDFC Bank', '50200012345678', 'HDFC0000123'])
        ws.append(['Rent', 'Indirect Expenses', 0, '', '', '', '', '', '', '', '', '', 'No', '', '', ''])
    else:
        ws.title = 'Vouchers'
        ws.append(VOUCHER_COLS)
        ws.append(['S-001', '2026-04-05', 'Sales', 'Bharat Fertilisers Ltd', 118000, '', 'Invoice for pumps', 'INV-001', 'INV-001', 'New Ref', '2026-05-20', ''])
        ws.append(['S-001', '2026-04-05', 'Sales', 'Sales Account', '', 100000, '', '', '', '', '', ''])
        ws.append(['S-001', '2026-04-05', 'Sales', 'Output CGST', '', 9000, '', '', '', '', '', ''])
        ws.append(['S-001', '2026-04-05', 'Sales', 'Output SGST', '', 9000, '', '', '', '', '', ''])
        ws.append(['R-001', '2026-04-25', 'Receipt', 'HDFC Bank Current A/c', 118000, '', 'Payment received', 'UTR123', '', '', '', ''])
        ws.append(['R-001', '2026-04-25', 'Receipt', 'Bharat Fertilisers Ltd', '', 118000, '', '', 'INV-001', 'Agst Ref', '', ''])
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='122C41')
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 22
    help_ws = wb.create_sheet('How to fill')
    for line in (['One row per ledger. Group must be an existing group name (e.g. Sundry Debtors, Bank Accounts, Indirect Expenses).']
                 if kind == 'ledgers' else
                 ['One row per ledger line. Rows with the same Voucher no + Date + Type form one voucher.',
                  'Type: Payment, Receipt, Contra, Journal, Sales, Purchase, Expense, Credit Note, Debit Note.',
                  'Each voucher\'s Debit total must equal its Credit total. Dates as YYYY-MM-DD or DD-MM-YYYY.',
                  'Bill type (for bill-wise parties): New Ref, Agst Ref, Advance, On Account.']):
        help_ws.append([line])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _sheet_rows(raw, wanted):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb[wanted] if wanted in wb.sheetnames else wb.worksheets[0]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    if not rows:
        return []
    head = [str(h or '').strip().lower() for h in rows[0]]
    return [{head[i]: r[i] for i in range(min(len(head), len(r)))} for r in rows[1:] if any(c not in (None, '') for c in r)]


def parse_excel_ledgers(raw):
    out = []
    for r in _sheet_rows(raw, 'Ledgers'):
        name = str(r.get('name') or '').strip()
        if not name:
            continue
        out.append({'name': name, 'group': str(r.get('group') or '').strip(), 'opening': abs(dec(r.get('opening balance'))),
                    'side': 'CR' if str(r.get('dr/cr') or 'Dr').strip().lower().startswith('c') else 'DR',
                    'gstin': str(r.get('gstin') or '').strip(), 'pan': str(r.get('pan') or '').strip(),
                    'state': str(r.get('state') or '').strip(), 'pincode': str(r.get('pin code') or '').strip()[:6],
                    'email': str(r.get('email') or '').strip(), 'phone': str(r.get('phone') or '').strip(),
                    'address': str(r.get('address') or '').strip(), 'credit_days': int(dec(r.get('credit days'))),
                    'bill_wise': str(r.get('bill-wise (yes/no)') or '').strip().lower().startswith('y'),
                    'bank_name': str(r.get('bank name') or '').strip(), 'account_number': str(r.get('account number') or '').strip(),
                    'ifsc': str(r.get('ifsc') or '').strip()})
    return {'groups': [], 'ledgers': out, 'vouchers': []}


def parse_excel_vouchers(raw):
    grouped = OrderedDict()
    for r in _sheet_rows(raw, 'Vouchers'):
        key = (str(r.get('voucher no') or '').strip(), str(r.get('date') or ''), str(r.get('type') or '').strip())
        if not r.get('ledger'):
            continue
        v = grouped.setdefault(key, {'type_name': key[2], 'type': BASE_TYPES.get(key[2].lower()), 'date': _date(r.get('date')),
                                     'number': key[0], 'narration': '', 'reference': '', 'guid': '', 'party': '', 'lines': []})
        v['narration'] = v['narration'] or str(r.get('narration') or '').strip()
        v['reference'] = v['reference'] or str(r.get('reference') or '').strip()
        dr, cr = dec(r.get('debit')), dec(r.get('credit'))
        ref = str(r.get('bill ref') or '').strip()
        bills = [{'ref': ref, 'type': BILL_TYPES.get(str(r.get('bill type') or 'new ref').strip().lower(), BillType.NEW_REF),
                  'amount': dr or cr, 'due': _date(r.get('due date'))}] if ref else []
        v['lines'].append({'ledger': str(r['ledger']).strip(), 'side': 'DR' if dr else 'CR', 'amount': dr or cr, 'bills': bills,
                           'cost_centre': str(r.get('cost centre') or '').strip()})
    return {'groups': [], 'ledgers': [], 'vouchers': list(grouped.values())}


def parse(job):
    job.file.open('rb')
    raw = job.file.read()
    job.file.close()
    if job.source == 'TALLY_XML':
        return parse_tally(raw)
    if job.source == 'EXCEL_LEDGERS':
        return parse_excel_ledgers(raw)
    return parse_excel_vouchers(raw)


# ─────────────────────────────────────────────────────────────────────────────
# Preview and commit
# ─────────────────────────────────────────────────────────────────────────────

def _group_lookup(tenant):
    groups = {g.name.lower(): g for g in AccountGroup.objects.filter(tenant=tenant)}
    return groups


def _resolve_group(name, groups):
    key = (name or '').strip().lower()
    if key in GROUP_ALIASES and GROUP_ALIASES[key]:
        key = GROUP_ALIASES[key].lower()
    return groups.get(key)


def analyse(tenant, data):
    groups = _group_lookup(tenant)
    existing = {l.lower() for l in Ledger.objects.filter(tenant=tenant).values_list('name', flat=True)}
    problems = []
    new_groups = [g for g in data['groups'] if g['name'].lower() not in groups and g['name'].lower() not in GROUP_ALIASES]
    file_groups = {g['name'].lower() for g in data['groups']}
    for g in new_groups:
        if g['parent'].lower() not in groups and g['parent'].lower() not in file_groups and g['parent'].lower() not in ('', 'primary'):
            problems.append(f'Group "{g["name"]}": parent "{g["parent"]}" not found.')
        if g['parent'].lower() in ('', 'primary'):
            problems.append(f'Group "{g["name"]}" is a new primary group — create it by hand first (primary groups decide nature).')
    new_ledgers, skip_ledgers = [], []
    for l in data['ledgers']:
        if l['name'].lower() in existing:
            skip_ledgers.append(l['name'])
            continue
        if not _resolve_group(l['group'], groups) and l['group'].lower() not in file_groups:
            problems.append(f'Ledger "{l["name"]}": group "{l["group"]}" not found.')
        new_ledgers.append(l)
    known = existing | {l['name'].lower() for l in data['ledgers']}
    by_type = Counter()
    fy_missing = set()
    fys = list(FinancialYear.objects.filter(tenant=tenant))
    already = set(Voucher.objects.filter(tenant=tenant, entry_mode='import').exclude(entry_meta__guid='')
                  .values_list('entry_meta__guid', flat=True)) if any(v['guid'] for v in data['vouchers']) else set()
    duplicates = 0
    for v in data['vouchers']:
        label = f'{v["type_name"] or "Voucher"} {v["number"] or ""} {v["date"] or ""}'.strip()
        if v['guid'] and v['guid'] in already:
            duplicates += 1
            continue
        if not v['type']:
            problems.append(f'{label}: "{v["type_name"]}" is not an accounting voucher type — skipped.')
            continue
        if not v['date']:
            problems.append(f'{label}: date missing.')
            continue
        dr = sum((l['amount'] for l in v['lines'] if l['side'] == 'DR'), ZERO)
        cr = sum((l['amount'] for l in v['lines'] if l['side'] == 'CR'), ZERO)
        if dr != cr or not dr:
            problems.append(f'{label}: debit ₹{dr:,.2f} and credit ₹{cr:,.2f} do not match.')
        for l in v['lines']:
            if l['ledger'].lower() not in known:
                problems.append(f'{label}: ledger "{l["ledger"]}" does not exist.')
        if not any(fy.start_date <= v['date'] <= fy.end_date for fy in fys):
            fy_missing.add(v['date'].year if v['date'].month >= 4 else v['date'].year - 1)
        by_type[v['type']] += 1
    return {
        'groups_new': len(new_groups), 'ledgers_new': len(new_ledgers), 'ledgers_existing': len(skip_ledgers),
        'vouchers': sum(by_type.values()), 'vouchers_by_type': dict(by_type), 'duplicates_skipped': duplicates,
        'years_to_open': sorted(f'{y}-{str(y + 1)[2:]}' for y in fy_missing),
        'date_range': [min((v['date'] for v in data['vouchers'] if v['date']), default=None),
                       max((v['date'] for v in data['vouchers'] if v['date']), default=None)],
        'sample_ledgers': [l['name'] for l in new_ledgers[:12]],
    }, problems[:300]


def preview(job):
    data = parse(job)
    summary, problems = analyse(job.tenant, data)
    job.summary, job.problems = _jsonable(summary), problems
    job.save(update_fields=['summary', 'problems'])
    return job


def _jsonable(obj):
    import json
    return json.loads(json.dumps(obj, default=str))


def _ensure_fy(tenant, d, user):
    from .services import create_financial_year, fy_start_for
    if not FinancialYear.objects.filter(tenant=tenant, start_date__lte=d, end_date__gte=d).exists():
        create_financial_year(tenant, fy_start_for(d), user)


def commit(job, user):
    from .services import _post, audit, refresh_totals, validate_voucher
    from rest_framework.exceptions import ValidationError
    data = parse(job)
    tenant = job.tenant
    created = Counter()
    failures = []
    with transaction.atomic():
        groups = _group_lookup(tenant)
        pending = [g for g in data['groups'] if g['name'].lower() not in groups and g['name'].lower() not in GROUP_ALIASES]
        for _ in range(10):                                   # parents before children
            left = []
            for g in pending:
                parent = _resolve_group(g['parent'], groups)
                if parent:
                    groups[g['name'].lower()] = AccountGroup.objects.create(tenant=tenant, name=g['name'], parent=parent, nature=parent.nature)
                    created['groups'] += 1
                else:
                    left.append(g)
            pending = left
            if not pending:
                break
        existing = {l.name.lower(): l for l in Ledger.objects.filter(tenant=tenant)}
        for l in data['ledgers']:
            if l['name'].lower() in existing:
                continue
            group = _resolve_group(l['group'], groups)
            if not group:
                failures.append(f'Ledger "{l["name"]}" skipped: group "{l["group"]}" not found.')
                continue
            ledger = Ledger(tenant=tenant, name=l['name'][:150], group=group, created_by=user,
                            opening_balance=l['opening'] if group.nature in ('ASSET', 'LIABILITY') else 0, opening_side=l['side'],
                            gstin=l.get('gstin', '')[:15], pan=l.get('pan', '')[:10], state=l.get('state', ''), pincode=l.get('pincode', ''),
                            email=l.get('email', '')[:254], phone=l.get('phone', '')[:20], address=l.get('address', ''),
                            credit_days=l.get('credit_days', 0), is_bill_wise=l.get('bill_wise', False),
                            bank_name=l.get('bank_name', ''), account_number=l.get('account_number', '')[:30], ifsc=l.get('ifsc', '')[:15])
            ledger.save()
            existing[ledger.name.lower()] = ledger
            created['ledgers'] += 1
    ccs = {c.name.lower(): c for c in CostCentre.objects.filter(tenant=tenant)}
    already = set(Voucher.objects.filter(tenant=tenant, entry_mode='import').exclude(entry_meta__guid='')
                  .values_list('entry_meta__guid', flat=True))
    for v in data['vouchers']:
        label = f'{v["type_name"]} {v["number"]} ({v["date"]})'
        if not v['type'] or not v['date'] or (v['guid'] and v['guid'] in already):
            continue
        try:
            with transaction.atomic():
                _ensure_fy(tenant, v['date'], user)
                party_ref = v['reference'] or v['number']
                voucher = Voucher.objects.create(
                    tenant=tenant, voucher_type=v['type'], voucher_date=v['date'], created_by=user, entry_mode='import',
                    narration=v['narration'][:2000], reference_number=(party_ref or '')[:100],
                    entry_meta={'source': job.source, 'guid': v['guid'], 'original_number': v['number']},
                )
                n = 1
                for line in v['lines']:
                    ledger = existing.get(line['ledger'].lower())
                    if not ledger:
                        raise ValidationError({'detail': f'ledger "{line["ledger"]}" does not exist'})
                    cc = ccs.get(line['cost_centre'].lower()) if line.get('cost_centre') else None
                    bills = line['bills'] if ledger.is_bill_wise and line['bills'] else [None]
                    for b in bills:
                        amount = b['amount'] if b and b['amount'] and len(bills) > 1 else line['amount']
                        VoucherLine.objects.create(
                            voucher=voucher, line_no=n, ledger=ledger, side=line['side'], amount=amount, cost_centre=cc,
                            bill_type=(b['type'] if b else (BillType.ON_ACCOUNT if ledger.is_bill_wise else '')),
                            bill_reference=(b['ref'][:100] if b else ''), bill_due_date=b['due'] if b else None)
                        n += 1
                refresh_totals(voucher)
                validate_voucher(voucher, business_rules=False)
                _post(voucher, user)
                created['vouchers'] += 1
        except ValidationError as exc:
            detail = exc.detail.get('detail') if isinstance(exc.detail, dict) else exc.detail
            failures.append(f'{label}: {detail}')
        except Exception as exc:                                # keep going; report the reason
            failures.append(f'{label}: {exc}')
    job.status = 'COMPLETED'
    job.completed_at = timezone.now()
    job.summary = {**(job.summary or {}), 'created': dict(created), 'failed': len(failures)}
    job.problems = failures[:500]
    job.save(update_fields=['status', 'completed_at', 'summary', 'problems'])
    audit(tenant, user, 'IMPORT', 'ImportJob', job.id, f'{job.get_source_display()}: {dict(created)}', failed=len(failures))
    return job
