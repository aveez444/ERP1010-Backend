"""Payroll: salary components & structures, salary revisions, payroll runs & payslips, loans, expense claims,
income-tax declarations and full & final settlement."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

__all__ = ['SalaryComponent', 'SalaryStructure', 'StructureLine', 'EmployeeSalary', 'PayrollRun', 'PayrollInput',
           'Payslip', 'Loan', 'LoanRepayment', 'ExpenseClaim', 'ExpenseLine', 'TaxDeclaration', 'Settlement']

D0 = Decimal('0')


def money(default=D0, **kw):
    return models.DecimalField(max_digits=14, decimal_places=2, default=default, **kw)


class SalaryComponent(TenantModelMixin):
    KINDS = [('EARNING', 'Earning'), ('DEDUCTION', 'Deduction'), ('EMPLOYER', 'Employer contribution (part of CTC)'),
             ('REIMBURSEMENT', 'Reimbursement')]
    CALCS = [('FIXED', 'Fixed amount per month'), ('PCT_CTC', '% of CTC'), ('PCT_BASIC', '% of Basic'),
             ('BALANCE', 'Balancing figure (what is left of CTC)'), ('STATUTORY', 'Worked out by the system'),
             ('VARIABLE', 'Entered in each payroll')]
    name = models.CharField(max_length=80)
    code = models.CharField(max_length=16)
    kind = models.CharField(max_length=14, choices=KINDS)
    calc = models.CharField(max_length=10, choices=CALCS, default='FIXED')
    value = models.DecimalField(max_digits=12, decimal_places=2, default=D0)
    taxable = models.BooleanField(default=True)
    pf_wage = models.BooleanField(default=False, help_text='Counts as wage for PF')
    esi_wage = models.BooleanField(default=True, help_text='Counts as wage for ESI')
    is_basic_da = models.BooleanField(default=False, help_text='Basic / DA — used for gratuity and the 50% wage rule')
    prorate = models.BooleanField(default=True, help_text='Reduced for loss-of-pay days')
    is_system = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    show_on_payslip = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='hr_unique_component_code')]

    def __str__(self):
        return f'{self.code} {self.name}'


class SalaryStructure(TenantModelMixin):
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=200, blank=True)
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class StructureLine(models.Model):
    structure = models.ForeignKey(SalaryStructure, on_delete=models.CASCADE, related_name='lines')
    component = models.ForeignKey(SalaryComponent, on_delete=models.CASCADE, related_name='+')
    calc = models.CharField(max_length=10, choices=SalaryComponent.CALCS)
    value = models.DecimalField(max_digits=12, decimal_places=2, default=D0)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']


class EmployeeSalary(TenantModelMixin):
    """A salary revision. The one with the latest effective date on or before a month is used for that month."""
    REASONS = [('JOINING', 'Joining'), ('INCREMENT', 'Annual increment'), ('PROMOTION', 'Promotion'),
               ('CORRECTION', 'Correction'), ('MARKET', 'Market correction'), ('CONFIRMATION', 'Confirmation')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='salaries')
    effective_from = models.DateField()
    ctc_annual = money()
    structure = models.ForeignKey(SalaryStructure, on_delete=models.PROTECT, related_name='+')
    breakup = models.JSONField(default=list, blank=True, help_text='[{code, name, kind, monthly, annual}]')
    gross_monthly = money()
    reason = models.CharField(max_length=12, choices=REASONS, default='JOINING')
    increment_pct = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-effective_from', '-id']


class PayrollRun(TenantModelMixin):
    STATUSES = [('DRAFT', 'Draft'), ('CALCULATED', 'Calculated — check it'), ('APPROVED', 'Approved'), ('PAID', 'Paid')]
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=10, choices=STATUSES, default='DRAFT')
    employees = models.PositiveIntegerField(default=0)
    total_gross = money()
    total_deductions = money()
    total_net = money()
    total_employer = money()
    warnings = models.JSONField(default=list, blank=True)
    notes = models.TextField(blank=True)
    calculated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    calculated_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    paid_on = models.DateField(null=True, blank=True)
    payment_reference = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-year', '-month']
        constraints = [models.UniqueConstraint(fields=['tenant', 'year', 'month'], name='hr_one_run_per_month')]

    @property
    def period_label(self):
        import calendar
        return f'{calendar.month_name[self.month]} {self.year}'


class PayrollInput(TenantModelMixin):
    """One-off amounts for a month: incentive, overtime, bonus, arrears, other deductions, or LOP correction."""
    run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name='inputs')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='+')
    component = models.ForeignKey(SalaryComponent, on_delete=models.CASCADE, null=True, blank=True, related_name='+')
    amount = money()
    lop_days_override = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)


class Payslip(TenantModelMixin):
    run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name='payslips')
    employee = models.ForeignKey('Employee', on_delete=models.PROTECT, related_name='payslips')
    days_in_period = models.DecimalField(max_digits=5, decimal_places=2, default=D0)
    paid_days = models.DecimalField(max_digits=5, decimal_places=2, default=D0)
    lop_days = models.DecimalField(max_digits=5, decimal_places=2, default=D0)
    earnings = models.JSONField(default=list)
    deductions = models.JSONField(default=list)
    employer = models.JSONField(default=list)
    gross = money()
    total_deductions = money()
    net_pay = money()
    ctc_monthly = money()
    pf_wage = money()
    esi_wage = money()
    tax_detail = models.JSONField(default=dict, blank=True, help_text='How the month\'s TDS was worked out')
    snapshot = models.JSONField(default=dict, blank=True, help_text='Department, designation, bank etc. at the time')
    on_hold = models.BooleanField(default=False)
    hold_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['employee__first_name']
        constraints = [models.UniqueConstraint(fields=['run', 'employee'], name='hr_one_payslip_per_run')]


class Loan(TenantModelMixin):
    KINDS = [('LOAN', 'Loan'), ('ADVANCE', 'Salary advance')]
    STATUSES = [('PENDING', 'Waiting for approval'), ('ACTIVE', 'Being repaid'), ('CLOSED', 'Repaid'), ('REJECTED', 'Rejected')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='loans')
    kind = models.CharField(max_length=8, choices=KINDS, default='ADVANCE')
    amount = money()
    interest_rate = models.DecimalField(max_digits=5, decimal_places=2, default=D0)
    emi = money()
    start_year = models.PositiveSmallIntegerField()
    start_month = models.PositiveSmallIntegerField()
    balance = money()
    reason = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=8, choices=STATUSES, default='PENDING')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class LoanRepayment(models.Model):
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='repayments')
    payslip = models.ForeignKey(Payslip, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    date = models.DateField()
    amount = money()
    note = models.CharField(max_length=100, blank=True)


class ExpenseClaim(TenantModelMixin):
    STATUSES = [('DRAFT', 'Draft'), ('SUBMITTED', 'Waiting for manager'), ('MANAGER_APPROVED', 'Waiting for HR / accounts'),
                ('APPROVED', 'Approved'), ('REJECTED', 'Rejected'), ('PAID', 'Paid')]
    PAY_VIA = [('PAYROLL', 'With salary'), ('DIRECT', 'Paid separately')]
    claim_no = models.CharField(max_length=30)
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='expense_claims')
    title = models.CharField(max_length=150)
    status = models.CharField(max_length=17, choices=STATUSES, default='DRAFT')
    total = money()
    approved_total = money()
    pay_via = models.CharField(max_length=8, choices=PAY_VIA, default='PAYROLL')
    manager_approver = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    hr_approver = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    paid_in_run = models.ForeignKey(PayrollRun, on_delete=models.SET_NULL, null=True, blank=True, related_name='expense_claims')
    paid_on = models.DateField(null=True, blank=True)
    auto_month = models.CharField(max_length=7, blank=True, help_text='YYYY-MM for the automatic field travel claim')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class ExpenseLine(models.Model):
    CATEGORIES = [('TRAVEL_KM', 'Own vehicle (per km)'), ('TRAVEL_FARE', 'Bus / train / air / cab'), ('LODGING', 'Hotel'),
                  ('FOOD', 'Food / daily allowance'), ('FUEL', 'Fuel'), ('PHONE', 'Phone / internet'),
                  ('CLIENT', 'Client entertainment'), ('SITE', 'Site / commissioning expenses'), ('OTHER', 'Other')]
    claim = models.ForeignKey(ExpenseClaim, on_delete=models.CASCADE, related_name='lines')
    date = models.DateField()
    category = models.CharField(max_length=12, choices=CATEGORIES)
    description = models.CharField(max_length=200, blank=True)
    km = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    amount = money()
    approved_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    receipt = models.FileField(upload_to='hr/receipts/', null=True, blank=True)
    field_day = models.ForeignKey('FieldDay', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    field_visit = models.ForeignKey('FieldVisit', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    system_note = models.CharField(max_length=200, blank=True, help_text='Checks done by the system (GPS km, limits)')

    class Meta:
        ordering = ['date', 'id']


class TaxDeclaration(TenantModelMixin):
    """Investments and other income an employee declares for the financial year (used for monthly TDS)."""
    STATUSES = [('DRAFT', 'Draft'), ('SUBMITTED', 'Submitted'), ('VERIFIED', 'Verified by payroll')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='tax_declarations')
    fy_start = models.PositiveSmallIntegerField(help_text='2026 for FY 2026-27')
    regime = models.CharField(max_length=4, default='NEW')
    items = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='DRAFT')
    verified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['employee', 'fy_start'], name='hr_one_declaration_per_fy')]


class Settlement(TenantModelMixin):
    """Full & final settlement when someone leaves."""
    STATUSES = [('DRAFT', 'Draft'), ('APPROVED', 'Approved'), ('PAID', 'Paid')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='settlements')
    separation = models.ForeignKey('Separation', on_delete=models.SET_NULL, null=True, blank=True, related_name='settlements')
    last_working_day = models.DateField()
    lines = models.JSONField(default=list, help_text='[{label, kind: EARNING|DEDUCTION, amount, note}]')
    total_earnings = money()
    total_deductions = money()
    net_amount = money()
    status = models.CharField(max_length=8, choices=STATUSES, default='DRAFT')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    paid_on = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
