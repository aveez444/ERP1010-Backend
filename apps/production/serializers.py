from rest_framework import serializers

from apps.engineering.serializers import TenantScopedPK
from apps.engineering.models import WorkCentre
from apps.hr.models import Employee
from apps.products.models import Product
from apps.stock.models import Batch, Warehouse
from apps.vendors.models import Vendor

from .models import (MaterialMovement, MaterialMovementLine, ProductionLog, ProductionReceipt, WOMaterial, WOOperation,
                     WorkOrder)
from . import services


def _name(u):
    return (u.get_full_name() or u.username) if u else ''


class WOMaterialSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    item_type = serializers.CharField(source='item.item_type', read_only=True)
    tracking = serializers.CharField(source='item.tracking', read_only=True)
    is_stockable = serializers.BooleanField(source='item.is_stockable', read_only=True)
    unit_symbol = serializers.CharField(source='item.unit.symbol', read_only=True, default='')
    in_wip = serializers.DecimalField(max_digits=15, decimal_places=3, read_only=True)
    to_issue = serializers.DecimalField(max_digits=15, decimal_places=3, read_only=True)
    batches = serializers.SerializerMethodField()

    class Meta:
        model = WOMaterial
        fields = ['id', 'sequence', 'item', 'part_no', 'item_name', 'item_type', 'tracking', 'is_stockable', 'unit_symbol',
                  'qty_per_piece', 'scrap_percent', 'required_qty', 'std_rate', 'issued_qty', 'consumed_qty', 'returned_qty',
                  'written_off_qty', 'in_wip', 'to_issue', 'batches']

    def get_batches(self, obj):
        return [{'batch': str(b.batch_id) if b.batch_id else None, 'batch_no': b.batch.batch_no if b.batch else '',
                 'heat_no': b.batch.heat_no if b.batch else '', 'issued': b.issued_qty, 'consumed': b.consumed_qty,
                 'returned': b.returned_qty, 'written_off': b.written_off_qty, 'in_wip': b.in_wip}
                for b in obj.batches.select_related('batch')]


class WOOperationSerializer(serializers.ModelSerializer):
    process_name = serializers.CharField(source='process_type.name', read_only=True, default='')
    work_centre_code = serializers.CharField(source='work_centre.code', read_only=True, default='')
    vendor_name = serializers.CharField(source='vendor.name', read_only=True, default='')
    std_cost_per_piece = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    job_work_orders = serializers.SerializerMethodField()

    class Meta:
        model = WOOperation
        fields = ['id', 'sequence', 'name', 'process_type', 'process_name', 'mode', 'can_outsource', 'work_centre',
                  'work_centre_code', 'std_minutes_per_piece', 'hourly_rate', 'vendor', 'vendor_name', 'job_work_rate',
                  'instructions', 'good_qty', 'reject_qty', 'actual_minutes', 'actual_cost', 'std_cost_per_piece',
                  'job_work_orders']

    def get_job_work_orders(self, obj):
        out = []
        for j in obj.job_work_orders.all():
            from apps.jobwork.services import order_progress
            p = order_progress(j)
            out.append({'id': str(j.pk), 'jwo_number': j.jwo_number, 'status': j.status, 'vendor_name': j.vendor.name,
                        'quantity': j.quantity, 'sent': p['sent'], 'good': p['good'], 'pending': p['pending'], 'to_send': p['to_send']})
        return out


class WorkOrderSerializer(serializers.ModelSerializer):
    item_id = TenantScopedPK(queryset=Product.objects.all(), source='item')
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    item_tracking = serializers.CharField(source='item.tracking', read_only=True)
    bom_revision = serializers.IntegerField(source='bom.revision', read_only=True)
    parent_number = serializers.CharField(source='parent.wo_number', read_only=True, default='')
    issue_from = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True)
    output_to = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True)
    issue_from_code = serializers.CharField(source='issue_from.code', read_only=True, default='')
    output_to_code = serializers.CharField(source='output_to.code', read_only=True, default='')
    created_by_name = serializers.SerializerMethodField()
    released_by_name = serializers.SerializerMethodField()
    routing = serializers.SerializerMethodField()
    children = serializers.SerializerMethodField()
    materials = WOMaterialSerializer(many=True, read_only=True)
    operations = WOOperationSerializer(many=True, read_only=True)
    is_late = serializers.SerializerMethodField()

    class Meta:
        model = WorkOrder
        fields = ['id', 'wo_number', 'item_id', 'part_no', 'item_name', 'item_tracking', 'bom', 'bom_revision', 'quantity',
                  'status', 'priority', 'planned_start', 'planned_end', 'parent', 'parent_number', 'sales_order_ref',
                  'issue_from', 'issue_from_code', 'output_to', 'output_to_code', 'remarks', 'completed_qty',
                  'scrapped_qty', 'created_by_name', 'released_by_name', 'released_at', 'closed_at', 'created_at',
                  'routing', 'children', 'materials', 'operations', 'is_late']
        read_only_fields = ['id', 'wo_number', 'bom', 'status', 'parent', 'completed_qty', 'scrapped_qty', 'released_at',
                            'closed_at', 'created_at']

    def get_created_by_name(self, obj):
        return _name(obj.created_by)

    def get_released_by_name(self, obj):
        return _name(obj.released_by)

    def get_routing(self, obj):
        return services.routing_shape(obj)[0]

    def get_children(self, obj):
        return [{'id': str(c.pk), 'wo_number': c.wo_number, 'part_no': c.item.part_no, 'quantity': c.quantity,
                 'completed_qty': c.completed_qty, 'status': c.status} for c in obj.children.select_related('item')]

    def get_is_late(self, obj):
        from django.utils import timezone
        return bool(obj.planned_end and obj.planned_end < timezone.localdate() and obj.status in ('RELEASED', 'IN_PROGRESS'))


class WorkOrderListSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    parent_number = serializers.CharField(source='parent.wo_number', read_only=True, default='')
    is_late = serializers.SerializerMethodField()
    current_step = serializers.SerializerMethodField()

    class Meta:
        model = WorkOrder
        fields = ['id', 'wo_number', 'part_no', 'item_name', 'quantity', 'completed_qty', 'scrapped_qty', 'status',
                  'priority', 'planned_start', 'planned_end', 'parent_number', 'sales_order_ref', 'created_at', 'is_late',
                  'current_step']

    def get_is_late(self, obj):
        from django.utils import timezone
        return bool(obj.planned_end and obj.planned_end < timezone.localdate() and obj.status in ('RELEASED', 'IN_PROGRESS'))

    def get_current_step(self, obj):
        for o in obj.operations.all():
            if o.good_qty < obj.quantity:
                return f"Op {o.sequence} {o.name} ({o.good_qty.normalize():f}/{obj.quantity.normalize():f})"
        return ''


class ProductionLogSerializer(serializers.ModelSerializer):
    wo_number = serializers.CharField(source='work_order.wo_number', read_only=True)
    part_no = serializers.CharField(source='work_order.item.part_no', read_only=True)
    op_sequence = serializers.IntegerField(source='operation.sequence', read_only=True)
    op_name = serializers.CharField(source='operation.name', read_only=True)
    operator_name = serializers.SerializerMethodField()
    work_centre_code = serializers.CharField(source='work_centre.code', read_only=True, default='')
    std_minutes = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ProductionLog
        fields = ['id', 'operation', 'work_order', 'wo_number', 'part_no', 'op_sequence', 'op_name', 'log_date', 'shift',
                  'operator', 'operator_name', 'work_centre', 'work_centre_code', 'minutes', 'std_minutes', 'good_qty',
                  'reject_qty', 'reject_reason', 'remarks', 'created_by_name', 'created_at']

    def get_operator_name(self, obj):
        return obj.operator.full_name if obj.operator_id else ''

    def get_std_minutes(self, obj):
        return (obj.operation.std_minutes_per_piece * (obj.good_qty + obj.reject_qty)).quantize(services.Q2)

    def get_created_by_name(self, obj):
        return _name(obj.created_by)


class LogCreateSerializer(serializers.Serializer):
    operation = serializers.PrimaryKeyRelatedField(queryset=WOOperation.objects.all())
    log_date = serializers.DateField(required=False)
    shift = serializers.ChoiceField(choices=['GENERAL', 'A', 'B', 'C'], required=False)
    operator = TenantScopedPK(queryset=Employee.objects.all(), required=False, allow_null=True)
    work_centre = TenantScopedPK(queryset=WorkCentre.objects.all(), required=False, allow_null=True)
    minutes = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, default=0)
    good_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    reject_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    reject_reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    remarks = serializers.CharField(required=False, allow_blank=True, max_length=255)

    def validate_operation(self, value):
        if value.work_order.tenant_id != self.context['request'].tenant.pk:
            raise serializers.ValidationError("Unknown operation.")
        return value


class ReceiptSerializer(serializers.ModelSerializer):
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')
    heat_no = serializers.CharField(source='batch.heat_no', read_only=True, default='')
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ProductionReceipt
        fields = ['id', 'receipt_number', 'receipt_date', 'good_qty', 'scrap_qty', 'scrap_reason', 'warehouse',
                  'warehouse_code', 'batch', 'batch_no', 'heat_no', 'material_value', 'conversion_value', 'overhead_value',
                  'unit_cost', 'remarks', 'created_by_name', 'created_at', 'qc_lot']

    qc_lot = serializers.SerializerMethodField()

    def get_created_by_name(self, obj):
        return _name(obj.created_by)

    def get_qc_lot(self, obj):
        lot = obj.inspection_lots.first()
        return {'id': str(lot.pk), 'lot_no': lot.lot_no, 'status': lot.status, 'decision': lot.decision,
                'accepted_qty': lot.accepted_qty, 'rejected_qty': lot.rejected_qty} if lot else None


class MovementSerializer(serializers.ModelSerializer):
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True)
    lines = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = MaterialMovement
        fields = ['id', 'doc_no', 'kind', 'warehouse', 'warehouse_code', 'posted_on', 'remarks', 'created_by_name',
                  'created_at', 'lines']

    def get_lines(self, obj):
        return [{'part_no': l.material.item.part_no, 'batch_no': l.batch.batch_no if l.batch else '',
                 'quantity': l.quantity, 'rate': l.rate} for l in obj.lines.select_related('material__item', 'batch')]

    def get_created_by_name(self, obj):
        return _name(obj.created_by)


class MoveLineInput(serializers.Serializer):
    material = serializers.PrimaryKeyRelatedField(queryset=WOMaterial.objects.all())
    batch = TenantScopedPK(queryset=Batch.objects.all(), required=False, allow_null=True)
    quantity = serializers.DecimalField(max_digits=15, decimal_places=3)


class MoveInput(serializers.Serializer):
    warehouse = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True)
    posted_on = serializers.DateField(required=False)
    remarks = serializers.CharField(required=False, allow_blank=True, max_length=255)
    lines = MoveLineInput(many=True)


class ReceiveInput(serializers.Serializer):
    receipt_date = serializers.DateField(required=False)
    good_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    scrap_qty = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, default=0)
    scrap_reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    warehouse = TenantScopedPK(queryset=Warehouse.objects.all(), required=False, allow_null=True)
    batch_no = serializers.CharField(required=False, allow_blank=True, max_length=60)
    remarks = serializers.CharField(required=False, allow_blank=True, max_length=255)


class SetOperationInput(serializers.Serializer):
    operation = serializers.PrimaryKeyRelatedField(queryset=WOOperation.objects.all())
    mode = serializers.ChoiceField(choices=['IN_HOUSE', 'JOB_WORK'], required=False)
    vendor = TenantScopedPK(queryset=Vendor.objects.all(), required=False, allow_null=True)
    job_work_rate = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    work_centre = TenantScopedPK(queryset=WorkCentre.objects.all(), required=False, allow_null=True)
    std_minutes_per_piece = serializers.DecimalField(max_digits=10, decimal_places=3, required=False)


class SendJobWorkInput(serializers.Serializer):
    operation = serializers.PrimaryKeyRelatedField(queryset=WOOperation.objects.all())
    quantity = serializers.DecimalField(max_digits=15, decimal_places=3, required=False, allow_null=True)
    vendor = TenantScopedPK(queryset=Vendor.objects.all(), required=False, allow_null=True)
    rate = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    expected_return_date = serializers.DateField(required=False, allow_null=True)
