import uuid
from django.db import models
from django.contrib.auth.models import User
from apps.tenants.models import Tenant


class TenantUser(models.Model):

    ROLE_CHOICES = (
        ('manager', 'Manager'),
        ('employee', 'Employee'),
    )

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)

    is_active = models.BooleanField(default=True)
    session_key = models.UUIDField(default=uuid.uuid4)

    def __str__(self):
        return f"{self.user.username} - {self.tenant.company_name}"
    
    
# Add to existing imports
import secrets
from django.utils import timezone
from datetime import timedelta

class PasswordResetToken(models.Model):
    """
    Model to store password reset tokens with expiry
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    token = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)

    def save(self, *args, **kwargs):
        if not self.token:
            # Generate a secure random token
            self.token = secrets.token_urlsafe(32)
        if not self.expires_at:
            # Token expires in 1 hour
            self.expires_at = timezone.now() + timedelta(hours=1)
        super().save(*args, **kwargs)

    def is_valid(self):
        """Check if token is still valid (not expired and not used)"""
        return not self.is_used and timezone.now() < self.expires_at

    def __str__(self):
        return f"Reset token for {self.user.email} - {self.created_at}"


class TwoFactorAuth(models.Model):
    """
    Optional two-step sign-in for one login (each person switches it on or off under Security).
    method: 'totp' = 6-digit code from an authenticator app (Google / Microsoft Authenticator),
            'email' = 6-digit code e-mailed at sign-in.
    Secrets and codes never leave the server except the setup QR / key shown once to the owner.
    Logic lives in apps/accounts/twofactor.py.
    """
    METHOD_CHOICES = (
        ('totp', 'Authenticator app'),
        ('email', 'Email code'),
    )

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='two_factor')
    method = models.CharField(max_length=10, choices=METHOD_CHOICES, default='totp')
    is_enabled = models.BooleanField(default=False)
    secret = models.CharField(max_length=64, blank=True)            # base32 key of the active authenticator
    pending_secret = models.CharField(max_length=64, blank=True)    # key shown during setup, until the first code proves it
    last_totp_step = models.BigIntegerField(default=0)              # a code is accepted once (no replay)
    backup_codes = models.JSONField(default=list, blank=True)       # sha256 of unused one-time backup codes
    email_code_hash = models.CharField(max_length=128, blank=True)
    email_code_expires = models.DateTimeField(null=True, blank=True)
    challenge_nonce = models.CharField(max_length=64, blank=True)   # the sign-in attempt waiting for a code
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    enabled_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"2FA for {self.user.username} ({'on' if self.is_enabled else 'off'})"
