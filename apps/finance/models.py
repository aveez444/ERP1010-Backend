# apps/finance/models.py

import uuid
from django.db import models
from django.contrib.auth.models import User
from core.mixins import TenantModelMixin


# ─────────────────────────────────────────────────────────────────────────────
# Choices
# ─────────────────────────────────────────────────────────────────────────────

class Nature(models.TextChoices):
    ASSET     = 'ASSET',     'Assets'
    LIABILITY = 'LIABILITY', 'Liabilities'
    INCOME    = 'INCOME',    'Income'
    EXPENSE   = 'EXPENSE',   'Expenses'


class LedgerKind(models.TextChoices):
    """Derived from the ledger's group — drives voucher validation."""
    BANK     = 'BANK',     'Bank'
    CASH     = 'CASH',     'Cash'
    CUSTOMER = 'CUSTOMER', 'Customer (Sundry Debtor)'
    VENDOR   = 'VENDOR',   'Vendor (Sundry Creditor)'
    TAX      = 'TAX',      'Duties & Taxes'
    GENERAL  = 'GENERAL',  'General'


class TaxType(models.TextChoices):
    CGST  = 'CGST',  'CGST'
    SGST  = 'SGST',  'SGST'
    IGST  = 'IGST',  'IGST'
    CESS  = 'CESS',  'Cess'
    TDS   = 'TDS',   'TDS'
    TCS   = 'TCS',   'TCS'
    OTHER = 'OTHER', 'Other'


class Side(models.TextChoices):
    DR = 'DR', 'Debit'
    CR = 'CR', 'Credit'


class VoucherType(models.TextChoices):
    PAYMENT     = 'PAYMENT',     'Payment'
    RECEIPT     = 'RECEIPT',     'Receipt'
    CONTRA      = 'CONTRA',      'Contra'
    JOURNAL     = 'JOURNAL',     'Journal'
    PURCHASE    = 'PURCHASE',    'Purchase'
    EXPENSE     = 'EXPENSE',     'Expense'
    SALES       = 'SALES',       'Sales'
    DEBIT_NOTE  = 'DEBIT_NOTE',  'Debit Note'
    CREDIT_NOTE = 'CREDIT_NOTE', 'Credit Note'


VOUCHER_PREFIX = {
    'PAYMENT': 'PMT', 'RECEIPT': 'RCT', 'CONTRA': 'CTR', 'JOURNAL': 'JRN',
    'PURCHASE': 'PUR', 'EXPENSE': 'EXP', 'SALES': 'SAL',
    'DEBIT_NOTE': 'DBN', 'CREDIT_NOTE': 'CRN',
}


class VoucherStatus(models.TextChoices):
    DRAFT            = 'DRAFT',            'Draft'
    PENDING_APPROVAL = 'PENDING_APPROVAL', 'Pending Approval'
    REJECTED         = 'REJECTED',         'Rejected'
    POSTED           = 'POSTED',           'Posted'
    CANCELLED        = 'CANCELLED',        'Cancelled'


class BillType(models.TextChoices):
    NEW_REF    = 'NEW_REF',    'New Ref'
    AGST_REF   = 'AGST_REF',   'Agst Ref'
    ADVANCE    = 'ADVANCE',    'Advance'
    ON_ACCOUNT = 'ON_ACCOUNT', 'On Account'


class PaymentMode(models.TextChoices):
    CASH   = 'CASH',   'Cash'
    CHEQUE = 'CHEQUE', 'Cheque'
    NEFT   = 'NEFT',   'NEFT'
    RTGS   = 'RTGS',   'RTGS'
    IMPS   = 'IMPS',   'IMPS'
    UPI    = 'UPI',    'UPI'
    CARD   = 'CARD',   'Card'
    OTHER  = 'OTHER',  'Other'


class DeducteeType(models.TextChoices):
    COMPANY    = 'COMPANY',    'Company'
    INDIVIDUAL = 'INDIVIDUAL', 'Individual / HUF'
    FIRM       = 'FIRM',       'Firm / LLP'
    OTHERS     = 'OTHERS',     'Others (AOP, trust, govt …)'


class PeriodStatus(models.TextChoices):
    OPEN   = 'OPEN',   'Open'
    CLOSED = 'CLOSED', 'Closed'


# ─────────────────────────────────────────────────────────────────────────────
# Financial Year + Accounting Period
# ─────────────────────────────────────────────────────────────────────────────

class FinancialYear(TenantModelMixin):
    """
    Indian financial year (1 Apr – 31 Mar by default). Creating one through
    services.create_financial_year() also creates its 12 monthly periods.

    Income / expense ledgers reset at the start of each year automatically —
    their balances are always computed within the year, so no closing
    entries are needed. Closing a year only locks it.
    """
    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name       = models.CharField(max_length=20, help_text="e.g. 2026-27")
    start_date = models.DateField()
    end_date   = models.DateField()
    is_closed  = models.BooleanField(default=False)
    closed_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='closed_financial_years')
    closed_at  = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'name'], name='unique_fy_name_per_tenant'),
            models.UniqueConstraint(fields=['tenant', 'start_date'], name='unique_fy_start_per_tenant'),
        ]

    @property
    def short_name(self):
        """'2026-27' → '26-27' (keeps voucher numbers within 16 characters)."""
        return f'{str(self.start_date.year)[2:]}-{str(self.end_date.year)[2:]}'

    def __str__(self):
        return self.name


class AccountingPeriod(models.Model):
    """Monthly posting period. CLOSED periods reject every posting dated inside them."""
    financial_year = models.ForeignKey(FinancialYear, on_delete=models.CASCADE, related_name='periods')
    name       = models.CharField(max_length=20, help_text="e.g. Apr 2026")
    start_date = models.DateField()
    end_date   = models.DateField()
    status     = models.CharField(max_length=10, choices=PeriodStatus.choices, default=PeriodStatus.OPEN)
    closed_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='closed_periods')
    closed_at  = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['start_date']
        constraints = [
            models.UniqueConstraint(fields=['financial_year', 'start_date'], name='unique_period_per_fy'),
        ]

    def __str__(self):
        return f'{self.name} ({self.status})'


# ─────────────────────────────────────────────────────────────────────────────
# Chart of Accounts: Groups + Ledgers + Cost Centres
# ─────────────────────────────────────────────────────────────────────────────

class AccountGroup(TenantModelMixin):
    """
    Tally-style group tree. The 28 reserved groups are seeded by
    services.initialize_finance() and cannot be edited or deleted.

    system_code identifies reserved groups that change voucher behaviour
    (BANK_ACCOUNTS, CASH_IN_HAND, SUNDRY_DEBTORS …). User-created sub-groups
    inherit nature and system behaviour from their parent.
    """
    id                   = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name                 = models.CharField(max_length=100)
    parent               = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True,
                                             related_name='children')
    nature               = models.CharField(max_length=10, choices=Nature.choices)
    affects_gross_profit = models.BooleanField(default=False,
                                               help_text="True for Sales, Purchase, Direct Income/Expense groups")
    system_code          = models.CharField(max_length=30, blank=True)
    is_reserved          = models.BooleanField(default=False)
    sequence             = models.IntegerField(default=100)
    schedule3_head       = models.CharField(max_length=40, blank=True,
                                            help_text="Schedule III line this group reports under (blank = automatic)")
    created_at           = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sequence', 'name']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'name'], name='unique_group_name_per_tenant'),
        ]

    def save(self, *args, **kwargs):
        if self.parent_id:
            self.nature = self.parent.nature
            self.affects_gross_profit = self.parent.affects_gross_profit
        super().save(*args, **kwargs)

    def resolved_system_code(self):
        """Nearest system_code walking up the tree (a sub-group of Bank Accounts behaves as a bank)."""
        node, seen = self, 0
        while node and seen < 20:
            if node.system_code:
                return node.system_code
            node, seen = node.parent, seen + 1
        return ''

    def __str__(self):
        return self.name


GROUP_CODE_TO_KIND = {
    'BANK_ACCOUNTS':    LedgerKind.BANK,
    'BANK_OD':          LedgerKind.BANK,
    'CASH_IN_HAND':     LedgerKind.CASH,
    'SUNDRY_DEBTORS':   LedgerKind.CUSTOMER,
    'SUNDRY_CREDITORS': LedgerKind.VENDOR,
    'DUTIES_TAXES':     LedgerKind.TAX,
}


def clean_str_field(val):
    if not val:
        return val
    return str(val).strip()


class Ledger(TenantModelMixin):
    """
    An account. kind and nature are derived from the group on every save,
    so moving a ledger to "Bank Accounts" makes it behave as a bank.

    opening_balance is the balance on the books-beginning date
    (FinanceSettings.books_beginning). Only balance-sheet ledgers carry it
    forward; income/expense ledgers restart every financial year.
    """
    id     = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code   = models.CharField(max_length=20, blank=True, help_text="Auto-generated: LDG00001")
    name   = models.CharField(max_length=150)
    alias  = models.CharField(max_length=100, blank=True)
    group  = models.ForeignKey(AccountGroup, on_delete=models.PROTECT, related_name='ledgers')
    kind   = models.CharField(max_length=10, choices=LedgerKind.choices, default=LedgerKind.GENERAL, editable=False)
    nature = models.CharField(max_length=10, choices=Nature.choices, editable=False)

    opening_balance = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    opening_side    = models.CharField(max_length=2, choices=Side.choices, default=Side.DR)

    # Party details (customers / vendors)
    is_bill_wise = models.BooleanField(default=False, help_text="Track invoices bill-by-bill")
    credit_days  = models.IntegerField(default=0)
    gstin        = models.CharField(max_length=15, blank=True)
    pan          = models.CharField(max_length=10, blank=True)
    state        = models.CharField(max_length=100, blank=True, help_text="Used for CGST/SGST vs IGST")
    contact_person = models.CharField(max_length=150, blank=True)
    email        = models.EmailField(blank=True)
    phone        = models.CharField(max_length=20, blank=True)
    address      = models.TextField(blank=True)

    # Bank details (bank ledgers)
    bank_name      = models.CharField(max_length=150, blank=True)
    account_number = models.CharField(max_length=30, blank=True)
    ifsc           = models.CharField(max_length=15, blank=True)
    branch         = models.CharField(max_length=150, blank=True)

    # Tax details (Duties & Taxes ledgers)
    tax_type = models.CharField(max_length=10, choices=TaxType.choices, blank=True)
    tax_rate = models.DecimalField(max_digits=6, decimal_places=3, default=0)

    pincode      = models.CharField(max_length=6, blank=True)

    # Foreign currency (party / bank ledgers kept in USD, EUR …). Blank = rupees.
    currency     = models.ForeignKey('finance.Currency', on_delete=models.PROTECT, null=True, blank=True, related_name='ledgers')

    # TDS / TCS on this party
    tds_section    = models.ForeignKey('finance.TdsSection', on_delete=models.SET_NULL, null=True, blank=True, related_name='parties')
    deductee_type  = models.CharField(max_length=12, choices=DeducteeType.choices, blank=True)
    ldc_rate       = models.DecimalField(max_digits=6, decimal_places=3, null=True, blank=True,
                                         help_text="Lower-deduction certificate rate (section 197)")
    ldc_certificate = models.CharField(max_length=30, blank=True)
    ldc_valid_to   = models.DateField(null=True, blank=True)

    schedule3_head = models.CharField(max_length=40, blank=True, help_text="Override the Schedule III line for this ledger")

    # Phase 2: credit control and MSME payment rule
    credit_limit = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True,
                                       help_text="Most this customer may owe us. Blank = no limit")
    is_msme      = models.BooleanField(default=False, help_text="Supplier registered under MSMED Act — must be paid within 45 days")

    cost_centre_required = models.BooleanField(default=False)
    is_system  = models.BooleanField(default=False, help_text="Seeded ledger — cannot be deleted or regrouped")
    is_active  = models.BooleanField(default=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='created_ledgers')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'name'], name='unique_ledger_name_per_tenant'),
            models.UniqueConstraint(fields=['tenant', 'code'], name='unique_ledger_code_per_tenant'),
        ]
        indexes = [
            models.Index(fields=['tenant', 'kind']),
            models.Index(fields=['tenant', 'group']),
        ]

    def save(self, *args, **kwargs):
        self.name  = clean_str_field(self.name)
        self.gstin = (clean_str_field(self.gstin) or '').upper()
        self.pan   = (clean_str_field(self.pan) or '').upper()
        self.ifsc  = (clean_str_field(self.ifsc) or '').upper()
        if self.opening_balance is not None and self.opening_balance < 0:
            self.opening_balance = abs(self.opening_balance)
            self.opening_side = Side.CR if self.opening_side == Side.DR else Side.DR
        self.credit_days = abs(self.credit_days or 0)

        self.nature = self.group.nature
        self.kind = GROUP_CODE_TO_KIND.get(self.group.resolved_system_code(), LedgerKind.GENERAL)
        if self.kind not in (LedgerKind.CUSTOMER, LedgerKind.VENDOR):
            self.is_bill_wise = False

        if not self.code:
            from .services import next_master_code
            self.code = next_master_code(Ledger, self.tenant, 'code', 'LDG')
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class CostCentre(TenantModelMixin):
    """Department / plant / project dimension on voucher lines."""
    id        = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code      = models.CharField(max_length=20, blank=True)
    name      = models.CharField(max_length=100)
    parent    = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True,
                                  related_name='children')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'name'], name='unique_cost_centre_name_per_tenant'),
        ]

    def save(self, *args, **kwargs):
        if not self.code:
            from .services import next_master_code
            self.code = next_master_code(CostCentre, self.tenant, 'code', 'CC')
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


# ─────────────────────────────────────────────────────────────────────────────
# Vouchers
# ─────────────────────────────────────────────────────────────────────────────

class VoucherSeries(TenantModelMixin):
    """
    One running counter per tenant × voucher type × financial year.
    Incremented only inside select_for_update() in services.next_voucher_number(),
    and only when a voucher is POSTED — drafts never consume numbers, so the
    posted series has no gaps.
    """
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher_type   = models.CharField(max_length=15, choices=VoucherType.choices)
    financial_year = models.ForeignKey(FinancialYear, on_delete=models.CASCADE, related_name='series')
    prefix         = models.CharField(max_length=12)
    next_number    = models.PositiveIntegerField(default=1)
    padding        = models.PositiveSmallIntegerField(default=5)
    branch         = models.ForeignKey('finance.Branch', on_delete=models.CASCADE, null=True, blank=True, related_name='series',
                                       help_text='Blank = head office series')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'voucher_type', 'financial_year'], condition=models.Q(branch__isnull=True),
                                    name='unique_series_per_type_fy'),
            models.UniqueConstraint(fields=['tenant', 'voucher_type', 'financial_year', 'branch'],
                                    condition=models.Q(branch__isnull=False), name='unique_branch_series_per_type_fy'),
        ]

    def __str__(self):
        return f'{self.prefix}/{self.financial_year.short_name} → {self.next_number}'


class Voucher(TenantModelMixin):
    """
    Lifecycle:
        DRAFT ──submit──▶ POSTED                       (no approval rule matched)
        DRAFT ──submit──▶ PENDING_APPROVAL ──approve──▶ POSTED
                                           └─reject──▶ REJECTED ──edit/submit──▶ …
        POSTED ──cancel──▶ CANCELLED  (+ a posted reversal voucher; nothing is deleted)

    Only DRAFT and REJECTED vouchers can be edited or deleted.
    lines are what the user entered; LedgerEntry rows are what was posted.

    entry_meta stores the entry screen's own state (item rows, GST switches,
    TDS) so an invoice-style voucher reopens exactly as it was typed.
    """
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher_type   = models.CharField(max_length=15, choices=VoucherType.choices)
    voucher_number = models.CharField(max_length=30, blank=True, help_text="Assigned on posting: PMT/26-27/00001")
    voucher_date   = models.DateField()
    financial_year = models.ForeignKey(FinancialYear, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='vouchers')
    status         = models.CharField(max_length=20, choices=VoucherStatus.choices, default=VoucherStatus.DRAFT)

    party_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='party_vouchers',
                                     help_text="First customer/vendor line — for listing and filtering")
    amount       = models.DecimalField(max_digits=18, decimal_places=2, default=0,
                                       help_text="Total of debit lines")

    narration         = models.TextField(blank=True)
    reference_number  = models.CharField(max_length=100, blank=True,
                                         help_text="Supplier bill no. / our invoice no. / cheque no.")
    reference_date    = models.DateField(null=True, blank=True)
    payment_mode      = models.CharField(max_length=10, choices=PaymentMode.choices, blank=True)
    instrument_number = models.CharField(max_length=50, blank=True, help_text="Cheque no. / UTR")
    instrument_date   = models.DateField(null=True, blank=True)
    attachment        = models.FileField(upload_to='finance_vouchers/%Y/%m/', null=True, blank=True)

    entry_mode = models.CharField(max_length=10, blank=True, help_text="account / invoice / journal")
    entry_meta = models.JSONField(default=dict, blank=True)

    reversal_of   = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='reversals')
    cancel_reason = models.TextField(blank=True)

    # Foreign currency: amounts are always rupees; these record what the document said.
    currency      = models.ForeignKey('finance.Currency', on_delete=models.PROTECT, null=True, blank=True, related_name='vouchers')
    exchange_rate = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)

    # Accruals / provisions: reverse automatically on this date (a new journal, not a cancellation).
    auto_reverse_date = models.DateField(null=True, blank=True)
    auto_reverse_of   = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True,
                                          related_name='auto_reversals')
    recurring         = models.ForeignKey('finance.RecurringVoucher', on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name='generated')
    approval_level    = models.PositiveSmallIntegerField(default=0, help_text='Approval levels completed so far')
    reject_reason = models.TextField(blank=True)

    # Phase 3: branch / GSTIN (blank = head office) and analysis tags {dimension_id: value_id}
    branch = models.ForeignKey('finance.Branch', on_delete=models.PROTECT, null=True, blank=True, related_name='vouchers')
    tags   = models.JSONField(default=dict, blank=True)

    created_by   = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='created_vouchers')
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='approved_vouchers')
    approved_at  = models.DateTimeField(null=True, blank=True)
    posted_by    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='posted_vouchers')
    posted_at    = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='cancelled_vouchers')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-voucher_date', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['tenant', 'voucher_type', 'financial_year', 'voucher_number'],
                condition=~models.Q(voucher_number=''),
                name='unique_voucher_number_per_type_fy',
            ),
        ]
        indexes = [
            models.Index(fields=['tenant', 'voucher_date']),
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'voucher_type', 'voucher_date']),
        ]

    @property
    def is_editable(self):
        return self.status in (VoucherStatus.DRAFT, VoucherStatus.REJECTED)

    def __str__(self):
        return self.voucher_number or f'{self.get_voucher_type_display()} (draft)'


class VoucherLine(models.Model):
    voucher     = models.ForeignKey(Voucher, on_delete=models.CASCADE, related_name='lines')
    line_no     = models.PositiveIntegerField(default=1)
    ledger      = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='voucher_lines')
    side        = models.CharField(max_length=2, choices=Side.choices)
    amount      = models.DecimalField(max_digits=18, decimal_places=2)
    cost_centre = models.ForeignKey(CostCentre, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name='voucher_lines')
    narration   = models.CharField(max_length=255, blank=True)

    bill_type      = models.CharField(max_length=12, choices=BillType.choices, blank=True)
    bill_reference = models.CharField(max_length=100, blank=True)
    bill_due_date  = models.DateField(null=True, blank=True)
    fc_amount      = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True,
                                         help_text="Amount in the voucher's foreign currency")
    tags           = models.JSONField(default=dict, blank=True, help_text='Overrides the voucher tags for this line')

    class Meta:
        ordering = ['line_no', 'id']

    def __str__(self):
        return f'{self.voucher} — {self.side} {self.ledger.name} {self.amount}'


# ─────────────────────────────────────────────────────────────────────────────
# General Ledger  (append-only — never updated or deleted)
# ─────────────────────────────────────────────────────────────────────────────

class LedgerEntryQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PermissionError('Ledger entries are permanent. Cancel the voucher to reverse them.')

    def delete(self):
        raise PermissionError('Ledger entries are permanent. Cancel the voucher to reverse them.')


class LedgerEntry(TenantModelMixin):
    """
    Immutable posting created only by services.post_voucher().
    Mirrors inventory.StockLedger: no update or delete path exists, and on
    PostgreSQL a trigger (migration 0002) rejects UPDATE/DELETE at the database.
    """
    id             = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher        = models.ForeignKey(Voucher, on_delete=models.PROTECT, related_name='entries')
    voucher_line   = models.ForeignKey(VoucherLine, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='entries')
    ledger         = models.ForeignKey(Ledger, on_delete=models.PROTECT, related_name='entries')
    financial_year = models.ForeignKey(FinancialYear, on_delete=models.PROTECT, related_name='entries')
    entry_date     = models.DateField()
    debit          = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    credit         = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cost_centre    = models.ForeignKey(CostCentre, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='entries')
    bill_type      = models.CharField(max_length=12, choices=BillType.choices, blank=True)
    bill_reference = models.CharField(max_length=100, blank=True)
    bill_due_date  = models.DateField(null=True, blank=True)
    narration      = models.CharField(max_length=255, blank=True)
    currency       = models.ForeignKey('finance.Currency', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    fc_amount      = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True,
                                         help_text='Signed foreign-currency amount (debit positive)')
    branch         = models.ForeignKey('finance.Branch', on_delete=models.PROTECT, null=True, blank=True, related_name='entries')
    tags           = models.JSONField(default=dict, blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)

    objects = LedgerEntryQuerySet.as_manager()

    class Meta:
        ordering = ['entry_date', 'created_at']
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(debit__gte=0) & models.Q(credit__gte=0)
                           & ((models.Q(debit=0) & models.Q(credit__gt=0))
                              | (models.Q(credit=0) & models.Q(debit__gt=0)))),
                name='ledger_entry_one_side_positive',
            ),
        ]
        indexes = [
            models.Index(fields=['tenant', 'ledger', 'entry_date']),
            models.Index(fields=['tenant', 'entry_date']),
            models.Index(fields=['tenant', 'ledger', 'bill_reference']),
            models.Index(fields=['tenant', 'branch', 'entry_date']),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionError('Ledger entries are permanent. Cancel the voucher to reverse them.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError('Ledger entries are permanent. Cancel the voucher to reverse them.')

    def __str__(self):
        return f'{self.entry_date} {self.ledger.name} Dr {self.debit} Cr {self.credit}'


# ─────────────────────────────────────────────────────────────────────────────
# Controls: approval rules, settings, audit log
# ─────────────────────────────────────────────────────────────────────────────

class ApprovalRule(TenantModelMixin):
    """A voucher needs manager approval when its amount ≥ min_amount (0 = always)."""
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    voucher_type = models.CharField(max_length=15, choices=VoucherType.choices)
    min_amount   = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    is_active    = models.BooleanField(default=False)

    class Meta:
        ordering = ['voucher_type']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'voucher_type'], name='unique_approval_rule_per_type'),
        ]

    def __str__(self):
        return f'{self.voucher_type} ≥ {self.min_amount} ({"on" if self.is_active else "off"})'


class FinanceSettings(models.Model):
    """One row per tenant. Created by services.initialize_finance()."""
    tenant = models.OneToOneField('tenants.Tenant', on_delete=models.CASCADE, related_name='finance_settings')
    is_initialized  = models.BooleanField(default=False)
    books_beginning = models.DateField(null=True, blank=True)
    company_state   = models.CharField(max_length=100, blank=True,
                                       help_text="Your GST state — decides CGST/SGST vs IGST")
    company_gstin   = models.CharField(max_length=15, blank=True)

    cash_payment_limit = models.DecimalField(max_digits=18, decimal_places=2, default=10000,
                                             help_text="Max cash paid to one party per day. 0 = no check.")
    cash_receipt_limit = models.DecimalField(max_digits=18, decimal_places=2, default=200000,
                                             help_text="Cash received from one party per day must stay below this. 0 = no check.")
    block_negative_cash = models.BooleanField(default=True)

    profit_loss_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    round_off_ledger   = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    input_cgst_ledger  = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    input_sgst_ledger  = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    input_igst_ledger  = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    output_cgst_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    output_sgst_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    output_igst_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tds_payable_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tcs_payable_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    forex_gain_loss_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    # Company details printed on e-invoices, e-way bills and returns
    legal_name    = models.CharField(max_length=200, blank=True)
    address_line1 = models.CharField(max_length=100, blank=True)
    address_line2 = models.CharField(max_length=100, blank=True)
    city          = models.CharField(max_length=60, blank=True)
    pincode       = models.CharField(max_length=6, blank=True)
    phone         = models.CharField(max_length=15, blank=True)
    email         = models.EmailField(blank=True)
    pan           = models.CharField(max_length=10, blank=True)
    tan           = models.CharField(max_length=10, blank=True)

    last_schedule_run = models.DateTimeField(null=True, blank=True)

    # Phase 2
    ai_enabled       = models.BooleanField(default=False, help_text="Allow bill reading and questions to be sent to Claude (Anthropic)")
    itc_hold_mode    = models.CharField(max_length=5, default='WARN', help_text="OFF / WARN / HOLD — payments to suppliers whose GST credit is at risk")
    credit_limit_mode = models.CharField(max_length=5, default='WARN', help_text="OFF / WARN / BLOCK — sales above a customer's credit limit")
    overdue_interest_rate = models.DecimalField(max_digits=6, decimal_places=2, default=18,
                                                help_text="% a year charged on overdue customer bills")
    interest_ledger  = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    upi_id           = models.CharField(max_length=60, blank=True, help_text="UPI ID printed on payment reminders, e.g. apocorp@hdfcbank")
    upi_name         = models.CharField(max_length=60, blank=True)

    # Phase 3
    inventory_enabled   = models.BooleanField(default=False, help_text='Count stock from item rows on purchase and sales vouchers')
    negative_stock_mode = models.CharField(max_length=5, default='WARN', help_text='OFF / WARN / BLOCK — selling more than is in stock')
    stock_ledger        = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    stock_change_ledger = models.ForeignKey(Ledger, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    require_2fa         = models.CharField(max_length=6, default='OFF', help_text='OFF / ADMINS / ALL — who must use a 6-digit code at login')
    gsp_mode            = models.CharField(max_length=7, default='OFF', help_text='OFF / SANDBOX / LIVE — direct e-invoice and e-way bill')

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Finance Settings'
        verbose_name_plural = 'Finance Settings'

    def __str__(self):
        return f'Finance Settings — {self.tenant}'


class FinanceAuditLog(TenantModelMixin):
    """Append-only trail of every finance action (create, edit, submit, approve, post, cancel, close)."""
    id           = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    action       = models.CharField(max_length=30)
    entity_type  = models.CharField(max_length=30)
    entity_id    = models.CharField(max_length=64)
    entity_label = models.CharField(max_length=150, blank=True)
    details      = models.JSONField(default=dict, blank=True)
    user         = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='finance_audit_logs')
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'entity_type', 'entity_id']),
            models.Index(fields=['tenant', '-created_at']),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise PermissionError('Audit log entries cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError('Audit log entries cannot be deleted.')

    def __str__(self):
        return f'{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.entity_label}'


# Phase 1 tables live in models_ext.py; importing them here registers them with Django.
from .models_ext import *  # noqa: E402,F401,F403
from .models_p2 import *  # noqa: E402,F401,F403
from .models_p3 import *  # noqa: E402,F401,F403
from .models_erp import *  # noqa: E402,F401,F403
