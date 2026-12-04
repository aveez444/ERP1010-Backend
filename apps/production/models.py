"""
ERP1010 production: work orders for batch manufacturing.

    WorkOrder           make N pieces of an item, from a snapshot of its active BOM revision
      WOMaterial        what the BOM needs (quantity × (1 + scrap %)); issued / consumed / returned / written off
        WOMaterialBatch which batches (heat numbers) were issued to this work order, and what happened to them
      WOOperation       routing steps; in-house (shift logs) or job work (linked job-work orders)
    MaterialMovement    issue to WIP / return to stores, one document per posting
    ProductionLog       shift log: operation, operator (HR employee), machine, minutes, good / rejected pieces
    ProductionReceipt   finished pieces received: consumes material from WIP and brings in the item

Routing rule (keeps stock honest): in-house operations come first; job-work operations may only follow them
(e.g. painting after assembly and testing), or the whole routing is job work (casting sent for machining).
A job-work step in the middle needs the intermediate stage to be its own semi-finished item.
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models

from core.mixins import TenantModelMixin

ZERO = Decimal(0)


class WOStatus(models.TextChoices):
    DRAFT = 'DRAFT', 'Draft'
    RELEASED = 'RELEASED', 'Released'
    IN_PROGRESS = 'IN_PROGRESS', 'In progress'
    COMPLETED = 'COMPLETED', 'Completed'
    CLOSED = 'CLOSED', 'Closed'
    CANCELLED = 'CANCELLED', 'Cancelled'


class Priority(models.TextChoices):
    LOW = 'LOW', 'Low'
    NORMAL = 'NORMAL', 'Normal'
    HIGH = 'HIGH', 'High'
    URGENT = 'URGENT', 'Urgent'


class WorkOrder(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    wo_number = models.CharField(max_length=30)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='work_orders')
    bom = models.ForeignKey('engineering.BOM', on_delete=models.PROTECT, related_name='work_orders',
                            help_text="BOM revision this work order was made from.")
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    status = models.CharField(max_length=12, choices=WOStatus.choices, default=WOStatus.DRAFT, db_index=True)
    priority = models.CharField(max_length=8, choices=Priority.choices, default=Priority.NORMAL)
    planned_start = models.DateField(null=True, blank=True)
    planned_end = models.DateField(null=True, blank=True)
    parent = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='children',
                               help_text="Made for this higher-level work order (semi-finished shortage).")
    sales_order_ref = models.CharField(max_length=80, blank=True, help_text="Customer order this is made for, if any.")
    issue_from = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
                                   help_text="Default stores to issue material from.")
    output_to = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
                                  help_text="Where finished pieces go.")
    remarks = models.TextField(blank=True)
    # Progress (kept up to date by services.refresh_progress)
    completed_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    scrapped_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    cost_card = models.JSONField(null=True, blank=True, help_text="Frozen when the work order is closed.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    released_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    released_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'wo_number'], name='unique_wo_number')]

    def __str__(self):
        return self.wo_number

    @property
    def is_active(self):
        return self.status in (WOStatus.RELEASED, WOStatus.IN_PROGRESS, WOStatus.COMPLETED)


class WOMaterial(models.Model):
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, related_name='materials')
    sequence = models.PositiveIntegerField(default=10)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='+')
    qty_per_piece = models.DecimalField(max_digits=15, decimal_places=6, help_text="BOM quantity per piece (without scrap).")
    scrap_percent = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    required_qty = models.DecimalField(max_digits=15, decimal_places=3, help_text="For the whole order, with scrap allowance.")
    std_rate = models.DecimalField(max_digits=15, decimal_places=4, default=0, help_text="Standard cost per unit when released.")
    issued_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    consumed_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    consumed_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    returned_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    written_off_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    written_off_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        ordering = ['sequence', 'id']

    @property
    def in_wip(self):
        return self.issued_qty - self.consumed_qty - self.returned_qty - self.written_off_qty

    @property
    def to_issue(self):
        return max(self.required_qty - self.issued_qty + self.returned_qty, ZERO)


class WOMaterialBatch(models.Model):
    material = models.ForeignKey(WOMaterial, on_delete=models.CASCADE, related_name='batches')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    issued_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    consumed_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    returned_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    written_off_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    first_issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['first_issued_at', 'id']
        constraints = [models.UniqueConstraint(fields=['material', 'batch'], name='unique_wo_material_batch')]

    @property
    def in_wip(self):
        return self.issued_qty - self.consumed_qty - self.returned_qty - self.written_off_qty


class OpMode(models.TextChoices):
    IN_HOUSE = 'IN_HOUSE', 'In-house'
    JOB_WORK = 'JOB_WORK', 'Job work'


class WOOperation(models.Model):
    work_order = models.ForeignKey(WorkOrder, on_delete=models.CASCADE, related_name='operations')
    bom_operation = models.ForeignKey('engineering.BOMOperation', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    sequence = models.PositiveIntegerField(default=10)
    name = models.CharField(max_length=150)
    process_type = models.ForeignKey('engineering.ProcessType', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    mode = models.CharField(max_length=10, choices=OpMode.choices, default=OpMode.IN_HOUSE)
    can_outsource = models.BooleanField(default=False, help_text="BOM step marked EITHER: mode can be chosen per order.")
    work_centre = models.ForeignKey('engineering.WorkCentre', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    std_minutes_per_piece = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    hourly_rate = models.DecimalField(max_digits=12, decimal_places=2, default=0, help_text="Work-centre rate when released.")
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    job_work_rate = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    instructions = models.TextField(blank=True)
    # Progress (from shift logs, or from linked job-work receipts)
    good_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    reject_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    actual_minutes = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    actual_cost = models.DecimalField(max_digits=15, decimal_places=2, default=0, help_text="Logged minutes × rate, or job-work charges.")

    class Meta:
        ordering = ['sequence', 'id']

    @property
    def std_cost_per_piece(self):
        if self.mode == OpMode.JOB_WORK:
            return Decimal(self.job_work_rate or 0)
        return Decimal(self.std_minutes_per_piece or 0) / Decimal(60) * Decimal(self.hourly_rate or 0)


class MovementKind(models.TextChoices):
    ISSUE = 'ISSUE', 'Issue to production'
    RETURN = 'RETURN', 'Return to stores'


class MaterialMovement(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    doc_no = models.CharField(max_length=30)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.PROTECT, related_name='material_movements')
    kind = models.CharField(max_length=8, choices=MovementKind.choices)
    warehouse = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, related_name='+', help_text="Stores side.")
    posted_on = models.DateField()
    remarks = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'doc_no'], name='unique_material_movement_no')]


class MaterialMovementLine(models.Model):
    movement = models.ForeignKey(MaterialMovement, on_delete=models.CASCADE, related_name='lines')
    material = models.ForeignKey(WOMaterial, on_delete=models.PROTECT, related_name='movement_lines')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    rate = models.DecimalField(max_digits=15, decimal_places=4, default=0)


class Shift(models.TextChoices):
    GENERAL = 'GENERAL', 'General'
    A = 'A', 'Shift A'
    B = 'B', 'Shift B'
    C = 'C', 'Shift C'


class ProductionLog(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation = models.ForeignKey(WOOperation, on_delete=models.PROTECT, related_name='logs')
    work_order = models.ForeignKey(WorkOrder, on_delete=models.PROTECT, related_name='logs')
    log_date = models.DateField()
    shift = models.CharField(max_length=8, choices=Shift.choices, default=Shift.GENERAL)
    operator = models.ForeignKey('hr.Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='production_logs')
    work_centre = models.ForeignKey('engineering.WorkCentre', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    minutes = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Machine / operator time spent.")
    good_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    reject_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    reject_reason = models.CharField(max_length=255, blank=True)
    remarks = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-log_date', '-created_at']


class ProductionReceipt(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    receipt_number = models.CharField(max_length=30)
    work_order = models.ForeignKey(WorkOrder, on_delete=models.PROTECT, related_name='receipts')
    receipt_date = models.DateField()
    good_qty = models.DecimalField(max_digits=15, decimal_places=3)
    scrap_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0,
                                    help_text="Rejected at final inspection: material consumed, nothing comes in.")
    scrap_reason = models.CharField(max_length=255, blank=True)
    warehouse = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, related_name='+')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    material_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    conversion_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    overhead_value = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    unit_cost = models.DecimalField(max_digits=15, decimal_places=4, default=0)
    remarks = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-receipt_date', '-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'receipt_number'], name='unique_production_receipt_no')]
