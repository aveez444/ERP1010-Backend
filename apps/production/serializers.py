from rest_framework import serializers

from .models import (
    WorkCenter,
    RoutingTemplate,
    RoutingStep,
    ProductionBatch,
    ProductionOrder,
    ProductionOperation,
    OperationLogEntry,
    ProductionHold,
    ProductionDocument,
    FATDetails,
    FATPunchListItem,
)


# ─────────────────────────────────────────────────────────────────────────────
# Work Center / Routing (master data)
# ─────────────────────────────────────────────────────────────────────────────

class WorkCenterSerializer(serializers.ModelSerializer):
    operators = serializers.SerializerMethodField()

    class Meta:
        model = WorkCenter
        fields = ['id', 'code', 'name', 'department', 'capacity_hours_per_day', 'is_active', 'operators']

    def get_operators(self, obj):
        return [
            {'user_id': a.tenant_user.user.id, 'username': a.tenant_user.user.username}
            for a in obj.assigned_operators.all()
        ]


class RoutingStepSerializer(serializers.ModelSerializer):
    work_center_name = serializers.CharField(source='work_center.name', read_only=True)

    class Meta:
        model = RoutingStep
        fields = [
            'id', 'template', 'sequence', 'name', 'work_center', 'work_center_name',
            'standard_hours', 'depends_on_step',
        ]


class RoutingTemplateSerializer(serializers.ModelSerializer):
    steps = RoutingStepSerializer(many=True, read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)

    class Meta:
        model = RoutingTemplate
        fields = ['id', 'name', 'item', 'item_name', 'item_category', 'is_active', 'steps']


# ─────────────────────────────────────────────────────────────────────────────
# Batch
# ─────────────────────────────────────────────────────────────────────────────

class ProductionBatchSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source='item.name', read_only=True)
    completed_units = serializers.SerializerMethodField()

    class Meta:
        model = ProductionBatch
        fields = [
            'id', 'batch_number', 'project', 'item', 'item_name',
            'total_quantity', 'completed_units', 'created_by', 'created_at',
        ]
        read_only_fields = ['batch_number', 'created_by', 'created_at']

    def get_completed_units(self, obj):
        return obj.orders.filter(status='COMPLETED').count()


# ─────────────────────────────────────────────────────────────────────────────
# Operation Log Entry
# ─────────────────────────────────────────────────────────────────────────────

class OperationLogEntrySerializer(serializers.ModelSerializer):
    logged_by_name = serializers.CharField(source='logged_by.get_full_name', read_only=True)

    class Meta:
        model = OperationLogEntry
        fields = [
            'id', 'operation', 'date', 'logged_by', 'logged_by_name',
            'hours_logged', 'qty_completed_today', 'qty_rejected_today',
            'notes', 'created_at',
        ]
        read_only_fields = ['logged_by', 'created_at']


class LogProgressSerializer(serializers.Serializer):
    """Input serializer for POST .../operations/{id}/log-progress/"""
    date = serializers.DateField()
    hours_logged = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=0)
    qty_completed_today = serializers.DecimalField(max_digits=15, decimal_places=3, min_value=0, default=0)
    qty_rejected_today = serializers.DecimalField(max_digits=15, decimal_places=3, min_value=0, default=0)
    notes = serializers.CharField(required=False, allow_blank=True, default='')


# ─────────────────────────────────────────────────────────────────────────────
# Hold
# ─────────────────────────────────────────────────────────────────────────────

class ProductionHoldSerializer(serializers.ModelSerializer):
    raised_by_name = serializers.CharField(source='raised_by.get_full_name', read_only=True)
    resolved_by_name = serializers.CharField(source='resolved_by.get_full_name', read_only=True)
    operation_name = serializers.CharField(source='operation.name', read_only=True)
    production_order_number = serializers.CharField(
        source='operation.production_order.production_order_number', read_only=True
    )
    is_open = serializers.SerializerMethodField()

    class Meta:
        model = ProductionHold
        fields = [
            'id', 'operation', 'operation_name', 'production_order_number',
            'reason', 'notes', 'ncr_id',
            'raised_by', 'raised_by_name', 'raised_at',
            'resolved_by', 'resolved_by_name', 'resolved_at',
            'is_open',
        ]
        read_only_fields = ['raised_by', 'raised_at', 'resolved_by', 'resolved_at']

    def get_is_open(self, obj):
        return obj.resolved_at is None


class RaiseHoldSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=ProductionHold._meta.get_field('reason').choices)
    notes = serializers.CharField(required=False, allow_blank=True, default='')
    ncr_id = serializers.UUIDField(required=False, allow_null=True, default=None)


# ─────────────────────────────────────────────────────────────────────────────
# Operation / Order
# ─────────────────────────────────────────────────────────────────────────────

class ProductionOperationSerializer(serializers.ModelSerializer):
    work_center_name = serializers.CharField(source='work_center.name', read_only=True)
    production_order_number = serializers.CharField(source='production_order.production_order_number', read_only=True)
    item_name = serializers.CharField(source='production_order.item.name', read_only=True)
    unit_serial = serializers.CharField(source='production_order.unit_serial', read_only=True)
    project_number = serializers.CharField(source='production_order.project.project_number', read_only=True)
    depends_on_name = serializers.CharField(source='depends_on.name', read_only=True)
    depends_on_status = serializers.CharField(source='depends_on.status', read_only=True)
    open_hold = serializers.SerializerMethodField()
    log_entries = OperationLogEntrySerializer(many=True, read_only=True)

    class Meta:
        model = ProductionOperation
        fields = [
            'id', 'production_order', 'production_order_number', 'item_name', 'unit_serial', 'project_number',
            'routing_step', 'sequence', 'name',
            'work_center', 'work_center_name', 'depends_on', 'depends_on_name', 'depends_on_status', 'status',
            'planned_qty', 'completed_qty', 'rejected_qty',
            'planned_hours', 'actual_hours',
            'planned_start', 'planned_end', 'actual_start', 'actual_end',
            'open_hold', 'log_entries',
        ]

    def get_open_hold(self, obj):
        hold = obj.holds.filter(resolved_at__isnull=True).order_by('-raised_at').first()
        return ProductionHoldSerializer(hold).data if hold else None


class ProductionOrderListSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source='item.name', read_only=True)
    project_number = serializers.CharField(source='project.project_number', read_only=True)
    progress_pct = serializers.SerializerMethodField()
    open_holds_count = serializers.SerializerMethodField()

    class Meta:
        model = ProductionOrder
        fields = [
            'id', 'production_order_number', 'project', 'project_number',
            'batch', 'parent_order', 'item', 'item_name', 'unit_serial',
            'quantity', 'status', 'planned_start', 'planned_end',
            'actual_start', 'actual_end', 'progress_pct', 'open_holds_count',
        ]

    def get_progress_pct(self, obj):
        return round(float(obj.progress_pct), 1)

    def get_open_holds_count(self, obj):
        return ProductionHold.objects.filter(
            operation__production_order=obj, resolved_at__isnull=True
        ).count()


class ProductionOrderDetailSerializer(ProductionOrderListSerializer):
    operations = ProductionOperationSerializer(many=True, read_only=True)
    sub_orders = ProductionOrderListSerializer(many=True, read_only=True)

    class Meta(ProductionOrderListSerializer.Meta):
        fields = ProductionOrderListSerializer.Meta.fields + [
            'engineering_package', 'created_by', 'created_at', 'updated_at',
            'operations', 'sub_orders',
        ]


class CreateProductionOrderSerializer(serializers.Serializer):
    """Input serializer for POST /api/production/orders/create/"""
    project_id = serializers.UUIDField()
    item_id = serializers.UUIDField()
    routing_template_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    batch_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    parent_order_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    engineering_package_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    unit_serial = serializers.CharField(required=False, allow_blank=True, default='')
    quantity = serializers.IntegerField(default=1, min_value=1)
    planned_start = serializers.DateField(required=False, allow_null=True, default=None)
    planned_end = serializers.DateField(required=False, allow_null=True, default=None)


# ─────────────────────────────────────────────────────────────────────────────
# Documents
# ─────────────────────────────────────────────────────────────────────────────

class ProductionDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.CharField(source='uploaded_by.get_full_name', read_only=True)

    class Meta:
        model = ProductionDocument
        fields = [
            'id', 'production_order', 'operation', 'doc_type', 'file',
            'description', 'uploaded_by', 'uploaded_by_name', 'uploaded_at',
        ]
        read_only_fields = ['uploaded_by', 'uploaded_at']


# ─────────────────────────────────────────────────────────────────────────────
# FAT
# ─────────────────────────────────────────────────────────────────────────────

class FATPunchListItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = FATPunchListItem
        fields = [
            'id', 'fat', 'issue', 'severity',
            'raised_at', 'resolved_at', 'resolved_by', 'resolution_notes',
        ]
        read_only_fields = ['raised_at']


class FATDetailsSerializer(serializers.ModelSerializer):
    punch_list = FATPunchListItemSerializer(many=True, read_only=True)
    open_punch_count = serializers.SerializerMethodField()

    class Meta:
        model = FATDetails
        fields = [
            'id', 'inspection_order', 'production_order',
            'scheduled_date', 'actual_date', 'attendees', 'result',
            'customer_signoff_file', 'created_at', 'punch_list', 'open_punch_count',
        ]
        read_only_fields = ['created_at']

    def get_open_punch_count(self, obj):
        return obj.punch_list.filter(resolved_at__isnull=True).count()
