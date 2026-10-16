# apps/finance/models_erp.py
"""
ERP link tables — how Finance knows which ERP record became which ledger or voucher.

  ErpLinkSettings  one row per company: on/off, auto-post or review, default ledgers, who gets Finance access
  ErpPartyLink     ERP customer / vendor  →  its Sundry Debtor / Creditor ledger (survives renames)
  ErpDocument      ERP sales invoice, vendor bill, PO advance or customer receipt  →  the voucher made from it

Imported at the bottom of models.py so Django registers them in the finance app.
Nothing here writes LedgerEntry rows — erp_link.py builds vouchers and posts them through services.
"""

import uuid

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

from .models import Ledger, Voucher


class ErpLinkSettings(models.Model):
    """How ERP documents reach the books, for one company."""
    tenant = models.OneToOneField('tenants.Tenant', on_delete=models.CASCADE, related_name='erp_link_settings')
    enabled = models.BooleanField(default=True, help_text='Off = ERP documents are not sent to Finance (nothing is queued)')
    auto_post = models.BooleanField(default=True, help_text='On = vouchers are submitted at once (approval rules still apply). '
                                                            'Off = they wait as drafts for an accountant to check and post.')

    sales_ledger    = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                        help_text='Income ledger for ERP sales invoices (blank = Sales Account)')
    purchase_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                        help_text='Ledger debited for approved vendor bills (blank = Purchase Account)')
    receipt_bank_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                            help_text='Bank account customer payments on proformas are received into')

    STOCK_SOURCES = [('AUTO', 'Automatic'), ('FINANCE', 'Finance inventory'), ('ERP', 'ERP Inventory module')]
    stock_source = models.CharField(max_length=10, choices=STOCK_SOURCES, default='AUTO',
                                    help_text='Where the month-end closing stock value comes from. Automatic = Finance '
                                              'inventory when it is switched on in Finance settings, otherwise the ERP Inventory module')

    manager_role  = models.ForeignKey('finance.FinanceRole', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                      help_text='Finance role given to ERP managers who have no role yet (blank = Administrator)')
    employee_role = models.ForeignKey('finance.FinanceRole', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                      help_text='Finance role given to ERP employees who have no role yet (blank = No access)')

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'ERP link — {self.tenant}'


class ErpPartyLink(TenantModelMixin):
    KIND_CHOICES = [('CUSTOMER', 'Customer'), ('VENDOR', 'Vendor')]

    kind       = models.CharField(max_length=10, choices=KIND_CHOICES)
    erp_id     = models.CharField(max_length=64)
    erp_code   = models.CharField(max_length=30, blank=True)
    ledger     = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='erp_links')
    synced_at  = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant', 'kind', 'erp_id'], name='unique_erp_party_link')]

    def __str__(self):
        return f'{self.kind} {self.erp_code or self.erp_id} → {self.ledger.name}'


class ErpDocType(models.TextChoices):
    SALES_INVOICE    = 'SALES_INVOICE',    'Sales invoice'
    VENDOR_BILL      = 'VENDOR_BILL',      'Vendor bill'
    PO_ADVANCE       = 'PO_ADVANCE',       'PO advance payment'
    CUSTOMER_RECEIPT = 'CUSTOMER_RECEIPT', 'Customer payment (proforma)'


class ErpDocStatus(models.TextChoices):
    WAITING   = 'WAITING',   'Waiting for Finance setup'
    FAILED    = 'FAILED',    'Needs attention'
    DRAFT     = 'DRAFT',     'Draft — to be checked'
    SUBMITTED = 'SUBMITTED', 'Posted / awaiting approval'
    CANCELLED = 'CANCELLED', 'Cancelled in ERP'


class ErpDocument(TenantModelMixin):
    """One ERP document on its way to (or already in) the books. Unique per document, so nothing posts twice."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    doc_type    = models.CharField(max_length=20, choices=ErpDocType.choices)
    erp_id      = models.CharField(max_length=64)
    erp_number  = models.CharField(max_length=100, blank=True)
    doc_date    = models.DateField(null=True, blank=True)
    party_name  = models.CharField(max_length=255, blank=True)
    amount      = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    status      = models.CharField(max_length=12, choices=ErpDocStatus.choices, default=ErpDocStatus.WAITING)
    voucher     = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='erp_documents')
    error       = models.TextField(blank=True)
    attempts    = models.PositiveIntegerField(default=0)
    payload     = models.JSONField(default=dict, blank=True, help_text='Extra details given by the ERP (bank ledger, mode …)')
    created_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'doc_type', 'erp_id'], name='unique_erp_document')]
        indexes = [models.Index(fields=['tenant', 'status'])]

    def __str__(self):
        return f'{self.get_doc_type_display()} {self.erp_number} ({self.status})'
