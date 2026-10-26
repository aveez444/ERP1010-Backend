# apps/field_service/models.py

import uuid
from decimal import Decimal
from django.db import models, transaction
from django.contrib.auth.models import User
from django.utils import timezone
from core.mixins import TenantModelMixin
from apps.customers.models import Customer, CustomerPOC, clean_str_field


# ─────────────────────────────────────────────────────────────────────────────
# Constants & Choices
# ─────────────────────────────────────────────────────────────────────────────

REGION_CHOICES = [
    ('NORTH', 'North'),
    ('SOUTH', 'South'),
    ('EAST', 'East'),
    ('WEST', 'West'),
    ('CENTRAL', 'Central'),
]

SERVICE_TYPE_CHOICES = [
    ('AMC', 'Annual Maintenance Contract'),
    ('CALIBRATION', 'Calibration'),
    ('INSTALLATION', 'Installation & Commissioning'),
    ('SHUTDOWN', 'Shutdown Support'),
    ('REPAIR', 'Breakdown / Repair'),
    ('TRAINING', 'Operator Training'),
    ('AUDIT', 'Technical Audit'),
    ('OM', 'Operation & Maintenance'),
    ('SPARES_SUPPLY', 'Spares / Consumables Supply'),
]

BILLING_UNIT_CHOICES = [
    ('MANDAY', 'Man-Day'),
    ('VISIT', 'Per Visit'),
    ('YEAR', 'Per Year'),
    ('PER_UNIT', 'Per Instrument'),
    ('LOT', 'Lump Sum'),
]

BILLING_FREQUENCY_CHOICES = [
    ('ONE_TIME', 'One-Time'),
    ('ANNUAL', 'Annual'),
    ('QUARTERLY', 'Quarterly'),
    ('PER_EVENT', 'Per Event'),
]

SKILL_LEVEL_CHOICES = [
    ('JUNIOR', 'Junior Engineer'),
    ('MID', 'Mid-Level Engineer'),
    ('SENIOR', 'Senior Engineer'),
    ('SPECIALIST', 'Domain Specialist'),
    ('LEAD', 'Team Lead'),
]


# ─────────────────────────────────────────────────────────────────────────────
# EngineerProfile
# ─────────────────────────────────────────────────────────────────────────────

class EngineerProfile(TenantModelMixin):
    """
    Extends django.contrib.auth.User with field-service-specific attributes.
    Tracks region assignment, skill level, dynamic cost rates, and
    certifications for workload-based dispatch.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name='engineer_profile'
    )

    employee_code = models.CharField(max_length=50, unique=True, blank=True)

    # ── Region allocation ──
    primary_region = models.CharField(
        max_length=20, choices=REGION_CHOICES, default='WEST'
    )
    secondary_regions = models.JSONField(
        default=list, blank=True,
        help_text='Array of region codes, e.g. ["NORTH", "CENTRAL"]'
    )

    # ── Dynamic cost rate based on skill level ──
    skill_level = models.CharField(
        max_length=20, choices=SKILL_LEVEL_CHOICES, default='MID'
    )
    base_daily_rate = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Base cost rate per man-day for this skill level (₹)'
    )
    region_allowance = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Additional daily allowance for primary region posting (₹)'
    )
    hourly_overtime_rate = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Overtime rate per hour beyond standard 8-hour day (₹)'
    )

    # ── Skills & Certifications ──
    skills = models.JSONField(
        default=list, blank=True,
        help_text='List of technical skills, e.g. ["SWAS", "CEMS", "pH Calibration"]'
    )

    phone = models.CharField(max_length=20, blank=True)
    is_active_field_engineer = models.BooleanField(
        default=True,
        help_text='Set to False when engineer is on leave or reassigned to office'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['user__first_name', 'user__last_name']
        indexes = [
            models.Index(fields=['tenant', 'primary_region']),
        ]

    @property
    def effective_daily_rate(self):
        """Dynamic cost rate = base_daily_rate + region_allowance."""
        return (self.base_daily_rate or 0) + (self.region_allowance or 0)

    def save(self, *args, **kwargs):
        if not self.employee_code:
            with transaction.atomic():
                last = (
                    EngineerProfile.objects
                    .select_for_update()
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.employee_code:
                    try:
                        number = int(last.employee_code.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                self.employee_code = f"ENG-{number:04d}"
        super().save(*args, **kwargs)

    def __str__(self):
        name = self.user.get_full_name() or self.user.username
        return f"{self.employee_code} — {name}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceContract  (auto-spawned from Order, 1 per service line item)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceContract(TenantModelMixin):
    """
    Entitlement / claim ticket auto-created when a Sales Order containing
    service line items is confirmed.  Tracks man-days sold, remaining
    entitlement, instruments covered, contract period, and region.
    """

    STATUS_CHOICES = [
        ('ACTIVE', 'Active'),
        ('EXPIRED', 'Expired'),
        ('EXHAUSTED', 'Exhausted'),
        ('CANCELLED', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    contract_number = models.CharField(max_length=50, unique=True, blank=True)

    # ── Source linkage (Sales Order or Service OA) ──
    order = models.ForeignKey(
        'orders.Order', on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='service_contracts'
    )
    oa_line_item = models.ForeignKey(
        'orders.OALineItem', on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='service_contract',
        help_text='The specific OA line item (service row) this contract was spawned from'
    )
    service_oa = models.ForeignKey(
        'ServiceOA', on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='service_contracts'
    )
    service_oa_line_item = models.ForeignKey(
        'ServiceOALineItem', on_delete=models.PROTECT,
        null=True, blank=True,
        related_name='service_contract',
        help_text='The specific Service OA line item this contract was spawned from'
    )
    customer = models.ForeignKey(
        'customers.Customer', on_delete=models.CASCADE,
        related_name='service_contracts'
    )

    # ── Service details ──
    service_type = models.CharField(max_length=30, choices=SERVICE_TYPE_CHOICES)
    billing_unit = models.CharField(max_length=30, choices=BILLING_UNIT_CHOICES)
    billing_frequency = models.CharField(
        max_length=30, choices=BILLING_FREQUENCY_CHOICES, default='ONE_TIME'
    )

    # ── Entitlement ──
    total_man_days_sold = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Entitled man-days from order line item'
    )
    man_days_consumed = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Sum of approved visit man-days consumed'
    )
    contract_value = models.DecimalField(
        max_digits=15, decimal_places=2, default=0,
        help_text='Total sold revenue for this service line'
    )

    # ── Contract period ──
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)

    # ── Region (derived from customer) ──
    region = models.CharField(max_length=20, choices=REGION_CHOICES, blank=True)

    # ── Instruments covered ──
    instruments_covered = models.JSONField(
        default=list, blank=True,
        help_text='Array of {"tag": "pH-101", "name": "pH Analyzer", "serial": "SN12345"}'
    )

    # ── SAC code for GST (services use SAC, products use HSN) ──
    sac_code = models.CharField(max_length=50, blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ACTIVE')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'customer']),
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'region']),
        ]

    @property
    def remaining_man_days(self):
        """Entitled minus consumed. Can go negative (overrun)."""
        return self.total_man_days_sold - self.man_days_consumed

    @property
    def is_overrun(self):
        return self.man_days_consumed > self.total_man_days_sold

    @property
    def is_expired(self):
        if self.end_date and timezone.now().date() > self.end_date:
            return True
        return False

    def save(self, *args, **kwargs):
        if not self.contract_number:
            with transaction.atomic():
                last = (
                    ServiceContract.objects
                    .select_for_update()
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.contract_number:
                    try:
                        number = int(last.contract_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.contract_number = f"SC-{year}-{number:04d}"

        # Auto-update status
        if self.status == 'ACTIVE':
            if self.is_expired:
                self.status = 'EXPIRED'
            elif self.total_man_days_sold > 0 and self.man_days_consumed >= self.total_man_days_sold:
                self.status = 'EXHAUSTED'

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.contract_number} — {self.customer}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceTicket  (helpdesk / CRM ticket assigned to field engineers)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceTicket(TenantModelMixin):
    """
    CRM ticket that drives field service execution.  Can be auto-spawned
    from a ServiceContract (scheduled AMC/calibration) or manually raised
    for ad-hoc breakdown / installation requests.
    """

    STATUS_CHOICES = [
        ('UNASSIGNED', 'Unassigned'),
        ('ASSIGNED', 'Assigned'),
        ('IN_PROGRESS', 'In Progress'),
        ('RESOLVED', 'Resolved'),
        ('CLOSED', 'Closed'),
        ('CANCELLED', 'Cancelled'),
    ]

    PRIORITY_CHOICES = [
        ('LOW', 'Low'),
        ('MEDIUM', 'Medium'),
        ('HIGH', 'High'),
        ('CRITICAL', 'Critical'),
    ]

    TICKET_TYPE_CHOICES = [
        ('PREVENTIVE_AMC', 'Preventive AMC Visit'),
        ('BREAKDOWN', 'Breakdown / Repair'),
        ('INSTALLATION', 'Installation & Commissioning'),
        ('CALIBRATION', 'Calibration'),
        ('SHUTDOWN', 'Shutdown Support'),
        ('TRAINING', 'Operator Training'),
        ('AUDIT', 'Technical Audit'),
        ('WARRANTY', 'Warranty Service'),
        ('SPARES', 'Spare Parts Request'),
        ('GENERAL', 'General Service Request'),
    ]

    INTAKE_CHANNEL_CHOICES = [
        ('PHONE', 'Phone'),
        ('EMAIL', 'Email'),
        ('PORTAL', 'Web Portal'),
        ('SERVICE_CALL', 'Service Call'),
        ('WARRANTY', 'Warranty Claim'),
        ('SPARES', 'Spare Parts Request'),
        ('INTERNAL', 'Internal / Scheduled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ticket_number = models.CharField(max_length=50, unique=True, blank=True)

    # ── Optional contract linkage (null for ad-hoc tickets) ──
    service_contract = models.ForeignKey(
        ServiceContract, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='tickets'
    )

    # ── Optional Open Site linkage ──
    open_site = models.ForeignKey(
        'OpenSite', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='service_tickets',
        help_text='Open site from dispatch that triggered this ticket'
    )

    # ── Customer & Location ──
    customer = models.ForeignKey(
        'customers.Customer', on_delete=models.CASCADE,
        related_name='service_tickets'
    )
    site_location = models.CharField(
        max_length=255, blank=True,
        help_text='Plant / site address for the visit'
    )
    region = models.CharField(max_length=20, choices=REGION_CHOICES, blank=True)

    # ── Ticket metadata ──
    intake_channel = models.CharField(
        max_length=30, choices=INTAKE_CHANNEL_CHOICES, default='PHONE'
    )
    ticket_type = models.CharField(
        max_length=30, choices=TICKET_TYPE_CHOICES, default='GENERAL'
    )
    priority = models.CharField(
        max_length=20, choices=PRIORITY_CHOICES, default='MEDIUM'
    )
    sla_deadline = models.DateTimeField(
        null=True, blank=True,
        help_text='Target completion datetime based on SLA rules'
    )

    # ── Assignment ──
    assigned_engineer = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='assigned_tickets',
        help_text='Primary field engineer'
    )
    secondary_engineers = models.ManyToManyField(
        User, blank=True, related_name='secondary_tickets',
        help_text='Supporting team members'
    )

    # ── Problem & resolution ──
    problem_description = models.TextField(
        blank=True,
        help_text='Details provided during service request intake'
    )
    remote_support_notes = models.TextField(
        blank=True,
        help_text='Notes from telephonic / remote resolution attempt'
    )
    resolution_summary = models.TextField(
        blank=True,
        help_text='Final resolution summary after ticket closure'
    )
    rejection_reason = models.TextField(
        blank=True,
        help_text='Manager rejection feedback when reverting ticket resolution'
    )

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='UNASSIGNED'
    )

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='created_service_tickets'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'region']),
            models.Index(fields=['tenant', 'assigned_engineer']),
            models.Index(fields=['tenant', 'customer']),
        ]

    @property
    def is_sla_breached(self):
        if self.sla_deadline and self.status not in ('RESOLVED', 'CLOSED', 'CANCELLED'):
            deadline = self.sla_deadline
            if isinstance(deadline, str):
                from django.utils.dateparse import parse_datetime, parse_date
                parsed = parse_datetime(deadline)
                if not parsed:
                    d = parse_date(deadline)
                    if d:
                        import datetime
                        parsed = datetime.datetime.combine(d, datetime.time.max)
                deadline = parsed
            if deadline:
                if hasattr(deadline, 'tzinfo') and timezone.is_naive(deadline):
                    deadline = timezone.make_aware(deadline)
                try:
                    return timezone.now() > deadline
                except TypeError:
                    return False
        return False

    def save(self, *args, **kwargs):
        # Auto-inherit region from customer if not set
        if not self.region and self.customer_id:
            try:
                self.region = self.customer.region or ''
            except Exception:
                pass

        if not self.ticket_number:
            with transaction.atomic():
                last = (
                    ServiceTicket.objects
                    .select_for_update()
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.ticket_number:
                    try:
                        number = int(last.ticket_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.ticket_number = f"TKT-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.ticket_number} — {self.customer}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceVisit  (engineer-facing on-site log)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisit(TenantModelMixin):
    """
    Operational log completed by field engineers during or after an on-site
    visit.  Contains check-in/out, work performed, man-days, travel, spares,
    customer sign-off, and approval workflow.
    """

    STATUS_CHOICES = [
        ('COMPLETED', 'Completed'),
        ('DRAFT', 'Draft'),
        ('SUBMITTED', 'Submitted'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    visit_number = models.CharField(max_length=50, unique=True, blank=True)

    # ── Linkage ──
    ticket = models.ForeignKey(
        ServiceTicket, on_delete=models.CASCADE, related_name='visits'
    )
    service_contract = models.ForeignKey(
        ServiceContract, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='visits',
        help_text='Populated from ticket.service_contract if present'
    )
    engineer = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='service_visits',
        help_text='The field engineer logging this visit'
    )

    # ── Check-in / Check-out ──
    check_in_time = models.DateTimeField(
        null=True, blank=True,
        help_text='Timestamp when engineer arrives on-site'
    )
    check_out_time = models.DateTimeField(
        null=True, blank=True,
        help_text='Timestamp when engineer departs site'
    )
    check_in_location = models.CharField(
        max_length=255, blank=True,
        help_text='GPS coordinates or address at check-in'
    )

    # ── Work log ──
    work_performed = models.TextField(
        blank=True, help_text='Detailed activity log'
    )
    technical_findings = models.TextField(
        blank=True, help_text='Observations, root cause, recommendations'
    )

    # ── Effort & Cost ──
    man_days_consumed = models.DecimalField(
        max_digits=6, decimal_places=2, default=0,
        help_text='Actual man-days spent on this visit (e.g. 1.50)'
    )
    travel_hours = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text='Travel time in hours (round trip)'
    )
    travel_cost = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Airfare / train / cab / lodging expenses (₹)'
    )
    other_expenses = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Miscellaneous site expenses (₹)'
    )

    # ── Approval ──
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='COMPLETED'
    )
    approved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='approved_visits'
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)

    # ── Customer sign-off ──
    customer_signature = models.FileField(
        upload_to='field_service/signatures/', null=True, blank=True,
        help_text='Digital signature image from customer representative'
    )
    customer_poc_name = models.CharField(
        max_length=150, blank=True,
        help_text='Name of customer representative who signed off'
    )
    customer_rating = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Customer satisfaction rating 1-5'
    )
    customer_feedback = models.TextField(
        blank=True, help_text='Optional customer review comments'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'engineer']),
            models.Index(fields=['tenant', 'ticket']),
        ]

    @property
    def visit_cost(self):
        """
        Total actual cost of this visit:
          (man_days × engineer effective daily rate) + travel + other expenses
          + sum of non-billable spares cost
        """
        eng_rate = 0
        try:
            eng_rate = self.engineer.engineer_profile.effective_daily_rate
        except Exception:
            pass

        labor_cost = float(self.man_days_consumed) * float(eng_rate)
        spares_cost = sum(
            float(s.quantity) * float(s.unit_cost_price)
            for s in self.spares_consumed.filter(billing_mode='INCLUDED_IN_CONTRACT')
        )
        return labor_cost + float(self.travel_cost) + float(self.other_expenses) + spares_cost

    def save(self, *args, **kwargs):
        # Inherit service_contract from ticket if not set
        if not self.service_contract_id and self.ticket_id:
            try:
                self.service_contract = self.ticket.service_contract
            except Exception:
                pass

        if not self.visit_number:
            with transaction.atomic():
                last = (
                    ServiceVisit.objects
                    .select_for_update()
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.visit_number:
                    try:
                        number = int(last.visit_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.visit_number = f"SV-{year}-{number:04d}"

        # Validate rating range
        if self.customer_rating is not None:
            self.customer_rating = max(1, min(5, self.customer_rating))

        super().save(*args, **kwargs)

        # Auto-advance linked ticket status to IN_PROGRESS when a visit is entered
        if self.ticket_id:
            try:
                ticket = self.ticket
                if ticket and ticket.status in ('UNASSIGNED', 'ASSIGNED'):
                    ticket.status = 'IN_PROGRESS'
                    ticket.save(update_fields=['status', 'updated_at'])
            except Exception:
                pass

    def __str__(self):
        return f"{self.visit_number} — {self.ticket}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceVisitInstrument  (instruments serviced during a visit)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitInstrument(models.Model):
    """
    Tracks individual instruments (analyzer tags) serviced during a
    ServiceVisit — calibration results, pass/fail status, readings.
    """

    CALIBRATION_STATUS_CHOICES = [
        ('PASSED', 'Passed'),
        ('FAILED', 'Failed'),
        ('ADJUSTED', 'Adjusted & Passed'),
        ('NOT_APPLICABLE', 'Not Applicable'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    visit = models.ForeignKey(
        ServiceVisit, on_delete=models.CASCADE, related_name='instruments'
    )

    instrument_tag = models.CharField(
        max_length=100,
        help_text='On-site instrument tag, e.g. "pH-101", "CC-201"'
    )
    analyzer_type = models.CharField(
        max_length=100, blank=True,
        help_text='e.g. "pH Analyzer", "Conductivity Meter", "Silica Analyzer"'
    )
    serial_number = models.CharField(max_length=100, blank=True)

    calibration_status = models.CharField(
        max_length=20, choices=CALIBRATION_STATUS_CHOICES, default='NOT_APPLICABLE'
    )
    test_readings = models.JSONField(
        default=dict, blank=True,
        help_text='e.g. {"expected": 7.00, "actual": 7.02, "buffer": "NIST 7.0"}'
    )
    remarks = models.TextField(blank=True)

    class Meta:
        ordering = ['instrument_tag']

    def __str__(self):
        return f"{self.instrument_tag} — {self.visit.visit_number}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceVisitSpare  (spares consumed during a visit)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitSpare(models.Model):
    """
    Tracks spares and consumables consumed during a visit.
    Engineers MUST explicitly classify each part as INCLUDED_IN_CONTRACT
    or BILLABLE_EXTRA during visit logging.
    """

    BILLING_MODE_CHOICES = [
        ('INCLUDED_IN_CONTRACT', 'Included in Contract'),
        ('BILLABLE_EXTRA', 'Billable Extra'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    visit = models.ForeignKey(
        ServiceVisit, on_delete=models.CASCADE, related_name='spares_consumed'
    )

    # ── Product linkage (optional for ad-hoc parts) ──
    product = models.ForeignKey(
        'products.Product', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='service_consumptions'
    )
    part_no = models.CharField(max_length=100, blank=True)
    description = models.CharField(max_length=255, blank=True)

    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    unit_cost_price = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text='Internal inventory cost price per unit (₹)'
    )
    unit_sell_price = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text='Unit selling price if billable (₹)'
    )

    billing_mode = models.CharField(
        max_length=30, choices=BILLING_MODE_CHOICES,
        help_text='Engineer must explicitly choose: contract-included or billable-extra'
    )

    # ── Optional linkage to BackOrder dispatch ──
    back_order_item = models.ForeignKey(
        'logistics.BackOrderLineItem', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='service_consumptions',
        help_text='Link to BackOrder dispatch if spares were shipped for this visit'
    )

    class Meta:
        ordering = ['part_no']

    def save(self, *args, **kwargs):
        if self.quantity is not None:
            self.quantity = abs(self.quantity)
        if self.unit_cost_price is not None:
            self.unit_cost_price = abs(self.unit_cost_price)
        if self.unit_sell_price is not None:
            self.unit_sell_price = abs(self.unit_sell_price)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.part_no or self.description} × {self.quantity}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceDocument  (documentation control per ticket/visit/contract)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceDocument(TenantModelMixin):
    """
    Documentation Control Module integration: attach service reports,
    calibration certificates, GA drawings, P&ID diagrams, O&M manuals,
    site photos, and compliance documents to tickets/visits/contracts.
    Supports revision tracking.
    """

    DOC_TYPE_CHOICES = [
        ('SERVICE_REPORT', 'Service Report'),
        ('CALIBRATION_CERT', 'Calibration Certificate'),
        ('GA_DRAWING', 'GA & Assembly Drawing'),
        ('PID_DIAGRAM', 'P&ID Diagram'),
        ('OM_MANUAL', 'O&M Manual'),
        ('SITE_PHOTO', 'Site Photo'),
        ('TEST_CERT', 'Test / Compliance Certificate'),
        ('DATASHEET', 'Technical Datasheet'),
        ('SOP', 'Standard Operating Procedure'),
        ('OTHER', 'Other'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # ── Flexible parent linkage (at least one should be set) ──
    ticket = models.ForeignKey(
        ServiceTicket, on_delete=models.CASCADE,
        null=True, blank=True, related_name='documents'
    )
    visit = models.ForeignKey(
        ServiceVisit, on_delete=models.CASCADE,
        null=True, blank=True, related_name='documents'
    )
    contract = models.ForeignKey(
        ServiceContract, on_delete=models.CASCADE,
        null=True, blank=True, related_name='documents'
    )

    doc_type = models.CharField(max_length=30, choices=DOC_TYPE_CHOICES)
    doc_number = models.CharField(
        max_length=100, blank=True,
        help_text='Auto-numbered revision code, e.g. "DOC-CAL-2026-091-R2"'
    )
    title = models.CharField(max_length=255, blank=True)
    revision = models.CharField(
        max_length=10, default='R0',
        help_text='Revision code: R0, R1, R2...'
    )

    file = models.FileField(upload_to='field_service/documents/')

    is_customer_accessible = models.BooleanField(
        default=False,
        help_text='If true, document is visible in customer portal'
    )

    uploaded_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='uploaded_service_docs'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.doc_number:
            with transaction.atomic():
                last = (
                    ServiceDocument.objects
                    .select_for_update()
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.doc_number:
                    try:
                        number = int(last.doc_number.split('-')[-2]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                type_code = self.doc_type[:3].upper() if self.doc_type else 'GEN'
                self.doc_number = f"DOC-{type_code}-{year}-{number:04d}-{self.revision}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.doc_number} — {self.title or self.doc_type}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceVisitPhoto  (site photos attached to a visit)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitPhoto(models.Model):
    """
    Quick photo uploads from engineer mobile portal — separate from
    ServiceDocument for simpler handling of camera captures.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    visit = models.ForeignKey(
        ServiceVisit, on_delete=models.CASCADE, related_name='photos'
    )
    image = models.ImageField(upload_to='field_service/visit_photos/')
    caption = models.CharField(max_length=255, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['uploaded_at']

    def __str__(self):
        return f"Photo — {self.visit.visit_number} — {self.caption or 'untitled'}"


# ─────────────────────────────────────────────────────────────────────────────
# OpenSite (Field Service Installation / Commissioning Site Tracking)
# ─────────────────────────────────────────────────────────────────────────────

class OpenSite(TenantModelMixin):
    """
    Tracks customer sites where equipment has been dispatched and requires
    future on-site engineering visits (installation, commissioning, PG test, etc.).
    Multiple partial dispatches to the same customer/site roll up into one OpenSite.
    """
    STATUS_CHOICES = [
        ('OPEN', 'Open (Awaiting Visit)'),
        ('TICKET_RAISED', 'Service Ticket Raised'),
        ('CLOSED', 'Closed'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    site_number = models.CharField(max_length=50, unique=True, blank=True)

    customer = models.ForeignKey(
        'customers.Customer',
        on_delete=models.CASCADE,
        related_name='open_sites'
    )

    site_name = models.CharField(
        max_length=255, blank=True,
        help_text='Friendly name for the site or plant (e.g. NTPC Dadri Unit 4)'
    )
    site_address = models.TextField(
        help_text='Detailed plant / site delivery address'
    )
    site_city = models.CharField(max_length=100, blank=True)
    region = models.CharField(
        max_length=20, choices=REGION_CHOICES, default='WEST'
    )

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='OPEN'
    )

    # ── Source Order & Dispatches ──
    order = models.ForeignKey(
        'orders.Order',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='open_sites'
    )
    primary_back_order = models.ForeignKey(
        'logistics.BackOrder',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='primary_open_sites'
    )
    dispatches = models.ManyToManyField(
        'logistics.BackOrder',
        blank=True,
        related_name='linked_open_sites'
    )

    # Aggregated list of dispatched systems / products across shipments
    # e.g. [{"back_order_number": "BO-2026-0001", "description": "SWAS Panel", "quantity": 1, "unit": "NOS", "dispatched_date": "2026-09-29"}]
    products_summary = models.JSONField(default=list, blank=True)

    # ── Site Contact ──
    contact_person = models.CharField(max_length=150, blank=True)
    contact_phone = models.CharField(max_length=50, blank=True)
    contact_email = models.EmailField(blank=True)

    # ── Scheduling & Ticket Transition ──
    target_visit_date = models.DateField(
        null=True, blank=True,
        help_text='Estimated date when customer site will be ready for visit'
    )
    linked_ticket = models.ForeignKey(
        ServiceTicket,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='linked_open_sites',
        help_text='Service ticket generated for on-site commissioning'
    )

    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='created_open_sites'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'customer']),
            models.Index(fields=['tenant', 'region']),
        ]

    def save(self, *args, **kwargs):
        if not self.region and self.customer_id:
            try:
                self.region = self.customer.region or 'WEST'
            except Exception:
                pass

        if not self.site_number:
            with transaction.atomic():
                last = (
                    OpenSite.objects
                    .select_for_update()
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.site_number:
                    try:
                        number = int(last.site_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.site_number = f"SITE-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.site_number} — {self.customer} ({self.site_city or self.region})"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceRequirement (Parts / Instruments Needed Flagged on Service Visit)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceRequirement(TenantModelMixin):
    """
    Tracks items/spares/instruments discovered to be needed on-site during a
    ServiceVisit, before they are actually supplied.
    Manager reviews this requirement and decides:
      - APPROVED_FREE: Covered under warranty/AMC (routes to logistics dispatch).
      - APPROVED_BILLABLE: Auto-spawns a pre-filled ServiceEnquiry for quotation.
      - REJECTED: Denied with reason.
      - INFO_REQUESTED: Returned to engineer for clarification.
    """
    REQUIREMENT_TYPE_CHOICES = [
        ('SPARE', 'Spare Part'),
        ('CONSUMABLE', 'Consumable / Chemical / Gas'),
        ('INSTRUMENT', 'Instrument / Analyzer Replacement'),
        ('ACCESSORY', 'Accessory / Cable / Fitting'),
        ('TOOL', 'Special Tooling'),
    ]

    URGENCY_CHOICES = [
        ('LOW', 'Low'),
        ('NORMAL', 'Normal'),
        ('HIGH', 'High'),
        ('CRITICAL', 'Critical / Plant Down'),
    ]

    SUGGESTED_COVERAGE_CHOICES = [
        ('WARRANTY', 'Covered under Warranty'),
        ('CONTRACT', 'Covered under AMC / Contract'),
        ('BILLABLE', 'Billable to Customer'),
    ]

    STATUS_CHOICES = [
        ('RAISED', 'Raised by Engineer'),
        ('UNDER_REVIEW', 'Under Review'),
        ('APPROVED_FREE', 'Approved (Free Supply)'),
        ('APPROVED_BILLABLE', 'Approved (Billable)'),
        ('REJECTED', 'Rejected'),
        ('INFO_REQUESTED', 'More Info Requested'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    requirement_number = models.CharField(max_length=50, unique=True, blank=True)

    visit = models.ForeignKey(
        ServiceVisit, on_delete=models.CASCADE,
        related_name='requirements'
    )
    ticket = models.ForeignKey(
        ServiceTicket, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='requirements'
    )

    # ── Product linkage (optional for custom/third-party items) ──
    product = models.ForeignKey(
        'products.Product', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_requirements'
    )
    part_no = models.CharField(max_length=100, blank=True)
    description = models.CharField(max_length=255)
    requirement_type = models.CharField(
        max_length=30, choices=REQUIREMENT_TYPE_CHOICES, default='SPARE'
    )

    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit = models.CharField(max_length=50, default='NOS')
    urgency = models.CharField(
        max_length=20, choices=URGENCY_CHOICES, default='NORMAL'
    )

    reason = models.TextField(
        blank=True, help_text="Why is this item needed on site? (e.g. glass electrode broken, zero drift)"
    )
    suggested_coverage = models.CharField(
        max_length=30, choices=SUGGESTED_COVERAGE_CHOICES, default='BILLABLE'
    )

    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default='RAISED'
    )

    manager_decision = models.CharField(max_length=50, blank=True)
    manager_notes = models.TextField(blank=True)
    decided_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='decided_service_requirements'
    )
    decided_at = models.DateTimeField(null=True, blank=True)

    # When approved as billable, auto-creates a ServiceEnquiry
    created_service_enquiry = models.ForeignKey(
        'ServiceEnquiry', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='spawned_from_requirements'
    )

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='raised_service_requirements'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'visit']),
        ]

    def save(self, *args, **kwargs):
        if not self.ticket_id and self.visit_id:
            try:
                self.ticket = self.visit.ticket
            except Exception:
                pass

        if not self.requirement_number:
            with transaction.atomic():
                last = (
                    ServiceRequirement.objects
                    .select_for_update()
                    .filter(tenant=self.tenant)
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.requirement_number:
                    try:
                        number = int(last.requirement_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.requirement_number = f"REQ-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.requirement_number} — {self.description} ({self.get_status_display()})"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceEnquiry (Dedicated Service Intake & Opportunity Model)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceEnquiry(TenantModelMixin):
    """
    Dedicated Enquiry model for Field Service operations, AMC renewals,
    breakdown repairs, and spares requirements raised from on-site visits.
    Parallel to enquiries.Enquiry but domain-specific.
    """
    ORIGIN_CHOICES = [
        ('DIRECT', 'Direct Customer Request'),
        ('VISIT_REQUIREMENT', 'Raised from Site Visit Requirement'),
        ('CONTRACT_RENEWAL', 'Contract Renewal'),
    ]

    PRIORITY_CHOICES = [
        ('LOW', 'Low'),
        ('MEDIUM', 'Medium'),
        ('HIGH', 'High'),
        ('CRITICAL', 'Critical'),
    ]

    STATUS_CHOICES = [
        ('NEW', 'New Enquiry'),
        ('QUOTED', 'Quoted'),
        ('UNDER_REVIEW', 'Under Review'),
        ('PO_RECEIVED', 'PO Received'),
        ('CLOSED', 'Closed'),
        ('LOST', 'Lost'),
        ('REGRET', 'Regret'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    enquiry_number = models.CharField(max_length=50, unique=True, blank=True)
    enquiry_date = models.DateField(default=timezone.localdate)

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE,
        related_name='service_enquiries'
    )
    poc = models.ForeignKey(
        CustomerPOC, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_enquiries'
    )
    poc_name = models.CharField(max_length=255, blank=True)
    poc_email = models.EmailField(blank=True)
    poc_phone = models.CharField(max_length=50, blank=True)
    poc_designation = models.CharField(max_length=255, blank=True)

    subject = models.CharField(max_length=255)
    origin = models.CharField(
        max_length=30, choices=ORIGIN_CHOICES, default='DIRECT'
    )

    # ── Operational Parent Linkages ──
    linked_ticket = models.ForeignKey(
        ServiceTicket, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_enquiries'
    )
    linked_visit = models.ForeignKey(
        ServiceVisit, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_enquiries'
    )
    linked_contract = models.ForeignKey(
        ServiceContract, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='renewal_enquiries'
    )
    linked_requirement = models.ForeignKey(
        ServiceRequirement, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_enquiries'
    )

    service_type = models.CharField(
        max_length=30, choices=SERVICE_TYPE_CHOICES, default='AMC'
    )

    # ── Site / Plant Location ──
    site_address = models.TextField(blank=True)
    site_city = models.CharField(max_length=100, blank=True)
    region = models.CharField(
        max_length=20, choices=REGION_CHOICES, default='WEST'
    )

    # List of analyzer tags or instruments covered: [{"tag": "pH-101", "name": "pH Meter"}]
    instruments_covered = models.JSONField(default=list, blank=True)

    scope_of_work = models.TextField(blank=True)
    priority = models.CharField(
        max_length=20, choices=PRIORITY_CHOICES, default='MEDIUM'
    )
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default='NEW'
    )

    assigned_to = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='assigned_service_enquiries'
    )

    due_date = models.DateField(null=True, blank=True)
    estimated_value = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )
    currency = models.CharField(max_length=10, default='INR')

    rejection_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_service_enquiries'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'customer']),
            models.Index(fields=['tenant', 'region']),
            models.Index(fields=['tenant', 'origin']),
        ]

    def save(self, *args, **kwargs):
        if not self.region and self.customer_id:
            try:
                self.region = self.customer.region or 'WEST'
            except Exception:
                pass

        if not self.enquiry_number:
            with transaction.atomic():
                last = (
                    ServiceEnquiry.objects
                    .select_for_update()
                    .filter(tenant=self.tenant)
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.enquiry_number:
                    try:
                        number = int(last.enquiry_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.enquiry_number = f"SENQ-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.enquiry_number} — {self.customer} ({self.subject})"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceQuotation & ServiceQuotationLineItem
# ─────────────────────────────────────────────────────────────────────────────

class ServiceQuotation(TenantModelMixin):
    """
    Dedicated Service Quotation supporting:
      1. Service line items (man-days, visits, calibration, AMC period)
      2. Spares / consumable product lines in the same document.
    Includes manager review/approval workflow, client negotiations, and PO capture.
    """
    REVIEW_STATUS_CHOICES = [
        ('UNDER_REVIEW', 'Under Review'),
        ('APPROVED', 'Approved'),
        ('REJECTED', 'Rejected'),
    ]

    VISIBILITY_CHOICES = [
        ('INTERNAL', 'Internal Only'),
        ('EXTERNAL', 'External / Client Visible'),
    ]

    CLIENT_STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('SENT', 'Sent to Customer'),
        ('UNDER_NEGOTIATION', 'Under Negotiation'),
        ('ACCEPTED', 'Accepted'),
        ('REJECTED_BY_CLIENT', 'Rejected by Client'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quotation_number = models.CharField(max_length=50, unique=True, blank=True)

    enquiry = models.ForeignKey(
        ServiceEnquiry, on_delete=models.CASCADE,
        related_name='quotations'
    )

    quotation_date = models.DateField(default=timezone.localdate)
    valid_till_date = models.DateField(null=True, blank=True)

    # ── PO Capture ──
    po_number = models.CharField(max_length=100, blank=True)
    po_date = models.DateField(null=True, blank=True)
    po_attachment = models.FileField(
        upload_to="service_quotation_po_files/", null=True, blank=True,
        help_text="Customer PO document file"
    )

    # ── Workflow statuses ──
    review_status = models.CharField(
        max_length=20, choices=REVIEW_STATUS_CHOICES, default='UNDER_REVIEW'
    )
    visibility = models.CharField(
        max_length=20, choices=VISIBILITY_CHOICES, default='INTERNAL'
    )
    client_status = models.CharField(
        max_length=30, choices=CLIENT_STATUS_CHOICES, default='DRAFT'
    )

    manager_remark = models.TextField(blank=True)
    rejected_at = models.DateTimeField(null=True, blank=True)

    currency = models.CharField(max_length=10, default='INR')
    exchange_rate = models.DecimalField(max_digits=10, decimal_places=4, default=1)

    service_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    spare_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    grand_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    # Commercial & Scope details
    commercial_terms = models.JSONField(default=dict, blank=True)
    scope_of_work = models.TextField(blank=True)
    exclusions = models.TextField(blank=True)
    payment_terms = models.TextField(blank=True)
    warranty_terms = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_service_quotations'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'review_status']),
            models.Index(fields=['tenant', 'client_status']),
            models.Index(fields=['tenant', 'enquiry']),
        ]

    def recalculate_totals(self):
        """Calculates service_total, spare_total, tax_amount, and grand_total from line items."""
        if hasattr(self, '_prefetched_objects_cache'):
            self._prefetched_objects_cache.pop('line_items', None)

        s_total = Decimal('0')
        p_total = Decimal('0')
        tax = Decimal('0')
        for item in self.line_items.all():
            base = Decimal(str(item.quantity or 0)) * Decimal(str(item.unit_price or 0))
            line_tot = Decimal(str(item.line_total or 0))
            if line_tot == Decimal('0') and base > Decimal('0'):
                line_tot = base

            line_tax = Decimal(str(item.tax_amount or 0))
            if line_tax == Decimal('0') and base > Decimal('0') and item.tax_percent:
                line_tax = base * (Decimal(str(item.tax_percent)) / Decimal('100'))

            if item.line_type == 'SERVICE':
                s_total += line_tot
            else:
                p_total += line_tot
            tax += line_tax

        self.service_total = s_total
        self.spare_total = p_total
        self.tax_amount = tax
        self.grand_total = s_total + p_total + tax
        self.save(update_fields=['service_total', 'spare_total', 'tax_amount', 'grand_total'])

    def save(self, *args, **kwargs):
        if not self.quotation_number:
            with transaction.atomic():
                last = (
                    ServiceQuotation.objects
                    .select_for_update()
                    .filter(tenant=self.tenant)
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.quotation_number:
                    try:
                        number = int(last.quotation_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.quotation_number = f"SQT-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.quotation_number} — {self.enquiry.customer}"


class ServiceQuotationLineItem(models.Model):
    LINE_TYPE_CHOICES = [
        ('SERVICE', 'Service Line (Man-days / Visits / AMC)'),
        ('PRODUCT_SPARE', 'Product / Spare / Consumable'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quotation = models.ForeignKey(
        ServiceQuotation, on_delete=models.CASCADE,
        related_name='line_items'
    )
    line_type = models.CharField(
        max_length=20, choices=LINE_TYPE_CHOICES, default='SERVICE'
    )

    # ── Service-specific details ──
    service_type = models.CharField(
        max_length=30, choices=SERVICE_TYPE_CHOICES, blank=True
    )
    billing_unit = models.CharField(
        max_length=30, choices=BILLING_UNIT_CHOICES, blank=True
    )
    billing_frequency = models.CharField(
        max_length=30, choices=BILLING_FREQUENCY_CHOICES, default='ONE_TIME'
    )
    man_days = models.DecimalField(
        max_digits=10, decimal_places=2, default=0,
        help_text='Entitled man-days for this service line'
    )
    instruments_covered = models.JSONField(default=list, blank=True)
    sac_code = models.CharField(max_length=50, blank=True)

    # ── Product/Spare-specific details ──
    product = models.ForeignKey(
        'products.Product', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_quote_items'
    )
    part_no = models.CharField(max_length=100, blank=True)
    hsn_code = models.CharField(max_length=50, blank=True)

    # ── Common item fields ──
    item_name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit = models.CharField(max_length=50, default='NOS')
    unit_price = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=18.0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    class Meta:
        ordering = ['id']

    def save(self, *args, **kwargs):
        if self.quantity is not None:
            self.quantity = abs(self.quantity)
        if self.unit_price is not None:
            self.unit_price = abs(self.unit_price)

        base = Decimal(str(self.quantity or 0)) * Decimal(str(self.unit_price or 0))
        self.tax_amount = base * (Decimal(str(self.tax_percent or 0)) / Decimal('100'))
        self.line_total = base
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.item_name} ({self.get_line_type_display()}) × {self.quantity}"


class ServiceQuotationAttachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quotation = models.ForeignKey(
        ServiceQuotation, on_delete=models.CASCADE, related_name="attachments"
    )
    file = models.FileField(upload_to="service_quotation_files/")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['uploaded_at']

    def __str__(self):
        return f"{self.quotation.quotation_number} - {self.file.name}"


# ─────────────────────────────────────────────────────────────────────────────
# ServiceOA (Service Order Acknowledgement) & ServiceOALineItem
# ─────────────────────────────────────────────────────────────────────────────

class ServiceOA(TenantModelMixin):
    """
    Dedicated Service Order Acknowledgement created from an approved ServiceQuotation.
    On confirmation/sharing, explicitly creates ServiceContract records for each
    service line item (eliminating heuristic keyword guessing from signals).
    """
    STATUS_CHOICES = [
        ('PENDING', 'Pending Review'),
        ('DRAFT', 'Draft'),
        ('CONFIRMED', 'Confirmed (Contracts Created)'),
        ('CANCELLED', 'Cancelled'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    soa_number = models.CharField(max_length=50, unique=True, blank=True)

    quotation = models.OneToOneField(
        ServiceQuotation, on_delete=models.CASCADE,
        related_name='soa'
    )
    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE,
        related_name='service_oas'
    )

    po_number = models.CharField(max_length=100, blank=True)
    po_date = models.DateField(null=True, blank=True)
    po_attachment = models.FileField(
        upload_to="service_oa_po_files/", null=True, blank=True
    )

    billing_snapshot = models.JSONField(default=dict, blank=True)
    shipping_snapshot = models.JSONField(default=dict, blank=True)

    currency = models.CharField(max_length=10, default='INR')
    exchange_rate = models.DecimalField(max_digits=12, decimal_places=4, default=1)

    service_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    spare_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    grand_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='PENDING'
    )
    is_cancelled = models.BooleanField(default=False)
    cancellation_reason = models.TextField(blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    notes = models.TextField(blank=True)

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_service_oas'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'customer']),
        ]

    def save(self, *args, **kwargs):
        if not self.soa_number:
            with transaction.atomic():
                last = (
                    ServiceOA.objects
                    .select_for_update()
                    .filter(tenant=self.tenant)
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.soa_number:
                    try:
                        number = int(last.soa_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.soa_number = f"SOA-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.soa_number} — {self.customer}"


class ServiceOALineItem(models.Model):
    LINE_TYPE_CHOICES = [
        ('SERVICE', 'Service Line'),
        ('PRODUCT_SPARE', 'Product / Spare'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    soa = models.ForeignKey(
        ServiceOA, on_delete=models.CASCADE,
        related_name='line_items'
    )
    quotation_line_item = models.ForeignKey(
        ServiceQuotationLineItem, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='soa_line_items'
    )
    line_type = models.CharField(
        max_length=20, choices=LINE_TYPE_CHOICES, default='SERVICE'
    )

    # ── Service Details ──
    service_type = models.CharField(max_length=30, blank=True)
    billing_unit = models.CharField(max_length=30, blank=True)
    billing_frequency = models.CharField(max_length=30, default='ONE_TIME')
    man_days = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    instruments_covered = models.JSONField(default=list, blank=True)
    sac_code = models.CharField(max_length=50, blank=True)

    # ── Product / Spare Details ──
    product = models.ForeignKey(
        'products.Product', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='service_oa_items'
    )
    part_no = models.CharField(max_length=100, blank=True)
    hsn_code = models.CharField(max_length=50, blank=True)

    # ── Item Details ──
    item_name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit = models.CharField(max_length=50, default='NOS')
    unit_price = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=18.0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    class Meta:
        ordering = ['id']

    def save(self, *args, **kwargs):
        if self.quantity is not None:
            self.quantity = abs(self.quantity)
        if self.unit_price is not None:
            self.unit_price = abs(self.unit_price)

        base = Decimal(str(self.quantity or 0)) * Decimal(str(self.unit_price or 0))
        self.tax_amount = base * (Decimal(str(self.tax_percent or 0)) / Decimal('100'))
        self.line_total = base
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.item_name} ({self.get_line_type_display()}) × {self.quantity}"




# ─────────────────────────────────────────────────────────────────────────────
# ServiceInvoice & ServiceInvoiceLineItem
# ─────────────────────────────────────────────────────────────────────────────

class ServiceInvoice(TenantModelMixin):
    """
    Dedicated Service GST Tax Invoice generated for customer support & field service:
      - Service OA billing (milestone or full)
      - Service Contract AMC installments (monthly, quarterly, annually)
      - Service Visit completion / Chargeable work & spares
      - Ad-hoc / standalone service billing
    """
    STATUS_CHOICES = [
        ('DRAFT', 'Draft'),
        ('CONFIRMED', 'Confirmed'),
        ('CANCELLED', 'Cancelled'),
    ]

    INVOICE_TYPE_CHOICES = [
        ('SOA_BILLING', 'Service OA Billing'),
        ('CONTRACT_AMC', 'Contract / AMC Installment'),
        ('VISIT_COMPLETION', 'Visit Completion & Spares'),
        ('ADHOC_SERVICE', 'Ad-hoc Service'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice_number = models.CharField(max_length=50, unique=True, blank=True)

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE,
        related_name='service_invoices'
    )

    # Optional source links
    service_oa = models.ForeignKey(
        'ServiceOA', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoices'
    )
    service_contract = models.ForeignKey(
        'ServiceContract', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoices'
    )
    service_ticket = models.ForeignKey(
        'ServiceTicket', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoices'
    )
    service_visit = models.ForeignKey(
        'ServiceVisit', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoices'
    )

    invoice_type = models.CharField(
        max_length=30, choices=INVOICE_TYPE_CHOICES, default='SOA_BILLING'
    )

    # PO / Reference details
    po_number = models.CharField(max_length=100, blank=True)
    po_date = models.DateField(null=True, blank=True)
    invoice_date = models.DateField(default=timezone.localdate)
    payment_due_date = models.DateField(null=True, blank=True)

    # Addresses
    bill_to = models.JSONField(default=dict, blank=True)
    ship_to = models.JSONField(default=dict, blank=True)
    place_of_supply = models.CharField(max_length=100, blank=True)
    state_code = models.CharField(max_length=100, blank=True)

    # Contact
    contact_name = models.CharField(max_length=255, blank=True)
    contact_phone = models.CharField(max_length=20, blank=True)
    contact_email = models.EmailField(blank=True)

    currency = models.CharField(max_length=10, default='INR')
    exchange_rate = models.DecimalField(max_digits=12, decimal_places=4, default=1)

    # Financials
    taxable_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    cgst_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    sgst_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    igst_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    round_off = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    grand_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='DRAFT'
    )
    is_cancelled = models.BooleanField(default=False)
    cancellation_reason = models.TextField(blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    notes = models.TextField(blank=True)
    payment_terms = models.TextField(blank=True)

    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_service_invoices'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['tenant', 'customer']),
            models.Index(fields=['tenant', 'invoice_date']),
        ]

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            with transaction.atomic():
                last = (
                    ServiceInvoice.objects
                    .select_for_update()
                    .filter(tenant=self.tenant)
                    .order_by('-created_at')
                    .first()
                )
                number = 1
                if last and last.invoice_number:
                    try:
                        number = int(last.invoice_number.split('-')[-1]) + 1
                    except (IndexError, ValueError):
                        number = 1
                year = timezone.now().year
                self.invoice_number = f"SINV-{year}-{number:04d}"

        super().save(*args, **kwargs)

    def recalculate_totals(self):
        """Recalculate invoice totals from line items."""
        lines = self.line_items.all()
        taxable = Decimal('0.00')
        cgst = Decimal('0.00')
        sgst = Decimal('0.00')
        igst = Decimal('0.00')
        total_tax = Decimal('0.00')

        # Check intra-state vs inter-state
        is_interstate = False
        tenant_state = ''
        if hasattr(self.tenant, 'gstin') and self.tenant.gstin and len(self.tenant.gstin) >= 2:
            tenant_state = self.tenant.gstin[:2]
        elif hasattr(self.tenant, 'state'):
            tenant_state = str(self.tenant.state).strip().lower()

        cust_state = str(self.state_code or self.bill_to.get('state_code') or self.bill_to.get('state') or '').strip().lower()
        if tenant_state and cust_state:
            is_interstate = (tenant_state != cust_state and tenant_state != cust_state[:2])

        for line in lines:
            line_base = Decimal(str(line.quantity or 0)) * Decimal(str(line.unit_price or 0))
            tax_rate = Decimal(str(line.tax_percent or 0)) / Decimal('100')
            line_tax = line_base * tax_rate
            taxable += line_base
            total_tax += line_tax

            if is_interstate:
                igst += line_tax
            else:
                cgst += (line_tax / Decimal('2'))
                sgst += (line_tax / Decimal('2'))

        self.taxable_amount = taxable
        self.tax_amount = total_tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        raw_total = taxable + total_tax
        rounded = round(raw_total)
        self.round_off = Decimal(str(rounded)) - raw_total
        self.grand_total = Decimal(str(rounded))
        self.save(update_fields=[
            'taxable_amount', 'tax_amount', 'cgst_amount', 'sgst_amount',
            'igst_amount', 'round_off', 'grand_total', 'updated_at'
        ])

    def __str__(self):
        return f"{self.invoice_number} — {self.customer}"


class ServiceInvoiceLineItem(models.Model):
    LINE_TYPE_CHOICES = [
        ('SERVICE', 'Service Line'),
        ('PRODUCT_SPARE', 'Product / Spare'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    invoice = models.ForeignKey(
        ServiceInvoice, on_delete=models.CASCADE,
        related_name='line_items'
    )
    service_oa_line_item = models.ForeignKey(
        'ServiceOALineItem', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoice_lines'
    )
    service_contract = models.ForeignKey(
        'ServiceContract', on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='invoice_lines'
    )

    line_type = models.CharField(
        max_length=20, choices=LINE_TYPE_CHOICES, default='SERVICE'
    )
    service_type = models.CharField(max_length=30, blank=True)
    item_name = models.CharField(max_length=255)
    description = models.TextField(blank=True)

    sac_code = models.CharField(max_length=50, blank=True, help_text='SAC code for services (e.g. 9987)')
    hsn_code = models.CharField(max_length=50, blank=True, help_text='HSN code for spares')

    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit = models.CharField(max_length=50, default='NOS')
    unit_price = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=18.0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    class Meta:
        ordering = ['id']

    def save(self, *args, **kwargs):
        if self.quantity is not None:
            self.quantity = abs(self.quantity)
        if self.unit_price is not None:
            self.unit_price = abs(self.unit_price)

        base = Decimal(str(self.quantity or 0)) * Decimal(str(self.unit_price or 0))
        self.tax_amount = base * (Decimal(str(self.tax_percent or 0)) / Decimal('100'))
        self.line_total = base
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.item_name} × {self.quantity}"
