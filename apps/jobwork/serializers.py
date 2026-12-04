from rest_framework import serializers

from apps.engineering.models import BOMOperation, ProcessType
from apps.engineering.serializers import TenantScopedPK
from apps.products.models import Product
from apps.stock.models import Batch, Warehouse
from apps.vendors.models import Vendor

from . import services
from .models import (ChallanLine, JobWorkChallan, JobWorkOrder, JobWorkReceipt, JobWorkSettings, ReceiptLine)


class JobWorkSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = JobWorkSettings
        fields = ['alert_days', 'input_limit_days', 'capital_goods_limit_days', 'itc04_frequency', 'default_tax_pct',
                  'updated_at']
        read_only_fields = ['updated_at']

    def validate_alert_days(self, value):
        parts = [p.strip() for p in (value or '').split(',') if p.strip()]
        if not parts or not all(p.isdigit() and 0 < int(p) < 1100 for p in parts):
            raise serializers.ValidationError("Enter days as numbers separated by commas, e.g. 180,270,330.")
        return ','.join(str(n) for n in sorted({int(p) for p in parts}))


# ───────────────────────────── orders
class JobWorkOrderSerializer(serializers.ModelSerializer):
    vendor_id = TenantScopedPK(queryset=Vendor.objects.all(), source='vendor')
    vendor_name = serializers.CharField(source='vendor.name', read_only=True)
    process_type_id = TenantScopedPK(queryset=ProcessType.objects.all(), source='process_type', required=False, allow_null=True)
    process_name = serializers.CharField(source='process_type.name', read_only=True, default='')
    bom_operation_id = serializers.PrimaryKeyRelatedField(queryset=BOMOperation.objects.all(), source='bom_operation',
                                                          required=False, allow_null=True)
    input_item_id = TenantScopedPK(queryset=Product.objects.all(), source='input_item')
    input_part_no = serializers.CharField(source='input_item.part_no', read_only=True)
    input_name = serializers.CharField(source='input_item.name', read_only=True)
    input_tracking = serializers.CharField(source='input_item.tracking', read_only=True)
    output_item_id = TenantScopedPK(queryset=Product.objects.all(), source='output_item')
    output_part_no = serializers.CharField(source='output_item.part_no', read_only=True)
    output_name = serializers.CharField(source='output_item.name', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()
    work_order_number = serializers.CharField(source='work_order.wo_number', read_only=True, default='')
    wo_step = serializers.SerializerMethodField()
    default_from = serializers.SerializerMethodField()
    default_to = serializers.SerializerMethodField()

    class Meta:
        model = JobWorkOrder
        fields = ['id', 'jwo_number', 'vendor_id', 'vendor_name', 'process_type_id', 'process_name', 'bom_operation_id',
                  'input_item_id', 'input_part_no', 'input_name', 'input_tracking', 'output_item_id', 'output_part_no',
                  'output_name', 'quantity', 'rate', 'tax_pct', 'expected_return_date', 'work_order_ref', 'status',
                  'instructions', 'created_by_name', 'created_at', 'progress', 'work_order', 'work_order_number',
                  'wo_step', 'default_from', 'default_to']
        read_only_fields = ['id', 'jwo_number', 'status', 'created_at', 'work_order']

    def get_created_by_name(self, obj):
        u = obj.created_by
        return (u.get_full_name() or u.username) if u else ''

    def get_progress(self, obj):
        return services.order_progress(obj)

    def get_wo_step(self, obj):
        op = obj.wo_operation
        return f"Op {op.sequence} {op.name}" if op else ''

    def _wip(self, obj):
        from apps.stock.services import default_warehouse
        return str(default_warehouse(obj.tenant, 'WIP').pk)

    def get_default_from(self, obj):
        # Work-order job work goes out of WIP (the order's material / unfinished pieces wait there)
        return self._wip(obj) if obj.work_order_id else None

    def get_default_to(self, obj):
        # Back to WIP when another outside step follows, else to the order's finished-goods location
        if not obj.work_order_id or not obj.wo_operation_id:
            return None
        later = obj.work_order.operations.filter(sequence__gt=obj.wo_operation.sequence).exists()
        if later:
            return self._wip(obj)
        return str(obj.work_order.output_to_id) if obj.work_order.output_to_id else None

    def validate(self, attrs):
        for f in ('input_item', 'output_item'):
            item = attrs.get(f)
            if item is not None and not item.is_stockable:
                raise serializers.ValidationError({f + '_id': f"{item.part_no} is not a stocked item."})
        if 'quantity' in attrs and attrs['quantity'] <= 0:
            raise serializers.ValidationError({'quantity': "Must be more than zero."})
        if 'rate' in attrs and attrs['rate'] < 0:
            raise serializers.ValidationError({'rate': "Cannot be negative."})
        op = attrs.get('bom_operation')
        tenant = self.context['request'].tenant
        if op is not None and op.bom.tenant_id != tenant.pk:
            raise serializers.ValidationError({'bom_operation_id': "Unknown routing step."})
        if self.instance is not None and self.instance.challans.exists():
            for f in ('vendor', 'input_item', 'output_item'):
                if f in attrs and getattr(self.instance, f) != attrs[f]:
                    raise serializers.ValidationError({f + '_id': "Goods have been sent on this order; this cannot change."})
        return attrs


# ───────────────────────────── challans
class ChallanLineSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    unit_symbol = serializers.CharField(source='item.unit.symbol', read_only=True, default='')
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')
    heat_no = serializers.CharField(source='batch.heat_no', read_only=True, default='')
    pending = serializers.DecimalField(max_digits=15, decimal_places=3, read_only=True)

    class Meta:
        model = ChallanLine
        fields = ['id', 'item', 'part_no', 'item_name', 'unit_symbol', 'batch', 'batch_no', 'heat_no', 'hsn_code',
                  'quantity', 'rate', 'value', 'returned_good', 'returned_rejected', 'returned_unprocessed', 'lost',
                  'pending']


class JobWorkChallanSerializer(serializers.ModelSerializer):
    lines = ChallanLineSerializer(many=True, read_only=True)
    vendor_name = serializers.CharField(source='vendor.name', read_only=True)
    jwo_number = serializers.CharField(source='order.jwo_number', read_only=True)
    process_name = serializers.CharField(source='order.process_type.name', read_only=True, default='')
    from_code = serializers.CharField(source='from_warehouse.code', read_only=True)
    from_name = serializers.CharField(source='from_warehouse.name', read_only=True)
    to_code = serializers.CharField(source='to_warehouse.code', read_only=True)
    total_value = serializers.DecimalField(max_digits=18, decimal_places=2, read_only=True)
    total_qty = serializers.SerializerMethodField()
    pending_qty = serializers.SerializerMethodField()
    days_out = serializers.IntegerField(read_only=True)
    level = serializers.SerializerMethodField()

    class Meta:
        model = JobWorkChallan
        fields = ['id', 'challan_number', 'order', 'jwo_number', 'process_name', 'vendor', 'vendor_name', 'challan_date',
                  'from_warehouse', 'from_code', 'from_name', 'to_warehouse', 'to_code', 'goods_kind', 'vehicle_number',
                  'transporter', 'eway_bill_number', 'eway_bill_date', 'place_of_supply', 'status', 'remarks',
                  'total_value', 'total_qty', 'pending_qty', 'days_out', 'level', 'created_at', 'lines']

    def get_total_qty(self, obj):
        return sum((l.quantity for l in obj.lines.all()), 0)

    def get_pending_qty(self, obj):
        return sum((l.pending for l in obj.lines.all()), 0)

    def get_level(self, obj):
        if obj.status in ('CLOSED', 'CANCELLED'):
            return 'closed'
        st = self.context.get('jw_settings') or JobWorkSettings.for_tenant(obj.tenant)
        return services.ageing_level(st, obj.days_out, obj.goods_kind)


class ChallanLineInput(serializers.Serializer):
    item = TenantScopedPK(queryset=Product.objects.all())
    batch = TenantScopedPK(queryset=Batch.objects.all(), required=False, allow_null=True)
    quantity = serializers.DecimalField(max_digits=15, decimal_places=3)


class ChallanCreateSerializer(serializers.Serializer):
    order = TenantScopedPK(queryset=JobWorkOrder.objects.all())
    challan_date = serializers.DateField(required=False)
    from_warehouse = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True)
    goods_kind = serializers.ChoiceField(choices=['INPUT', 'CAPITAL'], required=False)
    vehicle_number = serializers.CharField(required=False, allow_blank=True, max_length=30)
    transporter = serializers.CharField(required=False, allow_blank=True, max_length=120)
    eway_bill_number = serializers.CharField(required=False, allow_blank=True, max_length=30)
    eway_bill_date = serializers.DateField(required=False, allow_null=True)
    place_of_supply = serializers.CharField(required=False, allow_blank=True, max_length=60)
    remarks = serializers.CharField(required=False, allow_blank=True)
    lines = ChallanLineInput(many=True)


# ───────────────────────────── receipts
class ReceiptLineSerializer(serializers.ModelSerializer):
    challan_number = serializers.CharField(source='challan_line.challan.challan_number', read_only=True)
    part_no = serializers.CharField(source='challan_line.item.part_no', read_only=True)
    item_name = serializers.CharField(source='challan_line.item.name', read_only=True)
    input_batch_no = serializers.CharField(source='challan_line.batch.batch_no', read_only=True, default='')
    output_batch_no = serializers.CharField(source='output_batch.batch_no', read_only=True, default='')
    debit_note_number = serializers.CharField(source='debit_note.note_number', read_only=True, default='')

    class Meta:
        model = ReceiptLine
        fields = ['id', 'challan_line', 'challan_number', 'part_no', 'item_name', 'input_batch_no', 'good_qty',
                  'jw_reject_qty', 'material_reject_qty', 'loss_qty', 'unprocessed_qty', 'reject_reason',
                  'output_batch', 'output_batch_no', 'output_rate', 'charge', 'debit_note', 'debit_note_number']


class JobWorkReceiptSerializer(serializers.ModelSerializer):
    lines = ReceiptLineSerializer(many=True, read_only=True)
    vendor_name = serializers.CharField(source='vendor.name', read_only=True)
    jwo_number = serializers.CharField(source='order.jwo_number', read_only=True)
    output_part_no = serializers.CharField(source='order.output_item.part_no', read_only=True)
    to_code = serializers.CharField(source='to_warehouse.code', read_only=True)
    bill_number = serializers.CharField(source='bill.invoice_number', read_only=True, default='')
    good_total = serializers.SerializerMethodField()

    class Meta:
        model = JobWorkReceipt
        fields = ['id', 'receipt_number', 'order', 'jwo_number', 'output_part_no', 'vendor', 'vendor_name',
                  'receipt_date', 'vendor_challan_number', 'vendor_challan_date', 'to_warehouse', 'to_code',
                  'scrap_returned_kg', 'charge_amount', 'tax_amount', 'bill', 'bill_number', 'remarks', 'good_total',
                  'created_at', 'lines']

    def get_good_total(self, obj):
        return sum((l.good_qty for l in obj.lines.all()), 0)


class ReceiptLineInput(serializers.Serializer):
    challan_line = serializers.PrimaryKeyRelatedField(queryset=ChallanLine.objects.all())
    good_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    jw_reject_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    material_reject_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    loss_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    unprocessed_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    reject_reason = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate_challan_line(self, value):
        if value.challan.tenant_id != self.context['request'].tenant.pk:
            raise serializers.ValidationError("Unknown challan line.")
        return value


class ReceiptCreateSerializer(serializers.Serializer):
    order = TenantScopedPK(queryset=JobWorkOrder.objects.all())
    receipt_date = serializers.DateField(required=False)
    to_warehouse = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True)
    vendor_challan_number = serializers.CharField(required=False, allow_blank=True, max_length=40)
    vendor_challan_date = serializers.DateField(required=False, allow_null=True)
    scrap_returned_kg = serializers.DecimalField(max_digits=12, decimal_places=3, required=False, default=0)
    remarks = serializers.CharField(required=False, allow_blank=True)
    lines = ReceiptLineInput(many=True)
