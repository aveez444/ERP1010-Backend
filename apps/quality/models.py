"""
ERP1010 quality (in SAP terms: QM). Works on the stock and documents of purchase and production.

    QualitySettings      per company: when final inspection is needed, certificate wording, calibration alerts
    MeasuringInstrument  gauges / instruments with their calibration due date (overdue ones cannot be used)
    InspectionPlan       what to check on an item at a stage (incoming, in-process, final); one active per item × stage
      PlanCharacteristic   one check: a measurement with limits, an OK / not-OK attribute, a pressure test, or a remark
    InspectionLot        one quantity to inspect: from a GRN line, a work-order receipt, or raised by hand
      LotResult            the plan's checks copied onto the lot, with what was found
    NonConformance       NCR for rejected material: disposition, root cause, corrective / preventive action
    Certificate          test certificate for a customer (EN 10204 3.1 / 2.2, hydro test, conformity), with lines
      CertificateLine      one inspected lot (item, batch, quantity) on the certificate

Stock rule: goods waiting for inspection sit in the QUARANTINE location. The usage decision moves accepted pieces on
(stores / finished goods) and rejected pieces to the REJECTED location, and opens an NCR for them.
"""
import secrets
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from core.mixins import TenantModelMixin

DEFAULT_STATEMENT = (
    "We hereby certify that the products described above have been manufactured, inspected and tested in accordance "
    "with the order requirements and the applicable standards, and that the results shown comply with them."
)


class FinalInspection(models.TextChoices):
    PLAN = 'PLAN', 'Items with an active final-inspection plan'
    ALL = 'ALL', 'Every manufactured item'
    OFF = 'OFF', 'Off'


class QualitySettings(TenantModelMixin):
    final_inspection = models.CharField(max_length=5, choices=FinalInspection.choices, default=FinalInspection.PLAN,
                                        help_text="Which work-order receipts go to quarantine for final inspection.")
    certificate_statement = models.TextField(default=DEFAULT_STATEMENT)
    authorised_signatory = models.CharField(max_length=150, blank=True, help_text="Name printed for the authorising signature.")
    signatory_designation = models.CharField(max_length=150, default='Quality Assurance Manager')
    calibration_alert_days = models.PositiveIntegerField(default=15)
    block_overdue_instruments = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant'], name='unique_quality_settings_per_tenant')]
        verbose_name_plural = 'Quality settings'

    @classmethod
    def for_tenant(cls, tenant):
        obj, _ = cls.objects.get_or_create(tenant=tenant)
        return obj


# ───────────────────────────── instruments
class MeasuringInstrument(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=40)
    name = models.CharField(max_length=150)
    instrument_type = models.CharField(max_length=60, blank=True, help_text="Vernier, micrometer, pressure gauge, bore gauge …")
    make = models.CharField(max_length=100, blank=True)
    serial_no = models.CharField(max_length=100, blank=True)
    range_text = models.CharField(max_length=60, blank=True, help_text="e.g. 0-150 mm, 0-400 bar")
    least_count = models.CharField(max_length=30, blank=True)
    location = models.CharField(max_length=100, blank=True)
    calibration_agency = models.CharField(max_length=150, blank=True)
    calibration_frequency_days = models.PositiveIntegerField(default=365)
    last_calibrated_on = models.DateField(null=True, blank=True)
    calibration_due_on = models.DateField(null=True, blank=True)
    calibration_certificate_no = models.CharField(max_length=100, blank=True)
    calibration_certificate = models.FileField(upload_to='quality/calibration/', null=True, blank=True)
    is_active = models.BooleanField(default=True)
    remarks = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='unique_instrument_code_per_tenant')]

    def __str__(self):
        return f"{self.code} - {self.name}"

    def calibration_status(self, alert_days=15):
        if not self.calibration_due_on:
            return 'UNKNOWN'
        today = timezone.localdate()
        if self.calibration_due_on < today:
            return 'OVERDUE'
        if self.calibration_due_on <= today + timedelta(days=alert_days):
            return 'DUE_SOON'
        return 'OK'


# ───────────────────────────── plans
class Stage(models.TextChoices):
    INCOMING = 'INCOMING', 'Incoming (GRN)'
    IN_PROCESS = 'IN_PROCESS', 'In-process'
    FINAL = 'FINAL', 'Final'


class Sampling(models.TextChoices):
    ALL = 'ALL', 'Every piece (100%)'
    FIXED = 'FIXED', 'Fixed number of pieces'
    PERCENT = 'PERCENT', 'Percentage of the lot'


class CharKind(models.TextChoices):
    MEASURE = 'MEASURE', 'Measurement (with limits)'
    ATTRIBUTE = 'ATTRIBUTE', 'OK / not OK (count defects)'
    PRESSURE = 'PRESSURE', 'Pressure / leak test'
    TEXT = 'TEXT', 'Remark / document check'


class InspectionPlan(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='inspection_plans')
    stage = models.CharField(max_length=12, choices=Stage.choices)
    revision = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)
    sampling = models.CharField(max_length=8, choices=Sampling.choices, default=Sampling.ALL)
    sample_value = models.DecimalField(max_digits=10, decimal_places=2, default=0,
                                       help_text="Pieces (FIXED) or percent (PERCENT).")
    standard_ref = models.CharField(max_length=200, blank=True, help_text="e.g. API 598, ASME B16.34, IBR, drawing no.")
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['item__part_no', 'stage', '-revision']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'item', 'stage'], condition=Q(is_active=True), name='one_active_plan_per_item_stage'),
        ]

    def __str__(self):
        return f"{self.item.part_no} {self.stage} rev {self.revision}"

    def sample_size(self, lot_qty):
        q = Decimal(lot_qty or 0)
        if self.sampling == Sampling.FIXED:
            return min(q, Decimal(self.sample_value or 0)) or q
        if self.sampling == Sampling.PERCENT:
            n = (q * Decimal(self.sample_value or 0) / 100).to_integral_value(rounding='ROUND_CEILING')
            return min(q, max(n, Decimal(1)))
        return q


class CharacteristicFields(models.Model):
    """Shared by plan characteristics and the copies on a lot."""
    sequence = models.PositiveIntegerField(default=10)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=10, choices=CharKind.choices, default=CharKind.MEASURE)
    unit = models.CharField(max_length=20, blank=True)
    nominal = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    lower_limit = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    upper_limit = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    method = models.CharField(max_length=150, blank=True, help_text="Method / instrument type / reference.")
    test_medium = models.CharField(max_length=40, blank=True, help_text="Pressure test: water, air, nitrogen …")
    test_pressure = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, help_text="bar(g)")
    hold_seconds = models.PositiveIntegerField(null=True, blank=True, help_text="Minimum hold time at test pressure.")
    is_critical = models.BooleanField(default=True, help_text="A failure here rejects the lot.")
    on_certificate = models.BooleanField(default=True, help_text="Printed on test certificates.")

    class Meta:
        abstract = True
        ordering = ['sequence', 'id']

    @property
    def requirement(self):
        if self.kind == CharKind.PRESSURE:
            parts = []
            if self.test_pressure is not None:
                parts.append(f"{self.test_pressure.normalize():f} bar")
            if self.hold_seconds:
                parts.append(f"hold {self.hold_seconds} s")
            if self.test_medium:
                parts.append(self.test_medium)
            return ', '.join(parts) + ('; no visible leakage' if parts else 'No visible leakage')
        if self.kind == CharKind.MEASURE:
            u = f" {self.unit}" if self.unit else ''
            lo, hi, nom = self.lower_limit, self.upper_limit, self.nominal
            if lo is not None and hi is not None:
                base = f"{lo.normalize():f} – {hi.normalize():f}{u}"
                return f"{nom.normalize():f}{u} ({base})" if nom is not None else base
            if lo is not None:
                return f"≥ {lo.normalize():f}{u}"
            if hi is not None:
                return f"≤ {hi.normalize():f}{u}"
            return f"{nom.normalize():f}{u}" if nom is not None else '—'
        if self.kind == CharKind.ATTRIBUTE:
            return self.method or 'No defects'
        return self.method or '—'


class PlanCharacteristic(CharacteristicFields):
    plan = models.ForeignKey(InspectionPlan, on_delete=models.CASCADE, related_name='characteristics')

    class Meta(CharacteristicFields.Meta):
        pass


# ───────────────────────────── lots
class LotOrigin(models.TextChoices):
    GRN = 'GRN', 'Goods receipt'
    PRODUCTION = 'PRODUCTION', 'Work-order receipt'
    MANUAL = 'MANUAL', 'Raised by hand'


class LotStatus(models.TextChoices):
    OPEN = 'OPEN', 'Waiting'
    IN_PROGRESS = 'IN_PROGRESS', 'Results being recorded'
    DECIDED = 'DECIDED', 'Decision made'
    CANCELLED = 'CANCELLED', 'Cancelled'


class Decision(models.TextChoices):
    ACCEPTED = 'ACCEPTED', 'Accepted'
    PARTIAL = 'PARTIAL', 'Partly accepted'
    REJECTED = 'REJECTED', 'Rejected'


class InspectionLot(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    lot_no = models.CharField(max_length=30)
    stage = models.CharField(max_length=12, choices=Stage.choices)
    origin = models.CharField(max_length=12, choices=LotOrigin.choices)
    status = models.CharField(max_length=12, choices=LotStatus.choices, default=LotStatus.OPEN, db_index=True)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='inspection_lots')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='inspection_lots')
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    unit = models.CharField(max_length=30, blank=True)
    stock_factor = models.DecimalField(max_digits=12, decimal_places=4, default=1,
                                       help_text="Stock units per lot unit (GRN lots are in the purchase unit).")
    sample_size = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    plan = models.ForeignKey(InspectionPlan, on_delete=models.SET_NULL, null=True, blank=True, related_name='lots')
    warehouse = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
                                  help_text="Where the goods wait (quarantine). Blank: no stock moves on the decision.")
    destination = models.ForeignKey('stock.Warehouse', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
                                    help_text="Where accepted goods go.")
    grn_item = models.ForeignKey('purchase.GRNItem', on_delete=models.SET_NULL, null=True, blank=True, related_name='inspection_lots')
    receipt = models.ForeignKey('production.ProductionReceipt', on_delete=models.SET_NULL, null=True, blank=True, related_name='inspection_lots')
    work_order = models.ForeignKey('production.WorkOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='inspection_lots')
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    source_ref = models.CharField(max_length=80, blank=True, help_text="GRN / receipt / work order number.")
    customer_ref = models.CharField(max_length=80, blank=True, help_text="Customer order the goods are for.")
    due_on = models.DateField(null=True, blank=True)
    # decision
    decision = models.CharField(max_length=10, choices=Decision.choices, blank=True)
    accepted_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    rejected_qty = models.DecimalField(max_digits=15, decimal_places=3, default=0)
    decision_remarks = models.TextField(blank=True)
    inspected_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'lot_no'], name='unique_inspection_lot_no')]
        indexes = [models.Index(fields=['tenant', 'status', 'stage'])]

    def __str__(self):
        return self.lot_no


class ResultValue(models.TextChoices):
    PASS = 'PASS', 'Pass'
    FAIL = 'FAIL', 'Fail'


class LotResult(CharacteristicFields):
    lot = models.ForeignKey(InspectionLot, on_delete=models.CASCADE, related_name='results')
    readings = models.JSONField(default=list, blank=True, help_text="Measurements, one per sample piece.")
    pieces_checked = models.DecimalField(max_digits=15, decimal_places=3, null=True, blank=True)
    defects = models.DecimalField(max_digits=15, decimal_places=3, null=True, blank=True)
    actual_pressure = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    actual_hold_seconds = models.PositiveIntegerField(null=True, blank=True)
    leak_found = models.BooleanField(null=True, blank=True)
    text_value = models.CharField(max_length=255, blank=True)
    result = models.CharField(max_length=4, choices=ResultValue.choices, blank=True)
    instrument = models.ForeignKey(MeasuringInstrument, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    remarks = models.CharField(max_length=255, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    recorded_at = models.DateTimeField(null=True, blank=True)

    class Meta(CharacteristicFields.Meta):
        pass

    def numbers(self):
        out = []
        for r in self.readings or []:
            try:
                out.append(Decimal(str(r)))
            except Exception:
                pass
        return out

    @property
    def actual_text(self):
        if self.kind == CharKind.MEASURE:
            nums = self.numbers()
            if not nums:
                return ''
            u = f" {self.unit}" if self.unit else ''
            lo, hi = min(nums), max(nums)
            return f"{lo.normalize():f}{u}" if lo == hi else f"{lo.normalize():f} – {hi.normalize():f}{u} (n={len(nums)})"
        if self.kind == CharKind.PRESSURE:
            if self.actual_pressure is None and self.leak_found is None:
                return ''
            parts = []
            if self.actual_pressure is not None:
                parts.append(f"{self.actual_pressure.normalize():f} bar")
            if self.actual_hold_seconds:
                parts.append(f"{self.actual_hold_seconds} s")
            parts.append('leakage found' if self.leak_found else 'no leakage')
            return ', '.join(parts)
        if self.kind == CharKind.ATTRIBUTE:
            if self.defects is None:
                return ''
            chk = self.pieces_checked.normalize() if self.pieces_checked else None
            if not self.defects:
                return 'No defects' + (f" ({chk:f} checked)" if chk is not None else '')
            return f"{self.defects.normalize():f} defective" + (f" of {chk:f}" if chk is not None else '')
        return self.text_value


# ───────────────────────────── NCR
class NCRCategory(models.TextChoices):
    MATERIAL = 'MATERIAL', 'Material / casting'
    DIMENSIONAL = 'DIMENSIONAL', 'Dimensional'
    LEAKAGE = 'LEAKAGE', 'Leakage / pressure test'
    SURFACE = 'SURFACE', 'Surface / visual / finish'
    DOCUMENTATION = 'DOCUMENTATION', 'Documents / marking'
    OTHER = 'OTHER', 'Other'


class Disposition(models.TextChoices):
    SCRAP = 'SCRAP', 'Scrap'
    REWORK = 'REWORK', 'Rework'
    USE_AS_IS = 'USE_AS_IS', 'Use as is (concession)'
    RETURN_TO_VENDOR = 'RETURN_TO_VENDOR', 'Return to vendor'


class NCRStatus(models.TextChoices):
    OPEN = 'OPEN', 'Open'
    DISPOSITIONED = 'DISPOSITIONED', 'Disposition done'
    CLOSED = 'CLOSED', 'Closed'


class NonConformance(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ncr_no = models.CharField(max_length=30)
    lot = models.ForeignKey(InspectionLot, on_delete=models.SET_NULL, null=True, blank=True, related_name='ncrs')
    stage = models.CharField(max_length=12, choices=Stage.choices, default=Stage.FINAL)
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='+')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    stock_quantity = models.DecimalField(max_digits=15, decimal_places=3, default=0,
                                         help_text="Pieces in the REJECTED location waiting for the disposition (stock unit).")
    vendor = models.ForeignKey('vendors.Vendor', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    work_order = models.ForeignKey('production.WorkOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    category = models.CharField(max_length=15, choices=NCRCategory.choices, default=NCRCategory.OTHER)
    description = models.TextField()
    disposition = models.CharField(max_length=20, choices=Disposition.choices, blank=True)
    disposition_remarks = models.TextField(blank=True)
    root_cause = models.TextField(blank=True)
    corrective_action = models.TextField(blank=True)
    preventive_action = models.TextField(blank=True)
    status = models.CharField(max_length=15, choices=NCRStatus.choices, default=NCRStatus.OPEN, db_index=True)
    raised_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    dispositioned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    dispositioned_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'ncr_no'], name='unique_ncr_no')]

    def __str__(self):
        return self.ncr_no


# ───────────────────────────── certificates
class CertType(models.TextChoices):
    EN10204_31 = 'EN10204_31', 'Inspection certificate EN 10204 type 3.1'
    EN10204_22 = 'EN10204_22', 'Test report EN 10204 type 2.2'
    HYDRO = 'HYDRO', 'Hydrostatic / pressure test certificate'
    COC = 'COC', 'Certificate of conformity'


class CertStatus(models.TextChoices):
    DRAFT = 'DRAFT', 'Draft'
    ISSUED = 'ISSUED', 'Issued'
    REVOKED = 'REVOKED', 'Revoked'


def _token():
    return secrets.token_urlsafe(18)


class Certificate(TenantModelMixin):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    cert_no = models.CharField(max_length=30)
    cert_type = models.CharField(max_length=12, choices=CertType.choices, default=CertType.EN10204_31)
    status = models.CharField(max_length=8, choices=CertStatus.choices, default=CertStatus.DRAFT, db_index=True)
    customer_name = models.CharField(max_length=255, blank=True)
    customer_po_ref = models.CharField(max_length=120, blank=True, help_text="Customer's PO number / date.")
    sales_order_ref = models.CharField(max_length=80, blank=True)
    standard_ref = models.CharField(max_length=200, blank=True, help_text="Standards / specs the goods were tested to.")
    issue_date = models.DateField(default=timezone.localdate)
    remarks = models.TextField(blank=True)
    verification_token = models.CharField(max_length=40, unique=True, default=_token, editable=False)
    replaces = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='replaced_by')
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    issued_at = models.DateTimeField(null=True, blank=True)
    signatory_name = models.CharField(max_length=150, blank=True)
    signatory_designation = models.CharField(max_length=150, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_reason = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['tenant', 'cert_no'], name='unique_certificate_no')]

    def __str__(self):
        return self.cert_no


class CertificateLine(models.Model):
    certificate = models.ForeignKey(Certificate, on_delete=models.CASCADE, related_name='lines')
    sequence = models.PositiveIntegerField(default=10)
    lot = models.ForeignKey(InspectionLot, on_delete=models.PROTECT, related_name='certificate_lines')
    item = models.ForeignKey('products.Product', on_delete=models.PROTECT, related_name='+')
    batch = models.ForeignKey('stock.Batch', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    quantity = models.DecimalField(max_digits=15, decimal_places=3)
    description = models.CharField(max_length=255, blank=True)
    serial_nos = models.TextField(blank=True, help_text="Tag / serial numbers of the pieces, if marked.")

    class Meta:
        ordering = ['sequence', 'id']
