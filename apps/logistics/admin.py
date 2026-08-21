# apps/logistics/admin.py

from django.contrib import admin
from django.utils.html import format_html
from django.urls import reverse
from .models import (
    SalesInvoice,
    SalesInvoiceLineItem,
    PackagingSlip,
    PackagingItem,
    DeliveryChallan,
    BackOrder,
    BackOrderLineItem,
)
from .einvoice_models import TenantGSPConfig, EInvoiceRecord


# ─────────────────────────────────────────────────────────────────────────────
# SalesInvoice Admin
# ─────────────────────────────────────────────────────────────────────────────

@admin.register(SalesInvoice)
class SalesInvoiceAdmin(admin.ModelAdmin):
    list_display = [
        'invoice_number', 
        'order_link', 
        'back_order_link',
        'grand_total', 
        'status', 
        'invoice_date',
        'created_at'
    ]
    list_filter = ['status', 'invoice_date', 'created_at']
    search_fields = ['invoice_number', 'order__order_number', 'po_number']
    readonly_fields = ['invoice_number', 'created_at', 'updated_at']
    fieldsets = (
        ('Invoice Information', {
            'fields': (
                'invoice_number',
                'order',
                'back_order',
                'status',
            )
        }),
        ('Step 1: Invoice Details', {
            'fields': (
                'po_number',
                'po_date',
                'invoice_date',
                'amd_number',
                'amd_date',
                'location',
                'invoice_type',
            )
        }),
        ('Step 2: Address Snapshots', {
            'fields': (
                'bill_to',
                'ship_to',
                'contact_name',
                'contact_number',
                'contact_email',
                'consignee_gst',
                'consignor_gst',
                'state_code',
            )
        }),
        ('Step 3: Logistics Details', {
            'fields': (
                'date_of_removal',
                'time_of_removal',
                'mode_of_transport',
                'transporter',
                'vehicle_number',
                'lr_number',
            )
        }),
        ('Financial', {
            'fields': (
                'payment_due_date',
                'net_amount',
                'tax_amount',
                'grand_total',
            )
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    def order_link(self, obj):
        if obj.order:
            url = reverse('admin:orders_order_change', args=[obj.order.id])
            return format_html('<a href="{}">{}</a>', url, obj.order.order_number)
        return '-'
    order_link.short_description = 'Order'
    
    def back_order_link(self, obj):
        if obj.back_order:
            url = reverse('admin:logistics_backorder_change', args=[obj.back_order.id])
            return format_html('<a href="{}">{}</a>', url, obj.back_order.back_order_number)
        return '-'
    back_order_link.short_description = 'Back Order'


# ─────────────────────────────────────────────────────────────────────────────
# SalesInvoiceLineItem Admin (Inline)
# ─────────────────────────────────────────────────────────────────────────────

class SalesInvoiceLineItemInline(admin.TabularInline):
    model = SalesInvoiceLineItem
    extra = 1
    fields = [
        'oa_line_item',
        'job_code',
        'customer_part_no',
        'part_no',
        'description',
        'quantity',
        'unit',
        'unit_price',
        'tax_percent',
        'tax_amount',
        'total',
    ]
    readonly_fields = ['total', 'tax_amount']


@admin.register(SalesInvoiceLineItem)
class SalesInvoiceLineItemAdmin(admin.ModelAdmin):
    list_display = [
        'description',
        'invoice_link',
        'quantity',
        'unit_price',
        'tax_percent',
        'total',
        'oa_line_item_link'
    ]
    list_filter = ['invoice__status']
    search_fields = ['description', 'part_no', 'customer_part_no', 'job_code']
    readonly_fields = ['total', 'tax_amount']
    
    def invoice_link(self, obj):
        url = reverse('admin:logistics_salesinvoice_change', args=[obj.invoice.id])
        return format_html('<a href="{}">{}</a>', url, obj.invoice.invoice_number)
    invoice_link.short_description = 'Invoice'
    
    def oa_line_item_link(self, obj):
        if obj.oa_line_item:
            url = reverse('admin:orders_oalineitem_change', args=[obj.oa_line_item.id])
            return format_html('<a href="{}">OA Line {}</a>', url, obj.oa_line_item.id)
        return '-'
    oa_line_item_link.short_description = 'OA Line Item'


# ─────────────────────────────────────────────────────────────────────────────
# PackagingSlip Admin
# ─────────────────────────────────────────────────────────────────────────────

@admin.register(PackagingSlip)
class PackagingSlipAdmin(admin.ModelAdmin):
    list_display = [
        'packing_list_number',
        'invoice_link',
        'no_of_packages',
        'consignee_name',
        'created_at'
    ]
    search_fields = ['packing_list_number', 'invoice__invoice_number', 'consignee_name']
    readonly_fields = ['packing_list_number', 'created_at']
    
    def invoice_link(self, obj):
        url = reverse('admin:logistics_salesinvoice_change', args=[obj.invoice.id])
        return format_html('<a href="{}">{}</a>', url, obj.invoice.invoice_number)
    invoice_link.short_description = 'Invoice'


# ─────────────────────────────────────────────────────────────────────────────
# PackagingItem Admin (Inline)
# ─────────────────────────────────────────────────────────────────────────────

class PackagingItemInline(admin.TabularInline):
    model = PackagingItem
    extra = 1
    fields = [
        'serial_number',
        'unit',
        'packaging_type',
        'packaging_case_no',
        'packaging_dimension',
        'dimension_metric',
        'net_weight',
        'net_weight_metric',
        'gross_weight',
        'gross_weight_metric',
        'packing_list_number',
        'description',
    ]
    ordering = ['serial_number']


@admin.register(PackagingItem)
class PackagingItemAdmin(admin.ModelAdmin):
    list_display = [
        'serial_number',
        'packaging_slip_link',
        'packaging_type',
        'packaging_case_no',
        'net_weight',
        'gross_weight'
    ]
    list_filter = ['packaging_type']
    search_fields = ['packaging_case_no', 'packing_list_number', 'description']
    
    def packaging_slip_link(self, obj):
        url = reverse('admin:logistics_packagingslip_change', args=[obj.packaging_slip.id])
        return format_html('<a href="{}">{}</a>', url, obj.packaging_slip.packing_list_number)
    packaging_slip_link.short_description = 'Packaging Slip'


# ─────────────────────────────────────────────────────────────────────────────
# DeliveryChallan Admin
# ─────────────────────────────────────────────────────────────────────────────

@admin.register(DeliveryChallan)
class DeliveryChallanAdmin(admin.ModelAdmin):
    list_display = [
        'challan_number',
        'invoice_link',
        'challan_date',
        'remark',
        'created_at'
    ]
    list_filter = ['challan_date', 'created_at']
    search_fields = ['challan_number', 'invoice__invoice_number']
    readonly_fields = ['challan_number', 'created_at']
    fieldsets = (
        (None, {
            'fields': (
                'challan_number',
                'invoice',
                'challan_date',
                'remark',
            )
        }),
        ('Addresses', {
            'fields': ('bill_to', 'ship_to'),
            'classes': ('collapse',)
        }),
        ('Timestamps', {
            'fields': ('created_at',),
            'classes': ('collapse',)
        }),
    )
    
    def invoice_link(self, obj):
        url = reverse('admin:logistics_salesinvoice_change', args=[obj.invoice.id])
        return format_html('<a href="{}">{}</a>', url, obj.invoice.invoice_number)
    invoice_link.short_description = 'Invoice'


# ─────────────────────────────────────────────────────────────────────────────
# BackOrder Admin
# ─────────────────────────────────────────────────────────────────────────────

@admin.register(BackOrder)
class BackOrderAdmin(admin.ModelAdmin):
    list_display = [
        'back_order_number',
        'order_link',
        'status',
        'expected_dispatch_date',
        'tracking_status',
        'created_at'
    ]
    list_filter = ['status', 'tracking_status', 'created_at', 'expected_dispatch_date']
    search_fields = [
        'back_order_number',
        'order__order_number',
        'tracking_remark',
        'current_location'
    ]
    readonly_fields = ['back_order_number', 'created_at', 'updated_at']
    fieldsets = (
        ('Back Order Information', {
            'fields': (
                'back_order_number',
                'order',
                'status',
                'reason',
            )
        }),
        ('Dispatch Planning', {
            'fields': ('expected_dispatch_date',)
        }),
        ('Tracking Information', {
            'fields': (
                'tracking_status',
                'etd',
                'current_location',
                'tracking_remark',
            ),
            'classes': ('collapse',)
        }),
        ('Timestamps', {
            'fields': ('created_at', 'updated_at'),
            'classes': ('collapse',)
        }),
    )
    
    def order_link(self, obj):
        if obj.order:
            url = reverse('admin:orders_order_change', args=[obj.order.id])
            return format_html('<a href="{}">{}</a>', url, obj.order.order_number)
        return '-'
    order_link.short_description = 'Order'


# ─────────────────────────────────────────────────────────────────────────────
# BackOrderLineItem Admin (Inline)
# ─────────────────────────────────────────────────────────────────────────────

class BackOrderLineItemInline(admin.TabularInline):
    model = BackOrderLineItem
    extra = 1
    fields = [
        'oa_line_item',
        'job_code',
        'customer_part_no',
        'part_no',
        'description',
        'quantity_dispatching',
        'unit',
        'unit_price',
    ]
    readonly_fields = ['job_code', 'customer_part_no', 'part_no', 'description', 'unit', 'unit_price']


@admin.register(BackOrderLineItem)
class BackOrderLineItemAdmin(admin.ModelAdmin):
    list_display = [
        'description',
        'back_order_link',
        'quantity_dispatching',
        'unit',
        'oa_line_item_link'
    ]
    list_filter = ['back_order__status']
    search_fields = ['description', 'part_no', 'customer_part_no', 'job_code']
    
    def back_order_link(self, obj):
        url = reverse('admin:logistics_backorder_change', args=[obj.back_order.id])
        return format_html('<a href="{}">{}</a>', url, obj.back_order.back_order_number)
    back_order_link.short_description = 'Back Order'
    
    def oa_line_item_link(self, obj):
        if obj.oa_line_item:
            url = reverse('admin:orders_oalineitem_change', args=[obj.oa_line_item.id])
            return format_html('<a href="{}">OA Line {}</a>', url, obj.oa_line_item.id)
        return '-'
    oa_line_item_link.short_description = 'OA Line Item'


# ─────────────────────────────────────────────────────────────────────────────
# E-Invoice Admin (already present)
# ─────────────────────────────────────────────────────────────────────────────

@admin.register(TenantGSPConfig)
class TenantGSPConfigAdmin(admin.ModelAdmin):
    list_display = ['tenant', 'gsp_provider', 'gstin', 'is_active']

@admin.register(EInvoiceRecord)
class EInvoiceRecordAdmin(admin.ModelAdmin):
    list_display = ['invoice', 'irn', 'status', 'ack_date']
    readonly_fields = [
        'irn', 
        'ack_no', 
        'ack_date', 
        'signed_qr_data',
        'request_payload', 
        'raw_response'
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Register Inline Models with their parent models
# ─────────────────────────────────────────────────────────────────────────────

# Add inlines to parent admin classes
SalesInvoiceAdmin.inlines = [SalesInvoiceLineItemInline]
PackagingSlipAdmin.inlines = [PackagingItemInline]
BackOrderAdmin.inlines = [BackOrderLineItemInline]