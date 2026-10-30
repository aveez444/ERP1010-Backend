import uuid
from django.db import models, transaction
from django.contrib.auth.models import User
from django.utils import timezone
from apps.tenants.models import Tenant


class SupportTicket(models.Model):
    """
    Central multi-tenant support ticket created by any tenant user (Manager or Employee).
    Tracks issue details, client environment, dev assignments, internal notes, and resolutions.
    """
    CATEGORY_CHOICES = [
        ('BUG', 'Bug / Malfunction'),
        ('UI_UX', 'Display / Layout Glitch'),
        ('CALCULATION', 'GST / Pricing Calculation'),
        ('PERFORMANCE', 'Slow Loading / Freeze'),
        ('FEATURE', 'Feature Suggestion'),
        ('OTHER', 'General Support'),
    ]

    SEVERITY_CHOICES = [
        ('LOW', 'Low - Minor cosmetic issue'),
        ('MEDIUM', 'Medium - Normal workflow issue'),
        ('HIGH', 'High - Severely hindering work'),
        ('CRITICAL', 'Critical - System blocker / Cannot proceed'),
    ]

    STATUS_CHOICES = [
        ('OPEN', 'Open'),
        ('IN_PROGRESS', 'In Progress'),
        ('RESOLVED', 'Resolved'),
        ('CLOSED', 'Closed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ticket_number = models.CharField(max_length=50, unique=True, blank=True)

    # Multi-tenant link
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='support_tickets')
    tenant_name = models.CharField(max_length=200, blank=True)

    # Submitter info
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='submitted_support_tickets')
    created_by_name = models.CharField(max_length=200, blank=True)
    created_by_email = models.EmailField(blank=True)
    created_by_role = models.CharField(max_length=50, blank=True)

    # Issue particulars
    title = models.CharField(max_length=255)
    description = models.TextField()
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, default='BUG')
    severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default='MEDIUM')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='OPEN')

    # Auto-captured client context
    page_url = models.CharField(max_length=500, blank=True, help_text='Exact URL where issue occurred')
    browser_info = models.CharField(max_length=255, blank=True)
    attachment = models.FileField(upload_to='support_attachments/', null=True, blank=True)

    # Developer / Internal assignment & resolution
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_support_tickets')
    assigned_to_name = models.CharField(max_length=200, blank=True)
    resolution_note = models.TextField(blank=True, help_text='Summary of fix or update provided to user')
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_support_tickets')
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['status', 'severity']),
            models.Index(fields=['created_at']),
        ]

    def save(self, *args, **kwargs):
        if not self.ticket_number:
            with transaction.atomic():
                year = timezone.now().year
                last = (
                    SupportTicket.objects
                    .select_for_update()
                    .filter(ticket_number__startswith=f"TKT-{year}-")
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.ticket_number:
                    try:
                        number = int(last.ticket_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                self.ticket_number = f"TKT-{year}-{number:04d}"

        if self.tenant and not self.tenant_name:
            self.tenant_name = self.tenant.company_name or self.tenant.subdomain

        if self.created_by:
            if not self.created_by_name:
                self.created_by_name = (
                    f"{self.created_by.first_name} {self.created_by.last_name}".strip()
                    or self.created_by.username
                )
            if not self.created_by_email:
                self.created_by_email = self.created_by.email

        if self.status == 'RESOLVED' and not self.resolved_at:
            self.resolved_at = timezone.now()
        elif self.status == 'CLOSED' and not self.closed_at:
            self.closed_at = timezone.now()

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.ticket_number} - {self.title} ({self.tenant_name})"


class TicketMessage(models.Model):
    """
    Communication trail for a ticket.
    Supports both client-facing messages and internal dev/staff notes.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ticket = models.ForeignKey(SupportTicket, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    sender_name = models.CharField(max_length=200, blank=True)
    sender_role = models.CharField(max_length=50, blank=True)
    message = models.TextField()
    is_internal = models.BooleanField(default=False, help_text='True if visible only to technicians/devs')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def save(self, *args, **kwargs):
        if self.sender and not self.sender_name:
            self.sender_name = (
                f"{self.sender.first_name} {self.sender.last_name}".strip()
                or self.sender.username
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Message by {self.sender_name} on {self.ticket.ticket_number}"
