# apps/documents/models.py

from django.db import models
from apps.tenants.models import Tenant


class TenantLetterhead(models.Model):
    """
    One letterhead config per tenant.

    The tenant uploads a blank A4 PDF — their pre-designed stationery
    (logo, address bar, borders, watermark, footer already printed on it)
    with the CENTRE of the page left white/empty.

    Your system renders quotation content into that white space using
    fixed standard margins (45 mm top, 28 mm bottom, 18 mm left/right).
    Tell every tenant: "Design your header to fit in the top 45 mm and
    your footer to fit in the bottom 28 mm — leave the middle blank."

    Company info here fills the "From" block in every quotation PDF.
    """

    tenant = models.OneToOneField(
        Tenant,
        on_delete=models.CASCADE,
        related_name='letterhead',
    )

    # The tenant's blank letterhead PDF
    letterhead_pdf = models.FileField(
        upload_to='letterheads/pdfs/',
        null=True,
        blank=True,
        help_text=(
            "Blank A4 PDF with the company's pre-designed stationery. "
            "Header must fit within the top 45 mm; footer within the "
            "bottom 28 mm. Leave the middle of each page white/empty."
        ),
    )

    # ── Company info ─────────────────────────────────────────────────────────
    # Used in the "From" block of the quotation document.
    # These override whatever is on the Tenant model if set.
    company_name    = models.CharField(max_length=255, blank=True)
    company_address = models.TextField(blank=True)
    company_city    = models.CharField(
        max_length=100, blank=True,
        help_text="Required for e-invoice generation (IRP SellerDtls.Loc).",
    )
    company_pincode = models.CharField(
        max_length=6, blank=True,
        help_text="6-digit PIN code. Required for e-invoice generation (IRP SellerDtls.Pin).",
    )
    company_phone   = models.CharField(max_length=50,  blank=True)
    company_email   = models.EmailField(blank=True)
    company_gstin   = models.CharField(max_length=20,  blank=True)
    company_pan     = models.CharField(max_length=20,  blank=True)
    company_state   = models.CharField(
        max_length=100, blank=True,
        help_text="Used to determine CGST/SGST (intra-state) vs IGST (inter-state).",
    )

    # ── Bank details — printed at the bottom of every quotation PDF ──────────
    bank_name           = models.CharField(max_length=255, blank=True,
                            help_text="e.g. State Bank of India")
    bank_account_name   = models.CharField(max_length=255, blank=True,
                            help_text="Account holder name as per bank records")
    bank_branch         = models.CharField(max_length=255, blank=True,
                            help_text="Branch name / code")
    bank_account_number = models.CharField(max_length=50,  blank=True,
                            help_text="Bank account number")
    bank_ifsc           = models.CharField(max_length=20,  blank=True,
                            help_text="IFSC code")
    bank_micr           = models.CharField(max_length=20,  blank=True,
                            help_text="MICR code (optional)")

    # Accent colour for table headers inside the PDF
    accent_color = models.CharField(
        max_length=7, default='#122C41',
        help_text="Hex colour for table headers, e.g. #122C41",
    )

    # ── Default Quotation Documents ──
    default_company_profile = models.FileField(
        upload_to='tenant_docs/company_profiles/',
        null=True,
        blank=True,
        help_text="Default Company Profile PDF document for quotations."
    )
    default_manufacturing_capability = models.FileField(
        upload_to='tenant_docs/capabilities/',
        null=True,
        blank=True,
        help_text="Default Manufacturing Capability & QA PDF document for quotations."
    )
    default_customer_references = models.FileField(
        upload_to='tenant_docs/references/',
        null=True,
        blank=True,
        help_text="Default Customer & Project References PDF document for quotations."
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Tenant Letterhead'

    def __str__(self):
        return f"Letterhead — {self.tenant.company_name}"


import os
import uuid
from core.mixins import TenantModelMixin


class DocumentCategory(models.TextChoices):
    SALES_MARKETING  = 'sales-marketing',  'Sales & Marketing'
    CUSTOMER_SUPPORT = 'customer-support', 'Customer Support'
    LOGISTICS        = 'logistics',        'Logistics & Procurement'
    VENDORS          = 'vendors',          'Vendors'
    ENGINEERING      = 'engineering',      'Engineering'
    PURCHASE         = 'purchase',         'Purchase'
    INVENTORY        = 'inventory',        'Inventory'
    QUALITY_CONTROL  = 'quality-control',  'Quality Control'
    GENERAL          = 'general',          'General'


class CompanyDocument(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=255, help_text="Document title")
    category = models.CharField(
        max_length=50,
        choices=DocumentCategory.choices,
        default=DocumentCategory.SALES_MARKETING,
        help_text="Folder / Category for this document",
    )
    description = models.TextField(blank=True, help_text="Brief description of the document contents")
    file = models.FileField(
        upload_to='company_documents/%Y/%m/',
        help_text="Upload document (PDF, Word, Excel, Image, etc.)"
    )
    file_type = models.CharField(max_length=20, blank=True, help_text="File extension (e.g. pdf, docx, xlsx)")
    file_size = models.PositiveIntegerField(default=0, help_text="File size in bytes")
    version = models.CharField(max_length=20, default='1.0', blank=True, help_text="Document version (e.g. 1.0, 2.1)")
    is_active = models.BooleanField(default=True, help_text="Whether this document is visible to users")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Company Document'
        verbose_name_plural = 'Company Documents'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title} ({self.get_category_display()})"

    def save(self, *args, **kwargs):
        if self.file:
            if not self.file_type:
                ext = os.path.splitext(self.file.name)[1].lstrip('.').lower()
                self.file_type = ext
            try:
                if hasattr(self.file, 'size') and self.file.size:
                    self.file_size = self.file.size
            except Exception:
                pass
        super().save(*args, **kwargs)