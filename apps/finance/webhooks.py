# apps/finance/webhooks.py
"""
Webhooks: tell another program the moment something happens in the books.

  emit(tenant, 'voucher.posted', voucher=v)   called by the posting service; queues one delivery per
                                              matching webhook, sent after the transaction commits
  deliver()      POSTs the JSON with an HMAC-SHA256 signature the receiver can check
  retry_due()    hourly housekeeping re-sends failed deliveries with growing gaps (1 min … 24 h)

Signature: X-ApoCorp-Signature = "sha256=" + HMAC_SHA256(secret, f"{timestamp}.{body}")
"""

import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta

from django.db import close_old_connections, transaction
from django.utils import timezone

from .models_p3 import Webhook, WebhookDelivery

EVENTS = {
    'voucher.posted':            'A voucher is posted to the books',
    'voucher.awaiting_approval': 'A voucher is submitted and waits for approval',
    'voucher.rejected':          'An approver rejects a voucher',
    'voucher.cancelled':         'A posted voucher is cancelled (a reversal is posted)',
    'ledger.created':            'A ledger (party, bank, expense …) is created',
    'ledger.updated':            'A ledger is changed — e.g. a supplier bank account',
    'bank.statement_imported':   'A bank statement is imported (by hand or from a bank feed)',
    'einvoice.generated':        'An IRN is generated for an invoice',
    'payment_batch.created':     'A supplier payment batch creates its payment vouchers',
    'test':                      'Sent when you press "Send test"',
}
RETRY_MINUTES = [1, 5, 30, 120, 360, 1440, 1440]
MAX_ATTEMPTS = len(RETRY_MINUTES) + 1


def new_secret():
    return 'whsec_' + secrets.token_hex(24)


def _voucher_data(v):
    return {
        'id': str(v.id), 'voucher_type': v.voucher_type, 'voucher_number': v.voucher_number, 'voucher_date': v.voucher_date.isoformat(),
        'status': v.status, 'amount': str(v.amount), 'party': v.party_ledger.name if v.party_ledger_id else None,
        'party_id': str(v.party_ledger_id) if v.party_ledger_id else None, 'reference_number': v.reference_number,
        'narration': v.narration, 'branch': v.branch.code if v.branch_id else None,
        'lines': [{'ledger_id': str(l.ledger_id), 'ledger': l.ledger.name, 'side': l.side, 'amount': str(l.amount),
                   'bill_reference': l.bill_reference or None} for l in v.lines.select_related('ledger')],
    }


def build_payload(tenant, event, voucher=None, reversal=None, ledger=None, **extra):
    data = dict(extra)
    if voucher is not None:
        data['voucher'] = _voucher_data(voucher)
    if reversal is not None:
        data['reversal'] = {'id': str(reversal.id), 'voucher_number': reversal.voucher_number}
    if ledger is not None:
        data['ledger'] = {'id': str(ledger.id), 'name': ledger.name, 'code': ledger.code, 'kind': ledger.kind,
                          'gstin': ledger.gstin, 'group': ledger.group.name}
    return {'event': event, 'company': tenant.subdomain, 'occurred_at': timezone.now().isoformat(), 'data': data}


def emit(tenant, event, **objs):
    hooks = [h for h in Webhook.objects.filter(tenant=tenant, is_active=True) if event in h.events or '*' in h.events]
    if not hooks:
        return []
    payload = build_payload(tenant, event, **objs)
    now = timezone.now()
    rows = WebhookDelivery.objects.bulk_create([
        WebhookDelivery(tenant=tenant, webhook=h, event=event, payload=payload, next_attempt_at=now) for h in hooks])
    ids = [r.id for r in rows]
    transaction.on_commit(lambda: deliver_async(ids))
    return rows


def sign(secret, body, ts):
    return 'sha256=' + hmac.new(secret.encode(), f'{ts}.{body}'.encode(), hashlib.sha256).hexdigest()


def deliver(delivery):
    hook = delivery.webhook
    body = json.dumps({**delivery.payload, 'delivery_id': str(delivery.id)}, separators=(',', ':'), default=str)
    ts = str(int(time.time()))
    req = urllib.request.Request(hook.url, data=body.encode(), method='POST', headers={
        'Content-Type': 'application/json', 'User-Agent': 'ApoCorp-Finance-Webhooks/1.0',
        'X-ApoCorp-Event': delivery.event, 'X-ApoCorp-Delivery': str(delivery.id),
        'X-ApoCorp-Timestamp': ts, 'X-ApoCorp-Signature': sign(hook.secret, body, ts)})
    delivery.attempts += 1
    code, text = None, ''
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            code, text = resp.status, resp.read(500).decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        code, text = exc.code, exc.read(500).decode('utf-8', 'replace') if exc.fp else str(exc)
    except Exception as exc:                      # DNS, refused, timeout, TLS …
        text = f'{type(exc).__name__}: {exc}'
    delivery.response_code, delivery.response_body = code, text[:500]
    if code and 200 <= code < 300:
        delivery.status, delivery.delivered_at, delivery.next_attempt_at = 'SENT', timezone.now(), None
        Webhook.objects.filter(pk=hook.pk).update(failure_count=0)
    elif delivery.attempts >= MAX_ATTEMPTS:
        delivery.status, delivery.next_attempt_at = 'FAILED', None
        Webhook.objects.filter(pk=hook.pk).update(failure_count=hook.failure_count + 1)
    else:
        delivery.status = 'PENDING'
        delivery.next_attempt_at = timezone.now() + timedelta(minutes=RETRY_MINUTES[delivery.attempts - 1])
        Webhook.objects.filter(pk=hook.pk).update(failure_count=hook.failure_count + 1)
    delivery.save(update_fields=['attempts', 'response_code', 'response_body', 'status', 'delivered_at', 'next_attempt_at'])
    return delivery


def deliver_async(ids):
    def run():
        try:
            for d in WebhookDelivery.objects.filter(id__in=ids, status='PENDING').select_related('webhook'):
                deliver(d)
        finally:
            close_old_connections()
    threading.Thread(target=run, daemon=True).start()


def retry_due(tenant=None):
    qs = WebhookDelivery.objects.filter(status='PENDING', next_attempt_at__lte=timezone.now(), webhook__is_active=True)
    if tenant:
        qs = qs.filter(tenant=tenant)
    done = 0
    for d in qs.select_related('webhook')[:200]:
        deliver(d)
        done += 1
    return done


def send_test(hook):
    d = WebhookDelivery.objects.create(tenant=hook.tenant, webhook=hook, event='test',
                                       payload=build_payload(hook.tenant, 'test', message='Webhook test from ApoCorp Finance'),
                                       next_attempt_at=timezone.now())
    return deliver(d)
