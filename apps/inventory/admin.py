# apps/inventory/admin.py

from django.contrib import admin
from .models import (
    ItemMaster, Warehouse, StorageLocation,
    StockBatch, StockLedger,
    MaterialIssueSlip, MaterialIssueSlipItem,
    BarcodeLabel, StockReservation,
)


@admin.register(ItemMaster)
class ItemMasterAdmin(admin.ModelAdmin):
    list_display = ('item_code', 'name', 'item_type', 'category', 'uom', 'standard_cost', 'valuation_method', 'tenant')
    list_filter = ('item_type', 'valuation_method', 'category', 'tenant')
    search_fields = ('item_code', 'name', 'category', 'sub_category', 'hsn_code', 'description')
    readonly_fields = ('item_code',)


class StorageLocationInline(admin.TabularInline):
    model = StorageLocation
    extra = 1
    fields = ('zone', 'rack', 'shelf', 'bin_code', 'capacity', 'is_active')
    readonly_fields = ('bin_code',)


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'is_active', 'tenant')
    list_filter = ('is_active', 'tenant')
    search_fields = ('code', 'name', 'address')
    inlines = [StorageLocationInline]


@admin.register(StorageLocation)
class StorageLocationAdmin(admin.ModelAdmin):
    list_display = ('bin_code', 'warehouse', 'zone', 'rack', 'shelf', 'capacity', 'is_active')
    list_filter = ('is_active', 'warehouse')
    search_fields = ('bin_code', 'warehouse__code', 'warehouse__name')
    readonly_fields = ('bin_code',)


@admin.register(StockBatch)
class StockBatchAdmin(admin.ModelAdmin):
    list_display = ('batch_number', 'item', 'warehouse', 'storage_location', 'quantity_on_hand', 'quantity_reserved', 'qc_status', 'unit_cost', 'received_date', 'tenant')
    list_filter = ('qc_status', 'warehouse', 'tenant', 'received_date')
    search_fields = ('batch_number', 'item__item_code', 'item__name')
    readonly_fields = ('received_date',)


@admin.register(StockLedger)
class StockLedgerAdmin(admin.ModelAdmin):
    list_display = ('id', 'item', 'batch', 'warehouse', 'transaction_type', 'qty_in', 'qty_out', 'balance_after', 'unit_cost', 'created_at')
    list_filter = ('transaction_type', 'warehouse', 'created_at')
    search_fields = ('item__item_code', 'item__name', 'batch__batch_number', 'reference_type', 'remarks')
    readonly_fields = ('created_at',)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class MaterialIssueSlipItemInline(admin.TabularInline):
    model = MaterialIssueSlipItem
    extra = 1
    fields = ('item', 'batch', 'storage_location', 'requested_qty', 'issued_qty', 'uom')


@admin.register(MaterialIssueSlip)
class MaterialIssueSlipAdmin(admin.ModelAdmin):
    list_display = ('slip_number', 'project', 'production_order', 'status', 'issued_by', 'issued_at', 'total_cost', 'tenant')
    list_filter = ('status', 'tenant', 'issued_at')
    search_fields = ('slip_number', 'project__project_number', 'remarks')
    readonly_fields = ('slip_number', 'issued_at')
    inlines = [MaterialIssueSlipItemInline]


@admin.register(BarcodeLabel)
class BarcodeLabelAdmin(admin.ModelAdmin):
    list_display = ('barcode_data', 'label_type', 'item', 'batch', 'reference_id', 'generated_at', 'printed_at')
    list_filter = ('label_type', 'generated_at', 'printed_at')
    search_fields = ('barcode_data', 'item__item_code', 'item__name', 'batch__batch_number')
    readonly_fields = ('generated_at',)


@admin.register(StockReservation)
class StockReservationAdmin(admin.ModelAdmin):
    list_display = ('id', 'project', 'item', 'warehouse', 'requested_qty', 'approved_qty', 'issued_qty', 'status', 'required_by_date', 'tenant')
    list_filter = ('status', 'warehouse', 'tenant', 'required_by_date')
    search_fields = ('project__project_number', 'item__item_code', 'item__name', 'notes')
    readonly_fields = ('created_at', 'updated_at')
