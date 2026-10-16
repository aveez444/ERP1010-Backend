# apps/finance/cheques.py
"""
Cheque printing and the cheque register.

  amount_in_words()   ₹1,23,456.70 → "Rupees One Lakh Twenty Three Thousand Four Hundred Fifty Six and Seventy Paise Only"
  layout_for()        where each field sits on this bank's leaf (mm from the top-left); CTS-2010 defaults
  issue()             record a leaf against a payment voucher (next unused number from the cheque book)
  print_data()        everything the browser needs to print the cheque at the right positions
  positive_pay_csv()  the file many banks ask for, so only cheques you really issued get paid
"""

import csv
import io
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from .models import LedgerKind, Side, Voucher, VoucherStatus, VoucherType
from .models_p3 import Cheque, ChequeBook, ChequeLayout

ONES = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine', 'Ten', 'Eleven', 'Twelve',
        'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
TENS = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety']


def _two(n):
    return ONES[n] if n < 20 else (TENS[n // 10] + (' ' + ONES[n % 10] if n % 10 else ''))


def _three(n):
    h, rest = divmod(n, 100)
    parts = []
    if h:
        parts.append(ONES[h] + ' Hundred')
    if rest:
        parts.append(_two(rest))
    return ' '.join(parts)


def number_in_words(n):
    """Indian system: crore, lakh, thousand."""
    if n == 0:
        return 'Zero'
    parts = []
    crore, n = divmod(n, 10_000_000)
    lakh, n = divmod(n, 100_000)
    thousand, n = divmod(n, 1000)
    if crore:
        parts.append(number_in_words(crore) + ' Crore')
    if lakh:
        parts.append(_two(lakh) + ' Lakh')
    if thousand:
        parts.append(_two(thousand) + ' Thousand')
    if n:
        parts.append(_three(n))
    return ' '.join(parts)


def amount_in_words(amount):
    amount = Decimal(str(amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    rupees = int(amount)
    paise = int((amount - rupees) * 100)
    text = 'Rupees ' + number_in_words(rupees)
    if paise:
        text += f' and {_two(paise)} Paise'
    return text + ' Only'


# Standard CTS-2010 leaf (203 × 92 mm). Positions are the usual ones; a test print lets you fine-tune.
DEFAULT_FIELDS = {
    'date':     {'x': 155, 'y': 8, 'box_mm': 5.2, 'label': 'Date (DDMMYYYY boxes)'},
    'payee':    {'x': 22, 'y': 21, 'w': 150, 'label': 'Pay'},
    'words1':   {'x': 32, 'y': 29.5, 'w': 135, 'label': 'Rupees (line 1)'},
    'words2':   {'x': 10, 'y': 37.5, 'w': 140, 'label': 'Rupees (line 2)'},
    'amount':   {'x': 160, 'y': 36, 'label': '₹ figures'},
    'ac_payee': {'x': 12, 'y': 6, 'label': 'A/c Payee crossing'},
    'signatory': {'x': 150, 'y': 64, 'label': 'For company name (above signature)'},
}


def layout_for(bank_ledger):
    lay = ChequeLayout.objects.filter(bank_ledger=bank_ledger).first()
    fields = {**DEFAULT_FIELDS, **((lay.fields if lay else None) or {})}
    return {'width_mm': float(lay.width_mm) if lay else 203.0, 'height_mm': float(lay.height_mm) if lay else 92.0,
            'font_size': lay.font_size if lay else 12, 'print_ac_payee': lay.print_ac_payee if lay else True,
            'fields': fields, 'saved': bool(lay)}


def save_layout(tenant, bank_ledger, data):
    lay, _ = ChequeLayout.objects.get_or_create(tenant=tenant, bank_ledger=bank_ledger)
    fields = {}
    for key, default in DEFAULT_FIELDS.items():
        f = (data.get('fields') or {}).get(key) or {}
        fields[key] = {k: float(f.get(k, v)) if k != 'label' else default['label'] for k, v in default.items()}
    lay.fields = fields
    lay.width_mm = Decimal(str(data.get('width_mm') or 203))
    lay.height_mm = Decimal(str(data.get('height_mm') or 92))
    lay.font_size = int(data.get('font_size') or 12)
    lay.print_ac_payee = bool(data.get('print_ac_payee', True))
    lay.save()
    return layout_for(bank_ledger)


def split_words(text, first_line_chars=60):
    """Breaks the amount in words at a word boundary so it fits the two printed lines."""
    if len(text) <= first_line_chars:
        return text, ''
    cut = text.rfind(' ', 0, first_line_chars)
    return text[:cut], text[cut + 1:]


# ─────────────────────────────────────────────────────────────────────────────
# Cheque register
# ─────────────────────────────────────────────────────────────────────────────

def next_number(tenant, bank_ledger):
    used = set(Cheque.objects.filter(tenant=tenant, bank_ledger=bank_ledger).values_list('number', flat=True))
    for book in ChequeBook.objects.filter(tenant=tenant, bank_ledger=bank_ledger, is_active=True).order_by('first_number'):
        for n in range(book.first_number, book.last_number + 1):
            s = str(n).zfill(book.digits)
            if s not in used:
                return s, book
    return None, None


def books_status(tenant, bank_ledger):
    used = set(Cheque.objects.filter(tenant=tenant, bank_ledger=bank_ledger).values_list('number', flat=True))
    out = []
    for b in ChequeBook.objects.filter(tenant=tenant, bank_ledger=bank_ledger):
        nums = [str(n).zfill(b.digits) for n in range(b.first_number, b.last_number + 1)]
        left = sum(1 for n in nums if n not in used)
        out.append({'id': str(b.id), 'first': nums[0], 'last': nums[-1], 'leaves': len(nums), 'left': left,
                    'is_active': b.is_active, 'received_on': b.received_on})
    return out


def payment_details(voucher):
    """(bank ledger, payee, amount) for a payment voucher paid by a bank."""
    lines = list(voucher.lines.select_related('ledger'))
    bank = next((l for l in lines if l.side == Side.CR and l.ledger.kind == LedgerKind.BANK), None)
    if not bank:
        return None, '', Decimal('0')
    payee = voucher.party_ledger.name if voucher.party_ledger_id else next(
        (l.ledger.name for l in lines if l.side == Side.DR), '')
    return bank.ledger, payee, bank.amount


@transaction.atomic
def issue(voucher, user, number=None, payee=None, cheque_date=None):
    from .services import audit, fail
    if voucher.voucher_type not in (VoucherType.PAYMENT, VoucherType.CONTRA):
        fail('Cheques are written from Payment (or Contra) vouchers.')
    if voucher.status in (VoucherStatus.CANCELLED, VoucherStatus.REJECTED):
        fail('This voucher is cancelled or rejected.')
    bank, default_payee, amount = payment_details(voucher)
    if not bank:
        fail('This voucher is not paid from a bank ledger.')
    if Cheque.objects.filter(voucher=voucher, status__in=['ISSUED', 'PRINTED', 'CLEARED']).exists():
        fail('A cheque is already recorded for this voucher. Cancel it first to write a new one.')
    book = None
    if number:
        number = str(number).strip()
        if Cheque.objects.filter(tenant=voucher.tenant, bank_ledger=bank, number=number).exists():
            fail(f'Cheque {number} of {bank.name} is already in the register.')
    else:
        number, book = next_number(voucher.tenant, bank)
        if not number:
            fail(f'No unused cheque leaves for {bank.name}. Add the new cheque book in Cheques → Cheque books.')
    c = Cheque.objects.create(tenant=voucher.tenant, bank_ledger=bank, book=book, number=number,
                              cheque_date=cheque_date or voucher.instrument_date or voucher.voucher_date,
                              payee=(payee or default_payee)[:150], amount=amount, voucher=voucher, created_by=user)
    if not voucher.instrument_number:
        Voucher.objects.filter(pk=voucher.pk).update(instrument_number=number, payment_mode='CHEQUE',
                                                     instrument_date=c.cheque_date)
    audit(voucher.tenant, user, 'ISSUE', 'Cheque', c.id, f'{bank.name} cheque {number}', voucher=voucher.voucher_number or 'draft',
          amount=str(amount))
    return c


def print_data(cheque, company_name=''):
    words = amount_in_words(cheque.amount)
    w1, w2 = split_words(words)
    d = cheque.cheque_date or timezone.localdate()
    return {
        'id': str(cheque.id), 'number': cheque.number, 'bank': cheque.bank_ledger.name, 'payee': cheque.payee,
        'amount': f'{cheque.amount:,.2f}', 'amount_figures': f'**{_indian(cheque.amount)}/-', 'words': words,
        'words1': w1, 'words2': w2, 'date_digits': d.strftime('%d%m%Y'), 'date': d, 'company': company_name,
        'layout': layout_for(cheque.bank_ledger), 'status': cheque.status, 'print_count': cheque.print_count,
    }


def _indian(amount):
    from .services import inr
    return inr(amount).replace('₹', '')


def mark_printed(cheque, user):
    from .services import audit
    cheque.print_count += 1
    if cheque.status == 'ISSUED':
        cheque.status = 'PRINTED'
    cheque.save(update_fields=['print_count', 'status'])
    audit(cheque.tenant, user, 'PRINT', 'Cheque', cheque.id, f'Cheque {cheque.number}', times=cheque.print_count)
    return cheque


@transaction.atomic
def cancel(cheque, user, reason, spoilt=False):
    from .services import audit, fail
    if cheque.status in ('CANCELLED', 'SPOILT'):
        fail('This cheque is already cancelled.')
    if cheque.status == 'CLEARED':
        fail('This cheque has cleared the bank and cannot be cancelled. Cancel the payment voucher instead.')
    if not (reason or '').strip():
        fail('Give a reason (e.g. "printed wrongly", "lost").')
    cheque.status = 'SPOILT' if spoilt else 'CANCELLED'
    cheque.note = reason.strip()[:200]
    cheque.save(update_fields=['status', 'note'])
    audit(cheque.tenant, user, 'CANCEL', 'Cheque', cheque.id, f'Cheque {cheque.number}', reason=reason)
    return cheque


@transaction.atomic
def record_spoilt(tenant, bank_ledger, number, user, reason):
    from .services import audit, fail
    if Cheque.objects.filter(tenant=tenant, bank_ledger=bank_ledger, number=number).exists():
        fail(f'Cheque {number} is already in the register.')
    c = Cheque.objects.create(tenant=tenant, bank_ledger=bank_ledger, number=number, status='SPOILT',
                              note=(reason or 'Spoilt leaf')[:200], created_by=user)
    audit(tenant, user, 'SPOIL', 'Cheque', c.id, f'Cheque {number}', reason=reason)
    return c


def refresh_cleared(tenant):
    """Marks cheques CLEARED once their payment entry has a bank date (from reconciliation)."""
    from .models_ext import BankClearing
    open_ = Cheque.objects.filter(tenant=tenant, status__in=['ISSUED', 'PRINTED'], voucher__status=VoucherStatus.POSTED)
    cleared = set(BankClearing.objects.filter(tenant=tenant, ledger_entry__voucher__in=open_.values('voucher'))
                  .values_list('ledger_entry__voucher_id', flat=True))
    return open_.filter(voucher_id__in=cleared).update(status='CLEARED')


def register(tenant, bank_ledger=None, status=None, from_date=None, to_date=None):
    refresh_cleared(tenant)
    qs = Cheque.objects.filter(tenant=tenant).select_related('bank_ledger', 'voucher')
    if bank_ledger:
        qs = qs.filter(bank_ledger=bank_ledger)
    if status:
        qs = qs.filter(status__in=status.split(','))
    if from_date:
        qs = qs.filter(cheque_date__gte=from_date)
    if to_date:
        qs = qs.filter(cheque_date__lte=to_date)
    today = timezone.localdate()
    return [{
        'id': str(c.id), 'bank': c.bank_ledger.name, 'bank_id': str(c.bank_ledger_id), 'number': c.number,
        'cheque_date': c.cheque_date, 'payee': c.payee, 'amount': c.amount, 'status': c.status,
        'status_label': c.get_status_display(), 'note': c.note, 'print_count': c.print_count,
        'voucher_id': str(c.voucher_id) if c.voucher_id else None,
        'voucher_number': c.voucher.voucher_number if c.voucher else '',
        'voucher_status': c.voucher.status if c.voucher else '',
        'stale': bool(c.cheque_date and c.status in ('ISSUED', 'PRINTED') and (today - c.cheque_date).days > 90),
    } for c in qs.order_by('-cheque_date', '-number')[:500]]


def positive_pay_csv(tenant, bank_ledger, from_date, to_date):
    rows = Cheque.objects.filter(tenant=tenant, bank_ledger=bank_ledger, status__in=['ISSUED', 'PRINTED'],
                                 cheque_date__gte=from_date, cheque_date__lte=to_date).order_by('number')
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Account Number', 'Cheque Number', 'Cheque Date', 'Amount', 'Payee Name'])
    for c in rows:
        w.writerow([bank_ledger.account_number, c.number, c.cheque_date.strftime('%d/%m/%Y') if c.cheque_date else '',
                    f'{c.amount:.2f}', c.payee])
    return buf.getvalue(), rows.count()
