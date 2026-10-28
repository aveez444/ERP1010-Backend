# apps/finance/tds.py
"""
TDS (tax we deduct from suppliers) and TCS (tax we collect from customers).

  sections          editable rates and thresholds, seeded with the FY 2025-26 defaults
  compute()         which rate applies to a party and whether the threshold is crossed
  record_from_voucher()  called by services._post(): one TdsEntry per deduction
  create_challan()  deposit record (+ optional draft Payment voucher), with late interest
  quarterly_return()     26Q / 27EQ deductee rows, and Form 16A/27D data per party

Rates change with every Budget — the seeded values are a starting point and must be
checked by the company's CA. Every value is editable in Tax → TDS/TCS → Sections.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum

from .reqcache import memo
from .models import DeducteeType, Ledger, LedgerEntry, LedgerKind, Nature, Side, TaxType, Voucher, VoucherStatus, VoucherType
from .models_ext import TdsChallan, TdsEntry, TdsNature, TdsSection

ZERO = Decimal('0.00')

# (code, nature, description, rate_company, rate_individual, rate_no_pan, single, annual)
DEFAULT_SECTIONS = [
    ('194C',   'TDS', 'Payment to contractors / sub-contractors', 2, 1, 20, 30000, 100000),
    ('194J-b', 'TDS', 'Professional fees',                         10, 10, 20, 50000, 0),
    ('194J-a', 'TDS', 'Fees for technical services',               2, 2, 20, 50000, 0),
    ('194H',   'TDS', 'Commission or brokerage',                   2, 2, 20, 0, 20000),
    ('194I-b', 'TDS', 'Rent — land, building, furniture',          10, 10, 20, 50000, 0),
    ('194I-a', 'TDS', 'Rent — plant & machinery',                  2, 2, 20, 50000, 0),
    ('194A',   'TDS', 'Interest other than on securities',         10, 10, 20, 0, 10000),
    ('194Q',   'TDS', 'Purchase of goods (above ₹50 lakh a year)', Decimal('0.1'), Decimal('0.1'), 5, 0, 5000000),
    ('206C-1', 'TCS', 'Sale of scrap',                             1, 1, 5, 0, 0),
    ('206C-1F', 'TCS', 'Sale of a motor vehicle above ₹10 lakh',   1, 1, 5, 1000000, 0),
]


def money(v):
    return Decimal(str(v or 0)).quantize(Decimal('0.01'))


def ensure_sections(tenant):
    from .services import get_settings
    settings = get_settings(tenant)
    existing = set(TdsSection.objects.filter(tenant=tenant).values_list('nature', 'code'))
    for code, nature, desc, rc, ri, rnp, single, annual in DEFAULT_SECTIONS:
        if (nature, code) in existing:
            continue
        ledger = settings.tds_payable_ledger if nature == 'TDS' else settings.tcs_payable_ledger
        TdsSection.objects.create(tenant=tenant, code=code, nature=nature, description=desc,
                                  rate_company=rc, rate_individual=ri, rate_no_pan=rnp,
                                  threshold_single=single, threshold_annual=annual, payable_ledger=ledger)


def ensure_tcs_ledger(tenant):
    """TCS Payable ledger under Duties & Taxes, created on first use."""
    from .models import AccountGroup
    from .services import get_settings
    settings = get_settings(tenant)
    if settings.tcs_payable_ledger_id:
        return settings.tcs_payable_ledger
    ledger = Ledger.objects.filter(tenant=tenant, name='TCS Payable').first()
    if not ledger:
        group = AccountGroup.objects.get(tenant=tenant, system_code='DUTIES_TAXES')
        ledger = Ledger.objects.create(tenant=tenant, name='TCS Payable', group=group, tax_type=TaxType.TCS)
    settings.tcs_payable_ledger = ledger
    settings.save(update_fields=['tcs_payable_ledger'])
    TdsSection.objects.filter(tenant=tenant, nature='TCS', payable_ledger__isnull=True).update(payable_ledger=ledger)
    return ledger


def deductee_type(party):
    """From the ledger, else from the 4th character of the PAN (C = company, P/H = individual/HUF, F = firm)."""
    if party.deductee_type:
        return party.deductee_type
    code = (party.pan or '   ')[3:4].upper()
    return {'C': DeducteeType.COMPANY, 'P': DeducteeType.INDIVIDUAL, 'H': DeducteeType.INDIVIDUAL,
            'F': DeducteeType.FIRM}.get(code, DeducteeType.OTHERS)


def _fy_bounds(d):
    start = date(d.year if d.month >= 4 else d.year - 1, 4, 1)
    return start, date(start.year + 1, 3, 31)


def party_year_total(party, section, on_date, exclude_voucher=None):
    """Amount credited to / paid to the party this financial year for the kind of transaction the section covers."""
    start, _ = _fy_bounds(on_date)
    vtypes = [VoucherType.SALES] if section.nature == TdsNature.TCS else [VoucherType.PURCHASE, VoucherType.EXPENSE]
    qs = Voucher.objects.filter(tenant=party.tenant, party_ledger=party, voucher_type__in=vtypes,
                                status=VoucherStatus.POSTED, reversal_of__isnull=True,
                                voucher_date__gte=start, voucher_date__lte=on_date)
    if exclude_voucher:
        qs = qs.exclude(pk=exclude_voucher)
    total = ZERO
    for v in qs:
        items = (v.entry_meta or {}).get('items') or []
        taxable = sum((money(i.get('amount')) for i in items if i.get('ledger')), ZERO)
        total += taxable or v.amount
    return total


def compute(tenant, party, section, amount, on_date, exclude_voucher=None):
    """
    What to deduct on a new bill of `amount` (taxable value) to `party` under `section`.
    Returns {'applicable', 'rate', 'base', 'tds', 'reason', 'year_total'}.
    """
    amount = money(amount)
    dtype = deductee_type(party)
    if party.ldc_rate is not None and party.ldc_valid_to and party.ldc_valid_to >= on_date:
        rate, why_rate = Decimal(party.ldc_rate), f'lower-deduction certificate {party.ldc_certificate or ""}'.strip()
    elif not party.pan:
        rate, why_rate = Decimal(section.rate_no_pan), 'no PAN on the ledger (section 206AA/206CC)'
    elif dtype == DeducteeType.COMPANY:
        rate, why_rate = Decimal(section.rate_company), 'company rate'
    else:
        rate, why_rate = Decimal(section.rate_individual), 'individual / other rate'

    prior = party_year_total(party, section, on_date, exclude_voucher)
    year_total = prior + amount
    base, reason, applicable = amount, '', True

    already = (TdsEntry.objects.filter(tenant=tenant, party=party, section=section, is_cancelled=False,
                                       deducted_on__gte=_fy_bounds(on_date)[0])
               .aggregate(b=Sum('base_amount'))['b'] or ZERO)
    if section.code == '194Q':
        limit = Decimal(section.threshold_annual or 0)
        base = max(ZERO, year_total - max(limit, prior))
        applicable = base > 0
        reason = (f'Purchases this year reach ₹{year_total:,.0f}; TDS applies only above ₹{limit:,.0f}.'
                  if applicable else f'Purchases this year are ₹{year_total:,.0f}, below ₹{limit:,.0f}.')
    else:
        single, annual = Decimal(section.threshold_single or 0), Decimal(section.threshold_annual or 0)
        over_single = single and amount > single
        over_annual = annual and year_total > annual
        if not single and not annual:
            reason = 'No threshold for this section.'
        elif over_single or over_annual:
            if over_annual and not over_single:
                # Crossing the yearly limit: earlier bills that were not taxed are taxed now as well.
                base = max(amount, year_total - already)
                reason = (f'Year total ₹{year_total:,.0f} is above ₹{annual:,.0f}'
                          + (' — earlier untaxed bills are included.' if base > amount else '.'))
            else:
                reason = f'Bill of ₹{amount:,.0f} is above the ₹{single:,.0f} single-bill limit.'
        else:
            applicable = False
            limits = ' / '.join(x for x in [single and f'₹{single:,.0f} per bill', annual and f'₹{annual:,.0f} a year'] if x)
            reason = f'Below the limit ({limits}); year total so far ₹{year_total:,.0f}.'

    tds = (base * rate / 100).quantize(Decimal('1')) if applicable else ZERO   # TDS is rounded to the rupee
    return {'applicable': applicable, 'rate': str(rate), 'rate_basis': why_rate, 'base': str(money(base)),
            'tds': str(money(tds)), 'reason': reason, 'year_total': str(money(year_total)),
            'deductee_type': dtype, 'pan': party.pan,
            'payable_ledger': str(section.payable_ledger_id) if section.payable_ledger_id else None}


# ─────────────────────────────────────────────────────────────────────────────
# Recording deductions when a voucher posts
# ─────────────────────────────────────────────────────────────────────────────

def _tax_lines(voucher):
    for l in voucher.lines.select_related('ledger'):
        if l.ledger.kind == LedgerKind.TAX and l.ledger.tax_type in (TaxType.TDS, TaxType.TCS) and l.ledger.nature == Nature.LIABILITY:
            yield l


def record_from_voucher(voucher):
    """One TdsEntry per TDS/TCS payable line credited by a posted voucher. Called by services._post()."""
    if voucher.reversal_of_id or voucher.auto_reverse_of_id or TdsEntry.objects.filter(voucher=voucher).exists():
        return []
    party = voucher.party_ledger
    meta = (voucher.entry_meta or {}).get('tds') or {}
    created = []
    for line in _tax_lines(voucher):
        if line.side != Side.CR or not party:
            continue
        nature = TdsNature.TCS if line.ledger.tax_type == TaxType.TCS else TdsNature.TDS
        section = None
        if meta.get('section'):
            section = TdsSection.objects.filter(tenant=voucher.tenant, id=meta['section']).first()
        if not section and party.tds_section_id and party.tds_section.nature == nature:
            section = party.tds_section
        if not section:
            continue                        # no section chosen and none on the party — shown as "untracked" until linked
        rate = Decimal(str(meta.get('rate') or 0))
        base = money(meta.get('base'))
        if not base:
            items = (voucher.entry_meta or {}).get('items') or []
            base = sum((money(i.get('amount')) for i in items if i.get('ledger')), ZERO)
        if not base:
            # Taxable value = what the bill charged before GST: debits to ledgers that are not taxes or parties.
            base = sum((l.amount for l in voucher.lines.select_related('ledger')
                        if l.side == Side.DR and l.ledger.kind not in (LedgerKind.TAX, LedgerKind.CUSTOMER, LedgerKind.VENDOR,
                                                                       LedgerKind.BANK, LedgerKind.CASH)), ZERO)
        if not base and rate:
            base = money(line.amount * 100 / rate)
        if not rate and base:
            rate = (line.amount * 100 / base).quantize(Decimal('0.001'))
        created.append(TdsEntry.objects.create(
            tenant=voucher.tenant, voucher=voucher, section=section, party=party, nature=nature,
            deducted_on=voucher.voucher_date, base_amount=base, rate=rate, amount=line.amount,
            pan=party.pan, deductee_type=deductee_type(party),
        ))
    return created


# ─────────────────────────────────────────────────────────────────────────────
# Deposits (challans) and interest
# ─────────────────────────────────────────────────────────────────────────────

def due_date(month_start, nature=TdsNature.TDS):
    """TDS/TCS is due on the 7th of the next month; March deductions by 30 April."""
    if month_start.month == 3:
        return date(month_start.year, 4, 30)
    nxt = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt.replace(day=7)


def months_or_part(start, end):
    """Interest months under section 201(1A): each month or part of a month counts as one."""
    if end <= start:
        return 0
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day >= start.day:
        months += 1
    return max(months, 1)


def late_interest(entry_amount, deducted_on, deposit_date, month_start, nature=TdsNature.TDS):
    """1.5% a month (or part) from the deduction date when deposited after the due date."""
    if deposit_date <= due_date(month_start, nature):
        return ZERO
    return money(Decimal(entry_amount) * Decimal('0.015') * months_or_part(deducted_on, deposit_date))


@memo
def pending_by_month(tenant, nature=TdsNature.TDS, as_of=None):
    """Deducted but not yet deposited, grouped by month, with due date and interest if paid on as_of."""
    from django.utils import timezone
    as_of = as_of or timezone.localdate()
    groups = defaultdict(list)
    for e in (TdsEntry.objects.filter(tenant=tenant, nature=nature, challan__isnull=True, is_cancelled=False)
              .select_related('section', 'party', 'voucher').order_by('deducted_on')):
        groups[e.deducted_on.replace(day=1)].append(e)
    out = []
    for month, entries in sorted(groups.items()):
        due = due_date(month, nature)
        tax = sum((e.amount for e in entries), ZERO)
        interest = sum((late_interest(e.amount, e.deducted_on, as_of, month, nature) for e in entries), ZERO)
        by_section = defaultdict(lambda: ZERO)
        for e in entries:
            by_section[e.section.code] += e.amount
        out.append({'month': month, 'label': month.strftime('%b %Y'), 'due_date': due, 'overdue': as_of > due,
                    'days_late': max(0, (as_of - due).days), 'tax': money(tax), 'interest_if_paid_today': money(interest),
                    'entries': len(entries), 'by_section': {k: money(v) for k, v in by_section.items()},
                    'entry_ids': [str(e.id) for e in entries]})
    return out


@transaction.atomic
def create_challan(tenant, user, nature, month, deposit_date, challan_number='', bsr_code='', late_fee=0,
                   bank_ledger=None, interest_ledger=None, entry_ids=None):
    """Records a deposit for all undeposited entries of `month` (or just entry_ids), optionally with a Payment voucher."""
    from .services import audit, fail, submit_voucher
    from .models import VoucherLine
    qs = TdsEntry.objects.select_for_update().filter(tenant=tenant, nature=nature, challan__isnull=True, is_cancelled=False,
                                                     deducted_on__gte=month, deducted_on__lt=(month.replace(day=28) + timedelta(days=4)).replace(day=1))
    if entry_ids:
        qs = qs.filter(id__in=entry_ids)
    entries = list(qs.select_related('section'))
    if not entries:
        fail(f'Nothing is waiting to be deposited for {month:%b %Y}.')
    tax = sum((e.amount for e in entries), ZERO)
    interest = sum((late_interest(e.amount, e.deducted_on, deposit_date, month, nature) for e in entries), ZERO)
    challan = TdsChallan.objects.create(tenant=tenant, nature=nature, period_month=month, tax_amount=tax,
                                        interest=interest, late_fee=money(late_fee), challan_number=challan_number,
                                        bsr_code=bsr_code, deposit_date=deposit_date, created_by=user)
    TdsEntry.objects.filter(id__in=[e.id for e in entries]).update(challan=challan)

    if bank_ledger:
        v = Voucher.objects.create(
            tenant=tenant, voucher_type=VoucherType.PAYMENT, voucher_date=deposit_date, created_by=user,
            narration=f'{nature} deposited for {month:%b %Y}' + (f' — challan {challan_number}' if challan_number else ''),
            reference_number=challan_number, payment_mode='NEFT', entry_mode='journal',
        )
        per_ledger = defaultdict(lambda: ZERO)
        for e in entries:
            per_ledger[e.section.payable_ledger_id] += e.amount
        n = 1
        for ledger_id, amt in per_ledger.items():
            if not ledger_id:
                fail(f'Set the payable ledger for every {nature} section first (Tax → TDS/TCS → Sections).')
            VoucherLine.objects.create(voucher=v, line_no=n, ledger_id=ledger_id, side=Side.DR, amount=amt)
            n += 1
        extra = interest + money(late_fee)
        if extra:
            if not interest_ledger:
                fail('Choose a ledger for the interest / late fee (e.g. "Interest on TDS", an indirect expense).')
            VoucherLine.objects.create(voucher=v, line_no=n, ledger=interest_ledger, side=Side.DR, amount=extra)
            n += 1
        VoucherLine.objects.create(voucher=v, line_no=n, ledger=bank_ledger, side=Side.CR, amount=tax + extra)
        submit_voucher(v, user)
        challan.payment_voucher = v
        challan.save(update_fields=['payment_voucher'])
    audit(tenant, user, 'CREATE', 'TdsChallan', challan.id, f'{nature} {month:%b %Y} challan {challan_number}',
          amount=str(challan.total))
    return challan


# ─────────────────────────────────────────────────────────────────────────────
# Quarterly return data (26Q / 27EQ) and Form 16A / 27D
# ─────────────────────────────────────────────────────────────────────────────

QUARTERS = {1: (4, 6), 2: (7, 9), 3: (10, 12), 4: (1, 3)}


def quarter_bounds(fy_start_year, q):
    m1, m3 = QUARTERS[q]
    y = fy_start_year + (1 if q == 4 else 0)
    start = date(y, m1, 1)
    end = (date(y, m3, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start, end


def quarterly_return(tenant, nature, fy_start_year, quarter):
    start, end = quarter_bounds(fy_start_year, quarter)
    entries = list(TdsEntry.objects.filter(tenant=tenant, nature=nature, is_cancelled=False,
                                           deducted_on__gte=start, deducted_on__lte=end)
                   .select_related('section', 'party', 'challan', 'voucher').order_by('deducted_on'))
    rows = []
    for e in entries:
        c = e.challan
        rows.append({
            'deductee_code': '01' if e.deductee_type == DeducteeType.COMPANY else '02',
            'pan': e.pan or 'PANNOTAVBL', 'name': e.party.name, 'section': e.section.code,
            'date_of_payment': e.deducted_on, 'amount_paid': str(e.base_amount), 'rate': str(e.rate),
            'tax_deducted': str(e.amount), 'date_of_deduction': e.deducted_on,
            'challan_bsr': c.bsr_code if c else '', 'challan_date': c.deposit_date if c else None,
            'challan_serial': c.challan_number if c else '', 'voucher_number': e.voucher.voucher_number,
            'deposited': bool(c),
        })
    challans = TdsChallan.objects.filter(tenant=tenant, nature=nature, period_month__gte=start, period_month__lte=end)
    undeposited = [r for r in rows if not r['deposited']]
    no_pan = [r for r in rows if r['pan'] == 'PANNOTAVBL']
    return {
        'form': '27EQ' if nature == TdsNature.TCS else '26Q', 'quarter': f'Q{quarter}', 'from': start, 'to': end,
        'rows': rows, 'total_tax': str(sum((Decimal(r['tax_deducted']) for r in rows), ZERO)),
        'challans': [{'id': str(c.id), 'month': c.period_month, 'challan_number': c.challan_number, 'bsr_code': c.bsr_code,
                      'deposit_date': c.deposit_date, 'tax': str(c.tax_amount), 'interest': str(c.interest),
                      'late_fee': str(c.late_fee), 'total': str(c.total)} for c in challans],
        'warnings': ([f'{len(undeposited)} deduction(s) not yet deposited — deposit them before filing.'] if undeposited else [])
                    + ([f'{len(no_pan)} deductee(s) without PAN — they attract the higher rate and show as PANNOTAVBL.'] if no_pan else []),
        'due_date': {1: date(start.year, 7, 31), 2: date(start.year, 10, 31), 3: date(start.year + 1, 1, 31),
                     4: date(start.year, 5, 31)}[quarter],
    }


def certificate_data(tenant, party, nature, fy_start_year, quarter):
    """Form 16A (TDS) / 27D (TCS) contents for one party and quarter. The signed certificate comes from TRACES."""
    data = quarterly_return(tenant, nature, fy_start_year, quarter)
    rows = [r for r in data['rows'] if r['name'] == party.name]
    return {'form': '27D' if nature == TdsNature.TCS else '16A', 'party': party.name, 'pan': party.pan,
            'quarter': data['quarter'], 'from': data['from'], 'to': data['to'], 'rows': rows,
            'total_paid': str(sum((Decimal(r['amount_paid']) for r in rows), ZERO)),
            'total_tax': str(sum((Decimal(r['tax_deducted']) for r in rows), ZERO))}


def untracked_lines(tenant, since):
    """TDS/TCS credited in vouchers but not linked to a section — shown so nobody misses them in returns."""
    tracked = TdsEntry.objects.filter(tenant=tenant).values_list('voucher_id', flat=True)
    return list(LedgerEntry.objects.filter(tenant=tenant, entry_date__gte=since, credit__gt=0,
                                           ledger__tax_type__in=[TaxType.TDS, TaxType.TCS], ledger__nature=Nature.LIABILITY,
                                           voucher__reversal_of__isnull=True, voucher__status=VoucherStatus.POSTED)
                .exclude(voucher_id__in=tracked).exclude(voucher__voucher_type=VoucherType.PAYMENT)
                .select_related('voucher', 'ledger')[:50])


def backfill(tenant):
    """
    Records TdsEntry rows for posted vouchers that credited TDS/TCS before sections were set up —
    run after giving suppliers their default section. Returns how many were linked and how many
    still have no section.
    """
    linked, missing = 0, 0
    tracked = set(TdsEntry.objects.filter(tenant=tenant).values_list('voucher_id', flat=True))
    vids = set(LedgerEntry.objects.filter(tenant=tenant, credit__gt=0, ledger__tax_type__in=[TaxType.TDS, TaxType.TCS],
                                          ledger__nature=Nature.LIABILITY, voucher__status=VoucherStatus.POSTED,
                                          voucher__reversal_of__isnull=True)
               .exclude(voucher__voucher_type=VoucherType.PAYMENT).values_list('voucher_id', flat=True)) - tracked
    for v in Voucher.objects.filter(id__in=vids).select_related('party_ledger__tds_section'):
        made = record_from_voucher(v)
        if made:
            linked += 1
        else:
            missing += 1
    return {'linked': linked, 'still_missing': missing}
