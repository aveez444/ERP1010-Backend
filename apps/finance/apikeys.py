# apps/finance/apikeys.py
"""
Open API keys.

A key is shown once when it is made: apf_<prefix>_<secret>. Only its SHA-256 hash is stored.
Each key gets its own (password-less) user with a finance role, so every API call passes the same
permission checks, money limits, approval rules and audit trail as a person using the screens.

Send it as   Authorization: ApiKey apf_…   (or the header X-Api-Key: apf_…).
No X-Tenant-ID header is needed — the key belongs to one company.
"""

import hashlib
import hmac
import ipaddress
import secrets

from django.contrib.auth.models import Permission, User
from django.db import transaction
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models_ext import FinanceMember
from .models_p3 import ApiKey

PREFIX = 'apf_'
API_PATH = '/api/finance/'


def _hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def raw_from_request(request):
    auth = request.headers.get('Authorization', '')
    if auth.startswith('ApiKey '):
        return auth[7:].strip()
    return (request.headers.get('X-Api-Key') or '').strip()


def find(raw):
    """The active ApiKey for a raw key string, or None."""
    if not raw or not raw.startswith(PREFIX) or raw.count('_') < 2:
        return None
    prefix = raw[len(PREFIX):].split('_', 1)[0]
    key = ApiKey.objects.select_related('user', 'tenant').filter(prefix=prefix).first()
    if not key or not hmac.compare_digest(key.key_hash, _hash(raw)):
        return None
    return key


@transaction.atomic
def create(tenant, created_by, name, role, expires_on=None, allowed_ips=''):
    prefix = secrets.token_hex(4)
    while ApiKey.objects.filter(prefix=prefix).exists():
        prefix = secrets.token_hex(4)
    raw = f'{PREFIX}{prefix}_{secrets.token_urlsafe(32)}'
    user = User.objects.create(username=f'api-{prefix}', first_name=f'API: {name}'[:30], is_active=True)
    user.set_unusable_password()
    user.save()
    # ERP: no TenantUser row — a key is not an employee and must not appear in the ERP's user lists or open other
    # modules. Finance views accept it through IsTenantMember (request.auth is the ApiKey of this company).
    user.user_permissions.set(Permission.objects.filter(content_type__app_label='finance'))
    FinanceMember.objects.create(tenant=tenant, user=user, role=role)
    key = ApiKey.objects.create(tenant=tenant, name=name[:80], prefix=prefix, key_hash=_hash(raw), user=user,
                                expires_on=expires_on, allowed_ips=(allowed_ips or '').strip()[:300], created_by=created_by)
    return key, raw


@transaction.atomic
def revoke(key):
    key.is_active = False
    key.save(update_fields=['is_active'])
    User.objects.filter(pk=key.user_id).update(is_active=False)


def _ip_allowed(key, ip):
    rules = [r.strip() for r in (key.allowed_ips or '').split(',') if r.strip()]
    if not rules:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for r in rules:
        try:
            if addr in ipaddress.ip_network(r, strict=False):
                return True
        except ValueError:
            continue
    return False


def client_ip(request):
    return (request.META.get('REMOTE_ADDR') or '').strip()


class ApiKeyAuthentication(BaseAuthentication):
    """DRF authentication for 'Authorization: ApiKey …' / 'X-Api-Key'. Falls through when no key is sent."""

    def authenticate(self, request):
        raw = raw_from_request(request)
        if not raw or not request.path.startswith(API_PATH):
            return None                     # ERP: keys open the Finance API only
        key = find(raw)
        if not key or not key.is_active:
            raise AuthenticationFailed('This API key is not valid or has been switched off.')
        if key.expires_on and timezone.localdate() > key.expires_on:
            raise AuthenticationFailed(f'This API key expired on {key.expires_on:%d %b %Y}.')
        if not _ip_allowed(key, client_ip(request)):
            raise AuthenticationFailed('This API key may not be used from this computer (IP address).')
        tenant = getattr(request._request, 'tenant', None)
        if tenant and tenant.id != key.tenant_id:
            raise AuthenticationFailed('This API key belongs to a different company.')
        ApiKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now(), use_count=key.use_count + 1)
        return key.user, key

    def authenticate_header(self, request):
        return 'ApiKey'
