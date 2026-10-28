"""Tests for sign-in with optional two-step verification (apps/accounts/twofactor.py, views_2fa.py)."""
import re
import time
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.tenants.models import Tenant

from . import twofactor as tfa
from .models import TenantUser, TwoFactorAuth

PW = 'Str0ng!pass'


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class TwoFactorTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(company_name='Test Co', subdomain='testco')
        self.user = User.objects.create_user('asha', 'asha@example.com', PW)
        self.manager = User.objects.create_user('boss', 'boss@example.com', PW)
        TenantUser.objects.create(user=self.user, tenant=self.tenant, role='employee')
        TenantUser.objects.create(user=self.manager, tenant=self.tenant, role='manager')
        self.c = APIClient()

    # helpers
    def login(self, username='asha', password=PW):
        return self.c.post('/api/accounts/login/', {'company_code': 'testco', 'username': username, 'password': password}, format='json')

    def authed(self, user):
        c = APIClient()
        c.force_authenticate(user)
        c.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))
        return c

    def switch_on_app(self, user=None):
        c = self.authed(user or self.user)
        secret = c.post('/api/accounts/2fa/setup/', {'method': 'totp'}, format='json').data['secret']
        r = c.post('/api/accounts/2fa/enable/', {'method': 'totp', 'code': tfa.totp_now(secret)}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        return secret, r.data['backup_codes']

    # tests
    def test_login_without_2fa_returns_tokens(self):
        r = self.login()
        self.assertEqual(r.status_code, 200)
        self.assertIn('access', r.data)
        self.assertNotIn('two_factor_required', r.data)

    def test_totp_code_matches_rfc6238_vector(self):
        # RFC 6238 appendix B, SHA-1 secret "12345678901234567890", T=59 -> 94287082 (last 6 digits 287082)
        import base64
        secret = base64.b32encode(b'12345678901234567890').decode()
        self.assertEqual(tfa.totp_now(secret, at=59), '287082')

    def test_setup_needs_a_right_code_before_switching_on(self):
        c = self.authed(self.user)
        r = c.post('/api/accounts/2fa/setup/', {'method': 'totp'}, format='json')
        self.assertTrue(r.data['qr'].startswith('data:image/svg+xml;base64,'))
        self.assertIn('otpauth://totp/', r.data['otpauth_url'])
        r = c.post('/api/accounts/2fa/enable/', {'method': 'totp', 'code': '000000'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(TwoFactorAuth.objects.get(user=self.user).is_enabled)

    def test_login_with_app_code(self):
        secret, codes = self.switch_on_app()
        self.assertEqual(len(codes), 10)
        r = self.login()
        self.assertTrue(r.data['two_factor_required'])
        self.assertNotIn('access', r.data)
        challenge = r.data['challenge']
        self.assertEqual(self.c.post('/api/accounts/login/2fa/', {'challenge': challenge, 'code': '111111'}, format='json').status_code, 400)
        # the step the setup used is not "used up"; the current code still works for sign-in
        r = self.c.post('/api/accounts/login/2fa/', {'challenge': challenge, 'code': tfa.totp_now(secret)}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn('access', r.data)
        # the ticket works once only
        r = self.c.post('/api/accounts/login/2fa/', {'challenge': challenge, 'code': tfa.totp_now(secret)}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_same_app_code_cannot_be_used_twice(self):
        secret, _ = self.switch_on_app()
        code = tfa.totp_now(secret)
        ch = self.login().data['challenge']
        self.assertEqual(self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': code}, format='json').status_code, 200)
        ch = self.login().data['challenge']
        self.assertEqual(self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': code}, format='json').status_code, 400)

    def test_backup_code_works_once(self):
        _, codes = self.switch_on_app()
        ch = self.login().data['challenge']
        self.assertEqual(self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': codes[0]}, format='json').status_code, 200)
        ch = self.login().data['challenge']
        self.assertEqual(self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': codes[0]}, format='json').status_code, 400)
        self.assertEqual(TwoFactorAuth.objects.get(user=self.user).backup_codes.__len__(), 9)

    def test_five_wrong_codes_lock_the_login(self):
        secret, _ = self.switch_on_app()
        ch = self.login().data['challenge']
        for _ in range(5):
            r = self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': '000000'}, format='json')
        self.assertIn('Too many wrong codes', r.data['error'])
        r = self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': tfa.totp_now(secret)}, format='json')
        self.assertEqual(r.status_code, 400)            # right code, but locked
        self.assertEqual(self.login().status_code, 400)  # and the password step says so too

    def test_tampered_or_old_ticket_is_refused(self):
        self.switch_on_app()
        ch = self.login().data['challenge']
        self.assertEqual(self.c.post('/api/accounts/login/2fa/', {'challenge': ch + 'x', 'code': '123456'}, format='json').status_code, 400)
        later = time.time() + tfa.CHALLENGE_MAX_AGE + 5
        with mock.patch('django.core.signing.time.time', return_value=later):
            r = self.c.post('/api/accounts/login/2fa/', {'challenge': ch, 'code': '123456'}, format='json')
        self.assertIn('took too long', r.data['error'])

    def test_email_method(self):
        c = self.authed(self.user)
        r = c.post('/api/accounts/2fa/setup/', {'method': 'email'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        code = re.search(r'\b(\d{6})\b', mail.outbox[-1].body).group(1)
        self.assertEqual(c.post('/api/accounts/2fa/enable/', {'method': 'email', 'code': code}, format='json').status_code, 200)
        r = self.login()
        self.assertEqual(r.data['method'], 'email')
        code = re.search(r'\b(\d{6})\b', mail.outbox[-1].body).group(1)
        r = self.c.post('/api/accounts/login/2fa/', {'challenge': r.data['challenge'], 'code': code}, format='json')
        self.assertEqual(r.status_code, 200, r.data)

    def test_email_method_needs_an_address(self):
        self.user.email = ''
        self.user.save()
        r = self.authed(self.user).post('/api/accounts/2fa/setup/', {'method': 'email'}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_switch_off_needs_password_and_code(self):
        secret, _ = self.switch_on_app()
        c = self.authed(self.user)
        self.assertEqual(c.post('/api/accounts/2fa/disable/', {'password': 'wrong', 'code': tfa.totp_now(secret)}, format='json').status_code, 400)
        # a fresh 30-second step is needed: the code above was not consumed (wrong password), so it still works
        r = c.post('/api/accounts/2fa/disable/', {'password': PW, 'code': tfa.totp_now(secret)}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn('access', self.login().data)

    def test_manager_can_reset_a_team_member(self):
        self.switch_on_app()
        mc = self.authed(self.manager)
        team = mc.get('/api/accounts/2fa/team/').data
        self.assertTrue(next(t for t in team if t['username'] == 'asha')['two_factor'])
        self.assertEqual(mc.post(f'/api/accounts/2fa/team/{self.user.id}/reset/').status_code, 200)
        self.assertIn('access', self.login().data)
        # employees cannot use the manager tools
        self.assertEqual(self.authed(self.user).get('/api/accounts/2fa/team/').status_code, 403)

    def test_manager_cannot_reset_someone_from_another_company(self):
        other = Tenant.objects.create(company_name='Other', subdomain='other')
        outsider = User.objects.create_user('out', 'o@example.com', PW)
        TenantUser.objects.create(user=outsider, tenant=other, role='employee')
        r = self.authed(self.manager).post(f'/api/accounts/2fa/team/{outsider.id}/reset/')
        self.assertEqual(r.status_code, 404)
