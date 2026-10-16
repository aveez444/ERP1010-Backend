# apps/finance/models_ext.py
"""
Phase 1 tables: banking, recurring entries, budgets, fixed assets, TDS/TCS, GST returns,
e-invoice / e-way bill, multi-currency, roles & multi-level approvals, data import.

Imported at the bottom of models.py so Django registers them in the finance app.
As before, nothing here writes LedgerEntry rows — every posting still goes through
services._post().
"""

import uuid

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

from .models import CostCentre, FinancialYear, Ledger, LedgerEntry, Voucher, VoucherType


# ─────────────────────────────────────────────────────────────────────────────
# Multi-currency
# ─────────────────────────────────────────────────────────────────────────────

class Currency(TenantModelMixin):
    """INR is the base currency; every other currency is converted to INR on the voucher date."""
    id       = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code     = models.CharField(max_length=3)
    name     = models.CharField(max_length=60)
    symbol   = models.CharField(max_length=6, blank=True)
    decimals = models.PositiveSmallIntegerField(default=2)
    is_base  = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-is_base', 'code']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='unique_currency_per_tenant')]

    def __str__(self):
        return self.code


class ExchangeRate(TenantModelMixin):
    """How many rupees one unit of the currency is worth on a date."""
    id        = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    currency  = models.ForeignKey(Currency, on_delete=models.CASCADE, related_name='rates')
    rate_date = models.DateField()
    rate      = models.DecimalField(max_digits=18, decimal_places=6)

    class Meta:
        ordering = ['-rate_date']
        constraints = [models.UniqueConstraint(fields=['tenant', 'currency', 'rate_date'], name='unique_rate_per_day')]

    def __str__(self):
        return f'{self.currency.code} {self.rate_date} = ₹{self.rate}'


# ─────────────────────────────────────────────────────────────────────────────
# Banking: statements, reconciliation, rules
# ─────────────────────────────────────────────────────────────────────────────

class BankStatement(TenantModelMixin):
    id              = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_ledger     = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='bank_statements')
    file_name       = models.CharField(max_length=200, blank=True)
    period_from     = models.DateField(null=True, blank=True)
    period_to       = models.DateField(null=True, blank=True)
    opening_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True,
                                          help_text='As per bank. Positive = money in the account.')
    closing_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    line_count      = models.PositiveIntegerField(default=0)
    duplicates_skipped = models.PositiveIntegerField(default=0)
    uploaded_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    uploaded_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']


class StatementLineStatus(models.TextChoices):
    UNMATCHED = 'UNMATCHED', 'Unmatched'
    MATCHED   = 'MATCHED',   'Matched'
    IGNORED   = 'IGNORED',   'Ignored'


class BankStatementLine(TenantModelMixin):
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    statement   = models.ForeignKey(BankStatement, on_delete=models.CASCADE, related_name='lines')
    bank_ledger = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='statement_lines')
    line_no     = models.PositiveIntegerField(default=0)
    txn_date    = models.DateField()
    value_date  = models.DateField(null=True, blank=True)
    description = models.CharField(max_length=300, blank=True)
    reference   = models.CharField(max_length=100, blank=True, help_text='Cheque no. / UTR')
    withdrawal  = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    deposit     = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    balance     = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    status      = models.CharField(max_length=10, choices=StatementLineStatus.choices, default=StatementLineStatus.UNMATCHED)
    created_voucher = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    row_hash    = models.CharField(max_length=64)
    note        = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['txn_date', 'line_no']
        constraints = [models.UniqueConstraint(fields=['tenant', 'bank_ledger', 'row_hash'], name='unique_statement_row')]
        indexes = [models.Index(fields=['tenant', 'bank_ledger', 'status'])]

    @property
    def amount(self):
        """Signed from our books' view: deposit = debit to the bank ledger (positive)."""
        return self.deposit - self.withdrawal


class BankClearing(TenantModelMixin):
    """
    The bank date of one ledger entry (Tally's "Bank Date"). LedgerEntry stays
    immutable; clearing is recorded here and can be undone.
    """
    METHODS = (('AUTO', 'Auto-matched'), ('MANUAL', 'Matched by hand'), ('DATE', 'Bank date entered'))
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ledger_entry   = models.OneToOneField(LedgerEntry, on_delete=models.PROTECT, related_name='clearing')
    bank_date      = models.DateField()
    statement_line = models.ForeignKey(BankStatementLine, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='clearings')
    method         = models.CharField(max_length=10, choices=METHODS, default='MANUAL')
    confidence     = models.PositiveSmallIntegerField(default=100)
    cleared_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    cleared_at     = models.DateTimeField(auto_now_add=True)


class BankRule(TenantModelMixin):
    """"If the bank narration contains X, book it to ledger Y" — used when creating vouchers from statement lines."""
    DIRECTIONS = (('ANY', 'Money in or out'), ('IN', 'Money in'), ('OUT', 'Money out'))
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name        = models.CharField(max_length=100)
    bank_ledger = models.ForeignKey(Ledger, on_delete=models.CASCADE, null=True, blank=True, related_name='+',
                                    help_text='Blank = every bank account')
    contains    = models.CharField(max_length=100, help_text='Text to look for in the bank narration (not case-sensitive)')
    direction   = models.CharField(max_length=3, choices=DIRECTIONS, default='ANY')
    ledger      = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='+')
    narration   = models.CharField(max_length=200, blank=True)
    priority    = models.PositiveSmallIntegerField(default=100)
    is_active   = models.BooleanField(default=True)
    times_used  = models.PositiveIntegerField(default=0)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['priority', 'name']


# ─────────────────────────────────────────────────────────────────────────────
# Recurring & auto-reversing entries
# ─────────────────────────────────────────────────────────────────────────────

class Frequency(models.TextChoices):
    WEEKLY      = 'WEEKLY',      'Every week'
    MONTHLY     = 'MONTHLY',     'Every month'
    QUARTERLY   = 'QUARTERLY',   'Every quarter'
    HALF_YEARLY = 'HALF_YEARLY', 'Every six months'
    YEARLY      = 'YEARLY',      'Every year'


class RecurringVoucher(TenantModelMixin):
    """
    A template that produces a voucher on a schedule. lines holds
    [{ledger, side, amount, cost_centre, narration}] — plain Dr/Cr lines.
    reverse_next_period: the generated voucher reverses itself on the 1st of the
    next month (month-end provisions and accruals).
    """
    id            = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name          = models.CharField(max_length=120)
    voucher_type  = models.CharField(max_length=15, choices=VoucherType.choices)
    frequency     = models.CharField(max_length=12, choices=Frequency.choices, default=Frequency.MONTHLY)
    day_of_month  = models.PositiveSmallIntegerField(default=1, help_text='1–28, or 31 for the last day')
    start_date    = models.DateField()
    end_date      = models.DateField(null=True, blank=True)
    next_run_date = models.DateField()
    narration     = models.TextField(blank=True)
    lines         = models.JSONField(default=list)
    auto_post     = models.BooleanField(default=True, help_text='Off = create a draft for someone to check')
    reverse_next_period = models.BooleanField(default=False)
    is_active     = models.BooleanField(default=True)
    run_count     = models.PositiveIntegerField(default=0)
    last_run_date = models.DateField(null=True, blank=True)
    source_voucher = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['next_run_date', 'name']

    def __str__(self):
        return self.name


class RecurringRun(TenantModelMixin):
    id        = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    schedule  = models.ForeignKey(RecurringVoucher, on_delete=models.CASCADE, related_name='runs')
    run_date  = models.DateField()
    voucher   = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    status    = models.CharField(max_length=20)
    message   = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-run_date', '-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Budgets
# ─────────────────────────────────────────────────────────────────────────────

class Budget(TenantModelMixin):
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name           = models.CharField(max_length=100)
    financial_year = models.ForeignKey(FinancialYear, on_delete=models.CASCADE, related_name='budgets')
    cost_centre    = models.ForeignKey(CostCentre, on_delete=models.CASCADE, null=True, blank=True, related_name='budgets',
                                       help_text='Blank = whole company')
    is_active      = models.BooleanField(default=True)
    notes          = models.TextField(blank=True)
    created_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at     = models.DateTimeField(auto_now_add=True)
    updated_at     = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-financial_year__start_date', 'name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'financial_year', 'name'], name='unique_budget_name_per_fy')]


class BudgetLine(models.Model):
    """One ledger's budget for the 12 months of the year (Apr → Mar), as strings of rupees."""
    budget  = models.ForeignKey(Budget, on_delete=models.CASCADE, related_name='lines')
    ledger  = models.ForeignKey(Ledger, on_delete=models.CASCADE, related_name='budget_lines')
    amounts = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['budget', 'ledger'], name='unique_budget_ledger')]


# ─────────────────────────────────────────────────────────────────────────────
# Fixed assets & depreciation
# ─────────────────────────────────────────────────────────────────────────────

class DepMethod(models.TextChoices):
    SLM = 'SLM', 'Straight line (SLM)'
    WDV = 'WDV', 'Written-down value (WDV)'


class AssetCategory(TenantModelMixin):
    id                  = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name                = models.CharField(max_length=100)
    asset_ledger        = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='+')
    accum_dep_ledger    = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='+')
    dep_expense_ledger  = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='+')
    method              = models.CharField(max_length=3, choices=DepMethod.choices, default=DepMethod.SLM)
    useful_life_years   = models.DecimalField(max_digits=5, decimal_places=2, default=10,
                                              help_text='Companies Act Schedule II life (SLM)')
    wdv_rate            = models.DecimalField(max_digits=6, decimal_places=2, default=0, help_text='% per year (WDV)')
    residual_pct        = models.DecimalField(max_digits=5, decimal_places=2, default=5)
    it_block_rate       = models.DecimalField(max_digits=6, decimal_places=2, default=15,
                                              help_text='Income-tax block rate % (WDV)')

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='unique_asset_category')]

    def __str__(self):
        return self.name


class FixedAsset(TenantModelMixin):
    STATUS = (('ACTIVE', 'In use'), ('DISPOSED', 'Sold / scrapped'))
    id                 = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code               = models.CharField(max_length=20, blank=True)
    name               = models.CharField(max_length=150)
    category           = models.ForeignKey(AssetCategory, on_delete=models.PROTECT, related_name='assets')
    description        = models.TextField(blank=True)
    location           = models.CharField(max_length=100, blank=True)
    cost_centre        = models.ForeignKey(CostCentre, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    purchase_date      = models.DateField()
    put_to_use_date    = models.DateField()
    cost               = models.DecimalField(max_digits=18, decimal_places=2)
    residual_value     = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    opening_accum_dep  = models.DecimalField(max_digits=18, decimal_places=2, default=0,
                                             help_text='Depreciation already charged before these books began')
    purchase_voucher   = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    supplier           = models.CharField(max_length=150, blank=True)
    invoice_number     = models.CharField(max_length=60, blank=True)
    status             = models.CharField(max_length=10, choices=STATUS, default='ACTIVE')
    disposal_date      = models.DateField(null=True, blank=True)
    disposal_amount    = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    disposal_voucher   = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by         = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at         = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='unique_asset_code')]

    def save(self, *args, **kwargs):
        if not self.code:
            from .services import next_master_code
            self.code = next_master_code(FixedAsset, self.tenant, 'code', 'FA')
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.code} {self.name}'


class DepreciationRun(TenantModelMixin):
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    period_start = models.DateField()
    period_end   = models.DateField()
    total        = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    voucher      = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-period_end']
        constraints = [models.UniqueConstraint(fields=['tenant', 'period_end'], name='unique_dep_run_per_month')]


class DepreciationLine(models.Model):
    run         = models.ForeignKey(DepreciationRun, on_delete=models.CASCADE, related_name='lines')
    asset       = models.ForeignKey(FixedAsset, on_delete=models.PROTECT, related_name='depreciation')
    amount      = models.DecimalField(max_digits=18, decimal_places=2)
    opening_wdv = models.DecimalField(max_digits=18, decimal_places=2)
    closing_wdv = models.DecimalField(max_digits=18, decimal_places=2)


# ─────────────────────────────────────────────────────────────────────────────
# TDS / TCS
# ─────────────────────────────────────────────────────────────────────────────

class TdsNature(models.TextChoices):
    TDS = 'TDS', 'TDS (we deduct)'
    TCS = 'TCS', 'TCS (we collect)'


class TdsSection(TenantModelMixin):
    id               = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code             = models.CharField(max_length=12, help_text='e.g. 194C')
    nature           = models.CharField(max_length=3, choices=TdsNature.choices, default=TdsNature.TDS)
    description      = models.CharField(max_length=150)
    rate_company     = models.DecimalField(max_digits=6, decimal_places=3)
    rate_individual  = models.DecimalField(max_digits=6, decimal_places=3)
    rate_no_pan      = models.DecimalField(max_digits=6, decimal_places=3, default=20)
    threshold_single = models.DecimalField(max_digits=18, decimal_places=2, default=0,
                                           help_text='No deduction below this per bill (0 = no single limit)')
    threshold_annual = models.DecimalField(max_digits=18, decimal_places=2, default=0,
                                           help_text='No deduction until the year total crosses this (0 = no yearly limit)')
    payable_ledger   = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    is_active        = models.BooleanField(default=True)

    class Meta:
        ordering = ['nature', 'code']
        constraints = [models.UniqueConstraint(fields=['tenant', 'nature', 'code'], name='unique_tds_section')]

    def __str__(self):
        return f'{self.code} {self.description}'


class TdsChallan(TenantModelMixin):
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    nature         = models.CharField(max_length=3, choices=TdsNature.choices, default=TdsNature.TDS)
    period_month   = models.DateField(help_text='First day of the month the tax was deducted in')
    tax_amount     = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    interest       = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    late_fee       = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    challan_number = models.CharField(max_length=20, blank=True, help_text='Challan serial no.')
    bsr_code       = models.CharField(max_length=10, blank=True)
    deposit_date   = models.DateField()
    payment_voucher = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-deposit_date']

    @property
    def total(self):
        return self.tax_amount + self.interest + self.late_fee


class TdsEntry(TenantModelMixin):
    """One deduction (or collection), recorded when its voucher posts."""
    id            = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher       = models.ForeignKey(Voucher, on_delete=models.PROTECT, related_name='tds_entries')
    section       = models.ForeignKey(TdsSection, on_delete=models.PROTECT, related_name='entries')
    party         = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='tds_entries')
    nature        = models.CharField(max_length=3, choices=TdsNature.choices, default=TdsNature.TDS)
    deducted_on   = models.DateField()
    base_amount   = models.DecimalField(max_digits=18, decimal_places=2)
    rate          = models.DecimalField(max_digits=6, decimal_places=3)
    amount        = models.DecimalField(max_digits=18, decimal_places=2)
    pan           = models.CharField(max_length=10, blank=True)
    deductee_type = models.CharField(max_length=12, blank=True)
    challan       = models.ForeignKey(TdsChallan, on_delete=models.SET_NULL, null=True, blank=True, related_name='entries')
    is_cancelled  = models.BooleanField(default=False)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-deducted_on']
        indexes = [models.Index(fields=['tenant', 'nature', 'deducted_on'])]


# ─────────────────────────────────────────────────────────────────────────────
# GST returns, GSTR-2B, e-invoice, e-way bill
# ─────────────────────────────────────────────────────────────────────────────

class GstReturn(TenantModelMixin):
    TYPES = (('GSTR1', 'GSTR-1'), ('GSTR3B', 'GSTR-3B'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    return_type  = models.CharField(max_length=6, choices=TYPES)
    period       = models.DateField(help_text='First day of the return month')
    summary      = models.JSONField(default=dict)
    payload      = models.JSONField(default=dict)
    is_filed     = models.BooleanField(default=False)
    arn          = models.CharField(max_length=30, blank=True)
    filed_on     = models.DateField(null=True, blank=True)
    generated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    generated_at = models.DateTimeField(auto_now=True)
    gstin        = models.CharField(max_length=15, blank=True, help_text='Blank = the head-office GSTIN')

    class Meta:
        ordering = ['-period', 'return_type']
        constraints = [models.UniqueConstraint(fields=['tenant', 'return_type', 'period', 'gstin'], name='unique_gst_return_gstin')]


class Gstr2bUpload(TenantModelMixin):
    id          = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    period      = models.DateField()
    file_name   = models.CharField(max_length=200, blank=True)
    summary     = models.JSONField(default=dict)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    uploaded_at = models.DateTimeField(auto_now_add=True)
    gstin       = models.CharField(max_length=15, blank=True, help_text='Blank = the head-office GSTIN')

    class Meta:
        ordering = ['-period', '-uploaded_at']


class Gstr2bLine(TenantModelMixin):
    STATUS = (('MATCHED', 'Matched'), ('MISMATCH', 'Amounts differ'), ('NOT_IN_BOOKS', 'Not in our books'))
    id              = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    upload          = models.ForeignKey(Gstr2bUpload, on_delete=models.CASCADE, related_name='lines')
    supplier_gstin  = models.CharField(max_length=15)
    supplier_name   = models.CharField(max_length=150, blank=True)
    doc_type        = models.CharField(max_length=10, default='INV')
    doc_number      = models.CharField(max_length=40)
    doc_date        = models.DateField(null=True, blank=True)
    invoice_value   = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    taxable         = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    igst            = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cgst            = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    sgst            = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cess            = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    itc_available   = models.BooleanField(default=True)
    match_status    = models.CharField(max_length=14, choices=STATUS, default='NOT_IN_BOOKS')
    voucher         = models.ForeignKey(Voucher, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tax_difference  = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        ordering = ['supplier_gstin', 'doc_date']


class EInvoice(TenantModelMixin):
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher    = models.OneToOneField(Voucher, on_delete=models.CASCADE, related_name='einvoice')
    payload    = models.JSONField(default=dict)
    irn        = models.CharField(max_length=64, blank=True)
    ack_number = models.CharField(max_length=30, blank=True)
    ack_date   = models.DateTimeField(null=True, blank=True)
    signed_qr  = models.TextField(blank=True)
    is_cancelled = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)


class EwayBill(TenantModelMixin):
    MODES = (('1', 'Road'), ('2', 'Rail'), ('3', 'Air'), ('4', 'Ship'))
    id               = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher          = models.OneToOneField(Voucher, on_delete=models.CASCADE, related_name='ewaybill')
    payload          = models.JSONField(default=dict)
    transport_mode   = models.CharField(max_length=1, choices=MODES, default='1')
    distance_km      = models.PositiveIntegerField(default=0)
    transporter_id   = models.CharField(max_length=15, blank=True)
    transporter_name = models.CharField(max_length=100, blank=True)
    vehicle_number   = models.CharField(max_length=15, blank=True)
    ewb_number       = models.CharField(max_length=15, blank=True)
    ewb_date         = models.DateTimeField(null=True, blank=True)
    valid_upto       = models.DateTimeField(null=True, blank=True)
    created_by       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at       = models.DateTimeField(auto_now=True)


# ─────────────────────────────────────────────────────────────────────────────
# Roles, permissions & multi-level approvals
# ─────────────────────────────────────────────────────────────────────────────

class FinanceRole(TenantModelMixin):
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name         = models.CharField(max_length=60)
    description  = models.CharField(max_length=200, blank=True)
    capabilities = models.JSONField(default=list)
    is_system    = models.BooleanField(default=False)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='unique_finance_role')]

    def __str__(self):
        return self.name


class FinanceMember(TenantModelMixin):
    """A user's finance role and money limits. Created on first use from TenantUser.role."""
    id                  = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user                = models.OneToOneField(User, on_delete=models.CASCADE, related_name='finance_member')
    role                = models.ForeignKey(FinanceRole, on_delete=models.PROTECT, related_name='members')
    max_voucher_amount  = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True,
                                              help_text='Blank = no limit')
    max_approval_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    allowed_voucher_types = models.JSONField(default=list, blank=True, help_text='Empty = all types')
    access_until        = models.DateField(null=True, blank=True, help_text='Temporary access (e.g. an auditor) ends after this date')
    updated_at          = models.DateTimeField(auto_now=True)


class ApprovalLevel(models.Model):
    """Extra approval steps on an ApprovalRule: level 2 = second approver above min_amount, and so on."""
    rule          = models.ForeignKey('finance.ApprovalRule', on_delete=models.CASCADE, related_name='levels')
    level         = models.PositiveSmallIntegerField()
    min_amount    = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    approver_role = models.ForeignKey(FinanceRole, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    approver_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['level']
        constraints = [models.UniqueConstraint(fields=['rule', 'level'], name='unique_approval_level')]


class VoucherApproval(TenantModelMixin):
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher    = models.ForeignKey(Voucher, on_delete=models.CASCADE, related_name='approvals')
    level      = models.PositiveSmallIntegerField()
    user       = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    decision   = models.CharField(max_length=10, default='APPROVED')
    comment    = models.CharField(max_length=300, blank=True)
    decided_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['level', 'decided_at']


# ─────────────────────────────────────────────────────────────────────────────
# Data import
# ─────────────────────────────────────────────────────────────────────────────

class ImportJob(TenantModelMixin):
    SOURCES = (('TALLY_XML', 'Tally XML'), ('EXCEL_LEDGERS', 'Excel — ledgers'), ('EXCEL_VOUCHERS', 'Excel — vouchers'))
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source       = models.CharField(max_length=16, choices=SOURCES)
    file         = models.FileField(upload_to='finance_imports/%Y/%m/')
    file_name    = models.CharField(max_length=200, blank=True)
    status       = models.CharField(max_length=10, default='PREVIEW')
    summary      = models.JSONField(default=dict)
    problems     = models.JSONField(default=list)
    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at   = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
