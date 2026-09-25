# apps/qc/admin.py

from django.contrib import admin
from .models import (
    InspectionPlan, InspectionParameter,
    QCInspectionOrder, QCResult, QCAttachment,
    NCR,
)


class InspectionParameterInline(admin.TabularInline):
    model = InspectionParameter
    extra = 1
    fields = ('parameter_name', 'parameter_type', 'acceptance_criteria', 'measurement_unit', 'min_value', 'max_value', 'is_mandatory', 'sequence')


@admin.register(InspectionPlan)
class InspectionPlanAdmin(admin.ModelAdmin):
    list_display = ('id', 'item', 'item_category', 'qc_type', 'sampling_type', 'aql_level', 'is_active', 'tenant')
    list_filter = ('qc_type', 'sampling_type', 'is_active', 'tenant')
    search_fields = ('item__item_code', 'item__name', 'item_category')
    inlines = [InspectionParameterInline]


@admin.register(InspectionParameter)
class InspectionParameterAdmin(admin.ModelAdmin):
    list_display = ('parameter_name', 'plan', 'parameter_type', 'measurement_unit', 'min_value', 'max_value', 'is_mandatory', 'sequence')
    list_filter = ('parameter_type', 'is_mandatory')
    search_fields = ('parameter_name', 'plan__item__item_code', 'plan__item_category')


class QCResultInline(admin.TabularInline):
    model = QCResult
    extra = 0
    fields = ('parameter', 'measured_value', 'status', 'remarks')


class QCAttachmentInline(admin.TabularInline):
    model = QCAttachment
    extra = 0
    fields = ('file', 'description', 'uploaded_at')
    readonly_fields = ('uploaded_at',)


@admin.register(QCInspectionOrder)
class QCInspectionOrderAdmin(admin.ModelAdmin):
    list_display = (
        'qc_number', 'qc_type', 'item', 'status', 'outcome',
        'sample_qty', 'passed_qty', 'failed_qty',
        'inspector', 'reference_type', 'created_at', 'tenant',
    )
    list_filter = ('qc_type', 'status', 'outcome', 'tenant', 'created_at')
    search_fields = ('qc_number', 'item__item_code', 'item__name', 'remarks')
    readonly_fields = ('qc_number', 'created_at', 'completed_at')
    inlines = [QCResultInline, QCAttachmentInline]


@admin.register(QCResult)
class QCResultAdmin(admin.ModelAdmin):
    list_display = ('inspection_order', 'parameter', 'measured_value', 'status', 'remarks')
    list_filter = ('status',)
    search_fields = ('inspection_order__qc_number', 'parameter__parameter_name')


@admin.register(QCAttachment)
class QCAttachmentAdmin(admin.ModelAdmin):
    list_display = ('inspection_order', 'file', 'description', 'uploaded_at')
    list_filter = ('uploaded_at',)
    search_fields = ('inspection_order__qc_number', 'description')
    readonly_fields = ('uploaded_at',)


@admin.register(NCR)
class NCRAdmin(admin.ModelAdmin):
    list_display = ('ncr_number', 'inspection_order', 'disposition', 'status', 'raised_by', 'created_at', 'tenant')
    list_filter = ('disposition', 'status', 'tenant', 'created_at')
    search_fields = ('ncr_number', 'description', 'root_cause', 'corrective_action')
    readonly_fields = ('ncr_number', 'created_at')
