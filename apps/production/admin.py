from django.contrib import admin

from .models import MaterialMovement, ProductionLog, ProductionReceipt, WOMaterial, WOOperation, WorkOrder


class WOMaterialInline(admin.TabularInline):
    model = WOMaterial
    extra = 0
    fields = ['item', 'qty_per_piece', 'required_qty', 'issued_qty', 'consumed_qty', 'returned_qty', 'written_off_qty']
    readonly_fields = fields
    can_delete = False


class WOOperationInline(admin.TabularInline):
    model = WOOperation
    extra = 0
    fields = ['sequence', 'name', 'mode', 'work_centre', 'vendor', 'good_qty', 'reject_qty', 'actual_minutes', 'actual_cost']
    readonly_fields = fields
    can_delete = False


@admin.register(WorkOrder)
class WorkOrderAdmin(admin.ModelAdmin):
    list_display = ['wo_number', 'tenant', 'item', 'quantity', 'completed_qty', 'status', 'planned_end']
    list_filter = ['status', 'tenant']
    search_fields = ['wo_number', 'item__part_no']
    inlines = [WOMaterialInline, WOOperationInline]


@admin.register(ProductionLog)
class ProductionLogAdmin(admin.ModelAdmin):
    list_display = ['log_date', 'shift', 'work_order', 'operation', 'operator', 'minutes', 'good_qty', 'reject_qty']
    list_filter = ['shift', 'tenant']


@admin.register(ProductionReceipt)
class ProductionReceiptAdmin(admin.ModelAdmin):
    list_display = ['receipt_number', 'work_order', 'receipt_date', 'good_qty', 'scrap_qty', 'unit_cost']


@admin.register(MaterialMovement)
class MaterialMovementAdmin(admin.ModelAdmin):
    list_display = ['doc_no', 'work_order', 'kind', 'posted_on']
