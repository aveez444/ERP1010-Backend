from django.contrib import admin

from .models import ChallanLine, JobWorkChallan, JobWorkOrder, JobWorkReceipt, JobWorkSettings, ReceiptLine


class ChallanLineInline(admin.TabularInline):
    model = ChallanLine
    extra = 0
    readonly_fields = ['item', 'batch', 'quantity', 'rate', 'value', 'returned_good', 'returned_rejected',
                       'returned_unprocessed', 'lost']
    can_delete = False


class ReceiptLineInline(admin.TabularInline):
    model = ReceiptLine
    extra = 0
    readonly_fields = ['challan_line', 'good_qty', 'jw_reject_qty', 'material_reject_qty', 'loss_qty', 'unprocessed_qty',
                       'output_batch', 'output_rate', 'charge', 'debit_note']
    can_delete = False


@admin.register(JobWorkSettings)
class JobWorkSettingsAdmin(admin.ModelAdmin):
    list_display = ['tenant', 'alert_days', 'input_limit_days', 'itc04_frequency']


@admin.register(JobWorkOrder)
class JobWorkOrderAdmin(admin.ModelAdmin):
    list_display = ['jwo_number', 'tenant', 'vendor', 'input_item', 'output_item', 'quantity', 'rate', 'status']
    list_filter = ['status', 'tenant']
    search_fields = ['jwo_number', 'vendor__name']


@admin.register(JobWorkChallan)
class JobWorkChallanAdmin(admin.ModelAdmin):
    list_display = ['challan_number', 'tenant', 'vendor', 'challan_date', 'goods_kind', 'status']
    list_filter = ['status', 'goods_kind', 'tenant']
    search_fields = ['challan_number', 'vendor__name']
    inlines = [ChallanLineInline]


@admin.register(JobWorkReceipt)
class JobWorkReceiptAdmin(admin.ModelAdmin):
    list_display = ['receipt_number', 'tenant', 'vendor', 'receipt_date', 'charge_amount', 'bill']
    search_fields = ['receipt_number', 'vendor__name']
    inlines = [ReceiptLineInline]
