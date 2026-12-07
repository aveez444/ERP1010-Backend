from django.db import transaction
from rest_framework import serializers

from apps.engineering.serializers import TenantScopedPK
from apps.products.models import Product
from apps.stock.models import Batch, Warehouse

from .models import (Certificate, CertificateLine, InspectionLot, InspectionPlan, LotResult, MeasuringInstrument,
                     NonConformance, PlanCharacteristic, QualitySettings)
from . import services


def _name(u):
    return (u.get_full_name() or u.username) if u else ''


class SettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = QualitySettings
        fields = ['final_inspection', 'certificate_statement', 'authorised_signatory', 'signatory_designation',
                  'calibration_alert_days', 'block_overdue_instruments', 'updated_at']
        read_only_fields = ['updated_at']


class InstrumentSerializer(serializers.ModelSerializer):
    calibration_status = serializers.SerializerMethodField()

    class Meta:
        model = MeasuringInstrument
        exclude = ['tenant']
        read_only_fields = ['id', 'created_at']

    def get_calibration_status(self, obj):
        days = self.context.get('alert_days', 15)
        return obj.calibration_status(days)

    def validate(self, attrs):
        from datetime import timedelta
        last = attrs.get('last_calibrated_on', getattr(self.instance, 'last_calibrated_on', None))
        freq = attrs.get('calibration_frequency_days', getattr(self.instance, 'calibration_frequency_days', 365))
        if last and not attrs.get('calibration_due_on') and 'last_calibrated_on' in attrs:
            attrs['calibration_due_on'] = last + timedelta(days=freq or 365)
        return attrs


# ───────────────────────────── plans
class CharacteristicSerializer(serializers.ModelSerializer):
    requirement = serializers.CharField(read_only=True)

    class Meta:
        model = PlanCharacteristic
        fields = ['id', 'sequence', 'name', 'kind', 'unit', 'nominal', 'lower_limit', 'upper_limit', 'method',
                  'test_medium', 'test_pressure', 'hold_seconds', 'is_critical', 'on_certificate', 'requirement']
        read_only_fields = ['id']

    def validate(self, a):
        lo, hi = a.get('lower_limit'), a.get('upper_limit')
        if lo is not None and hi is not None and lo > hi:
            raise serializers.ValidationError(f"{a.get('name')}: the lower limit is above the upper limit.")
        if a.get('kind') == 'MEASURE' and lo is None and hi is None:
            raise serializers.ValidationError(f"{a.get('name')}: a measurement needs a lower and/or upper limit.")
        if a.get('kind') == 'PRESSURE' and not a.get('test_pressure'):
            raise serializers.ValidationError(f"{a.get('name')}: enter the test pressure.")
        return a


class PlanSerializer(serializers.ModelSerializer):
    item = TenantScopedPK(queryset=Product.objects.all())
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    characteristics = CharacteristicSerializer(many=True, required=False)
    lot_count = serializers.SerializerMethodField()

    class Meta:
        model = InspectionPlan
        fields = ['id', 'item', 'part_no', 'item_name', 'stage', 'revision', 'is_active', 'sampling', 'sample_value',
                  'standard_ref', 'notes', 'characteristics', 'lot_count', 'created_at', 'updated_at']
        read_only_fields = ['id', 'revision', 'created_at', 'updated_at']

    def get_lot_count(self, obj):
        return obj.lots.count()

    def validate(self, a):
        tenant = self.context['request'].tenant
        item = a.get('item', getattr(self.instance, 'item', None))
        stage = a.get('stage', getattr(self.instance, 'stage', None))
        active = a.get('is_active', getattr(self.instance, 'is_active', True))
        if active:
            clash = InspectionPlan.objects.filter(tenant=tenant, item=item, stage=stage, is_active=True)
            if self.instance:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                raise serializers.ValidationError("This item already has an active plan for that stage: edit it, or make it inactive first.")
        return a

    def _chars(self, plan, rows):
        plan.characteristics.all().delete()
        for i, c in enumerate(rows, start=1):
            c = dict(c)
            c.pop('id', None)
            c.setdefault('sequence', i * 10)
            PlanCharacteristic.objects.create(plan=plan, **c)

    @transaction.atomic
    def create(self, data):
        rows = data.pop('characteristics', [])
        req = self.context['request']
        last = InspectionPlan.objects.filter(tenant=req.tenant, item=data['item'], stage=data['stage']).order_by('-revision').first()
        plan = InspectionPlan.objects.create(tenant=req.tenant, created_by=req.user,
                                             revision=(last.revision + 1) if last else 1, **data)
        self._chars(plan, rows)
        return plan

    @transaction.atomic
    def update(self, plan, data):
        rows = data.pop('characteristics', None)
        for k, v in data.items():
            setattr(plan, k, v)
        if rows is not None:
            plan.revision += 1 if plan.lots.exists() else 0   # lots keep their own copy; a used plan gets a new revision no.
        plan.save()
        if rows is not None:
            self._chars(plan, rows)
        return plan


# ───────────────────────────── lots
class ResultSerializer(serializers.ModelSerializer):
    requirement = serializers.CharField(read_only=True)
    actual = serializers.CharField(source='actual_text', read_only=True)
    instrument_code = serializers.CharField(source='instrument.code', read_only=True, default='')
    recorded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = LotResult
        exclude = ['lot']

    def get_recorded_by_name(self, o):
        return _name(o.recorded_by)


class LotListSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')
    heat_no = serializers.CharField(source='batch.heat_no', read_only=True, default='')
    vendor_name = serializers.CharField(source='vendor.name', read_only=True, default='')
    stage_label = serializers.CharField(source='get_stage_display', read_only=True)
    origin_label = serializers.CharField(source='get_origin_display', read_only=True)

    class Meta:
        model = InspectionLot
        fields = ['id', 'lot_no', 'stage', 'stage_label', 'origin', 'origin_label', 'status', 'item', 'part_no', 'item_name',
                  'batch_no', 'heat_no', 'quantity', 'unit', 'sample_size', 'source_ref', 'customer_ref', 'vendor_name',
                  'due_on', 'decision', 'accepted_qty', 'rejected_qty', 'decided_at', 'created_at']


class LotDetailSerializer(LotListSerializer):
    results = ResultSerializer(many=True, read_only=True)
    plan_label = serializers.SerializerMethodField()
    standard_ref = serializers.CharField(source='plan.standard_ref', read_only=True, default='')
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True, default='')
    destination_code = serializers.CharField(source='destination.code', read_only=True, default='')
    work_order_id = serializers.CharField(source='work_order.id', read_only=True, default=None)
    work_order_no = serializers.CharField(source='work_order.wo_number', read_only=True, default='')
    grn_id = serializers.CharField(source='grn_item.grn.id', read_only=True, default=None)
    inspected_by_name = serializers.SerializerMethodField()
    decided_by_name = serializers.SerializerMethodField()
    suggestion = serializers.SerializerMethodField()
    ncrs = serializers.SerializerMethodField()
    certified_qty = serializers.SerializerMethodField()
    traceability = serializers.SerializerMethodField()

    class Meta(LotListSerializer.Meta):
        fields = LotListSerializer.Meta.fields + [
            'results', 'plan', 'plan_label', 'standard_ref', 'warehouse_code', 'destination_code', 'work_order_id',
            'work_order_no', 'grn_id', 'decision_remarks', 'inspected_by_name', 'decided_by_name', 'suggestion', 'ncrs',
            'certified_qty', 'traceability']

    def get_plan_label(self, o):
        return f"{o.plan.get_stage_display()} plan rev {o.plan.revision}" if o.plan_id else ''

    def get_inspected_by_name(self, o):
        return _name(o.inspected_by)

    def get_decided_by_name(self, o):
        return _name(o.decided_by)

    def get_suggestion(self, o):
        return services.suggestion(o)

    def get_ncrs(self, o):
        return [{'id': str(n.pk), 'ncr_no': n.ncr_no, 'status': n.status, 'quantity': n.quantity} for n in o.ncrs.all()]

    def get_certified_qty(self, o):
        return services.certified_qty(o)

    def get_traceability(self, o):
        return services.traceability(o.batch)


class ManualLotInput(serializers.Serializer):
    item = TenantScopedPK(queryset=Product.objects.all())
    stage = serializers.ChoiceField(choices=['INCOMING', 'IN_PROCESS', 'FINAL'])
    quantity = serializers.DecimalField(max_digits=15, decimal_places=3)
    batch = TenantScopedPK(queryset=Batch.objects.all(), required=False, allow_null=True)
    warehouse = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True,
                               help_text="Where the goods are; rejected pieces are moved from here.")
    work_order = serializers.UUIDField(required=False, allow_null=True)
    source_ref = serializers.CharField(required=False, allow_blank=True, max_length=80)
    customer_ref = serializers.CharField(required=False, allow_blank=True, max_length=80)


class ResultInput(serializers.Serializer):
    readings = serializers.JSONField(required=False)
    pieces_checked = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    defects = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    actual_pressure = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    actual_hold_seconds = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    leak_found = serializers.BooleanField(required=False, allow_null=True)
    text_value = serializers.CharField(required=False, allow_blank=True)
    result = serializers.CharField(required=False, allow_blank=True)
    instrument = TenantScopedPK(queryset=MeasuringInstrument.objects.all(), required=False, allow_null=True)
    remarks = serializers.CharField(required=False, allow_blank=True)


# ───────────────────────────── NCR
class NCRSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')
    lot_no = serializers.CharField(source='lot.lot_no', read_only=True, default='')
    lot_id = serializers.CharField(source='lot.id', read_only=True, default=None)
    vendor_name = serializers.CharField(source='vendor.name', read_only=True, default='')
    wo_number = serializers.CharField(source='work_order.wo_number', read_only=True, default='')
    raised_by_name = serializers.SerializerMethodField()
    closed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = NonConformance
        exclude = ['tenant']
        read_only_fields = [f.name for f in NonConformance._meta.fields if f.name not in
                            ('category', 'description', 'root_cause', 'corrective_action', 'preventive_action')]

    def get_raised_by_name(self, o):
        return _name(o.raised_by)

    def get_closed_by_name(self, o):
        return _name(o.closed_by)


# ───────────────────────────── certificates
class CertLineSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    lot_no = serializers.CharField(source='lot.lot_no', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')

    class Meta:
        model = CertificateLine
        fields = ['id', 'sequence', 'lot', 'lot_no', 'item', 'part_no', 'batch', 'batch_no', 'quantity', 'description', 'serial_nos']


class CertificateSerializer(serializers.ModelSerializer):
    lines = CertLineSerializer(many=True, read_only=True)
    type_label = serializers.CharField(source='get_cert_type_display', read_only=True)
    issued_by_name = serializers.SerializerMethodField()
    replaces_no = serializers.CharField(source='replaces.cert_no', read_only=True, default='')
    replaced_by = serializers.SerializerMethodField()
    total_qty = serializers.SerializerMethodField()

    class Meta:
        model = Certificate
        exclude = ['tenant', 'verification_token']

    def get_issued_by_name(self, o):
        return _name(o.issued_by)

    def get_replaced_by(self, o):
        n = o.replaced_by.first()
        return {'id': str(n.pk), 'cert_no': n.cert_no} if n else None

    def get_total_qty(self, o):
        return sum((l.quantity for l in o.lines.all()), 0)


class CertificateInput(serializers.Serializer):
    cert_type = serializers.ChoiceField(choices=['EN10204_31', 'EN10204_22', 'HYDRO', 'COC'], required=False)
    customer_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    customer_po_ref = serializers.CharField(required=False, allow_blank=True, max_length=120)
    sales_order_ref = serializers.CharField(required=False, allow_blank=True, max_length=80)
    standard_ref = serializers.CharField(required=False, allow_blank=True, max_length=200)
    issue_date = serializers.DateField(required=False)
    remarks = serializers.CharField(required=False, allow_blank=True)
    signatory_name = serializers.CharField(required=False, allow_blank=True, max_length=150)
    signatory_designation = serializers.CharField(required=False, allow_blank=True, max_length=150)
    lines = serializers.ListField(child=serializers.DictField(), required=False)
