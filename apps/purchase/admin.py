# apps/purchase/admin.py

from django.contrib import admin
from .models import (
    PurchaseIndent, PurchaseIndentItem,
    RFQ, RFQItem, RFQVendor,
    VendorQuotation, VendorQuotationItem,
    PurchaseOrder, PurchaseOrderItem,
    GRN, GRNItem,
    VendorInvoice,
)


class PurchaseIndentItemInline(admin.TabularInline):
    model = PurchaseIndentItem
    extra = 1
    fields = ('item', 'required_qty', 'fulfilled_qty', 'uom', 'required_by_date', 'status', 'specifications')


@admin.register(PurchaseIndent)
class PurchaseIndentAdmin(admin.ModelAdmin):
    list_display = ('indent_number', 'indent_type', 'department', 'project', 'status', 'raised_by', 'approved_by', 'created_at', 'tenant')
    list_filter = ('status', 'indent_type', 'tenant', 'created_at')
    search_fields = ('indent_number', 'department', 'notes', 'project__project_number')
    readonly_fields = ('indent_number', 'created_at', 'updated_at', 'approved_at')
    inlines = [PurchaseIndentItemInline]


class RFQItemInline(admin.TabularInline):
    model = RFQItem
    extra = 1
    fields = ('item', 'quantity', 'uom', 'specifications', 'drawing_ref')


class RFQVendorInline(admin.TabularInline):
    model = RFQVendor
    extra = 1
    fields = ('vendor', 'sent_at', 'response_deadline', 'status')


@admin.register(RFQ)
class RFQAdmin(admin.ModelAdmin):
    list_display = ('rfq_number', 'indent', 'status', 'created_by', 'required_delivery_date', 'created_at', 'tenant')
    list_filter = ('status', 'tenant', 'created_at')
    search_fields = ('rfq_number', 'indent__indent_number', 'notes')
    readonly_fields = ('rfq_number', 'created_at', 'updated_at')
    inlines = [RFQItemInline, RFQVendorInline]


class VendorQuotationItemInline(admin.TabularInline):
    model = VendorQuotationItem
    extra = 0
    fields = ('rfq_item', 'unit_price', 'qty', 'discount_pct', 'tax_pct', 'tax_amount', 'total_price', 'delivery_days', 'brand', 'make')
    readonly_fields = ('tax_amount', 'total_price')


@admin.register(VendorQuotation)
class VendorQuotationAdmin(admin.ModelAdmin):
    list_display = ('quote_number', 'rfq', 'vendor', 'quote_date', 'total_value', 'status', 'is_selected', 'created_at', 'tenant')
    list_filter = ('status', 'is_selected', 'tenant', 'created_at')
    search_fields = ('quote_number', 'rfq__rfq_number', 'vendor__name', 'vendor__vendor_code')
    readonly_fields = ('total_value', 'created_at')
    inlines = [VendorQuotationItemInline]


class PurchaseOrderItemInline(admin.TabularInline):
    model = PurchaseOrderItem
    extra = 0
    fields = ('item', 'quantity', 'received_qty', 'uom', 'unit_price', 'discount_pct', 'tax_pct', 'tax_amount', 'total_price', 'make')
    readonly_fields = ('tax_amount', 'total_price')


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ('po_number', 'vendor', 'project', 'status', 'po_date', 'delivery_date', 'sub_total', 'tax_amount', 'total_value', 'approved_by', 'tenant')
    list_filter = ('status', 'tenant', 'po_date')
    search_fields = ('po_number', 'vendor__name', 'vendor__vendor_code', 'project__project_number', 'notes')
    readonly_fields = ('po_number', 'po_date', 'sub_total', 'tax_amount', 'total_value', 'approved_at', 'created_at', 'updated_at')
    inlines = [PurchaseOrderItemInline]


class GRNItemInline(admin.TabularInline):
    model = GRNItem
    extra = 0
    fields = ('item', 'po_item', 'received_qty', 'accepted_qty', 'rejected_qty', 'uom', 'batch_number', 'storage_location', 'unit_cost')


@admin.register(GRN)
class GRNAdmin(admin.ModelAdmin):
    list_display = ('grn_number', 'po', 'vendor', 'warehouse', 'status', 'received_date', 'dc_number', 'received_by', 'tenant')
    list_filter = ('status', 'tenant', 'received_date', 'warehouse')
    search_fields = ('grn_number', 'po__po_number', 'vendor__name', 'dc_number', 'remarks')
    readonly_fields = ('grn_number', 'created_at')
    inlines = [GRNItemInline]


@admin.register(VendorInvoice)
class VendorInvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'vendor', 'po', 'grn', 'invoice_date', 'due_date', 'total_amount', 'match_status', 'payment_status', 'approved_by', 'tenant')
    list_filter = ('match_status', 'payment_status', 'tenant', 'invoice_date')
    search_fields = ('invoice_number', 'vendor__name', 'po__po_number', 'grn__grn_number', 'mismatch_notes')
    readonly_fields = ('created_at',)
