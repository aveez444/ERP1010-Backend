# apps/field_service/admin.py

from django.contrib import admin
from .models import (
    EngineerProfile,
    ServiceContract,
    ServiceTicket,
    ServiceVisit,
    ServiceVisitInstrument,
    ServiceVisitSpare,
    ServiceDocument,
    ServiceVisitPhoto,
)


@admin.register(EngineerProfile)
class EngineerProfileAdmin(admin.ModelAdmin):
    list_display = (
        'employee_code',
        'user',
        'primary_region',
        'skill_level',
        'base_daily_rate',
        'region_allowance',
        'is_active_field_engineer',
    )
    list_filter = ('primary_region', 'skill_level', 'is_active_field_engineer')
    search_fields = ('employee_code', 'user__username', 'user__first_name', 'user__last_name')


@admin.register(ServiceContract)
class ServiceContractAdmin(admin.ModelAdmin):
    list_display = (
        'contract_number',
        'customer',
        'service_type',
        'billing_unit',
        'total_man_days_sold',
        'man_days_consumed',
        'contract_value',
        'region',
        'status',
        'start_date',
        'end_date',
    )
    list_filter = ('status', 'service_type', 'region', 'billing_unit')
    search_fields = (
        'contract_number',
        'customer__company_name',
        'order__order_number',
    )
    raw_id_fields = ('order', 'oa_line_item', 'customer')


@admin.register(ServiceTicket)
class ServiceTicketAdmin(admin.ModelAdmin):
    list_display = (
        'ticket_number',
        'customer',
        'ticket_type',
        'priority',
        'status',
        'region',
        'assigned_engineer',
        'created_at',
    )
    list_filter = ('status', 'priority', 'ticket_type', 'region', 'intake_channel')
    search_fields = (
        'ticket_number',
        'customer__company_name',
        'problem_description',
    )
    raw_id_fields = ('customer', 'service_contract', 'assigned_engineer', 'created_by')


class ServiceVisitInstrumentInline(admin.TabularInline):
    model = ServiceVisitInstrument
    extra = 0


class ServiceVisitSpareInline(admin.TabularInline):
    model = ServiceVisitSpare
    extra = 0


class ServiceVisitPhotoInline(admin.TabularInline):
    model = ServiceVisitPhoto
    extra = 0


@admin.register(ServiceVisit)
class ServiceVisitAdmin(admin.ModelAdmin):
    list_display = (
        'visit_number',
        'ticket',
        'engineer',
        'man_days_consumed',
        'status',
        'check_in_time',
        'check_out_time',
        'created_at',
    )
    list_filter = ('status',)
    search_fields = (
        'visit_number',
        'ticket__ticket_number',
        'engineer__username',
        'engineer__first_name',
    )
    raw_id_fields = ('ticket', 'service_contract', 'engineer', 'approved_by')
    inlines = [
        ServiceVisitInstrumentInline,
        ServiceVisitSpareInline,
        ServiceVisitPhotoInline,
    ]


@admin.register(ServiceDocument)
class ServiceDocumentAdmin(admin.ModelAdmin):
    list_display = (
        'doc_number',
        'doc_type',
        'title',
        'revision',
        'is_customer_accessible',
        'uploaded_by',
        'created_at',
    )
    list_filter = ('doc_type', 'is_customer_accessible')
    search_fields = ('doc_number', 'title')
    raw_id_fields = ('ticket', 'visit', 'contract', 'uploaded_by')
