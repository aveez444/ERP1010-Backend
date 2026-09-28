from django.contrib import admin

from .models import (
    AccountGroup, AccountingPeriod, ApprovalRule, CostCentre, FinanceAuditLog, FinanceSettings,
    FinancialYear, Ledger, LedgerEntry, Voucher, VoucherLine,
)


class VoucherLineInline(admin.TabularInline):
    model = VoucherLine
    extra = 0


@admin.register(Voucher)
class VoucherAdmin(admin.ModelAdmin):
    list_display = ('voucher_number', 'voucher_type', 'voucher_date', 'status', 'amount', 'tenant')
    list_filter = ('voucher_type', 'status')
    search_fields = ('voucher_number', 'narration', 'reference_number')
    inlines = [VoucherLineInline]


@admin.register(LedgerEntry)
class LedgerEntryAdmin(admin.ModelAdmin):
    list_display = ('entry_date', 'ledger', 'debit', 'credit', 'voucher', 'tenant')
    list_filter = ('entry_date',)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Ledger)
class LedgerAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'group', 'kind', 'is_active', 'tenant')
    list_filter = ('kind', 'is_active')
    search_fields = ('name', 'code', 'gstin')


admin.site.register([AccountGroup, FinancialYear, AccountingPeriod, CostCentre, ApprovalRule, FinanceSettings])


@admin.register(FinanceAuditLog)
class FinanceAuditLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'action', 'entity_type', 'entity_label', 'user', 'tenant')

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
