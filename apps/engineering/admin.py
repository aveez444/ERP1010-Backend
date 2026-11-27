from django.contrib import admin

from .models import BOM, BOMLine, BOMOperation, ManufacturingSettings, ProcessType, WorkCentre


@admin.register(WorkCentre)
class WorkCentreAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'wc_type', 'hourly_rate', 'machine_count', 'shifts_per_day', 'is_active', 'tenant')
    list_filter = ('wc_type', 'is_active', 'tenant')
    search_fields = ('code', 'name')


@admin.register(ProcessType)
class ProcessTypeAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'sort_order', 'is_active', 'tenant')
    list_filter = ('is_active', 'tenant')
    search_fields = ('code', 'name')


class BOMLineInline(admin.TabularInline):
    model = BOMLine
    extra = 0
    raw_id_fields = ('component',)


class BOMOperationInline(admin.TabularInline):
    model = BOMOperation
    extra = 0
    raw_id_fields = ('default_vendor',)


@admin.register(BOM)
class BOMAdmin(admin.ModelAdmin):
    list_display = ('item', 'revision', 'status', 'quantity', 'activated_at', 'tenant')
    list_filter = ('status', 'tenant')
    search_fields = ('item__part_no', 'item__name')
    raw_id_fields = ('item',)
    inlines = [BOMLineInline, BOMOperationInline]
    readonly_fields = ('activated_by', 'activated_at', 'created_by', 'created_at', 'updated_at')


@admin.register(ManufacturingSettings)
class ManufacturingSettingsAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'overhead_percent', 'updated_at')
