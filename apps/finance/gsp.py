# apps/finance/gsp.py
"""
Direct e-invoice (IRN) and e-way bill generation — no JSON upload by hand.

Two modes (Finance Settings → Automation & AI → e-invoice connection):
  SANDBOX  a built-in simulator that behaves like the government system, for training and testing.
           IRNs are worked out the official way (SHA-256 of GSTIN + year + type + number) but are
           NOT registered anywhere — never print them on a real invoice.
  LIVE     the NIC e-invoice API (direct, or through your GST Suvidha Provider, which passes the
           same API through). The login details live only in backend/.env:

             GSP_BASE_URL=https://einv-apisandbox.nic.in      (NIC sandbox; your GSP gives its own address)
             GSP_CLIENT_ID=...           GSP_CLIENT_SECRET=...
             EINV_USERNAME=...           EINV_PASSWORD=...      (the API user made on the e-invoice portal)
             EINV_PUBLIC_KEY=C:\\path\\to\\einv_public_key.pem  (the public key file the portal gives you)
             GSP_EXTRA_HEADERS=gspappid: xyz; other: value      (only if your GSP asks for extra headers)
           A branch with its own GSTIN can have its own user: EINV_USERNAME_<GSTIN>, EINV_PASSWORD_<GSTIN>.

The NIC API encrypts every call: the login is RSA-encrypted with the portal's public key and carries a
random 32-byte app key; the reply's session key (SEK) is AES-256 (ECB) encrypted with that app key; each
invoice is AES-encrypted with the SEK. NicClient does exactly that and re-uses the session for 6 hours.
"""

import base64
import hashlib
import json
import os
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from django.conf import settings as dj_settings
from django.db import transaction
from django.utils import timezone

from .models_ext import EInvoice, EwayBill
from .models_p3 import EDocCall, GspSession

CANCEL_REASONS = {'1': 'Duplicate', '2': 'Data entry mistake', '3': 'Order cancelled', '4': 'Others'}


class GspError(Exception):
    def __init__(self, message, code='', info=None):
        super().__init__(message)
        self.code, self.info = code, info or {}


# ─────────────────────────────────────────────────────────────────────────────
# Crypto helpers (NIC scheme)
# ─────────────────────────────────────────────────────────────────────────────

def _aes_encrypt(key, data):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def _aes_decrypt(key, data):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded = dec.update(data) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _rsa_encrypt(public_pem, data):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_public_key(public_pem)
    return key.encrypt(data, padding.PKCS1v15())


def _load_public_key():
    value = os.environ.get('EINV_PUBLIC_KEY', '').strip()
    if not value:
        return None
    if value.startswith('-----BEGIN'):
        return value.replace('\\n', '\n').encode()
    try:
        raw = open(value, 'rb').read()
    except OSError:
        raise GspError(f'The public key file in EINV_PUBLIC_KEY was not found: {value}')
    if b'BEGIN' not in raw:              # the portal sometimes gives the key as bare base64
        raw = b'-----BEGIN PUBLIC KEY-----\n' + raw.strip() + b'\n-----END PUBLIC KEY-----\n'
    return raw


def config(gstin):
    env = os.environ
    return {
        'base_url': env.get('GSP_BASE_URL', '').rstrip('/'),
        'client_id': env.get('GSP_CLIENT_ID', ''), 'client_secret': env.get('GSP_CLIENT_SECRET', ''),
        'username': env.get(f'EINV_USERNAME_{gstin}') or env.get('EINV_USERNAME', ''),
        'password': env.get(f'EINV_PASSWORD_{gstin}') or env.get('EINV_PASSWORD', ''),
        'extra_headers': dict(h.split(':', 1) for h in env.get('GSP_EXTRA_HEADERS', '').split(';') if ':' in h),
    }


def missing_config(gstin):
    c = config(gstin)
    missing = [k for k, name in (('base_url', 'GSP_BASE_URL'), ('client_id', 'GSP_CLIENT_ID'), ('client_secret', 'GSP_CLIENT_SECRET'),
                                 ('username', 'EINV_USERNAME'), ('password', 'EINV_PASSWORD')) if not c[k]]
    names = {'base_url': 'GSP_BASE_URL', 'client_id': 'GSP_CLIENT_ID', 'client_secret': 'GSP_CLIENT_SECRET',
             'username': 'EINV_USERNAME', 'password': 'EINV_PASSWORD'}
    out = [names[k] for k in missing]
    if not os.environ.get('EINV_PUBLIC_KEY'):
        out.append('EINV_PUBLIC_KEY')
    return out


def _http(method, url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={**headers, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b'{}')
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b'{}')
        except ValueError:
            return exc.code, {}
    except urllib.error.URLError as exc:
        raise GspError(f'Could not reach the e-invoice system ({exc.reason}). Check the internet connection and GSP_BASE_URL.')


def _errors(resp):
    details = resp.get('ErrorDetails') or resp.get('error') or []
    if isinstance(details, dict):
        details = [details]
    msgs = [f"{d.get('ErrorCode', '')}: {d.get('ErrorMessage', '')}".strip(': ') for d in details if isinstance(d, dict)]
    code = details[0].get('ErrorCode', '') if details and isinstance(details[0], dict) else ''
    return code, '; '.join(msgs) or resp.get('message') or 'The e-invoice system refused the request.'


# ─────────────────────────────────────────────────────────────────────────────
# Live client
# ─────────────────────────────────────────────────────────────────────────────

class NicClient:
    AUTH = '/eivital/v1.04/auth'
    GENERATE = '/eicore/v1.03/Invoice'
    CANCEL = '/eicore/v1.03/Invoice/Cancel'
    BY_IRN = '/eicore/v1.03/Invoice/irn/'
    EWB = '/eiewb/v1.03/ewaybill'

    def __init__(self, tenant, gstin, http=None, public_key=None):
        self.tenant, self.gstin = tenant, gstin
        self.cfg = config(gstin)
        self.http = http or _http
        self.public_key = public_key
        missing = [m for m in missing_config(gstin) if not (m == 'EINV_PUBLIC_KEY' and public_key)]
        if missing:
            raise GspError('The e-invoice connection is not set up. Add these lines to backend\\.env: ' + ', '.join(missing))

    def _headers(self, token=None):
        h = {'client_id': self.cfg['client_id'], 'client_secret': self.cfg['client_secret'], 'Gstin': self.gstin, **self.cfg['extra_headers']}
        if token:
            h.update({'user_name': self.cfg['username'], 'AuthToken': token})
        return h

    def session(self, force=False):
        s = GspSession.objects.filter(tenant=self.tenant, gstin=self.gstin).first()
        if s and not force and s.expires_at > timezone.now() + timedelta(minutes=5):
            return s.auth_token, base64.b64decode(s.sek)
        app_key = secrets.token_bytes(32)
        login = json.dumps({'UserName': self.cfg['username'], 'Password': self.cfg['password'],
                            'AppKey': base64.b64encode(app_key).decode(), 'ForceRefreshAccessToken': bool(force)}).encode()
        pem = self.public_key or _load_public_key()
        body = {'Data': base64.b64encode(_rsa_encrypt(pem, login)).decode()}
        status, resp = self.http('POST', self.cfg['base_url'] + self.AUTH, self._headers(), body)
        if str(resp.get('Status')) != '1':
            code, msg = _errors(resp)
            raise GspError(f'E-invoice login failed — {msg}', code)
        data = resp['Data']
        sek = _aes_decrypt(app_key, base64.b64decode(data['Sek']))
        expiry = timezone.now() + timedelta(hours=6)
        if data.get('TokenExpiry'):
            try:
                expiry = timezone.make_aware(datetime.strptime(data['TokenExpiry'][:19], '%Y-%m-%d %H:%M:%S'))
            except ValueError:
                pass
        GspSession.objects.update_or_create(tenant=self.tenant, gstin=self.gstin, defaults={
            'auth_token': data['AuthToken'], 'sek': base64.b64encode(sek).decode(), 'expires_at': expiry})
        return data['AuthToken'], sek

    def call(self, method, path, payload=None, retry=True):
        token, sek = self.session()
        body = {'Data': base64.b64encode(_aes_encrypt(sek, json.dumps(payload).encode())).decode()} if payload is not None else None
        status, resp = self.http(method, self.cfg['base_url'] + path, self._headers(token), body)
        if str(resp.get('Status')) != '1':
            code, msg = _errors(resp)
            if retry and code in ('1005', '1004'):          # invalid / expired token → log in again once
                self.session(force=True)
                return self.call(method, path, payload, retry=False)
            raise GspError(msg, code, resp.get('InfoDtls'))
        data = resp.get('Data')
        if isinstance(data, str):
            data = json.loads(_aes_decrypt(sek, base64.b64decode(data)))
        return data or {}

    def generate_irn(self, payload):
        return self.call('POST', self.GENERATE, payload)

    def cancel_irn(self, irn, reason, remark):
        return self.call('POST', self.CANCEL, {'Irn': irn, 'CnlRsn': reason, 'CnlRem': remark[:100]})

    def get_irn(self, irn):
        return self.call('GET', self.BY_IRN + irn)

    def ewb_by_irn(self, data):
        return self.call('POST', self.EWB, data)


# ─────────────────────────────────────────────────────────────────────────────
# Sandbox (built-in simulator — nothing leaves this computer)
# ─────────────────────────────────────────────────────────────────────────────

def irn_for(gstin, fy, doc_type, doc_no):
    """The official IRN recipe: SHA-256 of seller GSTIN + financial year + document type + document number."""
    return hashlib.sha256(f'{gstin}{fy}{doc_type}{doc_no}'.upper().encode()).hexdigest()


class SandboxClient:
    def __init__(self, tenant, gstin, **_):
        self.tenant, self.gstin = tenant, gstin

    def _sign(self, data):
        import jwt
        return jwt.encode({'data': json.dumps(data, separators=(',', ':')), 'iss': 'ApoCorp offline e-invoice simulator — NOT VALID'},
                          dj_settings.SECRET_KEY, algorithm='HS256')

    def generate_irn(self, payload):
        doc = payload['DocDtls']
        d = datetime.strptime(doc['Dt'], '%d/%m/%Y')
        fy = f'{d.year if d.month >= 4 else d.year - 1}-{str((d.year if d.month >= 4 else d.year - 1) + 1)[2:]}'
        irn = irn_for(payload['SellerDtls']['Gstin'], fy, doc['Typ'], doc['No'])
        existing = EInvoice.objects.filter(tenant=self.tenant, irn=irn, is_cancelled=False).first()
        if existing:
            raise GspError('Duplicate IRN', '2150', [{'InfCd': 'DUPIRN', 'Desc': {'AckNo': existing.ack_number, 'Irn': irn,
                                                                                   'AckDt': existing.ack_date.strftime('%Y-%m-%d %H:%M:%S') if existing.ack_date else ''}}])
        now = timezone.localtime()
        ack = f'1{now:%y%m%d%H%M%S}{secrets.randbelow(100):02d}'[:15]
        items = payload.get('ItemList') or []
        qr = {'SellerGstin': payload['SellerDtls']['Gstin'], 'BuyerGstin': payload['BuyerDtls']['Gstin'], 'DocNo': doc['No'],
              'DocTyp': doc['Typ'], 'DocDt': doc['Dt'], 'TotInvVal': payload['ValDtls']['TotInvVal'], 'ItemCnt': len(items),
              'MainHsnCode': items[0]['HsnCd'] if items else '', 'Irn': irn, 'IrnDt': now.strftime('%Y-%m-%d %H:%M:%S')}
        return {'AckNo': int(ack), 'AckDt': now.strftime('%Y-%m-%d %H:%M:%S'), 'Irn': irn, 'SignedInvoice': self._sign(payload),
                'SignedQRCode': self._sign(qr), 'Status': 'ACT', 'EwbNo': None, 'EwbDt': None, 'EwbValidTill': None}

    def cancel_irn(self, irn, reason, remark):
        return {'Irn': irn, 'CancelDate': timezone.localtime().strftime('%Y-%m-%d %H:%M:%S')}

    def get_irn(self, irn):
        raise GspError('Not available in the sandbox.')

    def ewb_by_irn(self, data):
        now = timezone.localtime()
        km = int(data.get('Distance') or 0)
        days = max(1, -(-km // 200)) if km else 1          # one day per 200 km, as the rules say
        valid = (now + timedelta(days=days)).replace(hour=23, minute=59, second=0)
        return {'EwbNo': int(f'{now:%y%m%d}{secrets.randbelow(10 ** 6):06d}'), 'EwbDt': now.strftime('%Y-%m-%d %H:%M:%S'),
                'EwbValidTill': valid.strftime('%Y-%m-%d %H:%M:%S')}


# ─────────────────────────────────────────────────────────────────────────────
# Actions used by the screens
# ─────────────────────────────────────────────────────────────────────────────

def _settings(tenant):
    from .services import get_settings
    return get_settings(tenant)


def seller_gstin(voucher):
    if voucher.branch_id and voucher.branch.gstin:
        return voucher.branch.gstin
    return _settings(voucher.tenant).company_gstin


def client_for(voucher, http=None, public_key=None):
    mode = _settings(voucher.tenant).gsp_mode
    if mode == 'OFF':
        raise GspError('Direct e-invoicing is switched off. Turn it on in Finance Settings → Automation & AI (Sandbox to practise).')
    gstin = seller_gstin(voucher)
    if not gstin:
        raise GspError('Set the GSTIN in Finance Settings → Company details (or on the branch) first.')
    cls = SandboxClient if mode == 'SANDBOX' else NicClient
    return cls(voucher.tenant, gstin, http=http, public_key=public_key), mode


def _parse_dt(text):
    if not text:
        return None
    try:
        return timezone.make_aware(datetime.strptime(str(text)[:19], '%Y-%m-%d %H:%M:%S'))
    except ValueError:
        return None


def _log(voucher, action, mode, success, message, response, user):
    EDocCall.objects.create(tenant=voucher.tenant, voucher=voucher, action=action, mode=mode, success=success,
                            message=str(message)[:500], response=response or {}, user=user)


@transaction.atomic
def erp_owned(voucher):
    """ERP sales invoices are e-invoiced in Logistics (it has its own IRN screen) — never twice."""
    return ((voucher.entry_meta or {}).get('erp') or {}).get('type') == 'SALES_INVOICE'


def _not_erp(voucher):
    from .services import fail
    if erp_owned(voucher):
        fail(f'This sale came from ERP invoice {voucher.reference_number}. Make its e-invoice and e-way bill in '
             'Logistics → Invoices, so the invoice never gets two IRNs.')


def generate_irn(voucher, user, http=None, public_key=None):
    from . import gst
    from .services import audit, fail
    _not_erp(voucher)
    payload, errors = gst.einvoice_json(voucher)
    if errors:
        fail(errors[0], errors)
    existing = EInvoice.objects.filter(voucher=voucher).first()
    if existing and existing.irn and not existing.is_cancelled:
        fail(f'An IRN already exists for this invoice ({existing.irn[:12]}…).')
    try:
        client, mode = client_for(voucher, http, public_key)
        try:
            r = client.generate_irn(payload)
        except GspError as exc:
            if exc.code == '2150' and exc.info:          # already registered earlier — fetch it instead of failing
                desc = (exc.info[0] or {}).get('Desc') if isinstance(exc.info, list) else {}
                r = {'Irn': desc.get('Irn'), 'AckNo': desc.get('AckNo'), 'AckDt': desc.get('AckDt')}
                try:
                    r.update(client.get_irn(desc.get('Irn')) or {})
                except GspError:
                    pass
            else:
                raise
    except GspError as exc:
        _log(voucher, 'IRN', _settings(voucher.tenant).gsp_mode, False, exc, {'code': exc.code}, user)
        fail(f'E-invoice not generated: {exc}')
    obj, _ = EInvoice.objects.get_or_create(tenant=voucher.tenant, voucher=voucher, defaults={'created_by': user})
    obj.payload, obj.irn = payload, r.get('Irn') or ''
    obj.ack_number, obj.ack_date = str(r.get('AckNo') or ''), _parse_dt(r.get('AckDt'))
    obj.signed_qr, obj.is_cancelled = r.get('SignedQRCode') or obj.signed_qr, False
    obj.save()
    _log(voucher, 'IRN', mode, True, f'IRN {obj.irn[:16]}… ack {obj.ack_number}', {k: r.get(k) for k in ('Irn', 'AckNo', 'AckDt', 'Status')}, user)
    audit(voucher.tenant, user, 'IRN', 'EInvoice', voucher.id, voucher.voucher_number, irn=obj.irn[:20], mode=mode)
    from .webhooks import emit
    emit(voucher.tenant, 'einvoice.generated', voucher=voucher, irn=obj.irn, ack_number=obj.ack_number, mode=mode)
    return obj, mode


@transaction.atomic
def cancel_irn(voucher, user, reason, remark, http=None, public_key=None):
    from .services import audit, fail
    obj = EInvoice.objects.filter(voucher=voucher).first()
    if not obj or not obj.irn or obj.is_cancelled:
        fail('There is no active IRN on this invoice.')
    if reason not in CANCEL_REASONS:
        fail('Choose a reason for cancelling.')
    if obj.ack_date and timezone.now() - obj.ack_date > timedelta(hours=24):
        fail('An IRN can only be cancelled within 24 hours. Issue a credit note instead.')
    try:
        client, mode = client_for(voucher, http, public_key)
        client.cancel_irn(obj.irn, reason, remark or CANCEL_REASONS[reason])
    except GspError as exc:
        _log(voucher, 'CANCEL_IRN', _settings(voucher.tenant).gsp_mode, False, exc, {'code': exc.code}, user)
        fail(f'IRN not cancelled: {exc}')
    obj.is_cancelled = True
    obj.save(update_fields=['is_cancelled', 'updated_at'])
    _log(voucher, 'CANCEL_IRN', mode, True, f'IRN cancelled — {CANCEL_REASONS[reason]}', {}, user)
    audit(voucher.tenant, user, 'CANCEL_IRN', 'EInvoice', voucher.id, voucher.voucher_number, reason=CANCEL_REASONS[reason])
    return obj


@transaction.atomic
def eway_by_irn(voucher, user, transport, http=None, public_key=None):
    from .services import audit, fail
    _not_erp(voucher)
    inv = EInvoice.objects.filter(voucher=voucher, is_cancelled=False).exclude(irn='').first()
    if not inv:
        fail('Generate the e-invoice (IRN) first — the e-way bill is made from it.')
    km = int(transport.get('distance_km') or 0)
    if not km:
        fail('Enter the distance in km.')
    vehicle = (transport.get('vehicle_number') or '').replace(' ', '').upper()
    if transport.get('transport_mode', '1') == '1' and not vehicle and not transport.get('transporter_id'):
        fail('Enter the vehicle number, or the transporter ID if they will add the vehicle later.')
    data = {'Irn': inv.irn, 'Distance': km, 'TransMode': transport.get('transport_mode') or '1',
            'TransId': transport.get('transporter_id') or None, 'TransName': transport.get('transporter_name') or None,
            'VehNo': vehicle or None, 'VehType': 'R' if vehicle else None}
    try:
        client, mode = client_for(voucher, http, public_key)
        r = client.ewb_by_irn(data)
    except GspError as exc:
        _log(voucher, 'EWB', _settings(voucher.tenant).gsp_mode, False, exc, {'code': exc.code}, user)
        fail(f'E-way bill not generated: {exc}')
    obj, _ = EwayBill.objects.get_or_create(tenant=voucher.tenant, voucher=voucher, defaults={'created_by': user})
    obj.transport_mode, obj.distance_km = data['TransMode'], km
    obj.transporter_id, obj.transporter_name = transport.get('transporter_id') or '', transport.get('transporter_name') or ''
    obj.vehicle_number = vehicle
    obj.ewb_number, obj.ewb_date, obj.valid_upto = str(r.get('EwbNo') or ''), _parse_dt(r.get('EwbDt')), _parse_dt(r.get('EwbValidTill'))
    obj.payload = data
    obj.save()
    _log(voucher, 'EWB', mode, True, f'E-way bill {obj.ewb_number}', {k: r.get(k) for k in ('EwbNo', 'EwbDt', 'EwbValidTill')}, user)
    audit(voucher.tenant, user, 'EWB', 'EwayBill', voucher.id, voucher.voucher_number, ewb=obj.ewb_number, mode=mode)
    return obj, mode


def qr_png(text):
    """A PNG data URL of a QR code (e-invoice signed QR, phone link)."""
    if not text:
        return None
    import base64
    import io
    import qrcode
    img = qrcode.make(text, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()


def status(tenant):
    s = _settings(tenant)
    gstins = [s.company_gstin] if s.company_gstin else []
    from .models_p3 import Branch
    gstins += [b.gstin for b in Branch.objects.filter(tenant=tenant, is_active=True).exclude(gstin='') if b.gstin not in gstins]
    return {'mode': s.gsp_mode, 'gstins': [{'gstin': g, 'missing': missing_config(g)} for g in gstins],
            'live_ready': bool(gstins) and all(not missing_config(g) for g in gstins),
            'recent': [{'action': c.action, 'mode': c.mode, 'success': c.success, 'message': c.message, 'created_at': c.created_at,
                        'voucher_id': str(c.voucher_id) if c.voucher_id else None}
                       for c in EDocCall.objects.filter(tenant=tenant)[:15]]}
