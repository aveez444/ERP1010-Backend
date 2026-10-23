# apps/crm_link/views.py
"""
/api/crm-link/settings/        GET / PUT   the link settings (managers); the API key and secret are never sent back
/api/crm-link/test/            POST        can the ERP reach the CRM with this key?
/api/crm-link/sync/            POST        send what changed now
/api/crm-link/inbox/           GET         messages the CRM sent (?status=failed)
/api/crm-link/inbox/<id>/retry/ POST       handle a failed message again
/api/crm-link/problems/        GET         records the CRM refused, with the reason
/api/crm-link/webhook/<uuid>/  POST        where the CRM sends its messages (public; checked by signature)
"""
import json

from django.contrib.auth.models import User
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.permissions import IsManager

from . import inbound, outbound
from .client import Crm, CrmError
from .models import CrmInbox, CrmLink, CrmLinkSettings

MANAGER = [IsAuthenticated, IsManager]
EDITABLE = ('enabled', 'crm_url', 'customer_rule', 'create_enquiries', 'create_quotations', 'push_customers', 'push_items',
            'push_documents')


def get_settings(tenant):
    s, _ = CrmLinkSettings.objects.select_related('tenant', 'default_assignee').get_or_create(tenant=tenant)
    return s


def _hint(v):
    return f'…{v[-4:]}' if v else ''


def _people(tenant):
    return [{'id': u.id, 'name': u.get_full_name() or u.username, 'email': u.email}
            for u in User.objects.filter(tenantuser__tenant=tenant, tenantuser__is_active=True, is_active=True).order_by('first_name', 'username')]


def _out(request, s):
    counts = dict(CrmLink.objects.filter(tenant=s.tenant).exclude(crm_id='', object__in=['customer', 'product'])
                  .values_list('object').annotate(n=Count('id')))
    inbox = CrmInbox.objects.filter(tenant=s.tenant).aggregate(total=Count('id'), failed=Count('id', filter=Q(status='failed')))
    return {
        **{f: getattr(s, f) for f in EDITABLE},
        'default_assignee': s.default_assignee_id,
        'has_api_key': bool(s.api_key), 'api_key_hint': _hint(s.api_key),
        'has_webhook_secret': bool(s.webhook_secret), 'webhook_secret_hint': _hint(s.webhook_secret),
        'webhook_url': request.build_absolute_uri(f'/api/crm-link/webhook/{s.id}/'),
        'ready': s.ready, 'last_sync_at': s.last_sync_at, 'last_sync_result': s.last_sync_result, 'last_error': s.last_error,
        'counts': {'customers': counts.get('customer', 0), 'items': counts.get('product', 0), 'enquiries': counts.get('enquiry', 0),
                   'documents': counts.get('document', 0), 'messages': inbox['total'], 'failed_messages': inbox['failed'],
                   'problems': CrmLink.objects.filter(tenant=s.tenant).exclude(error='').count()},
        'people': _people(s.tenant),
    }


@api_view(['GET', 'PUT'])
@permission_classes(MANAGER)
def settings_view(request):
    s = get_settings(request.tenant)
    if request.method == 'PUT':
        d = request.data
        for f in EDITABLE:
            if f in d:
                setattr(s, f, d[f] if not isinstance(getattr(s, f), str) else str(d[f] or '').strip())
        if s.customer_rule not in dict(CrmLinkSettings.CUSTOMER_RULES):
            raise ValidationError({'customer_rule': 'Choose “won” or “all”.'})
        if s.crm_url and not s.crm_url.startswith(('http://', 'https://')):
            raise ValidationError({'crm_url': 'Start the address with https:// (or http:// on a test PC).'})
        if d.get('api_key'):
            key = str(d['api_key']).strip()
            if not key.startswith('crm_'):
                raise ValidationError({'api_key': 'A CRM API key starts with crm_ — copy it from CRM → Setup → API & webhooks.'})
            s.api_key = key
        if d.get('webhook_secret'):
            s.webhook_secret = str(d['webhook_secret']).strip()
        if 'default_assignee' in d:
            uid = d['default_assignee'] or None
            if uid and not User.objects.filter(pk=uid, tenantuser__tenant=request.tenant).exists():
                raise ValidationError({'default_assignee': 'Choose a person from this company.'})
            s.default_assignee_id = uid
        if s.enabled and not (s.crm_url and s.api_key):
            raise ValidationError({'enabled': 'Fill in the CRM address and the API key before switching the link on.'})
        s.save()
    else:
        outbound.maybe_sync_soon(s)
    return Response(_out(request, s))


@api_view(['POST'])
@permission_classes(MANAGER)
def test_view(request):
    s = get_settings(request.tenant)
    if not (s.crm_url and s.api_key):
        raise ValidationError('Fill in the CRM address and the API key first.')
    try:
        data = Crm(s).check()
    except CrmError as exc:
        return Response({'ok': False, 'message': str(exc)})
    return Response({'ok': True, 'message': f'Connected — the key can see {data.get("count", 0)} accounts in the CRM.'})


@api_view(['POST'])
@permission_classes(MANAGER)
def sync_view(request):
    s = get_settings(request.tenant)
    if request.data.get('retry_problems'):
        CrmLink.objects.filter(tenant=s.tenant).exclude(error='').update(sent_hash='', error='')
    return Response(outbound.sync(s))


@api_view(['GET'])
@permission_classes(MANAGER)
def inbox_view(request):
    qs = CrmInbox.objects.filter(tenant=request.tenant)
    if request.query_params.get('status'):
        qs = qs.filter(status=request.query_params['status'])
    rows = qs[:100]
    return Response({'results': [{
        'id': m.id, 'event_type': m.event_type, 'event_id': m.event_id, 'status': m.status, 'result': m.result, 'error': m.error,
        'attempts': m.attempts, 'received_at': m.received_at, 'by': (m.payload or {}).get('by'),
        'name': ((m.payload or {}).get('data') or {}).get('name'),
    } for m in rows]})


@api_view(['POST'])
@permission_classes(MANAGER)
def inbox_retry(request, pk):
    m = get_object_or_404(CrmInbox, pk=pk, tenant=request.tenant)
    if m.status != 'failed':
        raise ValidationError('Only failed messages can be tried again.')
    m.attempts += 1
    inbound.handle(get_settings(request.tenant), m.payload, inbox=m)
    return Response({'id': m.id, 'status': m.status, 'result': m.result, 'error': m.error})


@api_view(['GET'])
@permission_classes(MANAGER)
def problems_view(request):
    rows = CrmLink.objects.filter(tenant=request.tenant).exclude(error='').order_by('-updated_at')[:100]
    return Response({'results': [{'object': l.object, 'code': l.erp_code or l.erp_id, 'error': l.error, 'at': l.updated_at}
                                 for l in rows]})


@csrf_exempt
@require_POST
def webhook_view(request, key):
    """The CRM's messages. Answers 200 once the message is stored — failures are shown in the ERP with a Retry button."""
    s = CrmLinkSettings.objects.select_related('tenant', 'default_assignee').filter(pk=key).first()
    if s is None or not s.tenant.is_active:
        return JsonResponse({'error': 'Unknown address.'}, status=404)
    if not s.enabled or not s.webhook_secret:
        return JsonResponse({'error': 'The CRM link is switched off in the ERP.'}, status=403)
    if not inbound.valid_signature(s.webhook_secret, request.headers.get('X-ApoCorp-Signature'), request.body):
        return JsonResponse({'error': 'Signature does not match (check the signing secret in the ERP).'}, status=401)
    try:
        event = json.loads(request.body)
    except ValueError:
        return JsonResponse({'error': 'Not JSON.'}, status=400)
    if not isinstance(event, dict) or not event.get('id') or not event.get('type'):
        return JsonResponse({'error': 'Missing id or type.'}, status=400)
    m = inbound.handle(s, event)
    outbound.maybe_sync_soon(s)
    return JsonResponse({'status': m.status, 'result': m.result or m.error[:200]})
