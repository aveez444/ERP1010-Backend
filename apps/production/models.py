# apps/production/models.py

import uuid
from decimal import Decimal
from datetime import datetime

from django.db import models
from django.contrib.auth.models import User
from core.mixins import TenantModelMixin


# ─────────────────────────────────────────────────────────────────────────────
# Choices
# ─────────────────────────────────────────────────────────────────────────────

class ProductionOrderStatus(models.TextChoices):
    PLANNING    = 'PLANNING',    'Planning'
    RELEASED    = 'RELEASED',    'Released'
    IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
    ON_HOLD     = 'ON_HOLD',     'On Hold'
    COMPLETED   = 'COMPLETED',   'Completed'
    CANCELLED   = 'CANCELLED',   'Cancelled'


class OperationStatus(models.TextChoices):
    NOT_STARTED = 'NOT_STARTED', 'Not Started'
    IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
    ON_HOLD     = 'ON_HOLD',     'On Hold'
    COMPLETED   = 'COMPLETED',   'Completed'


class HoldReason(models.TextChoices):
    MATERIAL_SHORTAGE = 'MATERIAL_SHORTAGE', 'Material Shortage'
    DRAWING_QUERY      = 'DRAWING_QUERY',      'Drawing Query'
    QC_REJECT          = 'QC_REJECT',          'QC Reject / NCR'
    CUSTOMER_HOLD       = 'CUSTOMER_HOLD',      'Customer Hold'
    MANPOWER             = 'MANPOWER',            'Manpower Shortage'
    OTHER                 = 'OTHER',               'Other'


class ProductionDocType(models.TextChoices):
    MTC          = 'MTC',          'Material Test Certificate'
    NDE_REPORT   = 'NDE_REPORT',   'NDE / Inspection Report'
    CALIBRATION  = 'CALIBRATION',  'Calibration Certificate'
    WELD_LOG     = 'WELD_LOG',     'Weld Log'
    PHOTO        = 'PHOTO',        'Progress Photo'
    DRAWING_REV  = 'DRAWING_REV',  'Drawing Revision'
    FAT_REPORT   = 'FAT_REPORT',   'FAT Test Report'
    OTHER        = 'OTHER',        'Other'


class PunchSeverity(models.TextChoices):
    MINOR    = 'MINOR',    'Minor'
    MAJOR    = 'MAJOR',    'Major'
    CRITICAL = 'CRITICAL', 'Critical'


class FATResult(models.TextChoices):
    PASS        = 'PASS',        'Pass'
    FAIL        = 'FAIL',        'Fail'
    CONDITIONAL = 'CONDITIONAL', 'Conditional Pass'


# ─────────────────────────────────────────────────────────────────────────────
# Work Center
# ─────────────────────────────────────────────────────────────────────────────

class WorkCenter(TenantModelMixin):
    """
    A physical station/department on the shop floor — Fabrication, Welding,
    Panel Wiring, Assembly, FAT Bay, Painting, Packing, etc.
    """
    id   = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=20)
    name = models.CharField(max_length=150)
    department = models.CharField(max_length=100, blank=True)
    capacity_hours_per_day = models.DecimalField(max_digits=6, decimal_places=2, default=8)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['code']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'code'], name='unique_work_center_code_per_tenant'),
        ]

    def __str__(self):
        return f'{self.code} — {self.name}'


class WorkCenterAssignment(models.Model):
    """
    Links a shop-floor operator (accounts.TenantUser) to their home
    WorkCenter — drives the 'My Tasks' operator screen (Option A: tasks are
    scoped by station, not by named assignment on the operation itself).

    Lives here rather than on TenantUser/apps.accounts to keep the
    dependency direction consistent with the rest of this module —
    apps.production already imports TenantUser (see views._get_tenant_user),
    not the other way around. accounts.TenantUser.user is a strict
    OneToOneField to auth.User, so one operator can only ever have one
    assignment, tenant-wide, which this mirrors with its own OneToOne.
    """
    tenant_user = models.OneToOneField(
        'accounts.TenantUser', on_delete=models.CASCADE, related_name='work_center_assignment'
    )
    work_center = models.ForeignKey(
        WorkCenter, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_operators'
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        wc = self.work_center.code if self.work_center else 'unassigned'
        return f'{self.tenant_user.user.username} — {wc}'


# ─────────────────────────────────────────────────────────────────────────────
# Routing (master data — cloned into real operations per production order)
# ─────────────────────────────────────────────────────────────────────────────

class RoutingTemplate(TenantModelMixin):
    """
    Reusable operation sequence for a product family.

    Resolution mirrors apps.qc.InspectionPlan: item-specific template takes
    priority over item_category template when a Production Order is created.
    Either item or item_category must be set — not both, not neither.
    """
    id   = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)

    item = models.ForeignKey(
        'inventory.ItemMaster', on_delete=models.CASCADE,
        null=True, blank=True, related_name='routing_templates',
        help_text="Item-level template. Takes priority over category template."
    )
    item_category = models.CharField(
        max_length=100, blank=True,
        help_text="Category-level template, e.g. 'SWAS Panel'. Used when no item-specific template exists."
    )

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['item_category', 'name']

    def clean(self):
        from django.core.exceptions import ValidationError
        if not self.item and not self.item_category:
            raise ValidationError("Either item or item_category must be set.")

    def __str__(self):
        scope = str(self.item) if self.item else self.item_category
        return f'{self.name} ({scope})'


class RoutingStep(models.Model):
    """
    One step in a routing template. depends_on_step allows non-linear
    routing — e.g. wiring and tubing can run in parallel before assembly.
    """
    template = models.ForeignKey(RoutingTemplate, on_delete=models.CASCADE, related_name='steps')
    sequence = models.IntegerField(default=0)
    name = models.CharField(max_length=150, help_text="e.g. Fabrication, Wiring, FAT")
    work_center = models.ForeignKey(WorkCenter, on_delete=models.PROTECT, related_name='routing_steps')
    standard_hours = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    depends_on_step = models.ForeignKey(
        'self', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='dependent_steps'
    )

    class Meta:
        ordering = ['sequence']

    def __str__(self):
        return f'{self.template} — {self.sequence}. {self.name}'


# ─────────────────────────────────────────────────────────────────────────────
# Production Batch  (groups identical units ordered together)
# ─────────────────────────────────────────────────────────────────────────────

class ProductionBatch(TenantModelMixin):
    """
    Groups N identical units of the same product under one project — e.g.
    "10x SWAS Sample Cooler" for PRJ-2026-0014.

    Each physical unit still gets its own ProductionOrder so units can
    progress independently (unit 3 at FAT while unit 8 is still queued at
    Fabrication) — see ProductionOrder.batch below.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch_number = models.CharField(max_length=20, blank=True, help_text="Auto-generated: PB-2026-00001")

    project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='production_batches')
    item = models.ForeignKey(
        'inventory.ItemMaster', on_delete=models.PROTECT, related_name='production_batches',
        help_text="The finished/assembly item being produced, e.g. SWAS Sample Cooler."
    )

    total_quantity = models.PositiveIntegerField(default=1)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.batch_number:
            year = datetime.now().year
            prefix = f'PB-{year}-'
            last = (ProductionBatch.objects
                    .filter(tenant=self.tenant, batch_number__startswith=prefix)
                    .order_by('-created_at').first())
            n = 1
            if last and last.batch_number:
                try:
                    n = int(last.batch_number.replace(prefix, '')) + 1
                except ValueError:
                    pass
            self.batch_number = f'{prefix}{n:05d}'
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.batch_number} — {self.total_quantity}x {self.item.name}'


# ─────────────────────────────────────────────────────────────────────────────
# Production Order  (one per physical unit, or one per sub-assembly node)
# ─────────────────────────────────────────────────────────────────────────────

class ProductionOrder(TenantModelMixin):
    """
    Represents one physical unit — or one sub-assembly of a unit — moving
    through the shop floor.

    parent_order lets a complex product be broken into sub-assembly orders
    (e.g. "Analyzer Rack A", "Analyzer Rack B") that must close before the
    parent "Integration & FAT" order's operations can start. Leave null for
    a flat, single-order product — most simple items won't need this level.

    unit_serial identifies this specific physical unit within its batch
    (e.g. "SC-2026-014-03" for unit 3 of 10). Once this order completes and
    the unit is received into the finished-goods warehouse, this value
    should become the StockBatch.batch_number for items with
    is_serial_tracked=True on ItemMaster — reuses your existing serial
    tracking mechanism rather than inventing a second one.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    production_order_number = models.CharField(
        max_length=30, blank=True, help_text="Auto-generated: PRO-2026-00001"
    )

    project = models.ForeignKey('projects.Project', on_delete=models.CASCADE, related_name='production_orders')
    batch = models.ForeignKey(
        ProductionBatch, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='orders'
    )
    parent_order = models.ForeignKey(
        'self', on_delete=models.CASCADE,
        null=True, blank=True, related_name='sub_orders'
    )

    item = models.ForeignKey(
        'inventory.ItemMaster', on_delete=models.PROTECT, related_name='production_orders',
        help_text="The item/assembly this order produces."
    )
    engineering_package = models.ForeignKey(
        'engineering.EngineeringPackage', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='production_orders',
        help_text="Accepted BOM this order is built from."
    )

    unit_serial = models.CharField(max_length=50, blank=True, help_text="e.g. 'SC-2026-014-03' (unit 3 of 10)")
    quantity = models.PositiveIntegerField(default=1)

    status = models.CharField(
        max_length=20, choices=ProductionOrderStatus.choices, default=ProductionOrderStatus.PLANNING
    )

    planned_start = models.DateField(null=True, blank=True)
    planned_end   = models.DateField(null=True, blank=True)
    actual_start  = models.DateTimeField(null=True, blank=True)
    actual_end    = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'project', 'status']),
            models.Index(fields=['tenant', 'parent_order']),
        ]

    def save(self, *args, **kwargs):
        if not self.production_order_number:
            year = datetime.now().year
            prefix = f'PRO-{year}-'
            last = (ProductionOrder.objects
                    .filter(tenant=self.tenant, production_order_number__startswith=prefix)
                    .order_by('-created_at').first())
            n = 1
            if last and last.production_order_number:
                try:
                    n = int(last.production_order_number.replace(prefix, '')) + 1
                except ValueError:
                    pass
            self.production_order_number = f'{prefix}{n:05d}'
        super().save(*args, **kwargs)

    @property
    def total_planned_hours(self):
        if self.sub_orders.exists():
            return sum((c.total_planned_hours for c in self.sub_orders.all()), Decimal('0'))
        return sum((op.planned_hours for op in self.operations.all()), Decimal('0'))

    @property
    def progress_pct(self):
        """
        Weighted by planned_hours, not by operation count, so a 2-day
        welding step doesn't count the same as a 2-hour inspection.
        Rolls up from sub_orders first if this is a parent order.
        """
        if self.sub_orders.exists():
            children = list(self.sub_orders.all())
            total_weight = sum((c.total_planned_hours for c in children), Decimal('0'))
            if not total_weight:
                return Decimal('0')
            weighted = sum((c.progress_pct * c.total_planned_hours for c in children), Decimal('0'))
            return weighted / total_weight

        ops = list(self.operations.all())
        total_hours = sum((op.planned_hours for op in ops), Decimal('0'))
        if not total_hours:
            return Decimal('0')
        done_hours = sum(
            (op.planned_hours for op in ops if op.status == OperationStatus.COMPLETED), Decimal('0')
        )
        return (done_hours / total_hours) * 100

    def __str__(self):
        return f'{self.production_order_number} — {self.item.name}'


# ─────────────────────────────────────────────────────────────────────────────
# Production Operation
# ─────────────────────────────────────────────────────────────────────────────

class ProductionOperation(models.Model):
    """
    One step of a production order's routing. depends_on gates the start —
    an operation shouldn't move to IN_PROGRESS until its predecessor is
    COMPLETED (enforced in the service layer, not here, same as your
    Project.status transitions).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    production_order = models.ForeignKey(ProductionOrder, on_delete=models.CASCADE, related_name='operations')
    routing_step = models.ForeignKey(
        RoutingStep, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='operations',
        help_text="Source template step this was cloned from, if any."
    )

    sequence = models.IntegerField(default=0)
    name = models.CharField(max_length=150)
    work_center = models.ForeignKey(WorkCenter, on_delete=models.PROTECT, related_name='operations')
    depends_on = models.ForeignKey(
        'self', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='dependent_operations'
    )

    status = models.CharField(max_length=15, choices=OperationStatus.choices, default=OperationStatus.NOT_STARTED)

    planned_qty   = models.DecimalField(max_digits=15, decimal_places=3, default=1)
    completed_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    rejected_qty  = models.DecimalField(max_digits=15, decimal_places=3, default=0)

    planned_hours = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    actual_hours = models.DecimalField(
        max_digits=8, decimal_places=2, default=0,
        help_text="Denormalized sum of OperationLogEntry.hours_logged — kept in sync in the service layer."
    )

    planned_start = models.DateField(null=True, blank=True)
    planned_end   = models.DateField(null=True, blank=True)
    actual_start  = models.DateTimeField(null=True, blank=True)
    actual_end    = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['production_order', 'sequence']
        indexes = [
            models.Index(fields=['production_order', 'status']),
            models.Index(fields=['work_center', 'status']),
        ]

    def __str__(self):
        return f'{self.production_order.production_order_number} — {self.sequence}. {self.name}'


# ─────────────────────────────────────────────────────────────────────────────
# Operation Log Entry  (the daily confirmation / audit trail)
# ─────────────────────────────────────────────────────────────────────────────

class OperationLogEntry(models.Model):
    """
    One row per person per day logging work against an operation.

    This is the real audit trail. ProductionOperation.actual_hours and
    .completed_qty are denormalized rollups kept in sync from these rows —
    never edit those fields directly, always go through a new log entry
    (same principle as your StockLedger being append-only).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation = models.ForeignKey(ProductionOperation, on_delete=models.CASCADE, related_name='log_entries')

    date = models.DateField()
    logged_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='production_log_entries'
    )

    hours_logged        = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    qty_completed_today = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    qty_rejected_today  = models.DecimalField(max_digits=15, decimal_places=3, default=0)

    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-created_at']
        indexes = [
            models.Index(fields=['operation', 'date']),
        ]

    def __str__(self):
        return f'{self.operation} — {self.date} ({self.hours_logged}h)'


# ─────────────────────────────────────────────────────────────────────────────
# Production Hold
# ─────────────────────────────────────────────────────────────────────────────

class ProductionHold(models.Model):
    """
    An open hold (resolved_at is null) is what drives the plant head's
    "what's stuck and why" dashboard, sorted by raised_at age.

    QC_REJECT holds should be raised — and resolved — from the apps.qc NCR
    disposition flow (NCR.disposition == REWORK) rather than manually, so
    there's one rework mechanism, not two. ncr_id is a soft link (no FK,
    same reference_type/reference_id pattern apps.qc and apps.inventory
    already use) to avoid a hard dependency from production -> qc.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation = models.ForeignKey(ProductionOperation, on_delete=models.CASCADE, related_name='holds')

    reason = models.CharField(max_length=20, choices=HoldReason.choices)
    notes  = models.TextField(blank=True)

    ncr_id = models.UUIDField(
        null=True, blank=True, help_text="Set when reason=QC_REJECT and raised from an apps.qc.NCR."
    )

    raised_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='raised_production_holds'
    )
    raised_at = models.DateTimeField(auto_now_add=True)
    resolved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_production_holds'
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-raised_at']
        indexes = [
            models.Index(fields=['operation', 'resolved_at']),
        ]

    def __str__(self):
        status = 'OPEN' if not self.resolved_at else 'RESOLVED'
        return f'{self.operation} — {self.get_reason_display()} ({status})'


# ─────────────────────────────────────────────────────────────────────────────
# Production Document
# ─────────────────────────────────────────────────────────────────────────────

class ProductionDocument(models.Model):
    """
    Attach at whichever level makes sense: production_order for something
    that applies to the whole unit (a material test certificate), operation
    for something specific to one step (a weld inspection photo).
    Exactly one of production_order / operation should be set.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    production_order = models.ForeignKey(
        ProductionOrder, on_delete=models.CASCADE, null=True, blank=True, related_name='documents'
    )
    operation = models.ForeignKey(
        ProductionOperation, on_delete=models.CASCADE, null=True, blank=True, related_name='documents'
    )

    doc_type = models.CharField(max_length=20, choices=ProductionDocType.choices)
    file = models.FileField(upload_to='production_documents/%Y/%m/')
    description = models.CharField(max_length=255, blank=True)

    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']

    def clean(self):
        from django.core.exceptions import ValidationError
        if not self.production_order and not self.operation:
            raise ValidationError("Either production_order or operation must be set.")

    def __str__(self):
        return f'{self.get_doc_type_display()} — {self.description or self.file.name}'


# ─────────────────────────────────────────────────────────────────────────────
# FAT (Factory Acceptance Test) — extends apps.qc.QCInspectionOrder
# ─────────────────────────────────────────────────────────────────────────────

class FATDetails(models.Model):
    """
    One-to-one companion to a QCInspectionOrder (create it with
    qc_type=FINAL, reference_type='PRODUCTION_ORDER', reference_id=<this
    order's id> — or add a dedicated QCType.FAT to apps.qc if you'd rather
    distinguish it from a plain final inspection).

    Holds the customer-facing parts of FAT that don't belong on the generic
    QC model: who attended, the punch list, the customer sign-off document.
    The actual pass/fail technical checklist (flow rate, pressure, alarm
    triggers) stays as QCResult rows against the linked inspection_order —
    that part of apps.qc already fits perfectly and isn't duplicated here.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    inspection_order = models.OneToOneField(
        'qc.QCInspectionOrder', on_delete=models.CASCADE, related_name='fat_details'
    )
    production_order = models.ForeignKey(ProductionOrder, on_delete=models.CASCADE, related_name='fat_records')

    scheduled_date = models.DateField(null=True, blank=True)
    actual_date    = models.DateField(null=True, blank=True)
    attendees = models.JSONField(
        default=list, blank=True,
        help_text="[{'name': ..., 'company': ..., 'role': ...}, ...]"
    )

    result = models.CharField(max_length=15, choices=FATResult.choices, blank=True)
    customer_signoff_file = models.FileField(upload_to='fat_signoffs/%Y/%m/', null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'FAT — {self.production_order.production_order_number}'


class FATPunchListItem(models.Model):
    """Snags found during FAT that need fixing before dispatch."""
    fat = models.ForeignKey(FATDetails, on_delete=models.CASCADE, related_name='punch_list')

    issue = models.TextField()
    severity = models.CharField(max_length=10, choices=PunchSeverity.choices, default=PunchSeverity.MINOR)

    raised_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    resolution_notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-severity', 'raised_at']

    def __str__(self):
        status = 'OPEN' if not self.resolved_at else 'RESOLVED'
        return f'{self.fat} — {self.issue[:40]} ({status})'