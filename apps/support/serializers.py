from rest_framework import serializers
from django.contrib.auth.models import User
from apps.tenants.models import Tenant
from .models import SupportTicket, TicketMessage


class TicketMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = TicketMessage
        fields = [
            'id',
            'ticket',
            'sender',
            'sender_name',
            'sender_role',
            'message',
            'is_internal',
            'created_at',
        ]
        read_only_fields = ['id', 'ticket', 'sender', 'sender_name', 'sender_role', 'created_at']


class SupportTicketSerializer(serializers.ModelSerializer):
    messages = serializers.SerializerMethodField()
    attachment_url = serializers.SerializerMethodField()

    class Meta:
        model = SupportTicket
        fields = [
            'id',
            'ticket_number',
            'tenant',
            'tenant_name',
            'created_by',
            'created_by_name',
            'created_by_email',
            'created_by_role',
            'title',
            'description',
            'category',
            'severity',
            'status',
            'page_url',
            'browser_info',
            'attachment',
            'attachment_url',
            'assigned_to',
            'assigned_to_name',
            'resolution_note',
            'resolved_by',
            'resolved_at',
            'closed_at',
            'created_at',
            'updated_at',
            'messages',
        ]
        read_only_fields = [
            'id',
            'ticket_number',
            'tenant',
            'tenant_name',
            'created_by',
            'created_by_name',
            'created_by_email',
            'created_by_role',
            'resolved_by',
            'resolved_at',
            'closed_at',
            'created_at',
            'updated_at',
        ]

    def get_attachment_url(self, obj):
        if obj.attachment:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.attachment.url)
            return obj.attachment.url
        return None

    def get_messages(self, obj):
        request = self.context.get('request')
        is_internal_viewer = False
        if request and request.user and request.user.is_authenticated:
            # Check if staff or accessing through admin endpoint
            if request.user.is_staff or request.user.is_superuser:
                is_internal_viewer = True
            elif getattr(request, 'is_ops_admin', False):
                is_internal_viewer = True

        messages_qs = obj.messages.all()
        if not is_internal_viewer:
            messages_qs = messages_qs.filter(is_internal=False)

        return TicketMessageSerializer(messages_qs, many=True).data


class SupportTicketCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportTicket
        fields = [
            'title',
            'description',
            'category',
            'severity',
            'page_url',
            'browser_info',
            'attachment',
        ]


class AdminTicketUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupportTicket
        fields = [
            'status',
            'assigned_to',
            'assigned_to_name',
            'resolution_note',
            'severity',
            'category',
        ]
