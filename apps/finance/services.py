# apps/finance/services.py
"""
Business logic for the Finance module. Views call these — never inline in the viewset.

The one rule that matters: only _post() writes LedgerEntry rows. Every voucher —
typed by a user, approved by a manager, or a reversal — reaches the ledger
through it.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import F, Max, Min, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from .defaults import DEFAULT_APPROVAL_RULES, RESERVED_GROUPS, STARTER_LEDGERS, SYSTEM_LEDGERS
from .models import (
    VOUCHER_PREFIX, AccountGroup, AccountingPeriod, ApprovalRule, BillType, FinanceAuditLog,
    FinanceSettings, FinancialYear, Ledger, LedgerEntry, LedgerKind, Nature, PeriodStatus,
    Side, Voucher, VoucherLine, VoucherSeries, VoucherStatus, VoucherType,
)

ZERO = Decimal('0.00')
PAISA = Decimal('0.01')
CASH_BANK = {LedgerKind.CASH, LedgerKind.BANK}
PARTY = {LedgerKind.CUSTOMER, LedgerKind.VENDOR}
PL_NATURES = (Nature.INCOME, Nature.EXPENSE)
BS_NATURES = (Nature.ASSET, Nature.LIABILITY)


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────

def money(value):
    """Any number-ish value → Decimal rounded half-up to the paisa. Never float."""
    if value in (None, ''):
        return ZERO
    return Decimal(str(value)).quantize(PAISA, rounding=ROUND_HALF_UP)


def inr(value):
    """₹ with Indian digit grouping, for error messages: 1,18,000.00"""
    value = money(value)
    sign = '-' if value < 0 else ''
    whole, frac = f'{abs(value):.2f}'.split('.')
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ','.join(groups + [tail])
    return f'{sign}₹{whole}.{frac}'


def fail(message, errors=None):
    raise ValidationError({'detail': message, 'errors': errors or [message]})


def next_master_code(model, tenant, field, prefix):
    """Tenant-scoped sequential code for masters (LDG00001, CC00001)."""
    codes = model.objects.filter(tenant=tenant, **{f'{field}__startswith': prefix}).values_list(field, flat=True)
    numbers = [int(c[len(prefix):]) for c in codes if c[len(prefix):].isdigit()]
    return f'{prefix}{(max(numbers) + 1 if numbers else 1):05d}'


def audit(tenant, user, action, entity_type, entity_id, label='', **details):
    FinanceAuditLog.objects.create(
        tenant=tenant, user=user if (user and user.is_authenticated) else None,
        action=action, entity_type=entity_type, entity_id=str(entity_id),
        entity_label=str(label)[:150], details=details,
    )


def get_settings(tenant):
    settings, _ = FinanceSettings.objects.get_or_create(tenant=tenant)
    return settings


def require_initialized(tenant):
    if not get_settings(tenant).is_initialized:
        fail('Finance is not set up for this company yet. Open Finance → Settings and run setup.')


# ─────────────────────────────────────────────────────────────────────────────
# Financial years & periods
# ─────────────────────────────────────────────────────────────────────────────

def fy_start_for(d):
    """1 April of the financial year containing d."""
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def create_financial_year(tenant, start_date, user=None):
    start = date(start_date.year, start_date.month, 1)
    end = date(start.year + 1, start.month, 1) - timedelta(days=1)
    if FinancialYear.objects.filter(tenant=tenant, start_date__lte=end, end_date__gte=start).exists():
        fail(f'A financial year overlapping {start:%d-%b-%Y} to {end:%d-%b-%Y} already exists.')

    fy = FinancialYear.objects.create(
        tenant=tenant, name=f'{start.year}-{str(end.year)[2:]}', start_date=start, end_date=end,
    )
    cursor = start
    while cursor <= end:
        next_month = date(cursor.year + (cursor.month // 12), cursor.month % 12 + 1, 1)
        AccountingPeriod.objects.create(
            financial_year=fy, name=cursor.strftime('%b %Y'),
            start_date=cursor, end_date=next_month - timedelta(days=1),
        )
        cursor = next_month
    audit(tenant, user, 'CREATE', 'FinancialYear', fy.id, fy.name)
    return fy


def get_financial_year(tenant, d, required=True):
    fy = FinancialYear.objects.filter(tenant=tenant, start_date__lte=d, end_date__gte=d).first()
    if not fy and required:
        fail(f'No financial year covers {d:%d-%b-%Y}. Create it in Finance → Settings → Financial Years.')
    return fy


def assert_date_open(tenant, d):
    fy = get_financial_year(tenant, d)
    if fy.is_closed:
        fail(f'Financial year {fy.name} is closed. Entries dated {d:%d-%b-%Y} are not allowed.')
    period = fy.periods.filter(start_date__lte=d, end_date__gte=d).first()
    if period and period.status == PeriodStatus.CLOSED:
        fail(f'{period.name} is closed for posting. A manager can reopen it in Finance → Settings.')
    return fy


def _pending_in_range(tenant, start, end):
    return Voucher.objects.filter(
        tenant=tenant, status=VoucherStatus.PENDING_APPROVAL,
        voucher_date__gte=start, voucher_date__lte=end,
    ).count()


@transaction.atomic
def close_period(period, user):
    if period.status == PeriodStatus.CLOSED:
        fail(f'{period.name} is already closed.')
    pending = _pending_in_range(period.financial_year.tenant, period.start_date, period.end_date)
    if pending:
        fail(f'{pending} voucher(s) dated in {period.name} are waiting for approval. Approve or reject them first.')
    period.status, period.closed_by, period.closed_at = PeriodStatus.CLOSED, user, timezone.now()
    period.save(update_fields=['status', 'closed_by', 'closed_at'])
    audit(period.financial_year.tenant, user, 'CLOSE', 'AccountingPeriod', period.id, period.name)
    return period


@transaction.atomic
def reopen_period(period, user):
    if period.financial_year.is_closed:
        fail(f'Financial year {period.financial_year.name} is closed. Reopen the year first.')
    period.status, period.closed_by, period.closed_at = PeriodStatus.OPEN, None, None
    period.save(update_fields=['status', 'closed_by', 'closed_at'])
    audit(period.financial_year.tenant, user, 'REOPEN', 'AccountingPeriod', period.id, period.name)
    return period


@transaction.atomic
def close_financial_year(fy, user):
    if fy.is_closed:
        fail(f'{fy.name} is already closed.')
    pending = _pending_in_range(fy.tenant, fy.start_date, fy.end_date)
    if pending:
        fail(f'{pending} voucher(s) in {fy.name} are waiting for approval. Approve or reject them first.')
    now = timezone.now()
    fy.periods.filter(status=PeriodStatus.OPEN).update(status=PeriodStatus.CLOSED, closed_by=user, closed_at=now)
    fy.is_closed, fy.closed_by, fy.closed_at = True, user, now
    fy.save(update_fields=['is_closed', 'closed_by', 'closed_at'])

    next_start = fy.end_date + timedelta(days=1)
    if not FinancialYear.objects.filter(tenant=fy.tenant, start_date=next_start).exists():
        create_financial_year(fy.tenant, next_start, user)
    audit(fy.tenant, user, 'CLOSE', 'FinancialYear', fy.id, fy.name)
    return fy


@transaction.atomic
def reopen_financial_year(fy, user):
    fy.is_closed, fy.closed_by, fy.closed_at = False, None, None
    fy.save(update_fields=['is_closed', 'closed_by', 'closed_at'])
    audit(fy.tenant, user, 'REOPEN', 'FinancialYear', fy.id, fy.name)
    return fy


# ─────────────────────────────────────────────────────────────────────────────
# Setup
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def initialize_finance(tenant, user, company_state='', company_gstin='', books_beginning=None):
    """Seeds groups, system ledgers, the current financial year and approval rules. Safe to re-run."""
    settings, _ = FinanceSettings.objects.select_for_update().get_or_create(tenant=tenant)
    if settings.is_initialized:
        return settings

    groups = {}
    for name, parent, nature, gross, code, seq in RESERVED_GROUPS:
        parent_obj = groups.get(parent)
        group = AccountGroup.objects.filter(tenant=tenant, name=name).first()
        if not group:
            group = AccountGroup.objects.create(
                tenant=tenant, name=name, parent=parent_obj,
                nature=nature or parent_obj.nature,
                affects_gross_profit=gross if gross is not None else parent_obj.affects_gross_profit,
                system_code=code, is_reserved=True, sequence=seq,
            )
        groups[name] = group

    system = {}
    for key, name, group_name, tax_type, rate in SYSTEM_LEDGERS:
        ledger = Ledger.objects.filter(tenant=tenant, name=name).first()
        if not ledger:
            ledger = Ledger.objects.create(
                tenant=tenant, name=name, group=groups[group_name], tax_type=tax_type,
                tax_rate=rate, is_system=True, created_by=user,
            )
        system[key] = ledger

    for name, group_name in STARTER_LEDGERS:
        if not Ledger.objects.filter(tenant=tenant, name=name).exists():
            Ledger.objects.create(tenant=tenant, name=name, group=groups[group_name], created_by=user)

    start = fy_start_for(books_beginning or timezone.localdate())
    if not FinancialYear.objects.filter(tenant=tenant, start_date=start).exists():
        create_financial_year(tenant, start, user)

    for vtype, (active, minimum) in DEFAULT_APPROVAL_RULES.items():
        ApprovalRule.objects.get_or_create(
            tenant=tenant, voucher_type=vtype, defaults={'is_active': active, 'min_amount': minimum},
        )

    settings.books_beginning = books_beginning or start
    settings.company_state = company_state or settings.company_state
    settings.company_gstin = (company_gstin or getattr(tenant, 'gstin', '') or '').upper()
    settings.profit_loss_ledger = system['profit_loss']
    settings.round_off_ledger = system['round_off']
    settings.input_cgst_ledger = system['input_cgst']
    settings.input_sgst_ledger = system['input_sgst']
    settings.input_igst_ledger = system['input_igst']
    settings.output_cgst_ledger = system['output_cgst']
    settings.output_sgst_ledger = system['output_sgst']
    settings.output_igst_ledger = system['output_igst']
    settings.tds_payable_ledger = system['tds_payable']
    settings.is_initialized = True
    settings.save()
    audit(tenant, user, 'INITIALIZE', 'FinanceSettings', tenant.id, 'Finance setup')
    return settings


# ─────────────────────────────────────────────────────────────────────────────
# Balances
# ─────────────────────────────────────────────────────────────────────────────

def signed_opening(ledger):
    if ledger.nature in PL_NATURES:
        return ZERO
    amount = money(ledger.opening_balance)
    return amount if ledger.opening_side == Side.DR else -amount


def _sum_by_ledger(qs):
    return {
        row['ledger_id']: (row['dr'] or ZERO, row['cr'] or ZERO)
        for row in qs.values('ledger_id').annotate(dr=Sum('debit'), cr=Sum('credit'))
    }


def compute_balances(tenant, from_date, to_date, ledgers=None):
    """
    {ledger_id: {'opening', 'debit', 'credit', 'closing'}} — signed, debit positive.

    Balance-sheet ledgers: opening balance + every entry before from_date.
    Income/expense ledgers: only entries since the start of from_date's financial year.
    Profit & Loss A/c additionally carries the net result of all earlier years.
    """
    if ledgers is None:
        ledgers = list(Ledger.objects.filter(tenant=tenant).select_related('group'))
    fy_start = fy_start_for(from_date)
    fy = get_financial_year(tenant, from_date, required=False)
    if fy:
        fy_start = fy.start_date

    entries = LedgerEntry.objects.filter(tenant=tenant)
    before_bs = _sum_by_ledger(entries.filter(entry_date__lt=from_date, ledger__nature__in=BS_NATURES))
    before_pl = _sum_by_ledger(entries.filter(entry_date__gte=fy_start, entry_date__lt=from_date,
                                              ledger__nature__in=PL_NATURES))
    during = _sum_by_ledger(entries.filter(entry_date__gte=from_date, entry_date__lte=to_date))
    prior = entries.filter(entry_date__lt=fy_start, ledger__nature__in=PL_NATURES).aggregate(
        dr=Sum('debit'), cr=Sum('credit'))
    prior_result = (prior['dr'] or ZERO) - (prior['cr'] or ZERO)
    pl_ledger_id = get_settings(tenant).profit_loss_ledger_id

    result = {}
    for ledger in ledgers:
        b_dr, b_cr = (before_pl if ledger.nature in PL_NATURES else before_bs).get(ledger.id, (ZERO, ZERO))
        opening = signed_opening(ledger) + b_dr - b_cr
        if ledger.id == pl_ledger_id:
            opening += prior_result
        dr, cr = during.get(ledger.id, (ZERO, ZERO))
        result[ledger.id] = {
            'opening': money(opening), 'debit': money(dr), 'credit': money(cr),
            'closing': money(opening + dr - cr),
        }
    return result


def ledger_balance(ledger, as_of=None):
    """Signed closing balance (debit positive) of one ledger on a date."""
    as_of = as_of or timezone.localdate()
    return compute_balances(ledger.tenant, as_of, as_of, [ledger])[ledger.id]['closing']


def bill_outstanding(tenant, ledger, as_of=None):
    """
    {bill_reference: {'pending', 'original', 'bill_date', 'due_date', 'bill_type'}}
    pending is signed: positive = receivable from the party, negative = payable to them.
    """
    qs = LedgerEntry.objects.filter(tenant=tenant, ledger=ledger).exclude(bill_reference='')
    if as_of:
        qs = qs.filter(entry_date__lte=as_of)
    new_types = [BillType.NEW_REF, BillType.ADVANCE]
    rows = qs.values('bill_reference').annotate(
        dr=Sum('debit'), cr=Sum('credit'),
        orig_dr=Sum('debit', filter=Q(bill_type__in=new_types)),
        orig_cr=Sum('credit', filter=Q(bill_type__in=new_types)),
        bill_date=Min('entry_date', filter=Q(bill_type__in=new_types)),
        first_date=Min('entry_date'),
        due_date=Max('bill_due_date'),
    )
    out = {}
    for r in rows:
        pending = money((r['dr'] or ZERO) - (r['cr'] or ZERO))
        if pending == ZERO:
            continue
        out[r['bill_reference']] = {
            'pending': pending,
            'original': money((r['orig_dr'] or ZERO) + (r['orig_cr'] or ZERO)) or abs(pending),
            'bill_date': r['bill_date'] or r['first_date'],
            'due_date': r['due_date'],
        }
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Validation
# ─────────────────────────────────────────────────────────────────────────────

def _type_rules(voucher, lines, errors):
    t = voucher.voucher_type
    drs = [l for l in lines if l.side == Side.DR]
    crs = [l for l in lines if l.side == Side.CR]
    kind = lambda l: l.ledger.kind
    any_cash = lambda ls: any(kind(l) in CASH_BANK for l in ls)

    if t == VoucherType.PAYMENT:
        if not any_cash(crs):
            errors.append('A payment must be paid from a Cash or Bank ledger (credit side).')
        if any_cash(drs):
            errors.append('Cash or bank on the debit side is a transfer — use a Contra voucher.')
    elif t == VoucherType.RECEIPT:
        if not any_cash(drs):
            errors.append('A receipt must be received into a Cash or Bank ledger (debit side).')
        if any_cash(crs):
            errors.append('Cash or bank on the credit side is a transfer — use a Contra voucher.')
    elif t == VoucherType.CONTRA:
        for l in lines:
            if kind(l) not in CASH_BANK:
                errors.append(f'Contra vouchers only move money between Cash and Bank ledgers. "{l.ledger.name}" is neither.')
            if l.bill_type or l.bill_reference:
                errors.append('Contra vouchers cannot carry bill references.')
        if {l.ledger_id for l in drs} & {l.ledger_id for l in crs}:
            errors.append('The same ledger cannot be both debited and credited in a Contra.')
    elif t == VoucherType.JOURNAL:
        if any_cash(lines):
            errors.append('Journal vouchers cannot use Cash or Bank ledgers. Use Payment, Receipt or Contra.')
    elif t == VoucherType.PURCHASE:
        if any_cash(lines):
            errors.append('Purchase vouchers record bills on credit. For cash or bank purchases use Payment or Expense.')
        if not any(kind(l) in PARTY for l in crs):
            errors.append('Credit the supplier ledger in a Purchase voucher.')
    elif t == VoucherType.SALES:
        if any_cash(lines):
            errors.append('Sales vouchers record invoices on credit. Record money received with a Receipt voucher.')
        if not any(kind(l) in PARTY for l in drs):
            errors.append('Debit the customer ledger in a Sales voucher.')
    elif t == VoucherType.EXPENSE:
        if not any(l.ledger.nature == Nature.EXPENSE for l in drs):
            errors.append('Debit at least one expense ledger.')
        for l in drs:
            if l.ledger.nature != Nature.EXPENSE and kind(l) != LedgerKind.TAX:
                errors.append(f'Expense vouchers can only debit expense and tax ledgers. "{l.ledger.name}" is neither.')
        if not any(kind(l) in CASH_BANK | PARTY for l in crs):
            errors.append('Credit the Cash, Bank or party ledger that paid the expense.')
        if not voucher.reference_number and not voucher.attachment:
            errors.append('Enter the bill number or attach the bill — every expense needs a bill.')
    elif t == VoucherType.DEBIT_NOTE:
        if any_cash(lines):
            errors.append('Debit notes cannot use Cash or Bank ledgers.')
        if not any(kind(l) in PARTY for l in drs):
            errors.append('Debit the supplier ledger in a Debit Note.')
    elif t == VoucherType.CREDIT_NOTE:
        if any_cash(lines):
            errors.append('Credit notes cannot use Cash or Bank ledgers.')
        if not any(kind(l) in PARTY for l in crs):
            errors.append('Credit the customer ledger in a Credit Note.')


def _bill_rules(voucher, lines, errors):
    settling = defaultdict(lambda: ZERO)
    for l in lines:
        if not l.ledger.is_bill_wise:
            continue
        bill_type = l.bill_type or BillType.ON_ACCOUNT
        if bill_type != BillType.ON_ACCOUNT and not l.bill_reference:
            errors.append(f'Line {l.line_no}: enter the bill reference for "{l.ledger.name}".')
            continue
        if bill_type == BillType.NEW_REF:
            clash = LedgerEntry.objects.filter(
                tenant=voucher.tenant, ledger=l.ledger, bill_reference=l.bill_reference,
                bill_type=BillType.NEW_REF, voucher__status=VoucherStatus.POSTED,
            ).exclude(voucher=voucher).select_related('voucher').first()
            if clash:
                errors.append(f'Bill "{l.bill_reference}" already exists for {l.ledger.name} '
                              f'({clash.voucher.voucher_number}). Use Agst Ref to settle it, or a different reference.')
        elif bill_type == BillType.AGST_REF:
            signed = l.amount if l.side == Side.DR else -l.amount
            settling[(l.ledger, l.bill_reference)] += signed

    for (ledger, ref), signed in settling.items():
        pending = bill_outstanding(voucher.tenant, ledger).get(ref, {}).get('pending', ZERO)
        ok = (pending > 0 and signed < 0 and -signed <= pending) or (pending < 0 and signed > 0 and signed <= -pending)
        if pending == ZERO:
            errors.append(f'No pending bill "{ref}" for {ledger.name}.')
        elif not ok:
            errors.append(f'Bill "{ref}" of {ledger.name} has {inr(abs(pending))} pending; '
                          f'this voucher settles {inr(abs(signed))}.')


def _cash_rules(voucher, lines, errors):
    settings = get_settings(voucher.tenant)
    t = voucher.voucher_type
    party = next((l.ledger for l in lines if l.ledger.kind in PARTY), None)

    def cash_today(side_field):
        if not party:
            return ZERO
        same_day = Voucher.objects.filter(
            tenant=voucher.tenant, status=VoucherStatus.POSTED, voucher_date=voucher.voucher_date,
            party_ledger=party, reversal_of__isnull=True,
        ).exclude(pk=voucher.pk)
        total = LedgerEntry.objects.filter(voucher__in=same_day, ledger__kind=LedgerKind.CASH).aggregate(s=Sum(side_field))['s']
        return total or ZERO

    if t in (VoucherType.PAYMENT, VoucherType.EXPENSE) and settings.cash_payment_limit > 0:
        paid = sum((l.amount for l in lines if l.side == Side.CR and l.ledger.kind == LedgerKind.CASH), ZERO)
        if paid > 0:
            total = paid + cash_today('credit')
            if total > settings.cash_payment_limit:
                who = party.name if party else 'one person'
                errors.append(f'Cash paid to {who} on {voucher.voucher_date:%d-%b-%Y} would be {inr(total)}, above the '
                              f'{inr(settings.cash_payment_limit)} cash limit. Pay by bank, or a manager can change the limit in Settings.')

    if t == VoucherType.RECEIPT and settings.cash_receipt_limit > 0:
        received = sum((l.amount for l in lines if l.side == Side.DR and l.ledger.kind == LedgerKind.CASH), ZERO)
        if received > 0:
            total = received + cash_today('debit')
            if total >= settings.cash_receipt_limit:
                errors.append(f'Cash received from {party.name if party else "one person"} would be {inr(total)}. '
                              f'Cash receipts of {inr(settings.cash_receipt_limit)} or more are not allowed — receive it by bank.')

    if settings.block_negative_cash:
        movement = defaultdict(lambda: ZERO)
        for l in lines:
            if l.ledger.kind == LedgerKind.CASH:
                movement[l.ledger] += l.amount if l.side == Side.DR else -l.amount
        for ledger, net in movement.items():
            if net < 0:
                balance = ledger_balance(ledger, voucher.voucher_date)
                if balance + net < 0:
                    errors.append(f'"{ledger.name}" would go negative: balance on {voucher.voucher_date:%d-%b-%Y} is '
                                  f'{inr(balance)}, this voucher pays out {inr(-net)}.')


def validate_voucher(voucher, lines=None, *, business_rules=True):
    """Raises ValidationError({'detail', 'errors'}) listing every problem found."""
    lines = lines if lines is not None else list(voucher.lines.select_related('ledger', 'cost_centre'))
    errors = []

    if len(lines) < 2:
        errors.append('A voucher needs at least one debit line and one credit line.')
    for l in lines:
        if money(l.amount) <= 0:
            errors.append(f'Line {l.line_no}: amount must be greater than zero.')
        if l.ledger.tenant_id != voucher.tenant_id:
            errors.append(f'Line {l.line_no}: ledger does not belong to this company.')
        if not l.ledger.is_active:
            errors.append(f'Line {l.line_no}: ledger "{l.ledger.name}" is inactive.')
        if l.ledger.cost_centre_required and not l.cost_centre_id:
            errors.append(f'Line {l.line_no}: "{l.ledger.name}" needs a cost centre.')

    dr = sum((money(l.amount) for l in lines if l.side == Side.DR), ZERO)
    cr = sum((money(l.amount) for l in lines if l.side == Side.CR), ZERO)
    if lines and (dr == ZERO or cr == ZERO):
        errors.append('A voucher needs at least one debit line and one credit line.')
    if dr != cr:
        errors.append(f'Debit total {inr(dr)} does not equal credit total {inr(cr)} (difference {inr(abs(dr - cr))}).')

    try:
        assert_date_open(voucher.tenant, voucher.voucher_date)
    except ValidationError as exc:
        errors.append(exc.detail['detail'])

    if business_rules and not errors:
        _type_rules(voucher, lines, errors)
    if business_rules and not errors:
        _bill_rules(voucher, lines, errors)
    if business_rules and not errors:
        _cash_rules(voucher, lines, errors)

    if errors:
        fail(errors[0], errors)
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Voucher workflow
# ─────────────────────────────────────────────────────────────────────────────

def refresh_totals(voucher):
    lines = list(voucher.lines.select_related('ledger'))
    voucher.amount = sum((money(l.amount) for l in lines if l.side == Side.DR), ZERO)
    voucher.party_ledger = next((l.ledger for l in lines if l.ledger.kind in PARTY), None)
    voucher.save(update_fields=['amount', 'party_ledger', 'updated_at'])
    return voucher


def needs_approval(voucher):
    rule = ApprovalRule.objects.filter(tenant=voucher.tenant, voucher_type=voucher.voucher_type).first()
    return bool(rule and rule.is_active and voucher.amount >= rule.min_amount)


def next_voucher_number(tenant, voucher_type, fy):
    series, _ = VoucherSeries.objects.select_for_update().get_or_create(
        tenant=tenant, voucher_type=voucher_type, financial_year=fy,
        defaults={'prefix': VOUCHER_PREFIX[voucher_type]},
    )
    number = series.next_number
    VoucherSeries.objects.filter(pk=series.pk).update(next_number=F('next_number') + 1)
    return f'{series.prefix}/{fy.short_name}/{str(number).zfill(series.padding)}'


def _lock(voucher):
    return Voucher.objects.select_for_update().get(pk=voucher.pk)


def _post(voucher, user):
    """The only function that writes LedgerEntry rows."""
    fy = assert_date_open(voucher.tenant, voucher.voucher_date)
    lines = list(voucher.lines.select_related('ledger'))
    LedgerEntry.objects.bulk_create([
        LedgerEntry(
            tenant=voucher.tenant, voucher=voucher, voucher_line=l, ledger=l.ledger,
            financial_year=fy, entry_date=voucher.voucher_date,
            debit=money(l.amount) if l.side == Side.DR else ZERO,
            credit=money(l.amount) if l.side == Side.CR else ZERO,
            cost_centre=l.cost_centre, narration=l.narration,
            bill_type=l.bill_type if l.ledger.is_bill_wise else '',
            bill_reference=l.bill_reference if l.ledger.is_bill_wise else '',
            bill_due_date=l.bill_due_date if l.ledger.is_bill_wise else None,
        ) for l in lines
    ])
    voucher.voucher_number = next_voucher_number(voucher.tenant, voucher.voucher_type, fy)
    voucher.financial_year = fy
    voucher.status = VoucherStatus.POSTED
    voucher.posted_by, voucher.posted_at = user, timezone.now()
    voucher.save(update_fields=['voucher_number', 'financial_year', 'status', 'posted_by', 'posted_at', 'updated_at'])
    audit(voucher.tenant, user, 'POST', 'Voucher', voucher.id, voucher.voucher_number, amount=str(voucher.amount))
    return voucher


@transaction.atomic
def submit_voucher(voucher, user):
    v = _lock(voucher)
    if not v.is_editable:
        fail(f'Only draft or rejected vouchers can be submitted. This one is {v.get_status_display().lower()}.')
    refresh_totals(v)
    validate_voucher(v)
    v.submitted_at = timezone.now()
    if needs_approval(v):
        v.status, v.reject_reason = VoucherStatus.PENDING_APPROVAL, ''
        v.save(update_fields=['status', 'reject_reason', 'submitted_at', 'updated_at'])
        audit(v.tenant, user, 'SUBMIT', 'Voucher', v.id, f'{v.get_voucher_type_display()} {inr(v.amount)}')
        return v
    v.save(update_fields=['submitted_at'])
    return _post(v, user)


@transaction.atomic
def approve_voucher(voucher, user):
    v = _lock(voucher)
    if v.status != VoucherStatus.PENDING_APPROVAL:
        fail('Only vouchers waiting for approval can be approved.')
    if v.created_by_id == user.id:
        raise PermissionDenied('You cannot approve a voucher you created. Another manager must approve it.')
    validate_voucher(v)
    v.approved_by, v.approved_at = user, timezone.now()
    v.save(update_fields=['approved_by', 'approved_at'])
    audit(v.tenant, user, 'APPROVE', 'Voucher', v.id, f'{v.get_voucher_type_display()} {inr(v.amount)}')
    return _post(v, user)


@transaction.atomic
def reject_voucher(voucher, user, reason):
    v = _lock(voucher)
    if v.status != VoucherStatus.PENDING_APPROVAL:
        fail('Only vouchers waiting for approval can be rejected.')
    if not (reason or '').strip():
        fail('Give a reason so the person who entered it knows what to fix.')
    v.status, v.reject_reason = VoucherStatus.REJECTED, reason.strip()
    v.save(update_fields=['status', 'reject_reason', 'updated_at'])
    audit(v.tenant, user, 'REJECT', 'Voucher', v.id, f'{v.get_voucher_type_display()} {inr(v.amount)}', reason=reason)
    return v


@transaction.atomic
def cancel_voucher(voucher, user, reason):
    """Posts a mirror-image reversal voucher and marks the original CANCELLED. Nothing is deleted."""
    v = _lock(voucher)
    if v.status != VoucherStatus.POSTED:
        fail('Only posted vouchers can be cancelled.')
    if v.reversal_of_id:
        fail('This is a reversal voucher and cannot be cancelled.')
    if not (reason or '').strip():
        fail('Give a reason for cancelling this voucher.')

    for line in v.lines.select_related('ledger').filter(bill_type=BillType.NEW_REF).exclude(bill_reference=''):
        settled = LedgerEntry.objects.filter(
            tenant=v.tenant, ledger=line.ledger, bill_reference=line.bill_reference,
            bill_type=BillType.AGST_REF, voucher__status=VoucherStatus.POSTED,
        ).select_related('voucher').first()
        if settled:
            fail(f'Bill "{line.bill_reference}" has {settled.voucher.voucher_number} settled against it. Cancel that voucher first.')

    try:
        assert_date_open(v.tenant, v.voucher_date)
        reversal_date = v.voucher_date
    except ValidationError:
        reversal_date = timezone.localdate()

    reversal = Voucher.objects.create(
        tenant=v.tenant, voucher_type=v.voucher_type, voucher_date=reversal_date,
        narration=f'Reversal of {v.voucher_number}: {reason.strip()}',
        reference_number=v.voucher_number, reversal_of=v, created_by=user, entry_mode=v.entry_mode,
    )
    for l in v.lines.all():
        VoucherLine.objects.create(
            voucher=reversal, line_no=l.line_no, ledger_id=l.ledger_id,
            side=Side.CR if l.side == Side.DR else Side.DR, amount=l.amount,
            cost_centre_id=l.cost_centre_id, narration=l.narration,
            bill_type=l.bill_type, bill_reference=l.bill_reference, bill_due_date=l.bill_due_date,
        )
    refresh_totals(reversal)
    validate_voucher(reversal, business_rules=False)
    _post(reversal, user)

    v.status, v.cancel_reason = VoucherStatus.CANCELLED, reason.strip()
    v.cancelled_by, v.cancelled_at = user, timezone.now()
    v.save(update_fields=['status', 'cancel_reason', 'cancelled_by', 'cancelled_at', 'updated_at'])
    audit(v.tenant, user, 'CANCEL', 'Voucher', v.id, v.voucher_number, reason=reason, reversal=reversal.voucher_number)
    return v, reversal


# ─────────────────────────────────────────────────────────────────────────────
# Cross-Module Integration Services (Customer, Vendor, PO Advance, Invoices)
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def sync_customer_ledger(customer):
    """
    Auto-creates or updates the Sundry Debtor Ledger for a Customer.
    Groups under 'Sundry Debtors' reserved group.
    """
    if not customer.tenant:
        return None

    settings = get_settings(customer.tenant)
    if not settings.is_initialized:
        initialize_finance(customer.tenant, getattr(customer, 'created_by', None))

    debtors_group = AccountGroup.objects.filter(
        tenant=customer.tenant, system_code='SUNDRY_DEBTORS'
    ).first() or AccountGroup.objects.filter(
        tenant=customer.tenant, name__icontains='Debtors'
    ).first()

    if not debtors_group:
        return None

    company_name = getattr(customer, 'company_name', None) or getattr(customer, 'name', 'Customer')
    ledger_name = f"{company_name} (Customer)"
    ledger = Ledger.objects.filter(tenant=customer.tenant, name=ledger_name).first()

    gstin = str(getattr(customer, 'gstin', '') or '')[:15].upper()
    pan = str(getattr(customer, 'pan', '') or '')[:10].upper()
    state = str(getattr(customer, 'state', '') or '')[:100]

    if not ledger:
        ledger = Ledger.objects.create(
            tenant=customer.tenant,
            group=debtors_group,
            name=ledger_name,
            gstin=gstin,
            pan=pan,
            state=state,
            address=f"{getattr(customer, 'address_line1', '') or ''} {getattr(customer, 'city', '') or ''}".strip(),
            is_bill_wise=True,
            credit_days=getattr(customer, 'credit_terms_days', 30) or 30,
        )
    else:
        ledger.name = ledger_name
        ledger.gstin = gstin
        ledger.pan = pan
        ledger.state = state
        ledger.save()

    return ledger


@transaction.atomic
def sync_vendor_ledger(vendor):
    """
    Auto-creates or updates the Sundry Creditor Ledger for a Vendor.
    Groups under 'Sundry Creditors' reserved group.
    """
    if not vendor.tenant:
        return None

    settings = get_settings(vendor.tenant)
    if not settings.is_initialized:
        initialize_finance(vendor.tenant, getattr(vendor, 'created_by', None))

    creditors_group = AccountGroup.objects.filter(
        tenant=vendor.tenant, system_code='SUNDRY_CREDITORS'
    ).first() or AccountGroup.objects.filter(
        tenant=vendor.tenant, name__icontains='Creditors'
    ).first()

    if not creditors_group:
        return None

    vendor_name = getattr(vendor, 'name', None) or getattr(vendor, 'company_name', 'Vendor')
    ledger_name = f"{vendor_name} (Vendor)"
    ledger = Ledger.objects.filter(tenant=vendor.tenant, name=ledger_name).first()

    gstin = str(getattr(vendor, 'gstin', '') or '')[:15].upper()
    pan = str(getattr(vendor, 'pan', '') or '')[:10].upper()

    state = ''
    try:
        primary_addr = vendor.addresses.filter(address_type='BILLING').first() or vendor.addresses.first()
        if primary_addr:
            state = primary_addr.state or ''
    except Exception:
        state = getattr(vendor, 'state', '') or ''

    state = str(state)[:100]

    if not ledger:
        ledger = Ledger.objects.create(
            tenant=vendor.tenant,
            group=creditors_group,
            name=ledger_name,
            gstin=gstin,
            pan=pan,
            state=state,
            address=f"{state}".strip(),
            is_bill_wise=True,
        )
    else:
        ledger.name = ledger_name
        ledger.gstin = gstin
        ledger.pan = pan
        ledger.state = state
        ledger.save()

    return ledger


def sync_all_existing_masters(tenant=None):
    """Syncs all existing Customers and Vendors in DB into Chart of Accounts."""
    from apps.customers.models import Customer
    from apps.vendors.models import Vendor

    cust_qs = Customer.objects.all()
    vend_qs = Vendor.objects.all()

    if tenant:
        cust_qs = cust_qs.filter(tenant=tenant)
        vend_qs = vend_qs.filter(tenant=tenant)

    synced_cust = 0
    synced_vend = 0

    for c in cust_qs:
        try:
            sync_customer_ledger(c)
            synced_cust += 1
        except Exception as e:
            print(f"Failed to sync customer {c}: {e}")

    for v in vend_qs:
        try:
            sync_vendor_ledger(v)
            synced_vend += 1
        except Exception as e:
            print(f"Failed to sync vendor {v}: {e}")

    return synced_cust, synced_vend


@transaction.atomic
def create_po_advance_payment(po, bank_ledger_id, advance_amount, payment_mode='NEFT', reference_number='', user=None):
    """
    Generates a PAYMENT (F5) Advance Voucher for a Purchase Order (e.g. 20% PO Advance).
    Debits Vendor Sundry Creditor with BillType.ADVANCE and credits Bank Account.
    """
    require_initialized(po.tenant)
    vendor_ledger = sync_vendor_ledger(po.vendor)
    if not vendor_ledger:
        fail(f'Could not find or create ledger for vendor {po.vendor.company_name}')

    bank_ledger = Ledger.objects.get(tenant=po.tenant, id=bank_ledger_id)
    adv_amount = money(advance_amount)

    voucher = Voucher.objects.create(
        tenant=po.tenant,
        voucher_type=VoucherType.PAYMENT,
        voucher_date=timezone.localdate(),
        party_ledger=vendor_ledger,
        amount=adv_amount,
        narration=f'PO Advance Payment ({money(po.total_amount)} total) for PO #{po.po_number}',
        reference_number=reference_number or po.po_number,
        payment_mode=payment_mode,
        created_by=user,
        entry_mode='account',
    )

    # Debit line (Vendor - ADVANCE)
    VoucherLine.objects.create(
        voucher=voucher,
        line_no=1,
        ledger=vendor_ledger,
        side=Side.DR,
        amount=adv_amount,
        bill_type=BillType.ADVANCE,
        bill_reference=f'ADV/{po.po_number}',
        narration=f'Advance for PO #{po.po_number}',
    )

    # Credit line (Bank)
    VoucherLine.objects.create(
        voucher=voucher,
        line_no=2,
        ledger=bank_ledger,
        side=Side.CR,
        amount=adv_amount,
        narration=f'Bank payment for PO #{po.po_number} Advance',
    )

    refresh_totals(voucher)
    validate_voucher(voucher)
    return submit_voucher(voucher, user)


@transaction.atomic
def post_sales_invoice_voucher(invoice, user=None):
    """
    Auto-posts a SALES (F8) Voucher when a Sales Invoice is issued.
    Debits Customer Sundry Debtor (NEW_REF) and credits Sales Revenue & Output GST ledgers.
    """
    require_initialized(invoice.tenant)
    customer_ledger = sync_customer_ledger(invoice.customer)
    if not customer_ledger:
        fail(f'Could not find or create ledger for customer {invoice.customer.company_name}')

    settings = get_settings(invoice.tenant)
    sales_ledger = settings.profit_loss_ledger or Ledger.objects.filter(
        tenant=invoice.tenant, kind=LedgerKind.GENERAL, group__nature=Nature.INCOME
    ).first()

    if not sales_ledger:
        fail('No Sales Revenue Ledger found in Chart of Accounts. Configure it in Finance → Settings.')

    subtotal = money(invoice.subtotal_amount or invoice.total_amount)
    tax_total = money(invoice.tax_amount)
    grand_total = money(invoice.grand_total)

    voucher = Voucher.objects.create(
        tenant=invoice.tenant,
        voucher_type=VoucherType.SALES,
        voucher_date=invoice.invoice_date or timezone.localdate(),
        party_ledger=customer_ledger,
        amount=grand_total,
        narration=f'Sales Invoice #{invoice.invoice_number} issued to {invoice.customer.company_name}',
        reference_number=invoice.invoice_number,
        created_by=user,
        entry_mode='invoice',
    )

    line_idx = 1
    # Line 1: Debit Customer (NEW_REF)
    VoucherLine.objects.create(
        voucher=voucher,
        line_no=line_idx,
        ledger=customer_ledger,
        side=Side.DR,
        amount=grand_total,
        bill_type=BillType.NEW_REF,
        bill_reference=invoice.invoice_number,
        bill_due_date=invoice.due_date,
        narration=f'Sales Invoice #{invoice.invoice_number}',
    )
    line_idx += 1

    # Line 2: Credit Sales Revenue
    VoucherLine.objects.create(
        voucher=voucher,
        line_no=line_idx,
        ledger=sales_ledger,
        side=Side.CR,
        amount=subtotal,
        narration=f'Sales Revenue for Inv #{invoice.invoice_number}',
    )
    line_idx += 1

    # Line 3/4: Credit Output GST Ledgers if tax exists
    if tax_total > 0:
        cust_state = (invoice.customer.state or '').lower().strip()
        comp_state = (settings.company_state or '').lower().strip()
        is_intra = (cust_state == comp_state and cust_state != '')

        if is_intra and settings.output_cgst_ledger and settings.output_sgst_ledger:
            half_tax = money(tax_total / 2)
            VoucherLine.objects.create(
                voucher=voucher, line_no=line_idx, ledger=settings.output_cgst_ledger,
                side=Side.CR, amount=half_tax, narration='Output CGST',
            )
            line_idx += 1
            VoucherLine.objects.create(
                voucher=voucher, line_no=line_idx, ledger=settings.output_sgst_ledger,
                side=Side.CR, amount=tax_total - half_tax, narration='Output SGST',
            )
        elif settings.output_igst_ledger:
            VoucherLine.objects.create(
                voucher=voucher, line_no=line_idx, ledger=settings.output_igst_ledger,
                side=Side.CR, amount=tax_total, narration='Output IGST',
            )

    refresh_totals(voucher)
    validate_voucher(voucher)
    return submit_voucher(voucher, user)


@transaction.atomic
def post_purchase_invoice_voucher(vendor_invoice, user=None):
    """
    Auto-posts a PURCHASE (F9) Voucher when a Vendor Bill / GRN is approved.
    Debits Purchase/Inventory & Input GST ledgers, credits Vendor Sundry Creditor (NEW_REF).
    """
    require_initialized(vendor_invoice.tenant)
    vendor_ledger = sync_vendor_ledger(vendor_invoice.vendor)
    if not vendor_ledger:
        fail(f'Could not find or create ledger for vendor {vendor_invoice.vendor.company_name}')

    settings = get_settings(vendor_invoice.tenant)
    purchase_ledger = Ledger.objects.filter(
        tenant=vendor_invoice.tenant, kind=LedgerKind.GENERAL, group__nature=Nature.EXPENSE
    ).first()

    if not purchase_ledger:
        fail('No Purchase/Expense Ledger found in Chart of Accounts.')

    subtotal = money(vendor_invoice.sub_total or vendor_invoice.total_value)
    tax_total = money(vendor_invoice.tax_amount)
    grand_total = money(vendor_invoice.total_value)

    voucher = Voucher.objects.create(
        tenant=vendor_invoice.tenant,
        voucher_type=VoucherType.PURCHASE,
        voucher_date=vendor_invoice.invoice_date or timezone.localdate(),
        party_ledger=vendor_ledger,
        amount=grand_total,
        narration=f'Vendor Bill #{vendor_invoice.invoice_number} approved for {vendor_invoice.vendor.company_name}',
        reference_number=vendor_invoice.invoice_number,
        created_by=user,
        entry_mode='invoice',
    )

    line_idx = 1
    # Line 1: Credit Vendor (NEW_REF)
    VoucherLine.objects.create(
        voucher=voucher,
        line_no=line_idx,
        ledger=vendor_ledger,
        side=Side.CR,
        amount=grand_total,
        bill_type=BillType.NEW_REF,
        bill_reference=vendor_invoice.invoice_number,
        narration=f'Vendor Bill #{vendor_invoice.invoice_number}',
    )
    line_idx += 1

    # Line 2: Debit Purchase / Inventory
    VoucherLine.objects.create(
        voucher=voucher,
        line_no=line_idx,
        ledger=purchase_ledger,
        side=Side.DR,
        amount=subtotal,
        narration=f'Purchase Expense for Bill #{vendor_invoice.invoice_number}',
    )
    line_idx += 1

    # Line 3/4: Debit Input GST Ledgers if tax exists
    if tax_total > 0:
        vend_state = (vendor_invoice.vendor.state or '').lower().strip()
        comp_state = (settings.company_state or '').lower().strip()
        is_intra = (vend_state == comp_state and vend_state != '')

        if is_intra and settings.input_cgst_ledger and settings.input_sgst_ledger:
            half_tax = money(tax_total / 2)
            VoucherLine.objects.create(
                voucher=voucher, line_no=line_idx, ledger=settings.input_cgst_ledger,
                side=Side.DR, amount=half_tax, narration='Input CGST',
            )
            line_idx += 1
            VoucherLine.objects.create(
                voucher=voucher, line_no=line_idx, ledger=settings.input_sgst_ledger,
                side=Side.DR, amount=tax_total - half_tax, narration='Input SGST',
            )
        elif settings.input_igst_ledger:
            VoucherLine.objects.create(
                voucher=voucher, line_no=line_idx, ledger=settings.input_igst_ledger,
                side=Side.DR, amount=tax_total, narration='Input IGST',
            )

    refresh_totals(voucher)
    validate_voucher(voucher)
    return submit_voucher(voucher, user)


