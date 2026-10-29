"""
HR & People (Phase 1): people, attendance and leave.

Every table belongs to one tenant. An Employee may be linked to an ERP login (Django User + TenantUser);
employees without a login (e.g. shop-floor staff) are allowed too.
Day statuses (present / absent / leave / holiday) are worked out when read, never stored, so there are
no background jobs to keep in sync.
"""
from datetime import time

from django.contrib.auth.models import User
from django.db import models

from apps.tenants.models import Tenant


def default_work_days():
    return [0, 1, 2, 3, 4, 5]   # Monday=0 ... Saturday=5


PUNCH_RULES = (
    ('OFFICE', 'Inside office only'),
    ('ANYWHERE', 'From anywhere'),
    ('NONE', 'No punch needed'),
)
REQUEST_STATUS = (
    ('PENDING', 'Pending'),
    ('APPROVED', 'Approved'),
    ('REJECTED', 'Rejected'),
    ('CANCELLED', 'Cancelled'),
)


class HRSettings(models.Model):
    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name='hrms_settings')
    work_days = models.JSONField(default=default_work_days)
    shift_start = models.TimeField(default=time(9, 30))
    shift_end = models.TimeField(default=time(18, 30))
    grace_minutes = models.PositiveSmallIntegerField(default=15)
    half_day_minutes = models.PositiveSmallIntegerField(default=240)
    full_day_minutes = models.PositiveSmallIntegerField(default=480)
    default_punch_rule = models.CharField(max_length=10, choices=PUNCH_RULES, default='ANYWHERE')
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"HR settings - {self.tenant}"


class Department(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_departments')
    name = models.CharField(max_length=100)
    head = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['name']
        unique_together = ('tenant', 'name')

    def __str__(self):
        return self.name


class OfficeLocation(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_offices')
    name = models.CharField(max_length=100)
    address = models.TextField(blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    radius_m = models.PositiveIntegerField(default=200)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Employee(models.Model):
    STATUS = (('ACTIVE', 'Active'), ('ON_NOTICE', 'On notice'), ('EXITED', 'Exited'))
    EMPLOYMENT_TYPES = (('FULL_TIME', 'Full time'), ('PART_TIME', 'Part time'),
                        ('CONTRACT', 'Contract'), ('INTERN', 'Intern'))
    WORK_MODES = (('OFFICE', 'Office'), ('REMOTE', 'Remote'), ('HYBRID', 'Hybrid'), ('FIELD', 'Field'))
    GENDERS = (('M', 'Male'), ('F', 'Female'), ('O', 'Other'))

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_employees')
    user = models.OneToOneField(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='hrms_employee')

    employee_code = models.CharField(max_length=30)
    first_name = models.CharField(max_length=80)
    last_name = models.CharField(max_length=80, blank=True)
    work_email = models.EmailField(blank=True)
    personal_email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    gender = models.CharField(max_length=1, choices=GENDERS, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    blood_group = models.CharField(max_length=5, blank=True)
    address = models.TextField(blank=True)
    emergency_contact_name = models.CharField(max_length=100, blank=True)
    emergency_contact_phone = models.CharField(max_length=20, blank=True)

    designation = models.CharField(max_length=100, blank=True)
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    reporting_manager = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='reportees')
    office = models.ForeignKey(OfficeLocation, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    employment_type = models.CharField(max_length=10, choices=EMPLOYMENT_TYPES, default='FULL_TIME')
    work_mode = models.CharField(max_length=10, choices=WORK_MODES, default='OFFICE')
    punch_rule = models.CharField(max_length=10, choices=PUNCH_RULES, default='ANYWHERE')

    date_of_joining = models.DateField()
    probation_end_date = models.DateField(null=True, blank=True)
    date_of_exit = models.DateField(null=True, blank=True)
    exit_reason = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default='ACTIVE')

    # Kept for Phase 2 (payroll). Visible only to HR managers and the employee.
    ctc_annual = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    pan = models.CharField(max_length=10, blank=True)
    uan = models.CharField(max_length=12, blank=True)
    bank_name = models.CharField(max_length=100, blank=True)
    bank_account = models.CharField(max_length=30, blank=True)
    bank_ifsc = models.CharField(max_length=11, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['first_name', 'last_name']
        unique_together = ('tenant', 'employee_code')
        indexes = [models.Index(fields=['tenant', 'status'])]

    @property
    def full_name(self):
        return f"{self.first_name} {self.last_name}".strip()

    def __str__(self):
        return f"{self.full_name} ({self.employee_code})"


class ChecklistItem(models.Model):
    KINDS = (('ONBOARDING', 'Joining'), ('EXIT', 'Exit'))

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_checklist_items')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='checklist')
    kind = models.CharField(max_length=10, choices=KINDS)
    title = models.CharField(max_length=200)
    sort_order = models.PositiveSmallIntegerField(default=0)
    is_done = models.BooleanField(default=False)
    done_at = models.DateTimeField(null=True, blank=True)
    done_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['kind', 'sort_order', 'id']


class Resignation(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_resignations')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='resignations')
    reason = models.TextField()
    requested_last_day = models.DateField()
    approved_last_day = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=REQUEST_STATUS, default='PENDING')
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class Asset(models.Model):
    STATUS = (('AVAILABLE', 'Available'), ('ASSIGNED', 'Assigned'), ('RETIRED', 'Retired'))

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_assets')
    name = models.CharField(max_length=150)
    asset_tag = models.CharField(max_length=50, blank=True)
    category = models.CharField(max_length=60, blank=True)
    serial_number = models.CharField(max_length=100, blank=True)
    assigned_to = models.ForeignKey(Employee, on_delete=models.SET_NULL, null=True, blank=True, related_name='assets')
    assigned_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default='AVAILABLE')
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']


class Holiday(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_holidays')
    date = models.DateField()
    name = models.CharField(max_length=100)
    is_optional = models.BooleanField(default=False)

    class Meta:
        ordering = ['date']
        unique_together = ('tenant', 'date', 'name')


class LeaveType(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_leave_types')
    name = models.CharField(max_length=60)
    code = models.CharField(max_length=10)
    annual_quota = models.DecimalField(max_digits=5, decimal_places=1, default=0)
    carry_forward_max = models.DecimalField(max_digits=5, decimal_places=1, default=0)
    is_paid = models.BooleanField(default=True)
    allow_half_day = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        unique_together = ('tenant', 'code')

    def __str__(self):
        return self.name


class LeaveRequest(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_leave_requests')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_requests')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.PROTECT, related_name='requests')
    start_date = models.DateField()
    end_date = models.DateField()
    half_day = models.BooleanField(default=False)
    days = models.DecimalField(max_digits=5, decimal_places=1)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=REQUEST_STATUS, default='PENDING')
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date', '-id']
        indexes = [models.Index(fields=['tenant', 'status']), models.Index(fields=['employee', 'start_date'])]


class LeaveAdjustment(models.Model):
    """Manual credit (+) or debit (-) to a leave balance for one year, e.g. carry forward or comp-off."""
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_leave_adjustments')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='leave_adjustments')
    leave_type = models.ForeignKey(LeaveType, on_delete=models.CASCADE, related_name='adjustments')
    year = models.PositiveSmallIntegerField()
    days = models.DecimalField(max_digits=5, decimal_places=1)
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class AttendanceRecord(models.Model):
    SOURCES = (('PUNCH', 'Punch'), ('CORRECTION', 'Correction'), ('MANUAL', 'Added by HR'))

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_attendance')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='attendance')
    date = models.DateField()
    punch_in = models.DateTimeField(null=True, blank=True)
    punch_out = models.DateTimeField(null=True, blank=True)
    in_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    in_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    out_lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    out_lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    in_distance_m = models.PositiveIntegerField(null=True, blank=True)
    source = models.CharField(max_length=12, choices=SOURCES, default='PUNCH')
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-date']
        unique_together = ('employee', 'date')
        indexes = [models.Index(fields=['tenant', 'date'])]


class AttendanceCorrection(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_corrections')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='corrections')
    date = models.DateField()
    punch_in = models.TimeField()
    punch_out = models.TimeField()
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=10, choices=REQUEST_STATUS, default='PENDING')
    decided_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class HRAuditLog(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='hrms_audit_logs')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    action = models.CharField(max_length=60)
    target = models.CharField(max_length=150, blank=True)
    detail = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['tenant', '-created_at'])]
