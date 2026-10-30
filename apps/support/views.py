from rest_framework import status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.db.models import Count, Q
from django.utils import timezone
from django.contrib.auth.models import User

from core.viewsets import TenantModelViewSet
from apps.accounts.models import TenantUser
from apps.tenants.models import Tenant
from .models import SupportTicket, TicketMessage
from .serializers import (
    SupportTicketSerializer,
    SupportTicketCreateSerializer,
    AdminTicketUpdateSerializer,
    TicketMessageSerializer,
)


def _get_tenant_user(request):
    user = getattr(request, 'user', None)
    tenant = getattr(request, 'tenant', None)
    if not user or not getattr(user, 'is_authenticated', False) or not tenant:
        return None
    return TenantUser.objects.filter(user=user, tenant=tenant).first()


class ClientSupportTicketViewSet(TenantModelViewSet):
    """
    Tenant-facing ViewSet for clients/employees/managers to report issues
    and track tickets filed within their own tenant.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = SupportTicketSerializer

    def get_serializer_class(self):
        if self.action == 'create':
            return SupportTicketCreateSerializer
        return SupportTicketSerializer

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            return SupportTicket.objects.none()

        qs = SupportTicket.objects.filter(tenant=tenant).select_related('created_by', 'assigned_to').prefetch_related('messages')

        # Filter by status if provided
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter.upper())

        # Search filter
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(ticket_number__icontains=search) |
                Q(title__icontains=search) |
                Q(description__icontains=search)
            )

        return qs

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None)
        user = self.request.user
        tu = _get_tenant_user(self.request)

        user_name = f"{user.first_name} {user.last_name}".strip() or user.username
        user_role = tu.role if tu else ('manager' if user.is_staff else 'user')

        serializer.save(
            tenant=tenant,
            tenant_name=tenant.company_name or tenant.subdomain,
            created_by=user,
            created_by_name=user_name,
            created_by_email=user.email or '',
            created_by_role=user_role,
        )

    @action(detail=True, methods=['post'], url_path='add-message')
    def add_message(self, request, pk=None):
        ticket = self.get_object()
        message_text = request.data.get('message', '').strip()
        if not message_text:
            return Response({'error': 'Message content cannot be blank'}, status=status.HTTP_400_BAD_REQUEST)

        tu = _get_tenant_user(request)
        sender_role = tu.role if tu else 'user'
        sender_name = f"{request.user.first_name} {request.user.last_name}".strip() or request.user.username

        msg = TicketMessage.objects.create(
            ticket=ticket,
            sender=request.user,
            sender_name=sender_name,
            sender_role=sender_role,
            message=message_text,
            is_internal=False,  # Client messages are always public
        )

        # If ticket was resolved and client writes back, move back to IN_PROGRESS or OPEN
        if ticket.status == 'RESOLVED':
            ticket.status = 'IN_PROGRESS'
            ticket.save(update_fields=['status', 'updated_at'])

        return Response(TicketMessageSerializer(msg).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='close')
    def close_ticket(self, request, pk=None):
        ticket = self.get_object()
        ticket.status = 'CLOSED'
        ticket.closed_at = timezone.now()
        ticket.save(update_fields=['status', 'closed_at', 'updated_at'])
        return Response({'message': 'Ticket closed successfully', 'status': ticket.status})


class AdminSupportTicketViewSet(viewsets.ModelViewSet):
    """
    Central Developer / Ops Hub ViewSet across all tenants.
    Provides technicians full visibility, cross-tenant filtering,
    developer assignments, internal notes, and resolutions.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    serializer_class = SupportTicketSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Mark request as ops admin so serializer displays internal messages
        request.is_ops_admin = True

    def get_serializer_class(self):
        if self.action in ['update', 'partial_update']:
            return AdminTicketUpdateSerializer
        return SupportTicketSerializer

    def get_queryset(self):
        qs = SupportTicket.objects.select_related('tenant', 'created_by', 'assigned_to', 'resolved_by').prefetch_related('messages').all()

        # Filter by tenant
        tenant_id = self.request.query_params.get('tenant') or self.request.query_params.get('tenant_id')
        if tenant_id and tenant_id != 'all':
            qs = qs.filter(tenant_id=tenant_id)

        # Filter by status
        status_filter = self.request.query_params.get('status')
        if status_filter and status_filter != 'all':
            qs = qs.filter(status=status_filter.upper())

        # Filter by severity
        severity_filter = self.request.query_params.get('severity')
        if severity_filter and severity_filter != 'all':
            qs = qs.filter(severity=severity_filter.upper())

        # Filter by category
        category_filter = self.request.query_params.get('category')
        if category_filter and category_filter != 'all':
            qs = qs.filter(category=category_filter.upper())

        # Text search
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(ticket_number__icontains=search) |
                Q(title__icontains=search) |
                Q(description__icontains=search) |
                Q(tenant_name__icontains=search) |
                Q(created_by_name__icontains=search)
            )

        return qs

    def perform_update(self, serializer):
        old_status = serializer.instance.status
        instance = serializer.save()

        # If assigned_to changed, update assigned_to_name
        if instance.assigned_to and not instance.assigned_to_name:
            instance.assigned_to_name = (
                f"{instance.assigned_to.first_name} {instance.assigned_to.last_name}".strip()
                or instance.assigned_to.username
            )
            instance.save(update_fields=['assigned_to_name'])

        # Auto-track resolved_by and resolved_at
        if instance.status == 'RESOLVED' and (old_status != 'RESOLVED' or not instance.resolved_at):
            instance.resolved_by = self.request.user
            instance.resolved_at = timezone.now()
            instance.save(update_fields=['resolved_by', 'resolved_at'])
        elif instance.status == 'CLOSED' and not instance.closed_at:
            instance.closed_at = timezone.now()
            instance.save(update_fields=['closed_at'])

    @action(detail=False, methods=['get'], url_path='stats')
    def stats(self, request):
        tenant_id = request.query_params.get('tenant') or request.query_params.get('tenant_id')
        qs = SupportTicket.objects.all()
        if tenant_id and tenant_id != 'all':
            qs = qs.filter(tenant_id=tenant_id)

        counts = qs.aggregate(
            total=Count('id'),
            open=Count('id', filter=Q(status='OPEN')),
            in_progress=Count('id', filter=Q(status='IN_PROGRESS')),
            resolved=Count('id', filter=Q(status='RESOLVED')),
            closed=Count('id', filter=Q(status='CLOSED')),
            critical=Count('id', filter=Q(severity='CRITICAL', status__in=['OPEN', 'IN_PROGRESS'])),
        )
        return Response(counts)

    @action(detail=False, methods=['get'], url_path='tenants')
    def tenants_list(self, request):
        """Returns all tenants for the Ops Hub filter dropdown."""
        tenants = Tenant.objects.all().order_by('company_name')
        data = [
            {
                'id': str(t.id),
                'name': t.company_name or t.subdomain,
                'subdomain': t.subdomain,
            }
            for t in tenants
        ]
        return Response(data)

    @action(detail=False, methods=['get'], url_path='assignees')
    def assignees_list(self, request):
        """Returns staff and potential technician users for assignment."""
        users = User.objects.filter(is_active=True).order_by('first_name', 'username')
        data = [
            {
                'id': u.id,
                'name': f"{u.first_name} {u.last_name}".strip() or u.username,
                'email': u.email,
            }
            for u in users
        ]
        return Response(data)

    @action(detail=True, methods=['post'], url_path='add-message')
    def add_message(self, request, pk=None):
        ticket = self.get_object()
        message_text = request.data.get('message', '').strip()
        is_internal = request.data.get('is_internal', False)
        if isinstance(is_internal, str):
            is_internal = is_internal.lower() in ['true', '1']

        if not message_text:
            return Response({'error': 'Message cannot be empty'}, status=status.HTTP_400_BAD_REQUEST)

        sender_name = f"{request.user.first_name} {request.user.last_name}".strip() or request.user.username

        msg = TicketMessage.objects.create(
            ticket=ticket,
            sender=request.user,
            sender_name=sender_name,
            sender_role='Support Team',
            message=message_text,
            is_internal=is_internal,
        )

        return Response(TicketMessageSerializer(msg).data, status=status.HTTP_201_CREATED)
