"""
ERP1010 job work (subcontracting), as practised under GST section 143.

    JobWorkSettings     per company: ageing alert days, ITC-04 frequency
    JobWorkOrder        what a job worker does for us: input item → output item, process, rate per piece
    JobWorkChallan      outward delivery challan: goods move to the job worker's location (still ours, at full value)
      ChallanLine       item, batch, quantity, value at dispatch; tracks how much has come back
    JobWorkReceipt      goods coming back, against challan lines: good pieces (converted to the output item),
      ReceiptLine       job-worker rejects (debit note), material/foundry rejects (to rejected stock, claim on
                        the supplier), process loss / scrap, and pieces returned unprocessed

Stock always moves through apps.stock.services. Value per piece is the input item's average cost.
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from core.mixins import TenantModelMixin


class ITC04Frequency(models.TextChoices):
    HALF_YEARLY = 'HALF_YEARLY', 'Half-yearly (turnover above ₹5 crore)'
    ANNUAL = 'ANNUAL', 'Annual (turnover up to ₹5 crore)'


class JobWorkSettings(TenantModelMixin):
    """One row per company, created with defaults on first use."""
    alert_days = models.CharField(max_length=60, default='180,270,330',
                                  help_text="Days after the challan date when a reminder is raised, comma separated.")
    input_limit_days = models.PositiveIntegerField(default=365, help_text="GST: inputs must return within 1 year.")
    capital_goods_limit_days = models.PositiveIntegerField(default=1095, help_text="GST: capital goods within 3 years.")
    itc04_frequency = models.CharField(max_length=12, choices=ITC04Frequency.choices, default=ITC04Frequency.ANNUAL)
    default_tax_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('12.00'),
                                          help_text="GST % usually charged on job-work services.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant'], name='unique_jobwork_settings_per_tenant')]
        verbose_name_plural = 'Job work settings'

    @classmethod
    def for_tenant(cls, tenant):
        obj, _ = cls.objects.get_or_create(tenant=tenant)
        return obj

    @property
    def alert_day_list(self):
        out = []
        for p in (self.alert_days or '').split(','):
            p = p.strip()
            if p.isdigit():
                out.append(int(p))
        return sorted(set(out))


class JWOStatus(models.TextChoices):
    OPEN = 'OPEN', 'Open'
    CLOSED = 'CLOSED', 'Closed'
    CANCELLED = 'CANCELLED', 'Cancelled'


class JobWorkOrder(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    jwo_number = models.CharField(max_length=30)
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.PROTECT, related_name='job_work_orders')
    process_type = models.ForeignKey('engineering.ProcessType', on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name='job_work_orders')
    bom_operation = models.ForeignKey('engineering.BOMOperation', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='job_work_orders', help_text="The routing step this job work does.")
    input_item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='jw_inputs')
    output_item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='jw_outputs',
                                    help_text="What comes back. Same as input for processes like painting or plating.")
    quantity = models.DecimalField(max_digits=15, decimal_places=3, help_text="Planned pieces.")
    rate = models.DecimalField(max_digits=12, decimal_places=2, help_text="Job-work charge per good piece.")
    tax_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('12.00'))
    expected_return_date = models.DateField(null=True, blank=True)
    work_order_ref = models.CharField(max_length=60, blank=True, help_text="Free-text reference (customer order, etc.).")
    work_order = models.ForeignKey('production.WorkOrder', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='job_work_orders', help_text="Work order this job work is a step of.")
    wo_operation = models.ForeignKey('production.WOOperation', on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='job_work_orders')
    status = models.CharField(max_length=10, choices=JWOStatus.choices, default=JWOStatus.OPEN)
    instructions = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='created_job_work_orders')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'jwo_number'], name='unique_jwo_number')]

    def __str__(self):
        return self.jwo_number


class GoodsKind(models.TextChoices):
    INPUT = 'INPUT', 'Inputs / semi-finished goods'
    CAPITAL = 'CAPITAL', 'Capital goods (dies, jigs, fixtures, moulds)'


class ChallanStatus(models.TextChoices):
    OPEN = 'OPEN', 'Open (goods with job worker)'
    PARTIAL = 'PARTIAL', 'Partly returned'
    CLOSED = 'CLOSED', 'Fully accounted'
    CANCELLED = 'CANCELLED', 'Cancelled'


class JobWorkChallan(TenantModelMixin):
    """Delivery challan for goods sent to a job worker. Posted (stock moved) when created."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    challan_number = models.CharField(max_length=30)
    order = models.ForeignKey(JobWorkOrder, on_delete=models.PROTECT, related_name='challans')
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.PROTECT, related_name='job_work_challans')
    challan_date = models.DateField()
    from_warehouse = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, related_name='+',
                                       help_text="Our stores, WIP or finished goods.")
    to_warehouse = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, related_name='+')
    goods_kind = models.CharField(max_length=8, choices=GoodsKind.choices, default=GoodsKind.INPUT)
    vehicle_number = models.CharField(max_length=30, blank=True)
    transporter = models.CharField(max_length=120, blank=True)
    eway_bill_number = models.CharField(max_length=30, blank=True)
    eway_bill_date = models.DateField(null=True, blank=True)
    place_of_supply = models.CharField(max_length=60, blank=True)
    status = models.CharField(max_length=10, choices=ChallanStatus.choices, default=ChallanStatus.OPEN)
    remarks = models.TextField(blank=True)
    last_alert_day = models.PositiveIntegerField(default=0, help_text="Highest ageing reminder already sent.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='created_jw_challans')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-challan_date', '-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'challan_number'], name='unique_jw_challan_number')]

    def __str__(self):
        return self.challan_number

    @property
    def total_value(self):
        return sum((l.value for l in self.lines.all()), Decimal(0))

    @property
    def days_out(self):
        return (timezone.localdate() - self.challan_date).days


class ChallanLine(models.Model):
    challan = models.ForeignKey(JobWorkChallan, on_delete=models.CASCADE, related_name='lines')
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='+')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='jw_challan_lines')
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    rate = models.DecimalField(max_digits=15, decimal_places=4, help_text="Value per piece at dispatch (average cost).")
    value = models.DecimalField(max_digits=18, decimal_places=2)
    hsn_code = models.CharField(max_length=20, blank=True)
    # Running totals, updated by receipts
    returned_good = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    returned_rejected = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    returned_unprocessed = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    lost = models.DecimalField(max_digits=15, decimal_places=3, default=0, help_text="Process loss / scrap at job worker.")

    class Meta:
        ordering = ['id']

    @property
    def accounted(self):
        return self.returned_good + self.returned_rejected + self.returned_unprocessed + self.lost

    @property
    def pending(self):
        return self.quantity - self.accounted


class JobWorkReceipt(TenantModelMixin):
    """Goods received back from a job worker. Posted when created."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    receipt_number = models.CharField(max_length=30)
    order = models.ForeignKey(JobWorkOrder, on_delete=models.PROTECT, related_name='receipts')
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.PROTECT, related_name='job_work_receipts')
    receipt_date = models.DateField()
    vendor_challan_number = models.CharField(max_length=40, blank=True, help_text="Job worker's own challan / DC number.")
    vendor_challan_date = models.DateField(null=True, blank=True)
    to_warehouse = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, related_name='+',
                                     help_text="Where good pieces go (stores, WIP or finished goods).")
    scrap_returned_kg = models.DecimalField(max_digits=12, decimal_places=3, default=0,
                                            help_text="Turning chips / scrap returned by the job worker, if any.")
    charge_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0, help_text="Good pieces × rate.")
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    bill = models.ForeignKey('purchase.VendorInvoice', on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='job_work_receipts', help_text="The job worker's bill covering this receipt.")
    remarks = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='created_jw_receipts')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-receipt_date', '-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'receipt_number'], name='unique_jw_receipt_number')]

    def __str__(self):
        return self.receipt_number


class ReceiptLine(models.Model):
    receipt = models.ForeignKey(JobWorkReceipt, on_delete=models.CASCADE, related_name='lines')
    challan_line = models.ForeignKey(ChallanLine, on_delete=models.PROTECT, related_name='receipt_lines')
    good_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    jw_reject_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0,
                                        help_text="Spoiled by the job worker: their cost, recovered by debit note.")
    material_reject_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0,
                                              help_text="Defect in our material (e.g. casting porosity): back to rejected stock.")
    loss_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0,
                                   help_text="Normal process loss / scrap: cost spread over the good pieces.")
    unprocessed_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0,
                                          help_text="Returned without the work done.")
    reject_reason = models.CharField(max_length=255, blank=True)
    output_batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    output_rate = models.DecimalField(max_digits=15, decimal_places=4, default=0, help_text="Cost per good piece received.")
    charge = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    material_value = models.DecimalField(max_digits=18, decimal_places=2, default=0,
                                         help_text="Value of the input consumed for good pieces + process loss.")
    debit_note = models.ForeignKey('purchase.VendorDebitNote', on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='+')

    @property
    def consumed(self):
        return self.good_qty + self.jw_reject_qty + self.material_reject_qty + self.loss_qty + self.unprocessed_qty
