from django.contrib import admin

from .models import (Certificate, CertificateLine, InspectionLot, InspectionPlan, LotResult, MeasuringInstrument,
                     NonConformance, PlanCharacteristic, QualitySettings)


class PlanCharInline(admin.TabularInline):
    model = PlanCharacteristic
    extra = 0


@admin.register(InspectionPlan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ('item', 'stage', 'revision', 'is_active', 'tenant')
    list_filter = ('stage', 'is_active')
    inlines = [PlanCharInline]


class ResultInline(admin.TabularInline):
    model = LotResult
    extra = 0


@admin.register(InspectionLot)
class LotAdmin(admin.ModelAdmin):
    list_display = ('lot_no', 'stage', 'origin', 'item', 'quantity', 'status', 'decision', 'tenant')
    list_filter = ('stage', 'status', 'decision')
    search_fields = ('lot_no', 'item__part_no', 'source_ref')
    inlines = [ResultInline]


class CertLineInline(admin.TabularInline):
    model = CertificateLine
    extra = 0


@admin.register(Certificate)
class CertificateAdmin(admin.ModelAdmin):
    list_display = ('cert_no', 'cert_type', 'customer_name', 'status', 'issue_date', 'tenant')
    list_filter = ('cert_type', 'status')
    inlines = [CertLineInline]


admin.site.register(MeasuringInstrument)
admin.site.register(NonConformance)
admin.site.register(QualitySettings)
