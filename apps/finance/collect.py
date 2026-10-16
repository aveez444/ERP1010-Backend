# apps/finance/collect.py
"""
Smart collections, interest on overdue bills and credit limits.

  overview()        every customer who owes money, ranked by who to chase first, with how they
                    usually pay, the last reminder and any promise to pay
  draft_message()   a friendly / firm / final reminder with the bill list, a UPI payment link and
                    bank details — for e-mail, WhatsApp or SMS
  send()            e-mails it (when e-mail is set up in backend/.env) or returns a WhatsApp /
                    mail-app link for the user to send; every reminder is logged
  interest_*()      interest at the company rate on overdue bills, never charging the same days twice
  credit_check()    what a new sale does to a customer's credit limit (WARN shows it, BLOCK stops it)
"""

import io
import re
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import quote, urlencode

from django.conf import settings as dj_settings
from django.db import transaction
from django.utils import timezone

from . import reports
from .behaviour import describe, payment_behaviour
from .models import AccountGroup, Ledger, LedgerKind, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_p2 import CollectionAction, InterestCharge

ZERO = Decimal('0.00')
TONES = ('friendly', 'firm', 'final')


def _q(v, places='0.01'):
    return Decimal(v).quantize(Decimal(places), rounding=ROUND_HALF_UP)


def _inr(v):
    from .services import inr
    return inr(v)


def suggested_tone(days_overdue, reminders_sent):
    if days_overdue > 45 or reminders_sent >= 2:
        return 'final'
    if days_overdue > 15 or reminders_sent >= 1:
        return 'firm'
    return 'friendly'


# ─────────────────────────────────────────────────────────────────────────────
# Interest on overdue bills
# ─────────────────────────────────────────────────────────────────────────────

def _charged_upto(tenant):
    """{(party_id, bill_reference): last date already charged} — ignoring cancelled interest vouchers."""
    out = {}
    for pid, ref, upto in (InterestCharge.objects.filter(tenant=tenant, voucher__isnull=False)
                           .exclude(voucher__status__in=[VoucherStatus.CANCELLED])
                           .values_list('party_id', 'bill_reference', 'upto_date')):
        key = (str(pid), ref)
        if key not in out or upto > out[key]:
            out[key] = upto
    return out


def interest_preview(tenant, as_of=None, party_id=None, rate=None):
    from .services import get_settings
    as_of = as_of or timezone.localdate()
    rate = Decimal(str(rate if rate not in (None, '') else get_settings(tenant).overdue_interest_rate))
    recv = reports.outstanding(tenant, 'receivable', as_of, party_id)
    charged = _charged_upto(tenant)
    parties = []
    for p in recv['parties']:
        rows = []
        for b in p['bills']:
            if b['days_overdue'] <= 0 or b['bill_reference'].startswith('INT-'):
                continue                                   # no interest on interest
            due = b['due_date'] or b['bill_date']
            start = due + timedelta(days=1)
            last = charged.get((str(p['ledger_id']), b['bill_reference']))
            if last:
                start = max(start, last + timedelta(days=1))
            days = (as_of - start).days + 1
            if days <= 0:
                continue
            amount = _q(b['pending'] * rate / 100 * days / 365, '1')
            if amount < 1:
                continue
            rows.append({'bill_reference': b['bill_reference'], 'due_date': due, 'pending': b['pending'], 'from_date': start,
                         'upto_date': as_of, 'days': days, 'amount': amount})
        if rows:
            parties.append({'ledger_id': p['ledger_id'], 'name': p['name'], 'bills': rows,
                            'total': sum((r['amount'] for r in rows), ZERO)})
    parties.sort(key=lambda p: -p['total'])
    return {'as_of': as_of, 'rate': rate, 'parties': parties, 'total': sum((p['total'] for p in parties), ZERO)}


def interest_ledger(tenant):
    from .services import get_settings
    s = get_settings(tenant)
    if s.interest_ledger_id:
        return s.interest_ledger
    ledger = (Ledger.objects.filter(tenant=tenant, name__iexact='Interest on Late Payments').first()
              or Ledger.objects.filter(tenant=tenant, name__iexact='Interest Received').first())
    if not ledger:
        ledger = Ledger.objects.create(tenant=tenant, name='Interest on Late Payments',
                                       group=AccountGroup.objects.get(tenant=tenant, system_code='INDIRECT_INCOMES'))
    s.interest_ledger = ledger
    s.save(update_fields=['interest_ledger'])
    return ledger


@transaction.atomic
def charge_interest(tenant, user, as_of, party_ids, rate=None):
    """One journal per customer: Dr customer (a new bill 'INT-yyyymmdd'), Cr interest income. Goes through approvals."""
    from rest_framework.exceptions import APIException

    from .schedules import _message
    from .services import audit, fail, refresh_totals, submit_voucher
    preview = interest_preview(tenant, as_of, rate=rate)
    chosen = [p for p in preview['parties'] if str(p['ledger_id']) in {str(x) for x in party_ids}]
    if not chosen:
        fail('Nothing to charge for the chosen customers on this date.')
    income = interest_ledger(tenant)
    results = []
    for p in chosen:
        party = Ledger.objects.get(tenant=tenant, pk=p['ledger_id'])
        ref = f'INT-{as_of:%Y%m%d}'
        n = 1
        while VoucherLine.objects.filter(ledger=party, bill_reference=ref, voucher__tenant=tenant).exists():
            n += 1
            ref = f'INT-{as_of:%Y%m%d}-{n}'
        bills_text = ', '.join(f'{b["bill_reference"]} ({b["days"]} days)' for b in p['bills'][:6])
        v = Voucher.objects.create(
            tenant=tenant, voucher_type=VoucherType.JOURNAL, voucher_date=as_of, created_by=user, entry_mode='journal',
            narration=f'Interest @ {preview["rate"]}% p.a. on overdue bills: {bills_text}'[:500], reference_number=ref)
        bill = {'bill_type': 'NEW_REF', 'bill_reference': ref, 'bill_due_date': as_of + timedelta(days=party.credit_days or 0)} \
            if party.is_bill_wise else {}
        VoucherLine.objects.create(voucher=v, line_no=1, ledger=party, side=Side.DR, amount=p['total'],
                                   narration='Interest on late payment', **bill)
        VoucherLine.objects.create(voucher=v, line_no=2, ledger=income, side=Side.CR, amount=p['total'],
                                   narration=f'Interest — {party.name}')
        refresh_totals(v)
        for b in p['bills']:
            InterestCharge.objects.create(tenant=tenant, party=party, bill_reference=b['bill_reference'], from_date=b['from_date'],
                                          upto_date=b['upto_date'], principal=b['pending'], rate=preview['rate'],
                                          amount=b['amount'], voucher=v, created_by=user)
        status, message = 'DRAFT', ''
        try:
            with transaction.atomic():
                v = submit_voucher(v, user)
            status = v.status
        except APIException as exc:
            message = _message(exc)
        audit(tenant, user, 'INTEREST', 'Voucher', v.id, f'Interest {party.name}', amount=str(p['total']))
        results.append({'party': party.name, 'amount': p['total'], 'voucher_id': str(v.id),
                        'voucher_number': v.voucher_number, 'status': status, 'message': message})
    return results


# ─────────────────────────────────────────────────────────────────────────────
# Credit limits
# ─────────────────────────────────────────────────────────────────────────────

def credit_check(tenant, party, amount=0):
    from .services import get_settings, ledger_balance
    mode = get_settings(tenant).credit_limit_mode
    owed = max(ledger_balance(party), ZERO)
    after = owed + Decimal(str(amount or 0))
    limit = party.credit_limit
    exceeded = bool(limit is not None and after > limit)
    msg = ''
    if exceeded:
        msg = (f'{party.name} would owe {_inr(after)}, above the credit limit of {_inr(limit)} '
               f'(owes {_inr(owed)} today). Collect first, raise the limit, or ask a manager.')
    return {'mode': mode, 'limit': limit, 'owed': owed, 'after': after, 'available': (limit - owed) if limit is not None else None,
            'exceeded': exceeded and mode != 'OFF', 'blocked': exceeded and mode == 'BLOCK', 'message': msg}


# ─────────────────────────────────────────────────────────────────────────────
# Collections overview & reminders
# ─────────────────────────────────────────────────────────────────────────────

def _company(tenant):
    from .services import get_settings
    s = get_settings(tenant)
    bank = (Ledger.objects.filter(tenant=tenant, kind=LedgerKind.BANK, is_active=True).exclude(account_number='')
            .order_by('name').first())
    return s, bank


def upi_link(tenant, amount, note):
    s, _ = _company(tenant)
    if not s.upi_id:
        return ''
    params = {'pa': s.upi_id, 'pn': (s.upi_name or s.legal_name or tenant.company_name)[:40], 'am': f'{Decimal(amount):.2f}',
              'cu': 'INR', 'tn': note[:60]}
    return 'upi://pay?' + urlencode(params, quote_via=quote)


def qr_png(data):
    import qrcode
    img = qrcode.make(data, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def overview(tenant, as_of=None):
    as_of = as_of or timezone.localdate()
    recv = reports.outstanding(tenant, 'receivable', as_of)
    beh = payment_behaviour(tenant, 'receivable')
    interest = {str(p['ledger_id']): p['total'] for p in interest_preview(tenant, as_of)['parties']}
    ledgers = {str(l.id): l for l in Ledger.objects.filter(tenant=tenant, kind=LedgerKind.CUSTOMER)}
    actions = defaultdict(list)
    for a in CollectionAction.objects.filter(tenant=tenant, created_at__date__gte=as_of - timedelta(days=120)).select_related('created_by'):
        actions[str(a.party_id)].append(a)

    rows = []
    for p in recv['parties']:
        pid = str(p['ledger_id'])
        led = ledgers.get(pid)
        overdue_bills = [b for b in p['bills'] if b['days_overdue'] > 0]
        oldest = max((b['days_overdue'] for b in overdue_bills), default=0)
        acts = actions.get(pid, [])
        last = acts[0] if acts else None
        sent = sum(1 for a in acts if a.channel in ('EMAIL', 'WHATSAPP', 'SMS', 'LETTER'))
        promise = next((a.promise_date for a in acts if a.promise_date), None)
        b = beh.get(led.id) if led else None
        overdue = Decimal(p['overdue'])
        # Who to chase first: money × how late × how unreliable they usually are
        reliability = Decimal(str(1 + max(b['avg_delay'], 0) / 30)) if b else Decimal('1.3')
        score = float(overdue * (1 + Decimal(oldest) / 30) * reliability)
        broken = bool(promise and promise < as_of)
        rows.append({
            'ledger_id': pid, 'name': p['name'], 'phone': p['phone'], 'email': p['email'],
            'contact_person': led.contact_person if led else '', 'total': p['total'], 'overdue': p['overdue'],
            'oldest_days': oldest, 'bills': p['bills'], 'overdue_bills': len(overdue_bills),
            'behaviour': b, 'behaviour_text': describe(b), 'interest_accrued': interest.get(pid, ZERO),
            'credit_limit': led.credit_limit if led else None,
            'limit_used_pct': round(float(Decimal(p['total']) / led.credit_limit * 100)) if led and led.credit_limit else None,
            'last_action': {'channel': last.get_channel_display(), 'tone': last.tone, 'at': last.created_at,
                            'by': (last.created_by.get_full_name() or last.created_by.username) if last.created_by else ''} if last else None,
            'reminders_sent': sent, 'promise_date': promise, 'promise_broken': broken,
            'suggested_tone': suggested_tone(oldest, sent), 'priority': round(score),
        })
    rows.sort(key=lambda r: (-(r['priority'] + (10 ** 9 if r['promise_broken'] else 0)), -float(r['total'])))
    total_overdue = sum((Decimal(r['overdue']) for r in rows), ZERO)
    return {
        'as_of': as_of, 'summary': recv['summary'], 'customers': rows, 'total_overdue': total_overdue,
        'interest_accrued': sum(interest.values(), ZERO),
        'reminders_this_month': CollectionAction.objects.filter(tenant=tenant, created_at__date__gte=as_of.replace(day=1)).count(),
        'broken_promises': sum(1 for r in rows if r['promise_broken']),
        'email_ready': email_ready(), 'upi_ready': bool(_company(tenant)[0].upi_id),
    }


def email_ready():
    return bool(getattr(dj_settings, 'EMAIL_HOST_USER', '') and getattr(dj_settings, 'EMAIL_HOST', ''))


def draft_message(tenant, party, tone='friendly', channel='WHATSAPP', as_of=None):
    as_of = as_of or timezone.localdate()
    s, bank = _company(tenant)
    recv = reports.outstanding(tenant, 'receivable', as_of, party.id)
    p = recv['parties'][0] if recv['parties'] else None
    if not p:
        return {'subject': '', 'text': '', 'amount': ZERO, 'bills': [], 'upi_link': ''}
    bills = [b for b in p['bills'] if b['days_overdue'] > 0] or p['bills']
    amount = sum((b['pending'] for b in bills), ZERO)
    company = s.legal_name or tenant.company_name
    greet = f'Dear {party.contact_person or party.name},'
    lines = '\n'.join(f'  • {b["bill_reference"]} dated {b["bill_date"]:%d %b %Y} — {_inr(b["pending"])}'
                      + (f' ({b["days_overdue"]} days overdue)' if b['days_overdue'] > 0 else '') for b in bills[:12])
    oldest = max((b['days_overdue'] for b in bills), default=0)
    link = upi_link(tenant, amount, f'{company} dues {party.name}'[:60])
    pay = []
    if link:
        pay.append(f'Pay instantly by UPI to {s.upi_id} (amount {_inr(amount)}).')
    if bank:
        pay.append(f'Bank transfer: {bank.bank_name or bank.name}, A/c {bank.account_number}, IFSC {bank.ifsc}.')
    pay_text = '\n'.join(pay)
    rate = s.overdue_interest_rate
    if tone == 'friendly':
        body = (f'{greet}\n\nA friendly reminder that {_inr(amount)} is due from you:\n{lines}\n\n{pay_text}\n\n'
                f'If you have already paid, please ignore this message and share the payment reference. Thank you!\n\n— {company}')
        subject = f'Payment reminder — {_inr(amount)} due to {company}'
    elif tone == 'firm':
        by = as_of + timedelta(days=7)
        body = (f'{greet}\n\nOur records show {_inr(amount)} outstanding, the oldest bill now {oldest} days overdue:\n{lines}\n\n'
                f'Please arrange payment by {by:%d %b %Y}.\n{pay_text}\n\nFor any query on these bills, reply to this message.\n\n— {company}')
        subject = f'Overdue: {_inr(amount)} — please pay by {by:%d %b %Y}'
    else:
        accrued = sum((pp['total'] for pp in interest_preview(tenant, as_of, party.id)['parties']), ZERO)
        body = (f'{greet}\n\nDespite earlier reminders, {_inr(amount)} remains unpaid:\n{lines}\n\n'
                f'As per our terms, interest at {rate}% a year applies to overdue bills'
                + (f' ({_inr(accrued)} so far)' if accrued else '') + '. Please clear the dues within 3 days to avoid '
                f'interest being charged and supplies being put on hold.\n{pay_text}\n\n— {company}')
        subject = f'Final reminder — {_inr(amount)} overdue'
    if channel in ('WHATSAPP', 'SMS'):
        body = body.replace('\n\n', '\n')
    return {'subject': subject, 'text': body, 'amount': amount, 'bills': [b['bill_reference'] for b in bills], 'upi_link': link,
            'phone': party.phone, 'email': party.email}


def whatsapp_link(phone, text):
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) == 10:
        digits = '91' + digits
    return f'https://wa.me/{digits}?text={quote(text)}' if digits else f'https://wa.me/?text={quote(text)}'


def log_action(tenant, user, party, channel, tone='', message='', amount=0, bills=None, promise_date=None, status='LOGGED'):
    return CollectionAction.objects.create(tenant=tenant, party=party, channel=channel, tone=tone, message=message[:5000],
                                           amount=Decimal(str(amount or 0)), bills=bills or [], promise_date=promise_date,
                                           status=status, created_by=user)


def send(tenant, user, party, channel, tone, text, subject='', promise_date=None):
    """E-mail is sent from the server when configured; WhatsApp / mail-app links are returned for the user to press Send."""
    from django.core.mail import EmailMessage
    draft = draft_message(tenant, party, tone, channel)
    out = {'status': 'LOGGED', 'link': None, 'message': ''}
    if channel == 'EMAIL':
        if not party.email:
            out['message'] = f'{party.name} has no e-mail address on its ledger.'
        elif email_ready():
            try:
                EmailMessage(subject or draft['subject'], text, to=[party.email]).send(fail_silently=False)
                out['status'], out['message'] = 'SENT', f'E-mailed to {party.email}.'
            except Exception as exc:                         # SMTP errors are shown, and the reminder is still logged
                out['status'], out['message'] = 'FAILED', f'Could not send the e-mail: {exc}'
        else:
            out['link'] = f'mailto:{party.email}?subject={quote(subject or draft["subject"])}&body={quote(text)}'
            out['message'] = 'Opens in your e-mail app — press Send there.'
    elif channel == 'WHATSAPP':
        out['link'] = whatsapp_link(party.phone, text)
        out['message'] = 'Opens WhatsApp with the message ready — press Send there.'
    action = log_action(tenant, user, party, channel, tone, text, draft['amount'], draft['bills'], promise_date, out['status'])
    out['action_id'] = str(action.id)
    return out
