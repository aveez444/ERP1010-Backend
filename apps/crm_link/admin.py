from django.contrib import admin

from .models import CrmInbox, CrmLink


@admin.register(CrmLink)
class CrmLinkAdmin(admin.ModelAdmin):
    list_display = ('object', 'erp_code', 'crm_id', 'linked_in_crm', 'sent_at', 'error', 'tenant')
    list_filter = ('object', 'linked_in_crm')
    search_fields = ('erp_code', 'crm_id')


@admin.register(CrmInbox)
class CrmInboxAdmin(admin.ModelAdmin):
    list_display = ('event_type', 'event_id', 'status', 'result', 'received_at', 'tenant')
    list_filter = ('status', 'event_type')
