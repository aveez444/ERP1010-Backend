from django.db import transaction
from rest_framework import serializers

from apps.products.models import Product
from apps.vendors.models import Vendor
from .models import (BOM, BOMLine, BOMOperation, BOMStatus, ManufacturingSettings, OperationMode,
                     ProcessType, WorkCentre)


class TenantScopedPK(serializers.PrimaryKeyRelatedField):
    """A primary-key field that only accepts rows of the caller's company."""

    def get_queryset(self):
        qs = super().get_queryset()
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None)
        return qs.filter(tenant=tenant) if tenant is not None else qs.none()


class ManufacturingSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = ManufacturingSettings
        fields = ['overhead_percent', 'updated_at']
        read_only_fields = ['updated_at']

    def validate_overhead_percent(self, value):
        if value < 0 or value > 100:
            raise serializers.ValidationError("Overhead must be between 0 and 100%.")
        return value


class ProcessTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProcessType
        fields = ['id', 'code', 'name', 'description', 'sort_order', 'is_active', 'created_at']
        read_only_fields = ['id', 'created_at']

    def validate_code(self, value):
        value = value.strip().upper()
        qs = ProcessType.objects.filter(tenant=self.context['request'].tenant, code=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f"Process type '{value}' already exists.")
        return value


class WorkCentreSerializer(serializers.ModelSerializer):
    wc_type_display = serializers.CharField(source='get_wc_type_display', read_only=True)
    hours_per_day = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = WorkCentre
        fields = ['id', 'code', 'name', 'wc_type', 'wc_type_display', 'hourly_rate', 'machine_count',
                  'shifts_per_day', 'hours_per_shift', 'hours_per_day', 'department', 'description',
                  'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_code(self, value):
        value = value.strip().upper()
        qs = WorkCentre.objects.filter(tenant=self.context['request'].tenant, code=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f"Work centre '{value}' already exists.")
        return value

    def validate_hourly_rate(self, value):
        if value < 0:
            raise serializers.ValidationError("Hourly rate cannot be negative.")
        return value


class BOMLineSerializer(serializers.ModelSerializer):
    component_id = TenantScopedPK(queryset=Product.objects.all(), source='component')
    part_no = serializers.CharField(source='component.part_no', read_only=True)
    component_name = serializers.CharField(source='component.name', read_only=True)
    component_type = serializers.CharField(source='component.item_type', read_only=True)
    unit_symbol = serializers.CharField(source='component.unit.symbol', read_only=True, default='')

    class Meta:
        model = BOMLine
        fields = ['id', 'sequence', 'component_id', 'part_no', 'component_name', 'component_type',
                  'unit_symbol', 'quantity', 'scrap_percent', 'remarks']
        read_only_fields = ['id']

    def validate_quantity(self, value):
        if value <= 0:
            raise serializers.ValidationError("Quantity must be more than zero.")
        return value

    def validate_scrap_percent(self, value):
        if value < 0 or value >= 100:
            raise serializers.ValidationError("Scrap % must be from 0 to under 100.")
        return value


class BOMOperationSerializer(serializers.ModelSerializer):
    process_type_id = TenantScopedPK(queryset=ProcessType.objects.all(), source='process_type',
                                     required=False, allow_null=True)
    work_centre_id = TenantScopedPK(queryset=WorkCentre.objects.all(), source='work_centre',
                                    required=False, allow_null=True)
    default_vendor_id = TenantScopedPK(queryset=Vendor.objects.all(), source='default_vendor',
                                       required=False, allow_null=True)
    process_type_name = serializers.CharField(source='process_type.name', read_only=True, default='')
    work_centre_code = serializers.CharField(source='work_centre.code', read_only=True, default='')
    default_vendor_name = serializers.CharField(source='default_vendor.name', read_only=True, default='')
    mode_display = serializers.CharField(source='get_mode_display', read_only=True)

    class Meta:
        model = BOMOperation
        fields = ['id', 'sequence', 'name', 'process_type_id', 'process_type_name', 'mode', 'mode_display',
                  'work_centre_id', 'work_centre_code', 'std_minutes_per_piece', 'setup_minutes',
                  'default_vendor_id', 'default_vendor_name', 'job_work_rate', 'instructions']
        read_only_fields = ['id']

    def validate(self, data):
        mode = data.get('mode', OperationMode.IN_HOUSE)
        if mode in (OperationMode.IN_HOUSE, OperationMode.EITHER) and not data.get('work_centre'):
            raise serializers.ValidationError({'work_centre_id': "An in-house step needs a work centre."})
        for f in ('std_minutes_per_piece', 'setup_minutes', 'job_work_rate'):
            if data.get(f) is not None and data[f] < 0:
                raise serializers.ValidationError({f: "Cannot be negative."})
        return data


class BOMListSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    item_type = serializers.CharField(source='item.item_type', read_only=True)
    standard_cost = serializers.DecimalField(source='item.standard_cost', max_digits=15, decimal_places=4, read_only=True)
    line_count = serializers.IntegerField(read_only=True)
    operation_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = BOM
        fields = ['id', 'item', 'part_no', 'item_name', 'item_type', 'revision', 'status', 'quantity',
                  'standard_cost', 'line_count', 'operation_count', 'activated_at', 'updated_at']


class BOMSerializer(serializers.ModelSerializer):
    """
    Create/read/update a BOM with its lines and operations in one payload.
    Sending `lines` or `operations` replaces that whole list. Only DRAFT BOMs can be changed.
    """
    item_id = TenantScopedPK(queryset=Product.objects.all(), source='item')
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    standard_cost = serializers.DecimalField(source='item.standard_cost', max_digits=15, decimal_places=4, read_only=True)
    lines = BOMLineSerializer(many=True, required=False)
    operations = BOMOperationSerializer(many=True, required=False)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True, default='')
    activated_by_name = serializers.CharField(source='activated_by.username', read_only=True, default='')
    is_editable = serializers.BooleanField(read_only=True)

    class Meta:
        model = BOM
        fields = ['id', 'item_id', 'part_no', 'item_name', 'revision', 'status', 'quantity', 'remarks',
                  'change_note', 'standard_cost', 'is_editable', 'lines', 'operations',
                  'created_by_name', 'activated_by_name', 'activated_at', 'created_at', 'updated_at']
        read_only_fields = ['id', 'revision', 'status', 'activated_at', 'created_at', 'updated_at']

    def validate(self, data):
        if self.instance and not self.instance.is_editable:
            raise serializers.ValidationError(
                "Only a draft BOM can be changed. Create a new revision to change an active BOM.")
        if self.instance and 'item' in data and data['item'] != self.instance.item:
            raise serializers.ValidationError({'item_id': "The item of an existing BOM cannot be changed."})
        item = data.get('item') or (self.instance.item if self.instance else None)
        if item is not None and not item.is_manufactured:
            raise serializers.ValidationError({'item_id': f"{item.part_no} is not marked as manufactured."})
        if data.get('quantity') is not None and data['quantity'] <= 0:
            raise serializers.ValidationError({'quantity': "BOM quantity must be more than zero."})
        lines = data.get('lines')
        if lines is not None and item is not None:
            seen = set()
            for l in lines:
                if l['component'].pk == item.pk:
                    raise serializers.ValidationError({'lines': f"{item.part_no} cannot be a component of itself."})
                if l['component'].pk in seen:
                    raise serializers.ValidationError(
                        {'lines': f"{l['component'].part_no} is listed twice; combine the quantities."})
                seen.add(l['component'].pk)
        return data

    def _write_children(self, bom, lines, operations):
        if lines is not None:
            bom.lines.all().delete()
            BOMLine.objects.bulk_create([BOMLine(bom=bom, **l) for l in lines])
        if operations is not None:
            bom.operations.all().delete()
            BOMOperation.objects.bulk_create([BOMOperation(bom=bom, **o) for o in operations])

    @transaction.atomic
    def create(self, validated_data):
        from .services import next_revision
        lines = validated_data.pop('lines', None)
        operations = validated_data.pop('operations', None)
        validated_data['revision'] = next_revision(validated_data['tenant'], validated_data['item'])
        bom = BOM.objects.create(**validated_data)
        self._write_children(bom, lines or [], operations or [])
        return bom

    @transaction.atomic
    def update(self, instance, validated_data):
        lines = validated_data.pop('lines', None)
        operations = validated_data.pop('operations', None)
        for k, v in validated_data.items():
            setattr(instance, k, v)
        instance.save()
        self._write_children(instance, lines, operations)
        return instance
