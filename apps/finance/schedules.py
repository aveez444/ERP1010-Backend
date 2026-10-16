# apps/finance/schedules.py
"""
Recurring vouchers and automatic reversals.

  run_due(tenant)   creates every recurring voucher that has fallen due (catching up missed
                    months), then posts the reversal of every accrual whose reverse date has come.
  maybe_run(tenant) the same, at most once an hour — called when the dashboard opens, and by
                    `manage.py run_finance_schedules` for Windows Task Scheduler.

Generated vouchers go through submit_voucher(), so approvals, period locks and limits
apply exactly as if a person had typed them.
"""

import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from .models import Ledger, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_ext import Frequency, RecurringRun, RecurringVoucher

STEP_MONTHS = {Frequency.MONTHLY: 1, Frequency.QUARTERLY: 3, Frequency.HALF_YEARLY: 6, Frequency.YEARLY: 12}


def _day(year, month, day_of_month):
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day_of_month if day_of_month != 31 else last, last))


def next_date(schedule, after):
    """The run date following `after`."""
    if schedule.frequency == Frequency.WEEKLY:
        return after + timedelta(days=7)
    step = STEP_MONTHS[schedule.frequency]
    m = after.month - 1 + step
    return _day(after.year + m // 12, m % 12 + 1, schedule.day_of_month)


def first_date(frequency, day_of_month, start):
    if frequency == Frequency.WEEKLY:
        return start
    d = _day(start.year, start.month, day_of_month)
    if d < start:
        m = start.month
        d = _day(start.year + m // 12, m % 12 + 1, day_of_month)
    return d


def month_after(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def _message(exc):
    detail = getattr(exc, 'detail', None)
    if isinstance(detail, dict):
        detail = detail.get('detail') or next(iter(detail.values()), '')
    if isinstance(detail, list):
        detail = detail[0] if detail else ''
    return str(detail or exc)[:300]


def validate_lines(tenant, lines):
    from .services import fail, money
    if len(lines) < 2:
        fail('A recurring entry needs at least one debit and one credit line.')
    dr = sum((money(l.get('amount')) for l in lines if l.get('side') == 'DR'), Decimal('0'))
    cr = sum((money(l.get('amount')) for l in lines if l.get('side') == 'CR'), Decimal('0'))
    if dr != cr or dr == 0:
        fail(f'Debits (₹{dr:,.2f}) and credits (₹{cr:,.2f}) must be equal and above zero.')
    ids = {str(l.get('ledger')) for l in lines}
    found = set(str(i) for i in Ledger.objects.filter(tenant=tenant, id__in=ids).values_list('id', flat=True))
    if ids - found:
        fail('One of the ledgers no longer exists.')


@transaction.atomic
def create_from_voucher(voucher, user, name, frequency, day_of_month, start_date, end_date=None,
                        auto_post=True, reverse_next_period=False):
    lines = [{'ledger': str(l.ledger_id), 'side': l.side, 'amount': str(l.amount),
              'cost_centre': str(l.cost_centre_id) if l.cost_centre_id else None, 'narration': l.narration,
              'bill_type': 'ON_ACCOUNT' if l.ledger.is_bill_wise else ''}
             for l in voucher.lines.select_related('ledger')]
    return RecurringVoucher.objects.create(
        tenant=voucher.tenant, name=name or f'{voucher.get_voucher_type_display()} — {voucher.narration[:60] or voucher.voucher_number}',
        voucher_type=voucher.voucher_type, frequency=frequency, day_of_month=day_of_month,
        start_date=start_date, end_date=end_date, next_run_date=first_date(frequency, day_of_month, start_date),
        narration=voucher.narration, lines=lines, auto_post=auto_post, reverse_next_period=reverse_next_period,
        source_voucher=voucher, created_by=user,
    )


def _generate(schedule, run_date):
    """Creates (and if auto_post, submits) one voucher. Returns the RecurringRun."""
    from .services import refresh_totals, submit_voucher
    v = Voucher.objects.create(
        tenant=schedule.tenant, voucher_type=schedule.voucher_type, voucher_date=run_date,
        narration=(schedule.narration or schedule.name) + f' ({run_date:%b %Y})',
        reference_number=f'AUTO-{run_date:%Y%m%d}', created_by=schedule.created_by, recurring=schedule,
        entry_mode='journal', payment_mode='OTHER' if schedule.voucher_type in (VoucherType.PAYMENT, VoucherType.RECEIPT) else '',
        auto_reverse_date=month_after(run_date) if schedule.reverse_next_period else None,
    )
    for i, l in enumerate(schedule.lines, start=1):
        VoucherLine.objects.create(voucher=v, line_no=i, ledger_id=l['ledger'], side=l['side'], amount=Decimal(str(l['amount'])),
                                   cost_centre_id=l.get('cost_centre') or None, narration=l.get('narration') or '',
                                   bill_type=l.get('bill_type') or '')
    refresh_totals(v)
    status, message = 'DRAFT', 'Created as a draft for checking.'
    if schedule.auto_post:
        try:
            with transaction.atomic():
                v = submit_voucher(v, schedule.created_by)
            status = v.status
            message = f'Posted {v.voucher_number}.' if v.status == VoucherStatus.POSTED else 'Waiting for approval.'
        except (ValidationError, PermissionDenied, APIException) as exc:
            status, message = 'FAILED', f'Left as a draft: {_message(exc)}'
    return RecurringRun.objects.create(tenant=schedule.tenant, schedule=schedule, run_date=run_date, voucher=v,
                                       status=status, message=message)


def run_schedule(schedule, today):
    runs = []
    guard = 0
    while schedule.is_active and schedule.next_run_date <= today and guard < 36:
        if schedule.end_date and schedule.next_run_date > schedule.end_date:
            schedule.is_active = False
            break
        runs.append(_generate(schedule, schedule.next_run_date))
        schedule.last_run_date = schedule.next_run_date
        schedule.run_count += 1
        schedule.next_run_date = next_date(schedule, schedule.next_run_date)
        guard += 1
    if schedule.end_date and schedule.next_run_date > schedule.end_date:
        schedule.is_active = False
    schedule.save(update_fields=['last_run_date', 'run_count', 'next_run_date', 'is_active'])
    return runs


@transaction.atomic
def post_auto_reversal(voucher, user=None):
    """Mirror-image journal dated voucher.auto_reverse_date. The original stays POSTED (this is not a cancellation)."""
    from .services import _post, audit, refresh_totals, validate_voucher
    has_cash = voucher.lines.filter(ledger__kind__in=['CASH', 'BANK']).exists()
    rev = Voucher.objects.create(
        tenant=voucher.tenant, voucher_type=voucher.voucher_type if has_cash else VoucherType.JOURNAL,
        voucher_date=voucher.auto_reverse_date, auto_reverse_of=voucher, created_by=user or voucher.created_by,
        narration=f'Automatic reversal of {voucher.voucher_number} (accrual / provision)', reference_number=voucher.voucher_number,
        entry_mode='journal', currency_id=voucher.currency_id, exchange_rate=voucher.exchange_rate,
    )
    for l in voucher.lines.all():
        VoucherLine.objects.create(voucher=rev, line_no=l.line_no, ledger_id=l.ledger_id,
                                   side=Side.CR if l.side == Side.DR else Side.DR, amount=l.amount,
                                   cost_centre_id=l.cost_centre_id, narration=l.narration,
                                   bill_type='ON_ACCOUNT' if l.bill_type else '', fc_amount=l.fc_amount)
    refresh_totals(rev)
    validate_voucher(rev, business_rules=False)
    _post(rev, user or voucher.created_by)
    audit(voucher.tenant, user, 'REVERSE', 'Voucher', voucher.id, voucher.voucher_number, reversal=rev.voucher_number)
    return rev


def due_reversals(tenant, today):
    return (Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, auto_reverse_date__isnull=False,
                                   auto_reverse_date__lte=today, auto_reversals__isnull=True))


def run_due(tenant, today=None, user=None):
    from .services import get_settings
    today = today or timezone.localdate()
    result = {'generated': [], 'reversed': [], 'failed': []}
    for schedule in RecurringVoucher.objects.filter(tenant=tenant, is_active=True, next_run_date__lte=today):
        for run in run_schedule(schedule, today):
            (result['failed'] if run.status == 'FAILED' else result['generated']).append(
                {'schedule': schedule.name, 'date': run.run_date, 'status': run.status, 'message': run.message,
                 'voucher_id': str(run.voucher_id) if run.voucher_id else None})
    for v in due_reversals(tenant, today):
        try:
            rev = post_auto_reversal(v, user)
            result['reversed'].append({'voucher': v.voucher_number, 'reversal': rev.voucher_number, 'voucher_id': str(rev.id)})
        except (ValidationError, PermissionDenied, APIException) as exc:
            result['failed'].append({'schedule': f'Reversal of {v.voucher_number}', 'date': v.auto_reverse_date,
                                     'status': 'FAILED', 'message': _message(exc), 'voucher_id': str(v.id)})
    settings = get_settings(tenant)
    settings.last_schedule_run = timezone.now()
    settings.save(update_fields=['last_schedule_run'])
    return result


def maybe_run(tenant):
    from .services import get_settings
    settings = get_settings(tenant)
    if not settings.is_initialized:
        return None
    if settings.last_schedule_run and timezone.now() - settings.last_schedule_run < timedelta(hours=1):
        return None
    return run_due(tenant)


def upcoming(tenant, days=45):
    """Schedules and reversals due in the next `days` days — for the dashboard and the Recurring page."""
    today = timezone.localdate()
    until = today + timedelta(days=days)
    items = []
    for s in RecurringVoucher.objects.filter(tenant=tenant, is_active=True, next_run_date__lte=until):
        d, n = s.next_run_date, 0
        amount = sum((Decimal(str(l['amount'])) for l in s.lines if l['side'] == 'DR'), Decimal('0'))
        while d <= until and n < 10 and (not s.end_date or d <= s.end_date):
            items.append({'date': d, 'kind': 'recurring', 'name': s.name, 'voucher_type': s.voucher_type, 'amount': amount,
                          'id': str(s.id)})
            d, n = next_date(s, d), n + 1
    for v in Voucher.objects.filter(tenant=tenant, status=VoucherStatus.POSTED, auto_reverse_date__isnull=False,
                                    auto_reverse_date__lte=until, auto_reversals__isnull=True):
        items.append({'date': v.auto_reverse_date, 'kind': 'reversal', 'name': f'Reverse {v.voucher_number}',
                      'voucher_type': 'JOURNAL', 'amount': v.amount, 'id': str(v.id)})
    return sorted(items, key=lambda i: i['date'])
