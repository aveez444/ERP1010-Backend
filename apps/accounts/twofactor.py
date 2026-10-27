"""
Two-step sign-in (2FA) for ERP logins — optional, each person turns it on or off under Security.

Two methods:
  * totp  — 6-digit code from an authenticator app (Google Authenticator, Microsoft Authenticator, Authy …),
            standard RFC 6238 (SHA-1, 30-second steps, 6 digits), so no extra package is needed.
  * email — a 6-digit code e-mailed at sign-in (valid 10 minutes).
Both come with 10 one-time backup codes for a lost phone / mailbox.

Sign-in with 2FA on:
  1. POST /api/accounts/login/            password OK -> {two_factor_required, challenge} (no tokens yet)
  2. POST /api/accounts/login/2fa/        {challenge, code} -> the usual tokens
The challenge is a signed, 10-minute, single-use ticket. 5 wrong codes lock the login for 10 minutes.
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.core import signing
from django.core.mail import send_mail
from django.utils import timezone

from .models import TwoFactorAuth

ISSUER = getattr(settings, 'TWO_FACTOR_ISSUER', 'ApoCorp ERP')
STEP = 30
DIGITS = 6
WINDOW = 1                     # accept the code before / after the current one (clock drift)
CHALLENGE_MAX_AGE = 600        # seconds the sign-in ticket stays valid
EMAIL_CODE_MINUTES = 10
EMAIL_RESEND_SECONDS = 30
MAX_FAILED = 5
LOCK_MINUTES = 10
BACKUP_COUNT = 10
_SALT = 'apocorp.accounts.2fa'
_BACKUP_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'   # no 0/o, 1/l/i look-alikes


class TwoFactorError(Exception):
    """A message that can be shown to the person as it is."""


# ── TOTP (RFC 6238) ────────────────────────────────────────────────────────
def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii')


def _hotp(secret, counter):
    key = base64.b32decode(secret + '=' * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack('>Q', counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def totp_now(secret, at=None):
    return _hotp(secret, int((at or time.time()) // STEP))


def _match_totp(secret, code, last_step=0, at=None):
    """Step number the code belongs to, or None. Codes at or before last_step were already used."""
    now_step = int((at or time.time()) // STEP)
    for step in range(now_step - WINDOW, now_step + WINDOW + 1):
        if step > last_step and hmac.compare_digest(_hotp(secret, step), code):
            return step
    return None


def otpauth_url(secret, user, tenant=None):
    label = f'{user.username}@{tenant.subdomain}' if tenant else user.username
    return (f'otpauth://totp/{quote(ISSUER)}:{quote(label)}?secret={secret}&issuer={quote(ISSUER)}'
            f'&algorithm=SHA1&digits={DIGITS}&period={STEP}')


def qr_svg_data_url(text):
    """QR code of the setup link as an <img src> (SVG, so no image library is needed)."""
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    return 'data:image/svg+xml;base64,' + base64.b64encode(img.to_string()).decode('ascii')


# ── backup codes and e-mail codes ──────────────────────────────────────────
def _hash(value, user_id):
    return hashlib.sha256(f'{user_id}:{value}'.encode()).hexdigest()


def _normalise(code):
    return ''.join(ch for ch in str(code or '').lower() if ch.isalnum())


def new_backup_codes(tf):
    codes = [''.join(secrets.choice(_BACKUP_ALPHABET) for _ in range(8)) for _ in range(BACKUP_COUNT)]
    tf.backup_codes = [_hash(c, tf.user_id) for c in codes]
    return [f'{c[:4]}-{c[4:]}' for c in codes]


def mask_email(email):
    if not email or '@' not in email:
        return ''
    name, domain = email.split('@', 1)
    return f'{name[:2]}{"•" * max(1, len(name) - 2)}@{domain}'


def send_email_code(tf, purpose='sign in'):
    email = tf.user.email
    if not email:
        raise TwoFactorError('Your login has no e-mail address. Ask your manager to add one, or use an authenticator app.')
    now = timezone.now()
    if tf.email_code_expires and tf.email_code_expires - timedelta(minutes=EMAIL_CODE_MINUTES) + timedelta(seconds=EMAIL_RESEND_SECONDS) > now:
        raise TwoFactorError('A code was sent a moment ago. Please wait 30 seconds before asking for another.')
    code = f'{secrets.randbelow(10 ** DIGITS):0{DIGITS}d}'
    tf.email_code_hash = _hash(code, tf.user_id)
    tf.email_code_expires = now + timedelta(minutes=EMAIL_CODE_MINUTES)
    tf.save(update_fields=['email_code_hash', 'email_code_expires', 'updated_at'])
    try:
        send_mail(
            subject=f'{ISSUER} verification code: {code}',
            message=(f'Your {ISSUER} code to {purpose} is {code}.\n\n'
                     f'It expires in {EMAIL_CODE_MINUTES} minutes. If you did not try to {purpose}, change your password.'),
            from_email=settings.DEFAULT_FROM_EMAIL, recipient_list=[email], fail_silently=False,
        )
    except Exception:
        tf.email_code_hash, tf.email_code_expires = '', None
        tf.save(update_fields=['email_code_hash', 'email_code_expires', 'updated_at'])
        raise TwoFactorError('The code e-mail could not be sent. Check the e-mail settings with your administrator, or use an authenticator app.')
    return mask_email(email)


def _match_email(tf, code):
    return bool(tf.email_code_hash and tf.email_code_expires and tf.email_code_expires > timezone.now()
                and hmac.compare_digest(tf.email_code_hash, _hash(code, tf.user_id)))


# ── checking a code ────────────────────────────────────────────────────────
def check_lock(tf):
    if tf.locked_until and tf.locked_until > timezone.now():
        mins = max(1, int((tf.locked_until - timezone.now()).total_seconds() // 60) + 1)
        raise TwoFactorError(f'Too many wrong codes. Try again in {mins} minute{"s" if mins != 1 else ""}.')


def verify(tf, code, *, secret=None, method=None, allow_backup=True):
    """
    True when `code` is right for this login (authenticator / e-mail code, or a backup code).
    secret / method: check against a key still being set up. Wrong codes count towards the lock.
    """
    check_lock(tf)
    raw = _normalise(code)
    method = method or tf.method
    ok = False
    fields = ['failed_attempts', 'locked_until', 'updated_at']
    if raw.isdigit() and len(raw) == DIGITS:
        if method == 'totp':
            step = _match_totp(secret or tf.secret, raw, 0 if secret else tf.last_totp_step)
            if step is not None:
                ok = True
                if not secret:
                    tf.last_totp_step = step
                    fields.append('last_totp_step')
        elif method == 'email' and _match_email(tf, raw):
            ok = True
            tf.email_code_hash, tf.email_code_expires = '', None
            fields += ['email_code_hash', 'email_code_expires']
    if not ok and allow_backup and len(raw) == 8:
        h = _hash(raw, tf.user_id)
        if h in (tf.backup_codes or []):
            ok = True
            tf.backup_codes = [x for x in tf.backup_codes if x != h]      # each backup code works once
            fields.append('backup_codes')
    if ok:
        tf.failed_attempts, tf.locked_until = 0, None
    else:
        tf.failed_attempts += 1
        if tf.failed_attempts >= MAX_FAILED:
            tf.failed_attempts, tf.locked_until = 0, timezone.now() + timedelta(minutes=LOCK_MINUTES)
    tf.save(update_fields=fields)
    return ok


# ── sign-in ticket ─────────────────────────────────────────────────────────
def start_challenge(tf, tenant):
    """Password was right and 2FA is on: a signed single-use ticket for the code step."""
    tf.challenge_nonce = secrets.token_urlsafe(24)
    tf.save(update_fields=['challenge_nonce', 'updated_at'])
    email_hint = ''
    if tf.method == 'email':
        try:
            email_hint = send_email_code(tf)
        except TwoFactorError as exc:
            if 'wait 30 seconds' not in str(exc):     # a fresh code was sent moments ago: that one still works
                raise
            email_hint = mask_email(tf.user.email)
    ticket = signing.dumps({'u': tf.user_id, 't': str(tenant.id), 'n': tf.challenge_nonce}, salt=_SALT, compress=True)
    return ticket, email_hint


def read_challenge(ticket):
    """(TwoFactorAuth, tenant_id) for a ticket that is genuine, fresh and not used yet."""
    try:
        data = signing.loads(ticket or '', salt=_SALT, max_age=CHALLENGE_MAX_AGE)
    except signing.SignatureExpired:
        raise TwoFactorError('The sign-in took too long. Please enter your password again.')
    except signing.BadSignature:
        raise TwoFactorError('This sign-in link is not valid. Please enter your password again.')
    tf = TwoFactorAuth.objects.select_related('user').filter(user_id=data.get('u'), is_enabled=True).first()
    if not tf or not tf.challenge_nonce or not hmac.compare_digest(tf.challenge_nonce, data.get('n', '')):
        raise TwoFactorError('This sign-in was already used or replaced. Please enter your password again.')
    return tf, data.get('t')


def finish_challenge(tf):
    tf.challenge_nonce = ''
    tf.save(update_fields=['challenge_nonce', 'updated_at'])


# ── switching on / off ─────────────────────────────────────────────────────
def get_or_create(user):
    tf, _ = TwoFactorAuth.objects.get_or_create(user=user)
    return tf


def enable(tf, method):
    tf.method = method
    if method == 'totp':
        tf.secret, tf.pending_secret, tf.last_totp_step = tf.pending_secret, '', 0
    else:
        tf.secret = ''
    tf.is_enabled = True
    tf.enabled_at = timezone.now()
    codes = new_backup_codes(tf)
    tf.save()
    return codes


def disable(tf):
    tf.is_enabled = False
    tf.secret = tf.pending_secret = tf.email_code_hash = tf.challenge_nonce = ''
    tf.backup_codes = []
    tf.email_code_expires = tf.locked_until = tf.enabled_at = None
    tf.failed_attempts = tf.last_totp_step = 0
    tf.save()


def status(user):
    tf = TwoFactorAuth.objects.filter(user=user).first()
    on = bool(tf and tf.is_enabled)
    return {
        'enabled': on,
        'method': tf.method if on else None,
        'method_label': dict(TwoFactorAuth.METHOD_CHOICES).get(tf.method) if on else None,
        'backup_codes_left': len(tf.backup_codes or []) if on else 0,
        'enabled_at': tf.enabled_at.isoformat() if on and tf.enabled_at else None,
        'email': mask_email(user.email),
        'has_email': bool(user.email),
    }
