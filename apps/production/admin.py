from django.contrib import admin

from .models import (
    WorkCenter,
    RoutingTemplate,
    RoutingStep,
    ProductionBatch,
    ProductionOrder,
    ProductionOperation,
    OperationLogEntry,
    ProductionHold,
    ProductionDocument,
    FATDetails,
    FATPunchListItem,
)


@admin.register(WorkCenter)
class WorkCenterAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'department', 'is_active')
    search_fields = ('code', 'name')


class RoutingStepInline(admin.TabularInline):
    model = RoutingStep
    extra = 1


@admin.register(RoutingTemplate)
class RoutingTemplateAdmin(admin.ModelAdmin):
    list_display = ('name', 'item', 'item_category', 'is_active')
    inlines = [RoutingStepInline]


@admin.register(ProductionBatch)
class ProductionBatchAdmin(admin.ModelAdmin):
    list_display = ('batch_number', 'project', 'item', 'total_quantity', 'created_at')
    search_fields = ('batch_number',)


class ProductionOperationInline(admin.TabularInline):
    model = ProductionOperation
    extra = 0
    fields = ('sequence', 'name', 'work_center', 'status', 'planned_hours', 'actual_hours')


@admin.register(ProductionOrder)
class ProductionOrderAdmin(admin.ModelAdmin):
    list_display = ('production_order_number', 'project', 'item', 'status', 'unit_serial', 'created_at')
    list_filter = ('status',)
    search_fields = ('production_order_number', 'unit_serial')
    inlines = [ProductionOperationInline]


@admin.register(ProductionOperation)
class ProductionOperationAdmin(admin.ModelAdmin):
    list_display = ('production_order', 'sequence', 'name', 'work_center', 'status', 'actual_hours')
    list_filter = ('status', 'work_center')


@admin.register(OperationLogEntry)
class OperationLogEntryAdmin(admin.ModelAdmin):
    list_display = ('operation', 'date', 'logged_by', 'hours_logged', 'qty_completed_today')
    list_filter = ('date',)


@admin.register(ProductionHold)
class ProductionHoldAdmin(admin.ModelAdmin):
    list_display = ('operation', 'reason', 'raised_by', 'raised_at', 'resolved_at')
    list_filter = ('reason',)


@admin.register(ProductionDocument)
class ProductionDocumentAdmin(admin.ModelAdmin):
    list_display = ('doc_type', 'production_order', 'operation', 'uploaded_by', 'uploaded_at')
    list_filter = ('doc_type',)


@admin.register(FATDetails)
class FATDetailsAdmin(admin.ModelAdmin):
    list_display = ('production_order', 'scheduled_date', 'actual_date', 'result')


@admin.register(FATPunchListItem)
class FATPunchListItemAdmin(admin.ModelAdmin):
    list_display = ('fat', 'severity', 'raised_at', 'resolved_at')
    list_filter = ('severity',)