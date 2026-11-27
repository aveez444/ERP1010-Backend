from django.contrib import admin

from .models import (GRN, GRNItem, PurchaseIndent, PurchaseIndentItem, PurchaseOrder, PurchaseOrderItem, RFQ,
                     VendorDebitNote, VendorInvoice, VendorQuotation)


class IndentItemInline(admin.TabularInline):
    model = PurchaseIndentItem
    extra = 0
    raw_id_fields = ('item',)


@admin.register(PurchaseIndent)
class PurchaseIndentAdmin(admin.ModelAdmin):
    list_display = ('indent_number', 'indent_type', 'department', 'status', 'created_at', 'tenant')
    list_filter = ('status', 'tenant')
    inlines = [IndentItemInline]


@admin.register(RFQ)
class RFQAdmin(admin.ModelAdmin):
    list_display = ('rfq_number', 'status', 'created_at', 'tenant')
    list_filter = ('status', 'tenant')


@admin.register(VendorQuotation)
class VendorQuotationAdmin(admin.ModelAdmin):
    list_display = ('rfq', 'vendor', 'total_value', 'status', 'tenant')


class POItemInline(admin.TabularInline):
    model = PurchaseOrderItem
    extra = 0
    raw_id_fields = ('item',)


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ('po_number', 'vendor', 'po_date', 'total_value', 'status', 'tenant')
    list_filter = ('status', 'tenant')
    search_fields = ('po_number', 'vendor__name')
    inlines = [POItemInline]


class GRNItemInline(admin.TabularInline):
    model = GRNItem
    extra = 0
    raw_id_fields = ('item', 'po_item', 'batch')


@admin.register(GRN)
class GRNAdmin(admin.ModelAdmin):
    list_display = ('grn_number', 'vendor', 'po', 'received_date', 'status', 'tenant')
    list_filter = ('status', 'tenant')
    search_fields = ('grn_number', 'vendor__name', 'dc_number')
    inlines = [GRNItemInline]


@admin.register(VendorInvoice)
class VendorInvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'vendor', 'invoice_date', 'total_amount', 'debit_note_amount', 'match_status',
                    'payment_status', 'tenant')
    list_filter = ('match_status', 'payment_status', 'tenant')


@admin.register(VendorDebitNote)
class VendorDebitNoteAdmin(admin.ModelAdmin):
    list_display = ('note_number', 'vendor', 'reason', 'total_amount', 'status', 'goods_returned', 'tenant')
    list_filter = ('reason', 'status', 'tenant')
