"""Time & leave: shifts, holidays, daily attendance, punches, regularisation, leave types, leave ledger and requests."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

__all__ = ['Shift', 'Holiday', 'Attendance', 'AttendancePunch', 'Regularisation', 'LeaveType', 'LeaveLedger',
           'LeaveRequest']


class Shift(TenantModelMixin):
    name = models.CharField(max_length=60)
    code = models.CharField(max_length=12, blank=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    grace_minutes = models.PositiveSmallIntegerField(default=15)
    break_minutes = models.PositiveSmallIntegerField(default=60)
    is_night = models.BooleanField(default=False, help_text='Ends after midnight')
    week_off_days = models.JSONField(default=list, blank=True, help_text='Overrides the company work week when set')
    color = models.CharField(max_length=9, default='#1565C0')
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ['start_time']

    def __str__(self):
        return f'{self.name} ({self.start_time:%H:%M}–{self.end_time:%H:%M})'


class Holiday(TenantModelMixin):
    date = models.DateField()
    name = models.CharField(max_length=100)
    is_optional = models.BooleanField(default=False, help_text='Restricted holiday: employees may choose to take it')
    location = models.ForeignKey('WorkLocation', on_delete=models.CASCADE, null=True, blank=True, related_name='holidays',
                                 help_text='Empty = all locations')

    class Meta:
        ordering = ['date']


class Attendance(TenantModelMixin):
    """One row per employee per day, worked out from punches, leave, holidays and field duty."""
    STATUSES = [('P', 'Present'), ('A', 'Absent'), ('HD', 'Half day'), ('L', 'On leave'), ('H', 'Holiday'),
                ('WO', 'Week off'), ('OD', 'On duty (field)'), ('WFH', 'Work from home'), ('NJ', 'Not employed')]
    SOURCES = [('SYSTEM', 'Worked out'), ('WEB', 'Web punch'), ('MOBILE', 'Phone punch'), ('FIELD', 'Field day'),
               ('BIOMETRIC', 'Biometric'), ('MANUAL', 'HR entry'), ('REGULARISED', 'Regularised')]

    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='attendance')
    date = models.DateField()
    status = models.CharField(max_length=3, choices=STATUSES, default='A')
    paid_fraction = models.DecimalField(max_digits=3, decimal_places=2, default=Decimal('0'),
                                        help_text='1 = full paid day, 0.5 = half, 0 = loss of pay')
    first_in = models.DateTimeField(null=True, blank=True)
    last_out = models.DateTimeField(null=True, blank=True)
    worked_minutes = models.PositiveIntegerField(default=0)
    late_minutes = models.PositiveIntegerField(default=0)
    early_out_minutes = models.PositiveIntegerField(default=0)
    overtime_minutes = models.PositiveIntegerField(default=0)
    in_geofence_ok = models.BooleanField(null=True)
    leave_type = models.ForeignKey('LeaveType', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    source = models.CharField(max_length=12, choices=SOURCES, default='SYSTEM')
    remarks = models.CharField(max_length=200, blank=True)
    is_manual = models.BooleanField(default=False, help_text='Set by HR — not recalculated automatically')
    is_locked = models.BooleanField(default=False, help_text='Locked by an approved payroll')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date']
        constraints = [models.UniqueConstraint(fields=['employee', 'date'], name='hr_one_attendance_per_day')]
        indexes = [models.Index(fields=['tenant', 'date'])]


class AttendancePunch(TenantModelMixin):
    KINDS = [('IN', 'In'), ('OUT', 'Out')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='punches')
    at = models.DateTimeField()
    kind = models.CharField(max_length=3, choices=KINDS)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy_m = models.PositiveIntegerField(null=True, blank=True)
    distance_m = models.PositiveIntegerField(null=True, blank=True, help_text='From the nearest office')
    location = models.ForeignKey('WorkLocation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    geofence_ok = models.BooleanField(null=True)
    source = models.CharField(max_length=12, default='WEB')
    device = models.CharField(max_length=200, blank=True)
    selfie = models.ImageField(upload_to='hr/selfies/', null=True, blank=True)
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['-at']
        indexes = [models.Index(fields=['employee', 'at'])]


class Regularisation(TenantModelMixin):
    """'I forgot to punch' / 'I was at a client' — asks the manager to correct a day."""
    STATUSES = [('PENDING', 'Waiting for approval'), ('APPROVED', 'Approved'), ('REJECTED', 'Rejected'), ('CANCELLED', 'Cancelled')]
    REASONS = [('MISSED_PUNCH', 'Forgot to punch'), ('CLIENT_VISIT', 'Was at a client / site'), ('WFH', 'Worked from home'),
               ('DEVICE', 'Phone / GPS problem'), ('OTHER', 'Other')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='regularisations')
    date = models.DateField()
    reason_kind = models.CharField(max_length=14, choices=REASONS, default='MISSED_PUNCH')
    requested_in = models.TimeField(null=True, blank=True)
    requested_out = models.TimeField(null=True, blank=True)
    requested_status = models.CharField(max_length=3, choices=Attendance.STATUSES, default='P')
    reason = models.TextField()
    status = models.CharField(max_length=10, choices=STATUSES, default='PENDING')
    approver = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class LeaveType(TenantModelMixin):
    ACCRUALS = [('UPFRONT', 'Full year credited on 1st day of leave year'), ('MONTHLY', 'Credited every month'),
                ('NONE', 'No credit (granted when needed)')]
    GENDERS = [('ALL', 'Everyone'), ('F', 'Women'), ('M', 'Men')]
    name = models.CharField(max_length=60)
    code = models.CharField(max_length=6)
    is_paid = models.BooleanField(default=True)
    annual_quota = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0'))
    accrual = models.CharField(max_length=8, choices=ACCRUALS, default='MONTHLY')
    carry_forward_max = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0'))
    encashable = models.BooleanField(default=False)
    allow_half_day = models.BooleanField(default=True)
    allow_negative = models.BooleanField(default=False)
    unlimited = models.BooleanField(default=False, help_text='No balance check (e.g. loss of pay)')
    min_notice_days = models.PositiveSmallIntegerField(default=0)
    max_consecutive_days = models.PositiveSmallIntegerField(default=0, help_text='0 = no limit')
    document_after_days = models.PositiveSmallIntegerField(default=0, help_text='Ask for a document when longer than this (0 = never)')
    applicable_gender = models.CharField(max_length=3, choices=GENDERS, default='ALL')
    applicable_after_days = models.PositiveSmallIntegerField(default=0, help_text='Usable after this many days of service')
    sandwich = models.BooleanField(default=False, help_text='Week offs / holidays inside the leave also count')
    color = models.CharField(max_length=9, default='#2E9E4A')
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['order', 'name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='hr_unique_leave_code')]

    def __str__(self):
        return self.name


class LeaveLedger(TenantModelMixin):
    """Every credit and debit of leave. Balance = sum of days for (employee, type, leave year)."""
    KINDS = [('OPENING', 'Opening balance'), ('ACCRUAL', 'Credited'), ('AVAILED', 'Taken'), ('CANCEL', 'Leave cancelled'),
             ('ADJUST', 'Adjusted by HR'), ('CARRY', 'Carried forward'), ('LAPSE', 'Lapsed'), ('ENCASH', 'Encashed'),
             ('COMP_OFF', 'Comp-off earned')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='leave_ledger')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.CASCADE, related_name='ledger')
    year = models.PositiveSmallIntegerField(help_text='Leave year (the calendar year it starts in)')
    date = models.DateField()
    days = models.DecimalField(max_digits=6, decimal_places=2)
    kind = models.CharField(max_length=10, choices=KINDS)
    reference = models.CharField(max_length=40, blank=True)
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date', 'id']
        indexes = [models.Index(fields=['employee', 'leave_type', 'year'])]


class LeaveRequest(TenantModelMixin):
    STATUSES = [('PENDING', 'Waiting for approval'), ('APPROVED', 'Approved'), ('REJECTED', 'Rejected'),
                ('CANCELLED', 'Cancelled')]
    HALVES = [('', 'Full day'), ('FIRST', 'First half'), ('SECOND', 'Second half')]
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='leave_requests')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.PROTECT, related_name='requests')
    start_date = models.DateField()
    end_date = models.DateField()
    half = models.CharField(max_length=6, choices=HALVES, blank=True, help_text='Only for one-day requests')
    days = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0'))
    reason = models.TextField(blank=True)
    attachment = models.FileField(upload_to='hr/leave/', null=True, blank=True)
    handover_to = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    contact_during_leave = models.CharField(max_length=60, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='PENDING')
    approver = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    applied_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['tenant', 'status']), models.Index(fields=['employee', 'start_date'])]
