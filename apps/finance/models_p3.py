# apps/finance/models_p3.py
"""
Phase 3 tables: branches / GSTINs, analysis tags (dimensions), inventory, cheques and bank
payment files, live bank feeds, saved & scheduled reports, group consolidation, API keys and
webhooks, and the log of direct e-invoice / e-way bill calls.

Imported at the bottom of models.py so Django registers them in the finance app.
Nothing here writes LedgerEntry rows — postings still go only through services._post().
"""

import uuid

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

from .models import Ledger, Voucher


# ─────────────────────────────────────────────────────────────────────────────
# Branches (each may have its own GSTIN and its own voucher numbers)
# ─────────────────────────────────────────────────────────────────────────────

class Branch(TenantModelMixin):
    """
    A location of the company. Vouchers without a branch belong to the head office, which uses
    the GSTIN and address in Finance Settings. A branch with its own GSTIN files its own returns.
    """
    id            = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code          = models.CharField(max_length=4, help_text='Short code printed in voucher numbers, e.g. MUM')
    name          = models.CharField(max_length=100)
    gstin         = models.CharField(max_length=15, blank=True)
    state         = models.CharField(max_length=100, blank=True)
    address_line1 = models.CharField(max_length=100, blank=True)
    address_line2 = models.CharField(max_length=100, blank=True)
    city          = models.CharField(max_length=60, blank=True)
    pincode       = models.CharField(max_length=6, blank=True)
    phone         = models.CharField(max_length=15, blank=True)
    email         = models.EmailField(blank=True)
    own_series    = models.BooleanField(default=True, help_text='Number vouchers separately: SAL/MUM/26-27/00001')
    is_active     = models.BooleanField(default=True)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'code'], name='unique_branch_code'),
            models.UniqueConstraint(fields=['tenant', 'name'], name='unique_branch_name'),
        ]

    def save(self, *args, **kwargs):
        self.code = (self.code or '').strip().upper()
        self.gstin = (self.gstin or '').strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


# ─────────────────────────────────────────────────────────────────────────────
# Analysis tags (dimensions): Department, Project, Plant … on top of cost centres
# ─────────────────────────────────────────────────────────────────────────────

class Dimension(TenantModelMixin):
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name         = models.CharField(max_length=60, help_text='e.g. Department, Project, Plant')
    required_for = models.JSONField(default=list, blank=True,
                                    help_text="Ledger natures that must carry this tag: ['EXPENSE', 'INCOME']")
    sequence     = models.PositiveSmallIntegerField(default=10)
    is_active    = models.BooleanField(default=True)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sequence', 'name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='unique_dimension_name')]

    def __str__(self):
        return self.name


class DimensionValue(TenantModelMixin):
    id        = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dimension = models.ForeignKey(Dimension, on_delete=models.CASCADE, related_name='values')
    code      = models.CharField(max_length=20, blank=True)
    name      = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['dimension', 'name'], name='unique_dimension_value')]

    def __str__(self):
        return f'{self.dimension.name}: {self.name}'


# ─────────────────────────────────────────────────────────────────────────────
# Inventory
# ─────────────────────────────────────────────────────────────────────────────

class Godown(TenantModelMixin):
    """A store / warehouse where stock is kept."""
    id        = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name      = models.CharField(max_length=100)
    branch    = models.ForeignKey(Branch, on_delete=models.SET_NULL, null=True, blank=True, related_name='godowns')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='unique_godown_name')]

    def __str__(self):
        return self.name


class StockItem(TenantModelMixin):
    id              = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code            = models.CharField(max_length=30, blank=True)
    name            = models.CharField(max_length=150)
    category        = models.CharField(max_length=60, blank=True)
    unit            = models.CharField(max_length=8, default='NOS', help_text='GST unit (UQC): NOS, KGS, MTR …')
    hsn             = models.CharField(max_length=10, blank=True)
    gst_rate        = models.DecimalField(max_digits=5, decimal_places=2, default=18)
    is_service      = models.BooleanField(default=False, help_text='Services are billed but never counted as stock')
    sales_ledger    = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    purchase_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    sale_rate       = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    purchase_rate   = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    reorder_level   = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    opening_qty     = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    opening_value   = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    opening_godown  = models.ForeignKey(Godown, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    is_active       = models.BooleanField(default=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='unique_stock_item_name')]

    def save(self, *args, **kwargs):
        self.unit = (self.unit or 'NOS').strip().upper()[:8]
        if not self.code:
            from .services import next_master_code
            self.code = next_master_code(StockItem, self.tenant, 'code', 'ITM')
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class StockJournal(TenantModelMixin):
    """Stock moved without a sale or purchase: godown transfer, physical-count adjustment, consumption."""
    KINDS = (('TRANSFER', 'Transfer between godowns'), ('ADJUST', 'Physical count adjustment'),
             ('CONSUME', 'Consumed / written off'))
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number     = models.CharField(max_length=20, blank=True)
    date       = models.DateField()
    kind       = models.CharField(max_length=10, choices=KINDS)
    narration  = models.CharField(max_length=300, blank=True)
    is_cancelled = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-created_at']


class StockMovement(TenantModelMixin):
    """
    One item moving in or out of a godown. Created when a purchase / sales voucher with item
    rows is posted, or from a stock journal. Cost of goods out is worked out (weighted average)
    when reports run, so a back-dated purchase re-prices later sales automatically.
    """
    KINDS = (('OPENING', 'Opening'), ('PURCHASE', 'Purchase'), ('SALES', 'Sales'), ('SALES_RETURN', 'Sales return'),
             ('PURCHASE_RETURN', 'Purchase return'), ('TRANSFER', 'Transfer'), ('ADJUST', 'Adjustment'),
             ('CONSUME', 'Consumption'))
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item       = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name='movements')
    godown     = models.ForeignKey(Godown, on_delete=models.PROTECT, null=True, blank=True, related_name='movements')
    date       = models.DateField()
    kind       = models.CharField(max_length=16, choices=KINDS)
    qty_in     = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    qty_out    = models.DecimalField(max_digits=18, decimal_places=3, default=0)
    value_in   = models.DecimalField(max_digits=18, decimal_places=2, default=0, help_text='Cost of goods coming in')
    sale_value = models.DecimalField(max_digits=18, decimal_places=2, default=0, help_text='Billed value of goods going out')
    voucher    = models.ForeignKey(Voucher, on_delete=models.PROTECT, null=True, blank=True, related_name='stock_movements')
    journal    = models.ForeignKey(StockJournal, on_delete=models.CASCADE, null=True, blank=True, related_name='movements')
    is_cancelled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date', 'created_at']
        indexes = [models.Index(fields=['tenant', 'item', 'date'])]


class StockValuation(TenantModelMixin):
    """Month-end: the stock value worked out from movements, and the journal that brought the books in line."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    as_of       = models.DateField()
    stock_value = models.DecimalField(max_digits=18, decimal_places=2)
    book_value  = models.DecimalField(max_digits=18, decimal_places=2)
    voucher     = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-as_of', '-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Cheques and bank payment files
# ─────────────────────────────────────────────────────────────────────────────

class ChequeLayout(TenantModelMixin):
    """Where each field sits on this bank's cheque leaf, in millimetres from the top-left corner."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_ledger = models.OneToOneField(Ledger, on_delete=models.CASCADE, related_name='cheque_layout')
    width_mm    = models.DecimalField(max_digits=6, decimal_places=1, default=203)
    height_mm   = models.DecimalField(max_digits=6, decimal_places=1, default=92)
    fields      = models.JSONField(default=dict)
    font_size   = models.PositiveSmallIntegerField(default=12)
    print_ac_payee = models.BooleanField(default=True)
    updated_at  = models.DateTimeField(auto_now=True)


class ChequeBook(TenantModelMixin):
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_ledger  = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='cheque_books')
    first_number = models.PositiveIntegerField()
    last_number  = models.PositiveIntegerField()
    digits       = models.PositiveSmallIntegerField(default=6)
    received_on  = models.DateField(null=True, blank=True)
    is_active    = models.BooleanField(default=True)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Cheque(TenantModelMixin):
    """Cheque register: every leaf used — issued against a payment voucher, spoilt, or cancelled."""
    STATUS = (('ISSUED', 'Issued'), ('PRINTED', 'Printed'), ('CLEARED', 'Cleared'), ('CANCELLED', 'Cancelled'),
              ('SPOILT', 'Spoilt leaf'))
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_ledger = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='cheques')
    book        = models.ForeignKey(ChequeBook, on_delete=models.SET_NULL, null=True, blank=True, related_name='cheques')
    number      = models.CharField(max_length=12)
    cheque_date = models.DateField(null=True, blank=True)
    payee       = models.CharField(max_length=150, blank=True)
    amount      = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    voucher     = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='cheques')
    status      = models.CharField(max_length=10, choices=STATUS, default='ISSUED')
    note        = models.CharField(max_length=200, blank=True)
    print_count = models.PositiveSmallIntegerField(default=0)
    created_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'bank_ledger', 'number'], name='unique_cheque_number')]


class BankFileFormat(TenantModelMixin):
    """Column layout of the bulk-payment upload file a bank accepts (one per bank ledger)."""
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_ledger = models.OneToOneField(Ledger, on_delete=models.CASCADE, related_name='bank_file_format')
    preset      = models.CharField(max_length=20, default='GENERIC')
    columns     = models.JSONField(default=list)
    delimiter   = models.CharField(max_length=2, default=',')
    header_row  = models.BooleanField(default=True)
    date_format = models.CharField(max_length=12, default='%d/%m/%Y')
    extension   = models.CharField(max_length=5, default='csv')
    updated_at  = models.DateTimeField(auto_now=True)


class PaymentBatch(TenantModelMixin):
    """Several supplier payments made together: one payment voucher each, plus the bank upload file."""
    STATUS = (('DRAFT', 'Draft'), ('CREATED', 'Vouchers created'), ('EXPORTED', 'File downloaded'), ('DONE', 'Paid'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    number       = models.CharField(max_length=20, blank=True)
    bank_ledger  = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='payment_batches')
    payment_date = models.DateField()
    mode         = models.CharField(max_length=6, default='NEFT')
    status       = models.CharField(max_length=10, choices=STATUS, default='DRAFT')
    total        = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    note         = models.CharField(max_length=200, blank=True)
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)
    exported_at  = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']


class PaymentBatchLine(models.Model):
    batch          = models.ForeignKey(PaymentBatch, on_delete=models.CASCADE, related_name='lines')
    party          = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='+')
    bill_reference = models.CharField(max_length=100, blank=True)
    amount         = models.DecimalField(max_digits=18, decimal_places=2)
    beneficiary    = models.CharField(max_length=150, blank=True)
    account_number = models.CharField(max_length=30, blank=True)
    ifsc           = models.CharField(max_length=15, blank=True)
    voucher        = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    status         = models.CharField(max_length=12, default='READY')
    message        = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['id']


# ─────────────────────────────────────────────────────────────────────────────
# Live bank feeds
# ─────────────────────────────────────────────────────────────────────────────

class BankFeed(TenantModelMixin):
    """
    Pulls statements in automatically: from a folder the bank's host-to-host (SFTP) link or
    net-banking download writes to, or from an e-mail inbox the bank sends statements to.
    Passwords are never stored here — only the NAME of a line in backend/.env that holds them.
    """
    SOURCES = (('FOLDER', 'Folder'), ('IMAP', 'E-mail inbox'))
    id            = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_ledger   = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='bank_feeds')
    source        = models.CharField(max_length=6, choices=SOURCES, default='FOLDER')
    folder_path   = models.CharField(max_length=300, blank=True)
    imap_host     = models.CharField(max_length=120, blank=True)
    imap_user     = models.CharField(max_length=120, blank=True)
    imap_password_env = models.CharField(max_length=60, blank=True, help_text='Name of the .env line holding the password')
    imap_folder   = models.CharField(max_length=60, default='INBOX')
    sender_filter = models.CharField(max_length=120, blank=True, help_text='Only mails from this address / domain')
    pdf_password_env = models.CharField(max_length=60, blank=True, help_text='.env line with the PDF statement password')
    is_active     = models.BooleanField(default=True)
    last_checked  = models.DateTimeField(null=True, blank=True)
    last_status   = models.CharField(max_length=300, blank=True)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class BankFeedFile(TenantModelMixin):
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    feed       = models.ForeignKey(BankFeed, on_delete=models.CASCADE, related_name='files')
    file_name  = models.CharField(max_length=200)
    file_hash  = models.CharField(max_length=64)
    statement  = models.ForeignKey('finance.BankStatement', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    new_lines  = models.PositiveIntegerField(default=0)
    matched    = models.PositiveIntegerField(default=0)
    status     = models.CharField(max_length=10, default='IMPORTED')
    message    = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['feed', 'file_hash'], name='unique_feed_file')]


# ─────────────────────────────────────────────────────────────────────────────
# Saved views and scheduled report e-mails
# ─────────────────────────────────────────────────────────────────────────────

class SavedReport(TenantModelMixin):
    # ERP: custom_reports also has a SavedReport, so this one needs its own name on Tenant.
    tenant     = models.ForeignKey('tenants.Tenant', on_delete=models.CASCADE, related_name='finance_savedreport_objects')
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name       = models.CharField(max_length=100)
    report     = models.CharField(max_length=30)
    params     = models.JSONField(default=dict, blank=True)
    owner      = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    shared     = models.BooleanField(default=True, help_text='Everyone who can see reports can use it')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']


class ReportSchedule(TenantModelMixin):
    FREQ = (('DAILY', 'Every day'), ('WEEKLY', 'Every week'), ('MONTHLY', 'Every month'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    saved_report = models.ForeignKey(SavedReport, on_delete=models.CASCADE, related_name='schedules')
    frequency    = models.CharField(max_length=8, choices=FREQ, default='WEEKLY')
    weekday      = models.PositiveSmallIntegerField(default=0, help_text='0 = Monday (weekly)')
    day_of_month = models.PositiveSmallIntegerField(default=1, help_text='1–28 (monthly)')
    hour         = models.PositiveSmallIntegerField(default=9)
    recipients   = models.TextField(help_text='E-mail addresses, one per line or comma separated')
    is_active    = models.BooleanField(default=True)
    next_run_at  = models.DateTimeField(null=True, blank=True)
    last_run_at  = models.DateTimeField(null=True, blank=True)
    last_status  = models.CharField(max_length=300, blank=True)
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class ReportRun(TenantModelMixin):
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    saved_report = models.ForeignKey(SavedReport, on_delete=models.CASCADE, related_name='runs')
    schedule     = models.ForeignKey(ReportSchedule, on_delete=models.SET_NULL, null=True, blank=True, related_name='runs')
    file         = models.FileField(upload_to='finance_reports/%Y/%m/', null=True, blank=True)
    status       = models.CharField(max_length=10, default='DONE')
    message      = models.CharField(max_length=300, blank=True)
    emailed_to   = models.TextField(blank=True)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Group consolidation
# ─────────────────────────────────────────────────────────────────────────────

class ConsolidationGroup(TenantModelMixin):
    """A group of companies owned by the parent company (the tenant that owns this row)."""
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name         = models.CharField(max_length=120)
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']


class GroupLinkCode(TenantModelMixin):
    """Made by a subsidiary's administrator so the parent can add it — no company joins a group without consent."""
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code_hash  = models.CharField(max_length=64)
    hint       = models.CharField(max_length=4)
    expires_at = models.DateTimeField()
    used_by    = models.ForeignKey(ConsolidationGroup, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)


class ConsolidationMember(models.Model):
    group             = models.ForeignKey(ConsolidationGroup, on_delete=models.CASCADE, related_name='members')
    company           = models.ForeignKey('tenants.Tenant', on_delete=models.CASCADE, related_name='+')
    ownership_pct     = models.DecimalField(max_digits=6, decimal_places=2, default=100)
    acquired_on       = models.DateField(null=True, blank=True, help_text='Profits before this date are pre-acquisition')
    investment_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
                                          help_text="The parent's 'Investment in …' ledger for this company")
    joined_at         = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['joined_at']
        constraints = [models.UniqueConstraint(fields=['group', 'company'], name='unique_group_member')]


class IntercompanyLedger(models.Model):
    """A ledger (in any member company) that holds balances with another group company — eliminated on consolidation."""
    group        = models.ForeignKey(ConsolidationGroup, on_delete=models.CASCADE, related_name='intercompany')
    ledger       = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='+')
    counterparty = models.ForeignKey('tenants.Tenant', on_delete=models.CASCADE, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['group', 'ledger'], name='unique_ic_ledger')]


# ─────────────────────────────────────────────────────────────────────────────
# Open API keys and webhooks
# ─────────────────────────────────────────────────────────────────────────────

class ApiKey(TenantModelMixin):
    """
    A key another program uses instead of a login. Each key acts as its own user with a finance
    role, so every permission, limit and audit-trail rule applies to it exactly as to a person.
    Only a SHA-256 hash of the key is stored; the key itself is shown once.
    """
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name         = models.CharField(max_length=80)
    prefix       = models.CharField(max_length=12, unique=True)
    key_hash     = models.CharField(max_length=64)
    user         = models.OneToOneField(User, on_delete=models.CASCADE, related_name='api_key')
    allowed_ips  = models.CharField(max_length=300, blank=True, help_text='Comma separated; blank = any')
    expires_on   = models.DateField(null=True, blank=True)
    is_active    = models.BooleanField(default=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    use_count    = models.PositiveIntegerField(default=0)
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Webhook(TenantModelMixin):
    id            = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name          = models.CharField(max_length=80)
    url           = models.URLField(max_length=400)
    events        = models.JSONField(default=list)
    secret        = models.CharField(max_length=64)
    is_active     = models.BooleanField(default=True)
    failure_count = models.PositiveIntegerField(default=0)
    created_by    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class WebhookDelivery(TenantModelMixin):
    id              = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    webhook         = models.ForeignKey(Webhook, on_delete=models.CASCADE, related_name='deliveries')
    event           = models.CharField(max_length=40)
    payload         = models.JSONField(default=dict)
    status          = models.CharField(max_length=8, default='PENDING')
    attempts        = models.PositiveSmallIntegerField(default=0)
    response_code   = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body   = models.CharField(max_length=500, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at    = models.DateTimeField(null=True, blank=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'next_attempt_at'])]


# ─────────────────────────────────────────────────────────────────────────────
# Direct e-invoice / e-way bill (GSP) call log and session cache
# ─────────────────────────────────────────────────────────────────────────────

class GspSession(TenantModelMixin):
    """Auth token and session key from the e-invoice system, reused until they expire (6 hours)."""
    gstin      = models.CharField(max_length=15)
    auth_token = models.CharField(max_length=200)
    sek        = models.CharField(max_length=200, help_text='Session key (base64), already decrypted')
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant', 'gstin'], name='unique_gsp_session')]


class EDocCall(TenantModelMixin):
    """Every call made to the e-invoice / e-way bill system — what was asked and what came back."""
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher    = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    action     = models.CharField(max_length=20)
    mode       = models.CharField(max_length=8)
    success    = models.BooleanField(default=False)
    message    = models.CharField(max_length=500, blank=True)
    response   = models.JSONField(default=dict, blank=True)
    user       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
