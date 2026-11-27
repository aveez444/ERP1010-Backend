"""
ERP1010 engineering: the product definition for batch manufacturing.

    WorkCentre / ProcessType   masters, per company
    BOM (revisions)            what goes into an item; one ACTIVE revision per item
      BOMLine                  component + quantity per BOM quantity + scrap %
      BOMOperation             the routing: steps, where (work centre) or who (job worker), standard time / rate
    ManufacturingSettings      per-company costing settings (factory overhead %)

Items are apps.products.Product (the single item master).
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q

from core.mixins import TenantModelMixin


class ManufacturingSettings(TenantModelMixin):
    """One row per company. Created on first use with common defaults."""

    overhead_percent = models.DecimalField(
        max_digits=6, decimal_places=2, default=Decimal('5.00'),
        help_text="Factory overhead added on material + conversion, once per cost (not compounded per level).",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant'], name='unique_mfg_settings_per_tenant')]
        verbose_name_plural = 'Manufacturing settings'

    def __str__(self):
        return f"Manufacturing settings ({self.tenant})"

    @classmethod
    def for_tenant(cls, tenant):
        obj, _ = cls.objects.get_or_create(tenant=tenant)
        return obj


DEFAULT_PROCESS_TYPES = [
    ('MACHINING', 'Machining'),
    ('DRILL_THREAD', 'Drilling & threading'),
    ('HEAT_TREATMENT', 'Heat treatment'),
    ('PAINTING', 'Painting / coating'),
    ('PLATING', 'Plating'),
    ('LASER_MARKING', 'Laser marking'),
    ('ASSEMBLY', 'Assembly'),
    ('TESTING', 'Testing'),
    ('PACKING', 'Packing'),
]


class ProcessType(TenantModelMixin):
    """What kind of step an operation is (machining, painting ...). Starter list in DEFAULT_PROCESS_TYPES."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=30)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sort_order', 'name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='unique_process_type_code_per_tenant')]

    def __str__(self):
        return self.name

    @classmethod
    def ensure_defaults(cls, tenant):
        """Give a company the starter process types the first time it opens the list."""
        if cls.objects.filter(tenant=tenant).exists():
            return
        cls.objects.bulk_create([
            cls(tenant=tenant, code=code, name=name, sort_order=(i + 1) * 10)
            for i, (code, name) in enumerate(DEFAULT_PROCESS_TYPES)
        ])


class WorkCentreType(models.TextChoices):
    CNC = 'CNC', 'CNC lathe'
    VMC = 'VMC', 'VMC / milling'
    LATHE = 'LATHE', 'Conventional lathe'
    DRILLING = 'DRILLING', 'Drilling / tapping'
    GRINDING = 'GRINDING', 'Grinding / lapping'
    ASSEMBLY = 'ASSEMBLY', 'Assembly bench'
    TESTING = 'TESTING', 'Test bench'
    PAINTING = 'PAINTING', 'Paint booth'
    WASHING = 'WASHING', 'Washing / cleaning'
    OTHER = 'OTHER', 'Other'


class WorkCentre(TenantModelMixin):
    """A machine or a group of identical machines/benches, with an hourly rate (operator + power + machine)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=30)
    name = models.CharField(max_length=150)
    wc_type = models.CharField(max_length=20, choices=WorkCentreType.choices, default=WorkCentreType.OTHER)
    hourly_rate = models.DecimalField(max_digits=12, decimal_places=2, default=0,
                                      help_text="₹ per hour, including operator, power and machine cost.")
    machine_count = models.PositiveIntegerField(default=1)
    shifts_per_day = models.PositiveIntegerField(default=1)
    hours_per_shift = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('8.00'))
    department = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['code']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='unique_work_centre_code_per_tenant')]

    def __str__(self):
        return f"{self.code} - {self.name}"

    @property
    def hours_per_day(self):
        return Decimal(self.machine_count) * Decimal(self.shifts_per_day) * self.hours_per_shift


class BOMStatus(models.TextChoices):
    DRAFT = 'DRAFT', 'Draft'
    ACTIVE = 'ACTIVE', 'Active'
    OBSOLETE = 'OBSOLETE', 'Obsolete'


class BOM(TenantModelMixin):
    """
    A revision of an item's bill of materials and routing. Only DRAFT revisions can be edited.
    Activating a revision makes the previous ACTIVE one OBSOLETE; work orders keep the revision they were released with.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='boms')
    revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=10, choices=BOMStatus.choices, default=BOMStatus.DRAFT, db_index=True)
    quantity = models.DecimalField(max_digits=12, decimal_places=3, default=1,
                                   help_text="How many of the item this BOM makes. Line quantities are for this many.")
    remarks = models.TextField(blank=True)
    change_note = models.TextField(blank=True, help_text="What changed from the previous revision.")

    activated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='activated_boms')
    activated_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='created_boms')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['item__part_no', '-revision']
        verbose_name = 'BOM'
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'item', 'revision'], name='unique_bom_revision_per_item'),
            models.UniqueConstraint(fields=['tenant', 'item'], condition=Q(status='ACTIVE'),
                                    name='one_active_bom_per_item'),
        ]

    def __str__(self):
        return f"{self.item.part_no} rev {self.revision} ({self.status})"

    @property
    def is_editable(self):
        return self.status == BOMStatus.DRAFT


class BOMLine(models.Model):
    bom = models.ForeignKey(BOM, on_delete=models.CASCADE, related_name='lines')
    sequence = models.PositiveIntegerField(default=10)
    component = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='used_in_bom_lines')
    quantity = models.DecimalField(max_digits=15, decimal_places=4, help_text="Per BOM quantity, in the component's stock unit.")
    scrap_percent = models.DecimalField(max_digits=6, decimal_places=2, default=0,
                                        help_text="Extra allowed for loss, e.g. 2 means 2% more is issued and costed.")
    remarks = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['sequence', 'id']

    def __str__(self):
        return f"{self.component.part_no} × {self.quantity}"

    @property
    def gross_quantity(self):
        return self.quantity * (Decimal(1) + self.scrap_percent / Decimal(100))


class OperationMode(models.TextChoices):
    IN_HOUSE = 'IN_HOUSE', 'In-house'
    JOB_WORK = 'JOB_WORK', 'Job work'
    EITHER = 'EITHER', 'Either (default in-house)'


class BOMOperation(models.Model):
    """
    One routing step. IN_HOUSE: on a work centre, costed at minutes × hourly rate.
    JOB_WORK: sent out, costed at the per-piece job-work rate.
    EITHER: normally in-house (costed in-house); the plant manager can send it out on a work order.
    """

    bom = models.ForeignKey(BOM, on_delete=models.CASCADE, related_name='operations')
    sequence = models.PositiveIntegerField(default=10)
    name = models.CharField(max_length=150)
    process_type = models.ForeignKey(ProcessType, on_delete=models.SET_NULL, null=True, blank=True, related_name='operations')
    mode = models.CharField(max_length=10, choices=OperationMode.choices, default=OperationMode.IN_HOUSE)
    work_centre = models.ForeignKey(WorkCentre, on_delete=models.PROTECT, null=True, blank=True, related_name='operations')
    std_minutes_per_piece = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    setup_minutes = models.DecimalField(max_digits=10, decimal_places=2, default=0,
                                        help_text="Once per batch; not part of the standard cost per piece in V1.")
    default_vendor = models.ForeignKey('vendors.Vendor', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='default_job_operations')
    job_work_rate = models.DecimalField(max_digits=12, decimal_places=2, default=0, help_text="₹ per piece charged by the job worker.")
    instructions = models.TextField(blank=True)

    class Meta:
        ordering = ['sequence', 'id']

    def __str__(self):
        return f"Op {self.sequence}: {self.name}"
