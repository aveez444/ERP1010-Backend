from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from apps.products.models import Product
from apps.engineering.serializers import TenantScopedPK
from apps.vendors.models import Vendor
from . import services
from .models import (Batch, BatchSource, StockBalance, StockDocType, StockDocument, StockDocumentLine,
                     StockMovement, Warehouse, WarehouseKind)


class WarehouseSerializer(serializers.ModelSerializer):
    vendor_id = TenantScopedPK(queryset=Vendor.objects.all(), source='vendor', required=False, allow_null=True)
    vendor_name = serializers.CharField(source='vendor.name', read_only=True, default='')
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)

    class Meta:
        model = Warehouse
        fields = ['id', 'code', 'name', 'kind', 'kind_display', 'vendor_id', 'vendor_name', 'address',
                  'is_default', 'is_active', 'created_at']
        read_only_fields = ['id', 'created_at']

    def validate_code(self, value):
        value = value.strip().upper()
        qs = Warehouse.objects.filter(tenant=self.context['request'].tenant, code=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f"Location code {value} already exists.")
        return value

    def validate(self, data):
        kind = data.get('kind', getattr(self.instance, 'kind', None))
        vendor = data.get('vendor', getattr(self.instance, 'vendor', None))
        if kind == WarehouseKind.JOB_WORKER and not vendor:
            raise serializers.ValidationError({'vendor_id': "A job worker location needs the job worker (vendor)."})
        if kind != WarehouseKind.JOB_WORKER and vendor:
            raise serializers.ValidationError({'vendor_id': "Only job worker locations are linked to a vendor."})
        return data


class BatchSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    supplier_name = serializers.CharField(source='supplier.name', read_only=True, default='')
    on_hand = serializers.DecimalField(max_digits=15, decimal_places=3, read_only=True, default=None)

    class Meta:
        model = Batch
        fields = ['id', 'item', 'part_no', 'item_name', 'batch_no', 'heat_no', 'mtc_ref', 'mtc_file',
                  'supplier', 'supplier_name', 'source', 'received_on', 'remarks', 'on_hand', 'created_at']
        read_only_fields = ['id', 'item', 'batch_no', 'supplier', 'source', 'created_at']


class StockBalanceSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    unit_symbol = serializers.CharField(source='item.unit.symbol', read_only=True, default='')
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True)
    warehouse_kind = serializers.CharField(source='warehouse.kind', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')
    heat_no = serializers.CharField(source='batch.heat_no', read_only=True, default='')
    value = serializers.SerializerMethodField()

    class Meta:
        model = StockBalance
        fields = ['id', 'item', 'part_no', 'item_name', 'unit_symbol', 'warehouse', 'warehouse_code', 'warehouse_kind',
                  'batch', 'batch_no', 'heat_no', 'quantity', 'value']

    def get_value(self, obj):
        return str((obj.quantity * (obj.item.average_cost or 0)).quantize(Decimal('0.01')))


class StockMovementSerializer(serializers.ModelSerializer):
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    warehouse_code = serializers.CharField(source='warehouse.code', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')
    heat_no = serializers.CharField(source='batch.heat_no', read_only=True, default='')
    movement_type_display = serializers.CharField(source='get_movement_type_display', read_only=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True, default='')

    class Meta:
        model = StockMovement
        fields = ['id', 'posted_at', 'movement_type', 'movement_type_display', 'item', 'part_no', 'item_name',
                  'warehouse', 'warehouse_code', 'batch', 'batch_no', 'heat_no', 'quantity', 'rate', 'value',
                  'balance_after', 'average_cost_after', 'reference_type', 'reference_id', 'reference_no',
                  'remarks', 'created_by_name']


class StockDocumentLineSerializer(serializers.ModelSerializer):
    item_id = TenantScopedPK(queryset=Product.objects.all(), source='item')
    batch_id = TenantScopedPK(queryset=Batch.objects.all(), source='batch', required=False, allow_null=True)
    # A new batch can be created on an opening / + adjustment line:
    new_batch_no = serializers.CharField(write_only=True, required=False, allow_blank=True)
    new_heat_no = serializers.CharField(write_only=True, required=False, allow_blank=True)
    part_no = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name', read_only=True)
    batch_no = serializers.CharField(source='batch.batch_no', read_only=True, default='')

    class Meta:
        model = StockDocumentLine
        fields = ['id', 'item_id', 'part_no', 'item_name', 'batch_id', 'batch_no', 'new_batch_no', 'new_heat_no',
                  'quantity', 'rate', 'remarks']
        read_only_fields = ['id']


class StockDocumentSerializer(serializers.ModelSerializer):
    """
    Opening stock / adjustment / transfer, posted to the ledger as soon as it is saved.
      OPENING     to_warehouse, lines with quantity > 0 and rate
      ADJUSTMENT  to_warehouse (the location counted), lines with + or − quantity, reason required
      TRANSFER    from_warehouse → to_warehouse, lines with quantity > 0
    """
    from_warehouse_id = TenantScopedPK(queryset=Warehouse.objects.all(), source='from_warehouse', required=False, allow_null=True)
    to_warehouse_id = TenantScopedPK(queryset=Warehouse.objects.all(), source='to_warehouse', required=False, allow_null=True)
    from_warehouse_code = serializers.CharField(source='from_warehouse.code', read_only=True, default='')
    to_warehouse_code = serializers.CharField(source='to_warehouse.code', read_only=True, default='')
    lines = StockDocumentLineSerializer(many=True)
    created_by_name = serializers.CharField(source='created_by.username', read_only=True, default='')

    class Meta:
        model = StockDocument
        fields = ['id', 'doc_no', 'doc_type', 'doc_date', 'from_warehouse_id', 'from_warehouse_code',
                  'to_warehouse_id', 'to_warehouse_code', 'reason', 'lines', 'created_by_name', 'created_at']
        read_only_fields = ['id', 'doc_no', 'created_at']

    def validate(self, data):
        t, lines = data['doc_type'], data.get('lines') or []
        if not lines:
            raise serializers.ValidationError({'lines': "Add at least one line."})
        if t == StockDocType.TRANSFER and not (data.get('from_warehouse') and data.get('to_warehouse')):
            raise serializers.ValidationError("A transfer needs both the from and to locations.")
        if t in (StockDocType.OPENING, StockDocType.ADJUSTMENT) and not data.get('to_warehouse'):
            raise serializers.ValidationError({'to_warehouse_id': "Choose the location."})
        if t == StockDocType.ADJUSTMENT and not (data.get('reason') or '').strip():
            raise serializers.ValidationError({'reason': "Give the reason for the adjustment (e.g. physical count)."})
        for i, l in enumerate(lines, start=1):
            q = l['quantity']
            if q == 0 or (t != StockDocType.ADJUSTMENT and q < 0):
                raise serializers.ValidationError({'lines': f"Line {i}: quantity must be more than zero."})
            if l.get('rate') is not None and l['rate'] < 0:
                raise serializers.ValidationError({'lines': f"Line {i}: rate cannot be negative."})
        return data

    @transaction.atomic
    def create(self, validated_data):
        lines = validated_data.pop('lines')
        tenant, user = validated_data['tenant'], validated_data.get('created_by')
        validated_data['doc_no'] = services.next_doc_no(tenant, {'OPENING': 'OPS', 'ADJUSTMENT': 'ADJ', 'TRANSFER': 'STR'}[validated_data['doc_type']], StockDocument)
        doc = StockDocument.objects.create(**validated_data)
        ref = {'type': 'STOCK_DOC', 'id': doc.id, 'no': doc.doc_no}
        mtype = {'OPENING': 'OPENING', 'ADJUSTMENT': 'ADJUSTMENT', 'TRANSFER': 'TRANSFER'}[doc.doc_type]
        try:
            for l in lines:
                item, qty, batch = l['item'], l['quantity'], l.get('batch')
                new_no = (l.pop('new_batch_no', '') or '').strip()
                new_heat = (l.pop('new_heat_no', '') or '').strip()
                if new_no and qty > 0 and doc.doc_type != StockDocType.TRANSFER:
                    batch = services.get_or_create_batch(
                        tenant, item, new_no, heat_no=new_heat,
                        source=BatchSource.OPENING if doc.doc_type == StockDocType.OPENING else BatchSource.ADJUSTMENT,
                        received_on=doc.doc_date)
                l['batch'] = batch
                StockDocumentLine.objects.create(document=doc, **l)
                if doc.doc_type == StockDocType.TRANSFER:
                    services.transfer(tenant, item, doc.from_warehouse, doc.to_warehouse, qty, batch=batch, ref=ref,
                                      user=user, remarks=l.get('remarks', ''))
                elif qty > 0:
                    rate = l.get('rate')
                    if rate is None:
                        rate = item.average_cost or item.standard_cost or 0
                    services.receive(tenant, item, doc.to_warehouse, qty, rate, batch=batch, mtype=mtype, ref=ref,
                                     user=user, remarks=l.get('remarks', '') or doc.reason)
                else:
                    services.issue(tenant, item, doc.to_warehouse, -qty, batch=batch, mtype=mtype, ref=ref, user=user,
                                   remarks=l.get('remarks', '') or doc.reason)
        except services.StockError as exc:
            raise serializers.ValidationError({'lines': str(exc)})
        return doc
