"""
HR core tables: settings, organisation (departments, designations, grades, locations), the employee master,
documents, job history, announcements, notifications, access roles, assets and the audit log.

Other areas live beside this file and are imported at the bottom so Django sees one app:
  models_time.py    shifts, holidays, attendance, leave
  models_pay.py     salary structures, payroll, loans, expenses, tax declarations, final settlement
  models_perf.py    goals / OKRs, check-ins, review cycles, appraisals, 360° feedback, 1:1s, improvement plans
  models_field.py   field force: client sites, duty days, visits, live location pings
  models_talent.py  recruitment, onboarding / exit checklists, separations, learning, skills, letters
"""
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.db import models

from core.mixins import TenantModelMixin

D0 = Decimal('0')


def money(default=D0, **kw):
    return models.DecimalField(max_digits=14, decimal_places=2, default=default, **kw)


# ─────────────────────────────────────────────────────────────────────────────
# Settings (one row per company)
# ─────────────────────────────────────────────────────────────────────────────

class HrSettings(TenantModelMixin):
    SATURDAY_RULES = [('NONE', 'Saturdays are working days'), ('ALL', 'All Saturdays off'),
                      ('2ND_4TH', '2nd and 4th Saturday off'), ('1ST_3RD', '1st and 3rd Saturday off'),
                      ('ALTERNATE', '2nd, 4th and 5th Saturday off')]
    LOP_BASIS = [('CALENDAR', 'Calendar days of the month'), ('FIXED_30', 'Always 30 days'),
                 ('WORKING', 'Working days of the month')]
    REGIMES = [('NEW', 'New regime'), ('OLD', 'Old regime')]

    setup_done = models.BooleanField(default=False)
    is_demo = models.BooleanField(default=False)

    # Work week & attendance
    week_off_days = models.JSONField(default=list, blank=True, help_text='Python weekdays (0=Mon … 6=Sun), default [6]')
    saturday_rule = models.CharField(max_length=12, choices=SATURDAY_RULES, default='2ND_4TH')
    full_day_hours = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('8'))
    half_day_hours = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('4'))
    attendance_geofence = models.BooleanField(default=True, help_text='Office staff must punch inside their office geofence')
    default_geofence_m = models.PositiveIntegerField(default=200)
    selfie_on_punch = models.BooleanField(default=False)

    # Leave
    leave_year_start_month = models.PositiveSmallIntegerField(default=1)

    # Payroll & statutory
    lop_basis = models.CharField(max_length=10, choices=LOP_BASIS, default='CALENDAR')
    pf_enabled = models.BooleanField(default=True)
    pf_wage_ceiling = money(Decimal('15000'))
    pf_employee_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('12'))
    pf_employer_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('12'))
    pf_on_full_wage = models.BooleanField(default=False, help_text='Pay PF on the full PF wage instead of the ₹15,000 ceiling')
    apply_50pct_wage_rule = models.BooleanField(default=True, help_text='Labour codes (Nov 2025): allowances above 50% of pay count as wages for PF and gratuity')
    esi_enabled = models.BooleanField(default=True)
    esi_wage_limit = money(Decimal('21000'))
    esi_employee_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.75'))
    esi_employer_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('3.25'))
    pt_enabled = models.BooleanField(default=True)
    pt_state = models.CharField(max_length=4, default='MH')
    pt_slabs_override = models.JSONField(default=dict, blank=True)
    lwf_enabled = models.BooleanField(default=False)
    lwf_employee = money()
    lwf_employer = money()
    lwf_months = models.JSONField(default=list, blank=True, help_text='Months LWF is deducted, e.g. [6, 12]')
    tds_enabled = models.BooleanField(default=True)
    default_tax_regime = models.CharField(max_length=4, choices=REGIMES, default='NEW')
    tax_slabs_override = models.JSONField(default=dict, blank=True)
    gratuity_in_ctc = models.BooleanField(default=False, help_text='Show 4.81% gratuity provision as part of CTC')
    gratuity_min_years = models.PositiveSmallIntegerField(default=5)
    increment_matrix = models.JSONField(default=dict, blank=True, help_text='Final rating → suggested hike %, e.g. {"5": 15}')
    company_pan = models.CharField(max_length=10, blank=True)
    company_tan = models.CharField(max_length=10, blank=True)
    pf_establishment_code = models.CharField(max_length=30, blank=True)
    esi_employer_code = models.CharField(max_length=30, blank=True)

    # Expenses
    expense_hr_approval_above = money(Decimal('10000'))

    # Field force
    tracking_interval_sec = models.PositiveIntegerField(default=60)
    stale_after_min = models.PositiveIntegerField(default=10)
    visit_geofence_m = models.PositiveIntegerField(default=300)
    max_speed_kmph = models.PositiveIntegerField(default=160, help_text='Faster jumps between two GPS points are flagged as suspicious')
    km_rate_two_wheeler = money(Decimal('4'))
    km_rate_four_wheeler = money(Decimal('10'))
    require_visit_photo = models.BooleanField(default=False)
    auto_travel_claim = models.BooleanField(default=True, help_text='Ending a field day adds a km line to the month\'s travel claim')

    # Numbering & templates
    employee_code_prefix = models.CharField(max_length=10, default='EMP')
    next_employee_number = models.PositiveIntegerField(default=1)
    onboarding_tasks = models.JSONField(default=list, blank=True)
    offboarding_tasks = models.JSONField(default=list, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant'], name='hr_one_settings_per_company')]

    def __str__(self):
        return f'HR settings — {self.tenant}'


# ─────────────────────────────────────────────────────────────────────────────
# Organisation
# ─────────────────────────────────────────────────────────────────────────────

class WorkLocation(TenantModelMixin):
    """An office / plant / branch. The geofence is a circle around lat/lng."""
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=80, blank=True)
    state = models.CharField(max_length=4, blank=True, help_text='State code for professional tax, e.g. MH')
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    radius_m = models.PositiveIntegerField(default=200)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Department(TenantModelMixin):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True)
    parent = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='children')
    head = models.ForeignKey('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='heads_departments')
    cost_center = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Designation(TenantModelMixin):
    name = models.CharField(max_length=120)
    level = models.PositiveSmallIntegerField(default=5, help_text='1 = top (CEO) … higher = junior')
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True, related_name='designations')
    job_description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['level', 'name']

    def __str__(self):
        return self.name


class Grade(TenantModelMixin):
    code = models.CharField(max_length=20)
    name = models.CharField(max_length=80, blank=True)
    min_ctc = money()
    max_ctc = money()
    notice_days = models.PositiveSmallIntegerField(default=30)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'code']

    def __str__(self):
        return self.code


# ─────────────────────────────────────────────────────────────────────────────
# Employee master
# ─────────────────────────────────────────────────────────────────────────────

class Employee(TenantModelMixin):
    GENDERS = [('M', 'Male'), ('F', 'Female'), ('O', 'Other'), ('N', 'Prefer not to say')]
    MARITAL = [('SINGLE', 'Single'), ('MARRIED', 'Married'), ('OTHER', 'Other')]
    TYPES = [('PERMANENT', 'Permanent'), ('PROBATION', 'On probation'), ('CONTRACT', 'Contract'),
             ('FIXED_TERM', 'Fixed term'), ('INTERN', 'Intern'), ('TRAINEE', 'Trainee'), ('CONSULTANT', 'Consultant')]
    STATUSES = [('ONBOARDING', 'Joining soon'), ('ACTIVE', 'Active'), ('ON_NOTICE', 'On notice'),
                ('SEPARATED', 'Left'), ('INACTIVE', 'Inactive')]
    WORK_MODES = [('OFFICE', 'Office'), ('FIELD', 'Field (sales / service)'), ('HYBRID', 'Hybrid'), ('REMOTE', 'Remote')]
    PUNCH_RULES = [('AUTO', 'Follow work mode'), ('OFFICE', 'Only inside the office'), ('ANYWHERE', 'From anywhere'),
                   ('DISABLED', 'Switched off (HR / biometric marks attendance)')]
    PAY_MODES = [('BANK', 'Bank transfer'), ('CHEQUE', 'Cheque'), ('CASH', 'Cash')]
    REGIMES = HrSettings.REGIMES

    employee_code = models.CharField(max_length=30)
    user = models.OneToOneField(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='hr_employee')

    first_name = models.CharField(max_length=80)
    middle_name = models.CharField(max_length=80, blank=True)
    last_name = models.CharField(max_length=80, blank=True)
    gender = models.CharField(max_length=1, choices=GENDERS, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    marital_status = models.CharField(max_length=10, choices=MARITAL, blank=True)
    blood_group = models.CharField(max_length=5, blank=True)
    nationality = models.CharField(max_length=40, default='Indian', blank=True)
    photo = models.ImageField(upload_to='hr/photos/', null=True, blank=True)

    work_email = models.EmailField(blank=True)
    personal_email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    alt_phone = models.CharField(max_length=20, blank=True)
    current_address = models.TextField(blank=True)
    permanent_address = models.TextField(blank=True)
    city = models.CharField(max_length=80, blank=True)
    state = models.CharField(max_length=4, blank=True)
    pincode = models.CharField(max_length=10, blank=True)

    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    designation = models.ForeignKey(Designation, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    grade = models.ForeignKey(Grade, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    location = models.ForeignKey(WorkLocation, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    reporting_manager = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='reportees')
    shift = models.ForeignKey('Shift', on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')

    employment_type = models.CharField(max_length=12, choices=TYPES, default='PERMANENT')
    status = models.CharField(max_length=12, choices=STATUSES, default='ACTIVE')
    work_mode = models.CharField(max_length=8, choices=WORK_MODES, default='OFFICE')
    punch_rule = models.CharField(max_length=8, choices=PUNCH_RULES, default='AUTO',
                                  help_text='Where this person may punch in / out from the app or website')
    date_of_joining = models.DateField()
    probation_end_date = models.DateField(null=True, blank=True)
    confirmation_date = models.DateField(null=True, blank=True)
    contract_end_date = models.DateField(null=True, blank=True)
    date_of_exit = models.DateField(null=True, blank=True)
    exit_reason = models.CharField(max_length=200, blank=True)
    notice_period_days = models.PositiveSmallIntegerField(default=30)

    # Statutory & bank (shown in full only to HR / payroll)
    pan = models.CharField(max_length=10, blank=True)
    aadhaar = models.CharField(max_length=12, blank=True)
    uan = models.CharField(max_length=12, blank=True)
    pf_number = models.CharField(max_length=30, blank=True)
    esi_number = models.CharField(max_length=17, blank=True)
    pf_applicable = models.BooleanField(default=True)
    esi_applicable = models.BooleanField(default=True)
    pt_applicable = models.BooleanField(default=True)
    tax_regime = models.CharField(max_length=4, choices=REGIMES, default='NEW')
    payment_mode = models.CharField(max_length=8, choices=PAY_MODES, default='BANK')
    bank_name = models.CharField(max_length=80, blank=True)
    bank_account = models.CharField(max_length=30, blank=True)
    bank_ifsc = models.CharField(max_length=11, blank=True)

    emergency_name = models.CharField(max_length=100, blank=True)
    emergency_relation = models.CharField(max_length=40, blank=True)
    emergency_phone = models.CharField(max_length=20, blank=True)
    family = models.JSONField(default=list, blank=True)
    education = models.JSONField(default=list, blank=True)
    experience = models.JSONField(default=list, blank=True)
    tags = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['first_name', 'last_name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'employee_code'], name='hr_unique_employee_code')]
        indexes = [models.Index(fields=['tenant', 'status']), models.Index(fields=['tenant', 'department'])]

    @property
    def full_name(self):
        return ' '.join(p for p in (self.first_name, self.middle_name, self.last_name) if p)

    @property
    def is_current(self):
        return self.status in ('ACTIVE', 'ON_NOTICE')

    def __str__(self):
        return f'{self.employee_code} — {self.full_name}'


class EmployeeDocument(TenantModelMixin):
    KINDS = [('ID_PROOF', 'ID proof'), ('ADDRESS_PROOF', 'Address proof'), ('PAN', 'PAN card'), ('AADHAAR', 'Aadhaar'),
             ('EDUCATION', 'Education certificate'), ('EXPERIENCE', 'Experience / relieving letter'),
             ('OFFER', 'Offer letter'), ('CONTRACT', 'Contract / appointment'), ('PASSPORT', 'Passport'),
             ('VISA', 'Visa / permit'), ('LICENSE', 'Driving licence'), ('MEDICAL', 'Medical'), ('OTHER', 'Other')]
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='documents')
    kind = models.CharField(max_length=14, choices=KINDS, default='OTHER')
    title = models.CharField(max_length=150)
    file = models.FileField(upload_to='hr/documents/')
    expiry_date = models.DateField(null=True, blank=True)
    verified = models.BooleanField(default=False)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']


class EmploymentEvent(TenantModelMixin):
    """Job history: every hire, confirmation, promotion, transfer, increment and exit."""
    KINDS = [('JOINED', 'Joined'), ('CONFIRMED', 'Confirmed'), ('PROMOTED', 'Promoted'), ('TRANSFERRED', 'Transferred'),
             ('REDESIGNATED', 'Designation changed'), ('INCREMENT', 'Salary revised'), ('MANAGER_CHANGE', 'Manager changed'),
             ('STATUS_CHANGE', 'Status changed'), ('RESIGNED', 'Resigned'), ('SEPARATED', 'Left the company'),
             ('REHIRED', 'Re-hired'), ('NOTE', 'Note')]
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='events')
    kind = models.CharField(max_length=16, choices=KINDS)
    effective_date = models.DateField()
    details = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-effective_date', '-created_at']


# ─────────────────────────────────────────────────────────────────────────────
# Access, notifications, announcements, assets, audit
# ─────────────────────────────────────────────────────────────────────────────

class HrAccess(TenantModelMixin):
    """The HR role of a login. Line-manager rights come automatically from having reportees."""
    ROLES = [('HR_ADMIN', 'HR Administrator'), ('HR_EXEC', 'HR Executive'), ('PAYROLL', 'Payroll Administrator'),
             ('LEADERSHIP', 'Leadership (view all, approve)'), ('EMPLOYEE', 'Employee self-service')]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='hr_access')
    role = models.CharField(max_length=12, choices=ROLES, default='EMPLOYEE')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant', 'user'], name='hr_one_access_per_user')]


class HrNotification(TenantModelMixin):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='hr_notifications')
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    link = models.CharField(max_length=200, blank=True, help_text='Path inside HR, e.g. leave/approvals')
    kind = models.CharField(max_length=30, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['tenant', 'user', 'is_read'])]


class Announcement(TenantModelMixin):
    KINDS = [('NEWS', 'News'), ('POLICY', 'Policy'), ('EVENT', 'Event'), ('CELEBRATION', 'Celebration'), ('ALERT', 'Important')]
    title = models.CharField(max_length=200)
    body = models.TextField()
    kind = models.CharField(max_length=12, choices=KINDS, default='NEWS')
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True, help_text='Empty = everyone')
    pinned = models.BooleanField(default=False)
    requires_ack = models.BooleanField(default=False, help_text='Employees must press "I have read this"')
    attachment = models.FileField(upload_to='hr/announcements/', null=True, blank=True)
    published_at = models.DateTimeField(auto_now_add=True)
    expires_on = models.DateField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-pinned', '-published_at']


class AnnouncementAck(models.Model):
    announcement = models.ForeignKey(Announcement, on_delete=models.CASCADE, related_name='acks')
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='+')
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['announcement', 'employee'], name='hr_one_ack')]


class Asset(TenantModelMixin):
    KINDS = [('LAPTOP', 'Laptop'), ('DESKTOP', 'Desktop'), ('PHONE', 'Mobile phone'), ('SIM', 'SIM card'),
             ('VEHICLE', 'Vehicle'), ('TOOLKIT', 'Tool kit / instrument'), ('ID_CARD', 'ID / access card'),
             ('FURNITURE', 'Furniture'), ('OTHER', 'Other')]
    STATUSES = [('IN_STOCK', 'In stock'), ('ASSIGNED', 'With employee'), ('REPAIR', 'Under repair'),
                ('LOST', 'Lost'), ('RETIRED', 'Retired')]
    asset_code = models.CharField(max_length=30)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=10, choices=KINDS, default='LAPTOP')
    serial_number = models.CharField(max_length=80, blank=True)
    cost = money()
    purchase_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='IN_STOCK')
    assigned_to = models.ForeignKey(Employee, on_delete=models.SET_NULL, null=True, blank=True, related_name='assets')
    assigned_on = models.DateField(null=True, blank=True)
    history = models.JSONField(default=list, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['asset_code']


class HrAuditLog(TenantModelMixin):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    action = models.CharField(max_length=40)
    model = models.CharField(max_length=60)
    object_id = models.CharField(max_length=40, blank=True)
    summary = models.CharField(max_length=300)
    changes = models.JSONField(default=dict, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-at']
        indexes = [models.Index(fields=['tenant', '-at'])]


from .models_time import *      # noqa: E402,F401,F403
from .models_pay import *       # noqa: E402,F401,F403
from .models_perf import *      # noqa: E402,F401,F403
from .models_field import *     # noqa: E402,F401,F403
from .models_talent import *    # noqa: E402,F401,F403
