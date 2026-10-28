"""
API for two-step sign-in (see twofactor.py for how it works).

  POST login/2fa/                      {challenge, code}         second sign-in step -> tokens
  POST login/2fa/resend/               {challenge}               e-mail method: send a new code
  GET  2fa/                                                      my 2FA status
  POST 2fa/setup/                      {method}                  start: QR + key (app) or a code by e-mail
  POST 2fa/enable/                     {method, code}            prove the code works -> on, returns backup codes once
  POST 2fa/disable/                    {password, code}          switch off
  POST 2fa/backup-codes/               {password}                new set of backup codes
  GET  2fa/team/                       managers: who in the company has 2FA on
  POST 2fa/team/<user_id>/reset/       managers: switch it off for someone who lost their phone
"""
import logging
import uuid

from django.contrib.auth.models import User
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tenants.models import Tenant
from core.permissions import IsManager

from . import twofactor as tfa
from .models import TenantUser, TwoFactorAuth

log = logging.getLogger(__name__)


def issue_tokens(user, tenant, tenant_user):
    """The tokens a finished sign-in gets (same as before 2FA existed)."""
    # A new session_key on each login invalidates the previous device's session
    tenant_user.session_key = uuid.uuid4()
    tenant_user.save(update_fields=['session_key'])
    refresh = RefreshToken.for_user(user)
    refresh['session_key'] = str(tenant_user.session_key)
    return {
        "refresh": str(refresh),
        "access": str(refresh.access_token),
        "tenant_id": str(tenant.id),
        "role": tenant_user.role,
    }


def bad(message, code=400):
    return Response({"error": message}, status=code)


class TwoFactorLoginView(APIView):
    permission_classes = []
    authentication_classes = []

    def post(self, request):
        try:
            tf, tenant_id = tfa.read_challenge(request.data.get('challenge'))
            if not tfa.verify(tf, request.data.get('code')):
                tfa.check_lock(tf)        # the wrong code may have just locked the login
                return bad("That code is not right. Check the code and try again.")
        except tfa.TwoFactorError as exc:
            return bad(str(exc))
        tenant = Tenant.objects.filter(id=tenant_id, is_active=True).first()
        tenant_user = TenantUser.objects.filter(user=tf.user, tenant=tenant, is_active=True).first() if tenant else None
        if not tenant_user or not tf.user.is_active:
            return bad("User not allowed for this company", 403)
        tfa.finish_challenge(tf)
        return Response(issue_tokens(tf.user, tenant, tenant_user))


class TwoFactorResendView(APIView):
    permission_classes = []
    authentication_classes = []

    def post(self, request):
        try:
            tf, _ = tfa.read_challenge(request.data.get('challenge'))
            if tf.method != 'email':
                return bad("Open your authenticator app for the code.")
            hint = tfa.send_email_code(tf)
        except tfa.TwoFactorError as exc:
            return bad(str(exc))
        return Response({"message": f"A new code was sent to {hint}.", "email_hint": hint})


class TwoFactorStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(tfa.status(request.user))


class TwoFactorSetupView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        method = request.data.get('method') or 'totp'
        if method not in ('totp', 'email'):
            return bad("Choose an authenticator app or e-mail codes.")
        tf = tfa.get_or_create(request.user)
        if tf.is_enabled:
            return bad("Two-step sign-in is already on. Switch it off first to change the method.")
        if method == 'totp':
            tf.pending_secret = tfa.new_secret()
            tf.save(update_fields=['pending_secret', 'updated_at'])
            url = tfa.otpauth_url(tf.pending_secret, request.user, getattr(request, 'tenant', None))
            return Response({
                "method": "totp",
                "secret": tf.pending_secret,
                "otpauth_url": url,
                "qr": tfa.qr_svg_data_url(url),
            })
        try:
            hint = tfa.send_email_code(tf, purpose='switch on two-step sign-in')
        except tfa.TwoFactorError as exc:
            return bad(str(exc))
        return Response({"method": "email", "email_hint": hint})


class TwoFactorEnableView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        method = request.data.get('method') or 'totp'
        tf = tfa.get_or_create(request.user)
        if tf.is_enabled:
            return bad("Two-step sign-in is already on.")
        if method == 'totp' and not tf.pending_secret:
            return bad("Start the setup again — the QR code has expired.")
        try:
            ok = tfa.verify(tf, request.data.get('code'), secret=tf.pending_secret if method == 'totp' else None,
                            method=method, allow_backup=False)
        except tfa.TwoFactorError as exc:
            return bad(str(exc))
        if not ok:
            return bad("That code is not right. Check the time on your phone is automatic and try the newest code."
                       if method == 'totp' else "That code is not right or has expired.")
        codes = tfa.enable(tf, method)
        log.info('2FA switched on for %s (%s)', request.user.username, method)
        return Response({"message": "Two-step sign-in is on.", "backup_codes": codes, **tfa.status(request.user)})


class TwoFactorDisableView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        tf = TwoFactorAuth.objects.filter(user=request.user, is_enabled=True).first()
        if not tf:
            return bad("Two-step sign-in is already off.")
        if not request.user.check_password(request.data.get('password') or ''):
            return bad("Your password is not right.")
        try:
            if not tfa.verify(tf, request.data.get('code')):
                return bad("That code is not right.")
        except tfa.TwoFactorError as exc:
            return bad(str(exc))
        tfa.disable(tf)
        log.info('2FA switched off by %s', request.user.username)
        return Response({"message": "Two-step sign-in is off.", **tfa.status(request.user)})


class TwoFactorBackupCodesView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        tf = TwoFactorAuth.objects.filter(user=request.user, is_enabled=True).first()
        if not tf:
            return bad("Switch on two-step sign-in first.")
        if not request.user.check_password(request.data.get('password') or ''):
            return bad("Your password is not right.")
        codes = tfa.new_backup_codes(tf)
        tf.save(update_fields=['backup_codes', 'updated_at'])
        return Response({"backup_codes": codes, **tfa.status(request.user)})


class TwoFactorTeamView(APIView):
    permission_classes = [IsAuthenticated, IsManager]

    def get(self, request):
        members = TenantUser.objects.filter(tenant=request.tenant).select_related('user').order_by('user__username')
        on = dict(TwoFactorAuth.objects.filter(user__in=[m.user for m in members], is_enabled=True).values_list('user_id', 'method'))
        labels = dict(TwoFactorAuth.METHOD_CHOICES)
        return Response([{
            "user_id": m.user_id, "username": m.user.username, "name": m.user.get_full_name() or m.user.username,
            "role": m.role, "active": m.is_active, "two_factor": m.user_id in on, "method": labels.get(on.get(m.user_id)),
        } for m in members])


class TwoFactorTeamResetView(APIView):
    permission_classes = [IsAuthenticated, IsManager]

    def post(self, request, user_id):
        if not TenantUser.objects.filter(tenant=request.tenant, user_id=user_id).exists():
            return bad("This person is not in your company.", 404)
        tf = TwoFactorAuth.objects.filter(user_id=user_id, is_enabled=True).first()
        if not tf:
            return bad("Two-step sign-in is already off for this person.")
        tfa.disable(tf)
        who = User.objects.get(id=user_id).username
        log.warning('2FA reset for %s by manager %s', who, request.user.username)
        return Response({"message": f"Two-step sign-in was switched off for {who}. They can switch it on again under Security."})
