# apps/finance/models_p2.py
"""
Phase 2 tables: AI bill capture, assistant log, Guardian reviews, forecast snapshots,
month-end close checklist, the tamper-evident ledger seal chain, the auditor portal,
collections and interest on overdue bills.

Imported at the bottom of models.py so Django registers them in the finance app.
Nothing here writes LedgerEntry rows — postings still go only through services._post().
"""

import uuid

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

from .models import AccountingPeriod, Ledger, LedgerEntry, Voucher


# ─────────────────────────────────────────────────────────────────────────────
# AI bill capture
# ─────────────────────────────────────────────────────────────────────────────

class BillCapture(TenantModelMixin):
    """One uploaded supplier bill: what was read from it, and the draft voucher made from it."""
    STATUS = (('READ', 'Read — check and create'), ('MANUAL', 'Needs typing'), ('DRAFTED', 'Draft voucher created'),
              ('DISCARDED', 'Discarded'))
    ENGINES = (('claude', 'Claude AI'), ('text', 'Text in the PDF'), ('manual', 'Typed by hand'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    file         = models.FileField(upload_to='finance_captures/%Y/%m/')
    file_name    = models.CharField(max_length=200, blank=True)
    content_type = models.CharField(max_length=80, blank=True)
    file_hash    = models.CharField(max_length=64, db_index=True)
    status       = models.CharField(max_length=10, choices=STATUS, default='READ')
    engine       = models.CharField(max_length=10, choices=ENGINES, default='text')
    extracted    = models.JSONField(default=dict, blank=True, help_text='Fields read from the bill')
    confidence   = models.PositiveSmallIntegerField(default=0)
    warnings     = models.JSONField(default=list, blank=True)
    supplier     = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    voucher      = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Ask-your-books assistant
# ─────────────────────────────────────────────────────────────────────────────

class AssistantLog(TenantModelMixin):
    """Every question asked and how it was answered — so admins can see what was shared with the AI."""
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question   = models.TextField()
    answer     = models.TextField(blank=True)
    engine     = models.CharField(max_length=10, default='offline')
    tools_used = models.JSONField(default=list, blank=True)
    user       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Guardian 2.0 — a person's verdict on a finding
# ─────────────────────────────────────────────────────────────────────────────

class GuardianReview(TenantModelMixin):
    STATUS = (('OK', 'Checked — it is fine'), ('FALSE_ALARM', 'False alarm'), ('ESCALATED', 'Escalated'))
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key         = models.CharField(max_length=80, help_text='Stable fingerprint of the finding')
    kind        = models.CharField(max_length=30, blank=True)
    title       = models.CharField(max_length=200, blank=True)
    status      = models.CharField(max_length=12, choices=STATUS, default='OK')
    note        = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    reviewed_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-reviewed_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'key'], name='unique_guardian_review')]


# ─────────────────────────────────────────────────────────────────────────────
# Learning cash forecast — what we predicted each week, to measure accuracy
# ─────────────────────────────────────────────────────────────────────────────

class ForecastSnapshot(TenantModelMixin):
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    week_start = models.DateField(help_text='Monday of the week the forecast was made')
    opening    = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    weeks      = models.JSONField(default=list, help_text='[{week_start, inflow, outflow}] as predicted')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-week_start']
        constraints = [models.UniqueConstraint(fields=['tenant', 'week_start'], name='unique_forecast_week')]


# ─────────────────────────────────────────────────────────────────────────────
# Month-end close
# ─────────────────────────────────────────────────────────────────────────────

class CloseTask(TenantModelMixin):
    """A company's own close step (e.g. 'Stock count sheet received'), repeated every month."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title       = models.CharField(max_length=150)
    description = models.CharField(max_length=300, blank=True)
    owner       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    due_day     = models.PositiveSmallIntegerField(default=5, help_text='Days after month-end it should be done')
    sequence    = models.PositiveSmallIntegerField(default=100)
    is_active   = models.BooleanField(default=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sequence', 'title']


class CloseSignoff(TenantModelMixin):
    """Someone ticked a close step (automatic check overridden, or a custom task done) for one month."""
    STATUS = (('DONE', 'Done'), ('NOT_NEEDED', 'Not needed this month'))
    id       = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    period   = models.ForeignKey(AccountingPeriod, on_delete=models.CASCADE, related_name='signoffs')
    item_key = models.CharField(max_length=60)
    status   = models.CharField(max_length=12, choices=STATUS, default='DONE')
    note     = models.CharField(max_length=300, blank=True)
    by       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    at       = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['period', 'item_key'], name='unique_close_signoff')]


# ─────────────────────────────────────────────────────────────────────────────
# Tamper-evident ledger: every posted entry is sealed into a hash chain
# ─────────────────────────────────────────────────────────────────────────────

class LedgerSealQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PermissionError('Ledger seals are permanent.')

    def delete(self):
        raise PermissionError('Ledger seals are permanent.')


class LedgerSeal(TenantModelMixin):
    """
    seal n = SHA-256(seal n-1 + the entry's fields). Changing, deleting or back-inserting any
    posted entry — even directly in the database — breaks the chain from that point on.
    """
    id        = models.BigAutoField(primary_key=True)
    seq       = models.PositiveBigIntegerField()
    entry     = models.OneToOneField(LedgerEntry, on_delete=models.PROTECT, related_name='seal')
    prev_hash = models.CharField(max_length=64)
    hash      = models.CharField(max_length=64)
    sealed_at = models.DateTimeField(auto_now_add=True)

    objects = LedgerSealQuerySet.as_manager()

    class Meta:
        ordering = ['seq']
        constraints = [models.UniqueConstraint(fields=['tenant', 'seq'], name='unique_seal_seq')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionError('Ledger seals are permanent.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError('Ledger seals are permanent.')


class ChainAnchor(TenantModelMixin):
    """A published fingerprint of the chain at a point in time — keep a copy outside the system."""
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    seq        = models.PositiveBigIntegerField()
    hash       = models.CharField(max_length=64)
    entries    = models.PositiveIntegerField(default=0)
    note       = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Auditor portal
# ─────────────────────────────────────────────────────────────────────────────

class AuditEngagement(TenantModelMixin):
    STATUS = (('OPEN', 'In progress'), ('CLOSED', 'Completed'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name         = models.CharField(max_length=120, help_text='e.g. Statutory audit FY 2025-26')
    period_from  = models.DateField()
    period_to    = models.DateField()
    auditors     = models.ManyToManyField(User, blank=True, related_name='audit_engagements')
    access_until = models.DateField(null=True, blank=True, help_text="Auditors lose access after this date")
    materiality  = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status       = models.CharField(max_length=10, choices=STATUS, default='OPEN')
    notes        = models.TextField(blank=True)
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-period_to', 'name']


class AuditSample(TenantModelMixin):
    METHODS = (('RANDOM', 'Random'), ('MUS', 'Monetary unit (value-weighted)'), ('TOP', 'Largest items'),
               ('STRATIFIED', 'Stratified by amount'), ('GUARDIAN', 'Guardian-flagged'))
    id               = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    engagement       = models.ForeignKey(AuditEngagement, on_delete=models.CASCADE, related_name='samples')
    name             = models.CharField(max_length=120, blank=True)
    method           = models.CharField(max_length=12, choices=METHODS)
    params           = models.JSONField(default=dict, blank=True)
    seed             = models.PositiveIntegerField(default=0)
    population_count = models.PositiveIntegerField(default=0)
    population_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    created_by       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at       = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class AuditSampleItem(models.Model):
    STATUS = (('PENDING', 'Not checked'), ('VERIFIED', 'Verified'), ('EXCEPTION', 'Exception'))
    sample      = models.ForeignKey(AuditSample, on_delete=models.CASCADE, related_name='items')
    voucher     = models.ForeignKey(Voucher, on_delete=models.PROTECT, related_name='+')
    reason      = models.CharField(max_length=200, blank=True)
    status      = models.CharField(max_length=10, choices=STATUS, default='PENDING')
    note        = models.CharField(max_length=500, blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['id']


class AuditQuery(TenantModelMixin):
    STATUS = (('OPEN', 'Waiting for reply'), ('ANSWERED', 'Answered'), ('CLOSED', 'Closed'))
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    engagement  = models.ForeignKey(AuditEngagement, on_delete=models.CASCADE, related_name='queries')
    voucher     = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    subject     = models.CharField(max_length=150)
    question    = models.TextField()
    status      = models.CharField(max_length=10, choices=STATUS, default='OPEN')
    answer      = models.TextField(blank=True)
    raised_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    raised_at   = models.DateTimeField(auto_now_add=True)
    answered_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    answered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['status', '-raised_at']


# ─────────────────────────────────────────────────────────────────────────────
# Smart collections & interest on overdue bills
# ─────────────────────────────────────────────────────────────────────────────

class CollectionAction(TenantModelMixin):
    CHANNELS = (('EMAIL', 'Email'), ('WHATSAPP', 'WhatsApp'), ('CALL', 'Phone call'), ('SMS', 'SMS'),
                ('LETTER', 'Letter'), ('NOTE', 'Note'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    party        = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='collection_actions')
    channel      = models.CharField(max_length=10, choices=CHANNELS)
    tone         = models.CharField(max_length=10, blank=True)
    message      = models.TextField(blank=True)
    amount       = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    bills        = models.JSONField(default=list, blank=True)
    promise_date = models.DateField(null=True, blank=True, help_text='Customer promised to pay by')
    status       = models.CharField(max_length=10, default='LOGGED', help_text='SENT, LOGGED or FAILED')
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class InterestCharge(TenantModelMixin):
    """Interest charged on one overdue bill up to a date — so the same days are never charged twice."""
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    party          = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='interest_charges')
    bill_reference = models.CharField(max_length=100)
    from_date      = models.DateField()
    upto_date      = models.DateField()
    principal      = models.DecimalField(max_digits=18, decimal_places=2)
    rate           = models.DecimalField(max_digits=6, decimal_places=2)
    amount         = models.DecimalField(max_digits=18, decimal_places=2)
    voucher        = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-upto_date']
