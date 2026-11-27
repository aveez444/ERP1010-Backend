# apps/purchase/serializers.py

from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from apps.vendors.models import Vendor
from apps.vendors.serializers import VendorListSerializer

from .models import (
    PurchaseIndent, PurchaseIndentItem,
    RFQ, RFQItem, RFQVendor,
    VendorQuotation, VendorQuotationItem,
    PurchaseOrder, PurchaseOrderItem,
    GRN, GRNItem,
    VendorInvoice, VendorDebitNote,
)


class TenantScopedMixin:
    """
    Every link field (item, vendor, PO, GRN, warehouse …) only accepts rows of the caller's company.
    Applied to all purchase serializers, nested ones included.
    """

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None)
        for f in fields.values():
            target = getattr(f, 'child_relation', f)
            qs = getattr(target, 'queryset', None)
            if qs is not None and getattr(f, 'read_only', False) is False and hasattr(qs.model, 'tenant'):
                target.queryset = qs.filter(tenant=tenant) if tenant is not None else qs.none()
        return fields


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _user_name(user):
    if user:
        return user.get_full_name() or user.username
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Purchase Indent
# ─────────────────────────────────────────────────────────────────────────────

class PurchaseIndentItemSerializer(TenantScopedMixin, serializers.ModelSerializer):
    item_code = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name',      read_only=True)

    class Meta:
        model  = PurchaseIndentItem
        fields = '__all__'
        read_only_fields = ('indent', 'fulfilled_qty', 'status')


class PurchaseIndentSerializer(TenantScopedMixin, serializers.ModelSerializer):
    items          = PurchaseIndentItemSerializer(many=True, required=False)
    items_count    = serializers.SerializerMethodField()
    raised_by_name = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()

    class Meta:
        model  = PurchaseIndent
        fields = '__all__'
        read_only_fields = (
            'indent_number', 'tenant', 'raised_by',
            'approved_by', 'approved_at', 'created_at', 'updated_at',
        )

    def get_items_count(self, obj):
        return obj.items.count()

    def get_raised_by_name(self, obj):
        return _user_name(obj.raised_by)

    def get_approved_by_name(self, obj):
        return _user_name(obj.approved_by)

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        request    = self.context.get('request')
        if request:
            validated_data['raised_by'] = request.user

        indent = PurchaseIndent.objects.create(**validated_data)
        for item_data in items_data:
            # Snapshot available qty at indent time
            from apps.stock.services import item_on_hand
            item_data['available_qty_at_time'] = item_on_hand(indent.tenant, item_data['item'])
            PurchaseIndentItem.objects.create(indent=indent, **item_data)
        return indent

    @transaction.atomic
    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        if instance.status not in ('DRAFT', 'SUBMITTED'):
            raise serializers.ValidationError(
                "Indent can only be edited in DRAFT or SUBMITTED status."
            )
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            for item_data in items_data:
                PurchaseIndentItem.objects.create(indent=instance, **item_data)
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# RFQ
# ─────────────────────────────────────────────────────────────────────────────

class RFQItemSerializer(TenantScopedMixin, serializers.ModelSerializer):
    item_code = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name',      read_only=True)

    class Meta:
        model  = RFQItem
        fields = '__all__'
        read_only_fields = ('rfq',)


class RFQVendorSerializer(TenantScopedMixin, serializers.ModelSerializer):
    vendor_name = serializers.CharField(source='vendor.name',        read_only=True)
    vendor_code = serializers.CharField(source='vendor.vendor_code', read_only=True)

    class Meta:
        model  = RFQVendor
        fields = '__all__'
        read_only_fields = ('rfq', 'sent_at')


class RFQSerializer(TenantScopedMixin, serializers.ModelSerializer):
    items       = RFQItemSerializer(many=True, required=False)
    rfq_vendors = RFQVendorSerializer(many=True, required=False)
    vendors     = serializers.ListField(
        child=serializers.UUIDField(), required=False, write_only=True
    )
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model  = RFQ
        fields = '__all__'
        read_only_fields = ('rfq_number', 'tenant', 'created_by', 'created_at', 'updated_at')

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by)

    @transaction.atomic
    def create(self, validated_data):
        items_data   = validated_data.pop('items', [])
        vendors_data = validated_data.pop('rfq_vendors', [])
        vendors_ids  = validated_data.pop('vendors', [])
        request      = self.context.get('request')
        if request:
            validated_data['created_by'] = request.user
            if 'tenant' not in validated_data and hasattr(request, 'tenant'):
                validated_data['tenant'] = request.tenant

        rfq = RFQ.objects.create(**validated_data)

        # If items not passed explicitly, auto-carry from indent
        if items_data:
            for item_data in items_data:
                RFQItem.objects.create(rfq=rfq, **item_data)
        elif rfq.indent:
            for indent_item in rfq.indent.items.all():
                RFQItem.objects.create(
                    rfq=rfq,
                    item=indent_item.item,
                    quantity=indent_item.required_qty,
                    uom=indent_item.uom,
                    specifications=indent_item.specifications or '',
                )

        # Vendors can be passed either as rfq_vendors or as list of vendor UUIDs
        if vendors_data:
            for vendor_data in vendors_data:
                RFQVendor.objects.create(rfq=rfq, **vendor_data)
        elif vendors_ids:
            from apps.vendors.models import Vendor
            for v_id in vendors_ids:
                vendor = Vendor.objects.get(id=v_id, tenant=rfq.tenant)
                RFQVendor.objects.create(rfq=rfq, vendor=vendor)

        return rfq

    @transaction.atomic
    def update(self, instance, validated_data):
        items_data   = validated_data.pop('items', None)
        vendors_data = validated_data.pop('rfq_vendors', None)
        if instance.status not in ('DRAFT',):
            raise serializers.ValidationError("RFQ can only be edited in DRAFT status.")

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            for item_data in items_data:
                RFQItem.objects.create(rfq=instance, **item_data)
        if vendors_data is not None:
            instance.rfq_vendors.all().delete()
            for vendor_data in vendors_data:
                RFQVendor.objects.create(rfq=instance, **vendor_data)
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# Vendor Quotation
# ─────────────────────────────────────────────────────────────────────────────

class VendorQuotationItemSerializer(TenantScopedMixin, serializers.ModelSerializer):
    item_code = serializers.CharField(source='rfq_item.item.part_no', read_only=True)
    item_name = serializers.CharField(source='rfq_item.item.name',      read_only=True)
    uom       = serializers.CharField(source='rfq_item.uom',            read_only=True)
    quantity  = serializers.DecimalField(source='qty', max_digits=15, decimal_places=3, read_only=True)

    class Meta:
        model  = VendorQuotationItem
        fields = '__all__'
        read_only_fields = ('quotation', 'tax_amount', 'total_price')


class VendorQuotationSerializer(TenantScopedMixin, serializers.ModelSerializer):
    items       = VendorQuotationItemSerializer(many=True)
    vendor_name = serializers.CharField(source='vendor.name',        read_only=True)
    vendor_code = serializers.CharField(source='vendor.vendor_code', read_only=True)

    class Meta:
        model  = VendorQuotation
        fields = '__all__'
        read_only_fields = (
            'tenant', 'is_selected', 'total_value', 'created_at',
        )

    def validate(self, attrs):
        # Enforce justification when manually marking as SELECTED
        if attrs.get('status') == 'SELECTED' and not attrs.get('selection_justification'):
            # Check if this is L1 — we validate this in the select action instead
            pass
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        quotation  = VendorQuotation.objects.create(**validated_data)

        total = Decimal('0')
        for item_data in items_data:
            qi = VendorQuotationItem.objects.create(quotation=quotation, **item_data)
            total += qi.total_price

        quotation.total_value = total
        quotation.save(update_fields=['total_value'])
        return quotation

    @transaction.atomic
    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            total = Decimal('0')
            for item_data in items_data:
                qi = VendorQuotationItem.objects.create(quotation=instance, **item_data)
                total += qi.total_price
            instance.total_value = total
            instance.save(update_fields=['total_value'])
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# Purchase Order
# ─────────────────────────────────────────────────────────────────────────────

class PurchaseOrderItemSerializer(TenantScopedMixin, serializers.ModelSerializer):
    item_code    = serializers.CharField(source='item.part_no', read_only=True)
    item_name    = serializers.CharField(source='item.name',      read_only=True)
    is_stockable = serializers.BooleanField(source='item.is_stockable', read_only=True)
    pending_qty  = serializers.SerializerMethodField()

    class Meta:
        model  = PurchaseOrderItem
        fields = '__all__'
        read_only_fields = ('po', 'received_qty', 'tax_amount', 'total_price')

    def get_pending_qty(self, obj):
        return obj.pending_qty


class PurchaseOrderSerializer(TenantScopedMixin, serializers.ModelSerializer):
    items            = PurchaseOrderItemSerializer(many=True, required=False)
    vendor           = serializers.PrimaryKeyRelatedField(queryset=Vendor.objects.all(), required=False)
    vendor_name      = serializers.CharField(source='vendor.name',        read_only=True)
    vendor_code      = serializers.CharField(source='vendor.vendor_code', read_only=True)
    created_by_name  = serializers.SerializerMethodField()
    approved_by_name = serializers.SerializerMethodField()

    class Meta:
        model  = PurchaseOrder
        fields = '__all__'
        read_only_fields = (
            'po_number', 'tenant', 'po_date',
            'sub_total', 'tax_amount', 'total_value',
            'approved_by', 'approved_at',
            'created_by', 'created_at', 'updated_at',
        )

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by)

    def get_approved_by_name(self, obj):
        return _user_name(obj.approved_by)

    def validate(self, attrs):
        quotation = attrs.get('quotation')
        vendor = attrs.get('vendor')
        if not quotation and not vendor:
            raise serializers.ValidationError({"vendor": "Vendor is required when no quotation is selected."})
        if quotation:
            if not vendor:
                attrs['vendor'] = quotation.vendor
            if not attrs.get('rfq'):
                attrs['rfq'] = quotation.rfq
        return attrs

    def _recalculate_totals(self, items):
        sub_total = Decimal('0')
        tax_total = Decimal('0')
        for i in items:
            disc   = i.unit_price * i.quantity * (1 - Decimal(str(i.discount_pct)) / 100)
            tax    = round(disc * Decimal(str(i.tax_pct)) / 100, 2)
            sub_total += disc
            tax_total += tax
        return round(sub_total, 2), round(tax_total, 2), round(sub_total + tax_total, 2)

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items', None)
        request    = self.context.get('request')
        if request:
            validated_data['created_by'] = request.user
            if 'tenant' not in validated_data and hasattr(request, 'tenant'):
                validated_data['tenant'] = request.tenant

        quotation = validated_data.get('quotation')
        if quotation:
            if 'tenant' not in validated_data and quotation.tenant:
                validated_data['tenant'] = quotation.tenant
            if 'vendor' not in validated_data:
                validated_data['vendor'] = quotation.vendor
            if 'rfq' not in validated_data:
                validated_data['rfq'] = quotation.rfq

        po = PurchaseOrder.objects.create(**validated_data)
        po_items = []

        if items_data:
            for item_data in items_data:
                pi = PurchaseOrderItem.objects.create(po=po, **item_data)
                po_items.append(pi)
        elif quotation:
            for q_item in quotation.items.select_related('rfq_item__item').all():
                rfq_item = q_item.rfq_item
                item = rfq_item.item
                pi = PurchaseOrderItem.objects.create(
                    po=po,
                    item=item,
                    item_description=rfq_item.specifications or item.description or '',
                    quantity=q_item.qty,
                    uom=rfq_item.uom,
                    unit_price=q_item.unit_price,
                    discount_pct=q_item.discount_pct,
                    tax_group_code='',
                    tax_pct=q_item.tax_pct,
                    tax_amount=q_item.tax_amount,
                    total_price=q_item.total_price,
                    hsn_code=item.hsn_code or '',
                    make=q_item.make or q_item.brand or '',
                    drawing_ref=rfq_item.drawing_ref or '',
                )
                po_items.append(pi)

        sub, tax, total = self._recalculate_totals(po_items)
        po.sub_total   = sub
        po.tax_amount  = tax
        po.total_value = total
        po.save(update_fields=['sub_total', 'tax_amount', 'total_value'])
        return po

    @transaction.atomic
    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        if instance.status not in ('DRAFT', 'PENDING_APPROVAL'):
            raise serializers.ValidationError(
                "PO can only be edited in DRAFT or PENDING_APPROVAL status."
            )
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            po_items = []
            for item_data in items_data:
                pi = PurchaseOrderItem.objects.create(po=instance, **item_data)
                po_items.append(pi)
            sub, tax, total = self._recalculate_totals(po_items)
            instance.sub_total   = sub
            instance.tax_amount  = tax
            instance.total_value = total
            instance.save(update_fields=['sub_total', 'tax_amount', 'total_value'])
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# GRN
# ─────────────────────────────────────────────────────────────────────────────

class GRNItemSerializer(TenantScopedMixin, serializers.ModelSerializer):
    item_code = serializers.CharField(source='item.part_no', read_only=True)
    item_name = serializers.CharField(source='item.name',      read_only=True)
    is_stockable = serializers.BooleanField(source='item.is_stockable', read_only=True)

    class Meta:
        model  = GRNItem
        fields = '__all__'
        read_only_fields = ('grn', 'accepted_qty', 'rejected_qty', 'batch', 'rejection_reason')


class GRNSerializer(TenantScopedMixin, serializers.ModelSerializer):
    items            = GRNItemSerializer(many=True)
    vendor_name      = serializers.CharField(source='vendor.name',        read_only=True)
    vendor_code      = serializers.CharField(source='vendor.vendor_code', read_only=True)
    warehouse_code   = serializers.CharField(source='warehouse.code',     read_only=True, default='')
    po_number        = serializers.CharField(source='po.po_number',       read_only=True, default='')
    received_by_name = serializers.SerializerMethodField()
    inspected_by_name = serializers.SerializerMethodField()
    dc_attachment_url = serializers.SerializerMethodField()

    class Meta:
        model  = GRN
        fields = '__all__'
        read_only_fields = ('grn_number', 'tenant', 'received_by', 'created_at', 'status',
                            'inspected_by', 'inspected_at')

    def get_received_by_name(self, obj):
        return _user_name(obj.received_by)

    def get_inspected_by_name(self, obj):
        return _user_name(obj.inspected_by)

    def validate(self, attrs):
        po, vendor = attrs.get('po'), attrs.get('vendor')
        if po and vendor and po.vendor_id != vendor.pk:
            raise serializers.ValidationError({'vendor': "The vendor does not match the PO's vendor."})
        if po and po.status not in ('APPROVED', 'SENT', 'PARTIALLY_RECEIVED'):
            raise serializers.ValidationError({'po': f"Goods can only be received against an approved PO (this one is {po.status})."})
        return attrs

    def get_dc_attachment_url(self, obj):
        request = self.context.get('request')
        if obj.dc_attachment and request:
            return request.build_absolute_uri(obj.dc_attachment.url)
        return None

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        request    = self.context.get('request')
        if request:
            validated_data['received_by'] = request.user

        grn = GRN.objects.create(**validated_data)
        for item_data in items_data:
            GRNItem.objects.create(grn=grn, **item_data)
        return grn

    @transaction.atomic
    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        if instance.status not in ('DRAFT',):
            raise serializers.ValidationError("GRN items can only be edited in DRAFT status.")

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            instance.items.all().delete()
            for item_data in items_data:
                GRNItem.objects.create(grn=instance, **item_data)
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# Vendor Invoice
# ─────────────────────────────────────────────────────────────────────────────

class VendorInvoiceSerializer(TenantScopedMixin, serializers.ModelSerializer):
    vendor_name      = serializers.CharField(source='vendor.name',        read_only=True)
    vendor_code      = serializers.CharField(source='vendor.vendor_code', read_only=True)
    po_number        = serializers.CharField(source='po.po_number',       read_only=True)
    grn_number       = serializers.CharField(source='grn.grn_number',     read_only=True)
    approved_by_name = serializers.SerializerMethodField()
    attachment_url   = serializers.SerializerMethodField()

    class Meta:
        model  = VendorInvoice
        fields = '__all__'
        read_only_fields = (
            'tenant', 'match_status', 'mismatch_notes',
            'approved_by', 'due_date', 'created_at', 'debit_note_amount',
        )

    net_payable = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)

    def get_approved_by_name(self, obj):
        return _user_name(obj.approved_by)

    def get_attachment_url(self, obj):
        request = self.context.get('request')
        if obj.attachment and request:
            return request.build_absolute_uri(obj.attachment.url)
        return None

# ─────────────────────────────────────────────────────────────────────────────
# Vendor Debit Note (ERP1010)
# ─────────────────────────────────────────────────────────────────────────────

class VendorDebitNoteSerializer(TenantScopedMixin, serializers.ModelSerializer):
    vendor_name     = serializers.CharField(source='vendor.name', read_only=True)
    grn_number      = serializers.CharField(source='grn.grn_number', read_only=True, default='')
    part_no         = serializers.CharField(source='grn_item.item.part_no', read_only=True, default='')
    invoice_number  = serializers.CharField(source='adjusted_invoice.invoice_number', read_only=True, default='')
    reason_display  = serializers.CharField(source='get_reason_display', read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model  = VendorDebitNote
        fields = '__all__'
        read_only_fields = ('tenant', 'note_number', 'tax_amount', 'total_amount', 'status', 'adjusted_invoice',
                            'goods_returned', 'created_by', 'created_at', 'grn_item')

    def get_created_by_name(self, obj):
        return _user_name(obj.created_by)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Amount must be more than zero.")
        return value
