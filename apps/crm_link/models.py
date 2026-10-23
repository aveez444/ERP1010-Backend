# apps/crm_link/models.py
"""
ERP ↔ ApoCorp CRM bridge.

  CrmLinkSettings   one per company: the CRM's address + API key (ERP → CRM calls), the webhook signing secret
                    (CRM → ERP messages) and the rules (when to make customers, enquiries, what to send)
  CrmLink           "this ERP record is that CRM record" + a fingerprint of what was last sent, so a sync only
                    sends what changed (customers, items, won deals → enquiries, orders / invoices / payments)
  CrmInbox          every webhook message the CRM sent, once (repeats are ignored), with what the ERP did with it
"""
import uuid

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin


class CrmLinkSettings(models.Model):
    CUSTOMER_RULES = [
        ('won', 'When a deal is won'),
        ('all', 'For every new CRM account'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)   # also the webhook address
    tenant = models.OneToOneField('tenants.Tenant', on_delete=models.CASCADE, related_name='crm_link_settings')
    enabled = models.BooleanField(default=False)
    crm_url = models.CharField(max_length=255, blank=True, help_text='e.g. https://crm.apocorp.com')
    api_key = models.CharField(max_length=200, blank=True, help_text='CRM → Setup → API & webhooks → New key (read and write)')
    webhook_secret = models.CharField(max_length=100, blank=True, help_text='Shown once when the webhook is made in the CRM')

    customer_rule = models.CharField(max_length=10, choices=CUSTOMER_RULES, default='won')
    create_enquiries = models.BooleanField(default=True, help_text='Won CRM deal → ERP enquiry')
    create_quotations = models.BooleanField(default=True, help_text='… with a draft quotation from the deal products')
    push_customers = models.BooleanField(default=True, help_text='Send every ERP customer to the CRM')
    push_items = models.BooleanField(default=True, help_text='Send ERP items to the CRM product list')
    push_documents = models.BooleanField(default=True, help_text='Send orders, invoices, payments and deliveries')
    default_assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                         help_text='Enquiries go to this person when the CRM owner has no ERP login')

    last_sync_at = models.DateTimeField(null=True, blank=True)
    last_sync_result = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'CRM link — {self.tenant}'

    @property
    def ready(self):
        return bool(self.enabled and self.crm_url and self.api_key)


class CrmLink(TenantModelMixin):
    OBJECTS = [
        ('customer', 'Customer ↔ account'),
        ('product', 'Item ↔ product'),
        ('enquiry', 'Enquiry ← won deal'),
        ('document', 'Order / invoice / payment sent'),
    ]

    object = models.CharField(max_length=10, choices=OBJECTS)
    erp_id = models.CharField(max_length=100, help_text='ERP primary key (documents: kind:number)')
    erp_code = models.CharField(max_length=100, blank=True, help_text='Customer code / part no. / enquiry no.')
    crm_id = models.CharField(max_length=64, blank=True)
    linked_in_crm = models.BooleanField(default=False, help_text='The CRM knows our code (link call made)')
    sent_hash = models.CharField(max_length=64, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant', 'object', 'erp_id'], name='crm_link_unique_erp')]
        indexes = [models.Index(fields=['tenant', 'object', 'crm_id'])]

    def __str__(self):
        return f'{self.object} {self.erp_code or self.erp_id} ↔ {self.crm_id}'


class CrmInbox(TenantModelMixin):
    STATUSES = [
        ('done', 'Done'),
        ('ignored', 'Nothing to do'),
        ('failed', 'Failed'),
    ]

    event_id = models.CharField(max_length=64)
    event_type = models.CharField(max_length=60)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUSES, default='done')
    result = models.CharField(max_length=255, blank=True)
    error = models.TextField(blank=True)
    attempts = models.PositiveIntegerField(default=1)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-received_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'event_id'], name='crm_inbox_unique_event')]

    def __str__(self):
        return f'{self.event_type} {self.event_id} ({self.status})'
