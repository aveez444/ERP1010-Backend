"""
ERP1010 stock.

    Warehouse      a place stock sits: stores, WIP, finished goods, quarantine, rejected, scrap,
                   or a job worker's premises (goods there are still ours, at full value)
    Batch          a lot of one item: batch no., foundry heat no., MTC reference; parent batches give traceability
    StockBalance   current quantity per item × warehouse × batch (kept in step by apps.stock.services)
    StockMovement  the ledger: every in/out with quantity, rate and value. Never edited, only added to.

Valuation is weighted average per item across all locations (Product.average_cost).
Only apps.stock.services should create movements or change balances.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from core.mixins import TenantModelMixin


class WarehouseKind(models.TextChoices):
    STORES = 'STORES', 'Stores'
    WIP = 'WIP', 'Work in progress'
    FINISHED = 'FINISHED', 'Finished goods'
    QUARANTINE = 'QUARANTINE', 'Quarantine (awaiting QC)'
    REJECTED = 'REJECTED', 'Rejected'
    SCRAP = 'SCRAP', 'Scrap'
    JOB_WORKER = 'JOB_WORKER', "Job worker's premises"


class Warehouse(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=30)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=15, choices=WarehouseKind.choices, default=WarehouseKind.STORES)
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.PROTECT, null=True, blank=True,
                               related_name='stock_locations', help_text="Set for job worker locations.")
    address = models.TextField(blank=True)
    is_default = models.BooleanField(default=False, help_text="Default location of its kind (e.g. default stores for GRNs).")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['kind', 'code']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'code'], name='unique_warehouse_code_per_tenant'),
            models.UniqueConstraint(fields=['tenant', 'vendor'], condition=Q(kind='JOB_WORKER'),
                                    name='one_location_per_job_worker'),
        ]

    def __str__(self):
        return f"{self.code} - {self.name}"


class BatchSource(models.TextChoices):
    PURCHASE = 'PURCHASE', 'Purchase (GRN)'
    PRODUCTION = 'PRODUCTION', 'Production'
    JOB_WORK = 'JOB_WORK', 'Job work'
    OPENING = 'OPENING', 'Opening stock'
    ADJUSTMENT = 'ADJUSTMENT', 'Adjustment'


class Batch(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='batches')
    batch_no = models.CharField(max_length=60)
    heat_no = models.CharField(max_length=60, blank=True, help_text="Foundry / mill heat number.")
    mtc_ref = models.CharField(max_length=100, blank=True, help_text="Mill test certificate number.")
    mtc_file = models.FileField(upload_to='stock/mtc/', null=True, blank=True)
    supplier = models.ForeignKey('vendors.Vendor', on_delete=models.SET_NULL, null=True, blank=True, related_name='batches')
    source = models.CharField(max_length=12, choices=BatchSource.choices, default=BatchSource.PURCHASE)
    parents = models.ManyToManyField('self', symmetrical=False, blank=True, related_name='children',
                                     help_text="Batches consumed to make this one (heat-number traceability).")
    received_on = models.DateField(null=True, blank=True)
    remarks = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Batches'
        constraints = [models.UniqueConstraint(fields=['tenant', 'item', 'batch_no'], name='unique_batch_no_per_item')]

    def __str__(self):
        return f"{self.batch_no}" + (f" (heat {self.heat_no})" if self.heat_no else '')


class StockBalance(TenantModelMixin):
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='stock_balances')
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, related_name='balances')
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, null=True, blank=True, related_name='balances')
    quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'item', 'warehouse', 'batch'], condition=Q(batch__isnull=False),
                                    name='unique_balance_with_batch'),
            models.UniqueConstraint(fields=['tenant', 'item', 'warehouse'], condition=Q(batch__isnull=True),
                                    name='unique_balance_without_batch'),
        ]
        indexes = [models.Index(fields=['tenant', 'item']), models.Index(fields=['tenant', 'warehouse'])]

    def __str__(self):
        return f"{self.item.part_no} @ {self.warehouse.code}: {self.quantity}"


class MovementType(models.TextChoices):
    OPENING = 'OPENING', 'Opening stock'
    RECEIPT = 'RECEIPT', 'Receipt'
    ISSUE = 'ISSUE', 'Issue'
    TRANSFER = 'TRANSFER', 'Transfer'
    PRODUCTION = 'PRODUCTION', 'Production output'
    JOB_WORK = 'JOB_WORK', 'Job work'
    DISPATCH = 'DISPATCH', 'Dispatch to customer'
    RETURN = 'RETURN', 'Return'
    ADJUSTMENT = 'ADJUSTMENT', 'Adjustment'
    SCRAP = 'SCRAP', 'Scrap'


class StockMovement(TenantModelMixin):
    """One ledger line. quantity > 0 is stock in, < 0 is stock out; value = quantity × rate."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    posted_at = models.DateTimeField(db_index=True)
    movement_type = models.CharField(max_length=12, choices=MovementType.choices)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='stock_movements')
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, related_name='movements')
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, null=True, blank=True, related_name='movements')
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    rate = models.DecimalField(max_digits=15, decimal_places=4, help_text="Value per stock unit at posting.")
    value = models.DecimalField(max_digits=18, decimal_places=2)
    # Item-wide position after this line (all locations), for the stock card.
    balance_after = models.DecimalField(max_digits=15, decimal_places=3)
    average_cost_after = models.DecimalField(max_digits=15, decimal_places=4)

    reference_type = models.CharField(max_length=30, blank=True, help_text="GRN, WORK_ORDER, JOB_WORK, ADJUSTMENT …")
    reference_id = models.CharField(max_length=64, blank=True)
    reference_no = models.CharField(max_length=60, blank=True)
    transfer_group = models.UUIDField(null=True, blank=True, help_text="Links the out and in lines of one transfer.")
    remarks = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='stock_movements')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-posted_at', '-created_at']
        indexes = [
            models.Index(fields=['tenant', 'item', 'posted_at']),
            models.Index(fields=['tenant', 'warehouse', 'posted_at']),
            models.Index(fields=['tenant', 'reference_type', 'reference_id']),
        ]

    def __str__(self):
        return f"{self.posted_at:%Y-%m-%d} {self.movement_type} {self.item.part_no} {self.quantity}"


class StockDocType(models.TextChoices):
    OPENING = 'OPENING', 'Opening stock'
    ADJUSTMENT = 'ADJUSTMENT', 'Stock adjustment'
    TRANSFER = 'TRANSFER', 'Stock transfer'


class StockDocument(TenantModelMixin):
    """A manual stock entry: opening stock, a count adjustment, or a transfer between locations. Posted once."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    doc_no = models.CharField(max_length=30)
    doc_type = models.CharField(max_length=12, choices=StockDocType.choices)
    doc_date = models.DateField()
    from_warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    to_warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    reason = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='stock_documents')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-doc_date', '-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'doc_no'], name='unique_stock_doc_no')]

    def __str__(self):
        return self.doc_no


class StockDocumentLine(models.Model):
    document = models.ForeignKey(StockDocument, on_delete=models.CASCADE, related_name='lines')
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT)
    batch = models.ForeignKey(Batch, on_delete=models.PROTECT, null=True, blank=True)
    quantity = models.DecimalField(max_digits=15, decimal_places=3, help_text="Adjustment: + adds, − removes.")
    rate = models.DecimalField(max_digits=15, decimal_places=4, null=True, blank=True,
                               help_text="For stock added (opening / + adjustment). Blank = current average cost.")
    remarks = models.CharField(max_length=255, blank=True)
