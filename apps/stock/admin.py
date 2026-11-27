from django.contrib import admin

from .models import Batch, StockBalance, StockDocument, StockDocumentLine, StockMovement, Warehouse


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'kind', 'vendor', 'is_default', 'is_active', 'tenant')
    list_filter = ('kind', 'is_active', 'tenant')
    search_fields = ('code', 'name')


@admin.register(Batch)
class BatchAdmin(admin.ModelAdmin):
    list_display = ('batch_no', 'heat_no', 'item', 'supplier', 'source', 'received_on', 'tenant')
    list_filter = ('source', 'tenant')
    search_fields = ('batch_no', 'heat_no', 'item__part_no')
    raw_id_fields = ('item', 'supplier')
    filter_horizontal = ('parents',)


@admin.register(StockBalance)
class StockBalanceAdmin(admin.ModelAdmin):
    list_display = ('item', 'warehouse', 'batch', 'quantity', 'tenant')
    list_filter = ('warehouse__kind', 'tenant')
    search_fields = ('item__part_no',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ('posted_at', 'movement_type', 'item', 'warehouse', 'batch', 'quantity', 'rate', 'value', 'reference_no')
    list_filter = ('movement_type', 'warehouse__kind', 'tenant')
    search_fields = ('item__part_no', 'reference_no', 'batch__batch_no')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class StockDocumentLineInline(admin.TabularInline):
    model = StockDocumentLine
    extra = 0
    can_delete = False


@admin.register(StockDocument)
class StockDocumentAdmin(admin.ModelAdmin):
    list_display = ('doc_no', 'doc_type', 'doc_date', 'from_warehouse', 'to_warehouse', 'tenant')
    list_filter = ('doc_type', 'tenant')
    inlines = [StockDocumentLineInline]
