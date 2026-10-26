# apps/field_service/views.py

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.db import transaction
from django.db.models import Sum, Count, Q, F, DecimalField, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from decimal import Decimal

from core.viewsets import TenantModelViewSet
from core.mixins import ModelPermissionMixin
from apps.accounts.models import TenantUser

from .models import (
    EngineerProfile, ServiceContract, ServiceTicket,
    ServiceVisit, ServiceVisitInstrument, ServiceVisitSpare,
    ServiceDocument, ServiceVisitPhoto, OpenSite,
    ServiceRequirement, ServiceEnquiry,
    ServiceQuotation, ServiceQuotationLineItem, ServiceQuotationAttachment,
    ServiceOA, ServiceOALineItem,
    ServiceInvoice, ServiceInvoiceLineItem,
)
from .serializers import (
    EngineerProfileSerializer,
    ServiceContractSerializer, ServiceContractListSerializer,
    ServiceTicketSerializer, ServiceTicketListSerializer,
    ServiceVisitSerializer, ServiceVisitListSerializer,
    ServiceDocumentSerializer, ServiceVisitPhotoSerializer,
    ProfitabilityReportSerializer, OpenSiteSerializer,
    ServiceRequirementSerializer, ServiceEnquirySerializer,
    ServiceQuotationSerializer, ServiceQuotationLineItemSerializer,
    ServiceQuotationAttachmentSerializer,
    ServiceOASerializer, ServiceOALineItemSerializer,
    ServiceInvoiceSerializer, ServiceInvoiceLineItemSerializer,
)


def _get_tenant_user(request):
    """Safely fetch TenantUser for the current user and tenant."""
    user = getattr(request, 'user', None)
    tenant = getattr(request, 'tenant', None)
    if not user or not getattr(user, 'is_authenticated', False) or not tenant:
        return None
    return TenantUser.objects.filter(
        user=user,
        tenant=tenant
    ).first()


def _get_customer_address_snapshots(customer):
    """Safely extracts bill_to and ship_to fallback dictionaries from a Customer."""
    if not customer:
        return {}, {}
    billing_addr = customer.addresses.filter(address_type='BILLING').first() or customer.addresses.first()
    shipping_addr = customer.addresses.filter(address_type='SHIPPING').first() or billing_addr

    poc = customer.pocs.first()

    bill_to = {
        'company_name': customer.company_name,
        'address': billing_addr.address_line if billing_addr else '',
        'city': (billing_addr.city if billing_addr and billing_addr.city else customer.city) or '',
        'state': (billing_addr.state if billing_addr and billing_addr.state else customer.state) or '',
        'gstin': customer.gst_number or '',
        'contact_person': poc.name if poc else '',
        'contact_phone': (poc.phone if poc and poc.phone else customer.telephone_primary) or '',
        'contact_email': (poc.email if poc and poc.email else customer.email) or '',
    }

    ship_to = {
        'company_name': customer.company_name,
        'address': shipping_addr.address_line if shipping_addr else bill_to['address'],
        'city': (shipping_addr.city if shipping_addr and shipping_addr.city else bill_to['city']) or '',
        'state': (shipping_addr.state if shipping_addr and shipping_addr.state else bill_to['state']) or '',
        'gstin': customer.gst_number or '',
    }

    return bill_to, ship_to

def _require_manager_role(request, action_description="perform this action"):
    """Enforce manager-only access."""
    tenant_user = _get_tenant_user(request)
    if not tenant_user or tenant_user.role != 'manager':
        raise PermissionDenied(f"Only managers are allowed to {action_description}.")
    return tenant_user


def _resolve_engineer_user(eng_id):
    """
    Safely resolves an engineer reference to a Django User instance.
    Accepts:
      - User integer ID (e.g. 2, '2')
      - EngineerProfile UUID or UUID string (e.g. '21c6613f-16d8-4d65-8a08-33ade3dc141b')
      - User instance
    Prevents django.core.exceptions.ValidationError when filtering UUIDField with integer IDs.
    """
    if not eng_id:
        return None
    from django.contrib.auth.models import User
    if isinstance(eng_id, User):
        return eng_id

    import uuid as uuid_lib
    from django.core.exceptions import ValidationError as DjangoValidationError

    # 1. Try if it's a valid UUID (meaning it's an EngineerProfile UUID)
    try:
        val_uuid = uuid_lib.UUID(str(eng_id).strip())
        ep = EngineerProfile.objects.filter(id=val_uuid).first()
        if ep and ep.user:
            return ep.user
    except (ValueError, TypeError, AttributeError, DjangoValidationError):
        pass

    # 2. Try integer or integer string (User PK)
    try:
        val_int = int(str(eng_id).strip())
        u = User.objects.filter(id=val_int).first()
        if u:
            return u
    except (ValueError, TypeError):
        pass

    # 3. Try EngineerProfile by user_id if needed
    try:
        val_int = int(str(eng_id).strip())
        ep = EngineerProfile.objects.filter(user_id=val_int).first()
        if ep and ep.user:
            return ep.user
    except (ValueError, TypeError, DjangoValidationError):
        pass

    return None


def calculate_profitability_report(tenant, user, query_params):
    """
    Computes profitability metrics for active service contracts:
      - total_cost: sum of actual costs for all APPROVED visits
      - gross_profit: contract_value - total_cost
      - margin_percent: (gross_profit / contract_value) * 100
    Filters supported:
      - ?region=X
      - ?customer=uuid
      - ?margin_below=0 (red-flag threshold filter)
    Returns:
      List of dictionary items ordered by margin_percent ascending (worst margin first).
    """
    contracts = ServiceContract.objects.filter(
        tenant=tenant,
        status='ACTIVE'
    ).select_related('customer').prefetch_related(
        'visits__engineer__engineer_profile',
        'visits__spares_consumed'
    )

    # Employee-role filtering: restrict to contracts where customer is in employee assignments
    tenant_user = TenantUser.objects.filter(user=user, tenant=tenant).first()
    if tenant_user and tenant_user.role == 'employee':
        contracts = contracts.filter(
            Q(customer__account_manager=user) |
            Q(tickets__assigned_engineer=user) |
            Q(tickets__secondary_engineers=user)
        ).distinct()

    # Query parameter filters
    region = query_params.get('region')
    if region:
        contracts = contracts.filter(region__iexact=region)

    customer_id = query_params.get('customer')
    if customer_id:
        contracts = contracts.filter(customer_id=customer_id)

    margin_below_param = query_params.get('margin_below')
    margin_cutoff = None
    if margin_below_param is not None:
        try:
            margin_cutoff = Decimal(str(margin_below_param))
        except (ValueError, TypeError):
            margin_cutoff = None

    report_items = []
    for contract in contracts:
        # Sum cost of all active/completed visits for this contract
        active_visits = [v for v in contract.visits.all() if v.status in ('COMPLETED', 'APPROVED', 'SUBMITTED', 'DRAFT')]
        total_cost = Decimal('0.00')
        for visit in active_visits:
            total_cost += Decimal(str(round(visit.visit_cost, 2)))

        contract_val = contract.contract_value or Decimal('0.00')
        gross_profit = contract_val - total_cost

        if contract_val > Decimal('0'):
            margin_percent = round(((gross_profit / contract_val) * Decimal('100')), 2)
        elif total_cost > Decimal('0'):
            margin_percent = Decimal('-100.00')
        else:
            margin_percent = Decimal('0.00')

        # Red-flag filter: exclude contracts above threshold
        if margin_cutoff is not None and margin_percent > margin_cutoff:
            continue

        # Attach computed attributes to model instance for serializer compatibility
        contract.total_cost = total_cost
        contract.gross_profit = gross_profit
        contract.margin_percent = margin_percent

        report_items.append({
            'contract': contract,
            'data': {
                'id': str(contract.id),
                'contract_id': str(contract.id),
                'contract_number': contract.contract_number,
                'customer_id': str(contract.customer_id) if contract.customer_id else None,
                'customer_name': contract.customer.company_name if contract.customer else '',
                'region': contract.region,
                'service_type': contract.service_type,
                'status': contract.status,
                'total_man_days_sold': float(contract.total_man_days_sold or 0),
                'man_days_consumed': float(contract.man_days_consumed or 0),
                'remaining_man_days': float(contract.remaining_man_days or 0),
                'contract_value': float(contract_val),
                'total_cost': float(total_cost),
                'gross_profit': float(gross_profit),
                'margin_percent': float(margin_percent),
                'is_overrun': contract.is_overrun,
            },
            'margin_percent': margin_percent,
        })

    # Order by margin ascending (worst first)
    report_items.sort(key=lambda item: item['margin_percent'])
    return report_items


def serialize_profitability_report(report_items, request):
    """Helper to format profitability report items using ProfitabilityReportSerializer."""
    contracts = [item['contract'] for item in report_items]
    dict_data = [item['data'] for item in report_items]
    try:
        serializer = ProfitabilityReportSerializer(contracts, many=True, context={'request': request})
        return serializer.data
    except Exception:
        try:
            serializer = ProfitabilityReportSerializer(dict_data, many=True, context={'request': request})
            return serializer.data
        except Exception:
            return dict_data


# ─────────────────────────────────────────────────────────────────────────────
# 1. EngineerProfileViewSet
# ─────────────────────────────────────────────────────────────────────────────

class EngineerProfileViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for managing Field Service Engineer Profiles.
    Tracks regional assignments, base rates, skill levels, and active workload.
    Filters:
      - ?region=NORTH
      - ?is_active=true
    """
    queryset = EngineerProfile.objects.all().select_related('user')
    serializer_class = EngineerProfileSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = super().get_queryset().select_related('user')

        # Annotate active_ticket_count (tickets in ASSIGNED or IN_PROGRESS)
        queryset = queryset.annotate(
            active_ticket_count=Count(
                'user__assigned_tickets',
                filter=Q(
                    user__assigned_tickets__status__in=['ASSIGNED', 'IN_PROGRESS'],
                    user__assigned_tickets__tenant=self.request.tenant
                ),
                distinct=True
            )
        )

        # Region filter
        region = self.request.query_params.get('region')
        if region:
            queryset = queryset.filter(
                Q(primary_region__iexact=region) |
                Q(secondary_regions__icontains=region)
            )

        # Active field engineer filter
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            if is_active.lower() in ('true', '1'):
                queryset = queryset.filter(is_active_field_engineer=True)
            elif is_active.lower() in ('false', '0'):
                queryset = queryset.filter(is_active_field_engineer=False)

        return queryset

    def perform_create(self, serializer):
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role != 'manager':
            raise PermissionDenied("Only managers can add field engineers.")

        user = serializer.validated_data.get('user')
        if not user:
            raise ValidationError({"user": "Please select a user to add as a field engineer."})

        # Ensure user belongs to this tenant
        if not TenantUser.objects.filter(user=user, tenant=self.request.tenant, is_active=True).exists():
            raise ValidationError({"user": "Selected user does not belong to your organization."})

        if EngineerProfile.objects.filter(user=user).exists():
            raise ValidationError({"user": f"{user.get_full_name() or user.username} is already registered as a field engineer."})

        serializer.save(tenant=self.request.tenant)

    def perform_update(self, serializer):
        instance = self.get_object()
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            if instance.user != self.request.user:
                raise PermissionDenied("You can only update your own engineer profile.")
        serializer.save()

    def perform_destroy(self, instance):
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role != 'manager':
            raise PermissionDenied("Only managers can remove field engineers.")
        instance.delete()


# ─────────────────────────────────────────────────────────────────────────────
# 2. ServiceContractViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceContractViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for ServiceContract lifecycle and entitlement tracking.
    Filters:
      - ?customer=uuid
      - ?region=X
      - ?status=ACTIVE
      - ?service_type=AMC
    Employee role:
      - Filters to contracts where customer is assigned to the current employee.
    """
    queryset = ServiceContract.objects.all().select_related('order', 'oa_line_item', 'customer')
    serializer_class = ServiceContractSerializer
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        """Use lighter list serializer for collection listings."""
        if self.action == 'list':
            return ServiceContractListSerializer
        return ServiceContractSerializer

    def get_queryset(self):
        queryset = super().get_queryset().select_related('order', 'oa_line_item', 'customer')

        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            queryset = queryset.filter(
                Q(customer__account_manager=self.request.user) |
                Q(tickets__assigned_engineer=self.request.user) |
                Q(tickets__secondary_engineers=self.request.user)
            ).distinct()

        customer_id = self.request.query_params.get('customer')
        if customer_id:
            queryset = queryset.filter(customer_id=customer_id)

        service_oa = self.request.query_params.get('service_oa')
        if service_oa:
            queryset = queryset.filter(service_oa_id=service_oa)

        order_id = self.request.query_params.get('order')
        if order_id:
            queryset = queryset.filter(order_id=order_id)

        region = self.request.query_params.get('region')
        if region:
            queryset = queryset.filter(region__iexact=region)

        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status__iexact=status_param)

        service_type = self.request.query_params.get('service_type')
        if service_type:
            queryset = queryset.filter(service_type__iexact=service_type)

        return queryset

    @action(detail=False, methods=['get'], url_path='profitability-report')
    def profitability_report(self, request):
        """
        GET /api/field_service/contracts/profitability-report/
        Aggregates costs and margins for active contracts (worst margin first).
        Filters: ?region=X, ?customer=uuid, ?margin_below=0
        """
        report_items = calculate_profitability_report(
            tenant=request.tenant,
            user=request.user,
            query_params=request.query_params
        )
        data = serialize_profitability_report(report_items, request)
        return Response(data)


# ─────────────────────────────────────────────────────────────────────────────
# 3. ServiceTicketViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceTicketViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for Service Tickets (helpdesk and field service dispatch requests).
    Filters:
      - ?status=UNASSIGNED
      - ?region=X
      - ?priority=HIGH
      - ?customer=uuid
      - ?assigned_engineer=uuid
    Employee role:
      - Only see tickets assigned to them (primary or secondary).
    Custom actions:
      - POST /api/field_service/tickets/{id}/assign/
    """
    queryset = ServiceTicket.objects.all().select_related(
        'customer', 'service_contract', 'assigned_engineer', 'created_by'
    ).prefetch_related('secondary_engineers')
    serializer_class = ServiceTicketSerializer
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        """Use lighter list serializer for collection listings."""
        if self.action == 'list':
            return ServiceTicketListSerializer
        return ServiceTicketSerializer

    def get_queryset(self):
        queryset = super().get_queryset().select_related(
            'customer', 'service_contract', 'assigned_engineer', 'created_by'
        ).prefetch_related('secondary_engineers')

        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            queryset = queryset.filter(
                Q(assigned_engineer=self.request.user) |
                Q(secondary_engineers=self.request.user)
            ).distinct()

        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status__iexact=status_param)

        region = self.request.query_params.get('region')
        if region:
            queryset = queryset.filter(region__iexact=region)

        priority = self.request.query_params.get('priority')
        if priority:
            queryset = queryset.filter(priority__iexact=priority)

        customer_id = self.request.query_params.get('customer')
        if customer_id:
            queryset = queryset.filter(customer_id=customer_id)

        assigned_engineer_id = self.request.query_params.get('assigned_engineer')
        if assigned_engineer_id:
            queryset = queryset.filter(assigned_engineer_id=assigned_engineer_id)

        service_contract_id = self.request.query_params.get('service_contract')
        if service_contract_id:
            queryset = queryset.filter(service_contract_id=service_contract_id)

        return queryset

    def perform_create(self, serializer):
        service_contract = serializer.validated_data.get('service_contract')
        if service_contract:
            existing_ticket = ServiceTicket.objects.filter(service_contract=service_contract).first()
            if existing_ticket:
                raise ValidationError({
                    "service_contract": f"A service ticket ({existing_ticket.ticket_number}) already exists for this contract. Only 1 ticket is allowed per contract."
                })
        serializer.save(
            tenant=self.request.tenant,
            created_by=self.request.user
        )

    def perform_update(self, serializer):
        instance = self.get_object()
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            is_assigned = (
                instance.assigned_engineer == self.request.user or
                instance.secondary_engineers.filter(id=self.request.user.id).exists()
            )
            if not is_assigned:
                raise PermissionDenied("You can only update tickets assigned to you.")

            new_status = serializer.validated_data.get('status')
            if new_status == 'CLOSED':
                raise PermissionDenied("Field engineers cannot close tickets directly. Please submit the ticket for manager approval.")
        serializer.save()

    @action(detail=True, methods=['post'], url_path='submit_resolution')
    def submit_resolution(self, request, pk=None):
        """
        Field engineer or manager submits ticket for resolution approval.
        Ticket transitions: IN_PROGRESS -> RESOLVED.
        Payload:
          - resolution_summary: string (optional)
        """
        ticket = self.get_object()
        tenant_user = _get_tenant_user(request)
        if tenant_user and tenant_user.role == 'employee':
            is_assigned = (
                ticket.assigned_engineer == request.user or
                ticket.secondary_engineers.filter(id=request.user.id).exists()
            )
            if not is_assigned:
                raise PermissionDenied("You can only submit resolution for tickets assigned to you.")

        if ticket.status not in ('IN_PROGRESS', 'RESOLVED'):
            raise ValidationError(
                f"Cannot submit resolution for ticket with status '{ticket.status}'. Ticket must be IN_PROGRESS."
            )

        resolution_summary = request.data.get('resolution_summary', '').strip()
        if resolution_summary:
            ticket.resolution_summary = resolution_summary

        ticket.status = 'RESOLVED'
        ticket.rejection_reason = ''
        ticket.save(update_fields=['status', 'resolution_summary', 'rejection_reason', 'updated_at'])

        serializer = ServiceTicketSerializer(ticket, context={'request': request})
        return Response({
            "message": f"Ticket {ticket.ticket_number} submitted for manager approval.",
            "ticket": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='approve_closure')
    def approve_closure(self, request, pk=None):
        """
        Manager only: approves ticket resolution and marks ticket as CLOSED.
        Ticket transitions: RESOLVED -> CLOSED.
        """
        _require_manager_role(request, "approve and close service tickets")
        ticket = self.get_object()

        if ticket.status not in ('RESOLVED', 'IN_PROGRESS'):
            raise ValidationError(
                f"Cannot approve ticket with status '{ticket.status}'. Ticket must be in RESOLVED or IN_PROGRESS status."
            )

        ticket.status = 'CLOSED'
        ticket.save(update_fields=['status', 'updated_at'])

        serializer = ServiceTicketSerializer(ticket, context={'request': request})
        return Response({
            "message": f"Ticket {ticket.ticket_number} approved and marked CLOSED.",
            "ticket": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='reject_resolution')
    def reject_resolution(self, request, pk=None):
        """
        Manager only: rejects resolution and reverts ticket back to IN_PROGRESS.
        Ticket transitions: RESOLVED -> IN_PROGRESS.
        Payload:
          - rejection_reason: string (required)
        """
        _require_manager_role(request, "reject ticket resolution")
        ticket = self.get_object()

        if ticket.status != 'RESOLVED':
            raise ValidationError(
                f"Cannot reject ticket with status '{ticket.status}'. Ticket must be in RESOLVED status."
            )

        rejection_reason = request.data.get('rejection_reason', '').strip()
        if not rejection_reason:
            raise ValidationError({"rejection_reason": "Rejection reason is required when rejecting a ticket resolution."})

        ticket.status = 'IN_PROGRESS'
        ticket.rejection_reason = rejection_reason
        ticket.save(update_fields=['status', 'rejection_reason', 'updated_at'])

        serializer = ServiceTicketSerializer(ticket, context={'request': request})
        return Response({
            "message": f"Ticket {ticket.ticket_number} resolution rejected. Reverted back to IN_PROGRESS.",
            "ticket": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='assign')
    def assign(self, request, pk=None):
        """
        Assign an engineer to this ticket and update status to ASSIGNED.
        Payload:
          - assigned_engineer / engineer: User ID or EngineerProfile UUID (required)
          - secondary_engineers: array of User IDs or EngineerProfile UUIDs (optional)
        """
        ticket = self.get_object()
        engineer_id = request.data.get('assigned_engineer') or request.data.get('engineer')
        if not engineer_id:
            raise ValidationError({"assigned_engineer": "Engineer ID is required."})

        engineer = _resolve_engineer_user(engineer_id)
        if not engineer:
            raise ValidationError({"assigned_engineer": "Engineer user not found."})

        # Ensure target engineer belongs to current tenant
        if not TenantUser.objects.filter(user=engineer, tenant=request.tenant, is_active=True).exists():
            raise ValidationError({"assigned_engineer": "User is not an active member of this organization."})

        ticket.assigned_engineer = engineer
        if ticket.visits.exists():
            ticket.status = 'IN_PROGRESS'
        elif ticket.status in ('UNASSIGNED', ''):
            ticket.status = 'ASSIGNED'

        secondary_ids = request.data.get('secondary_engineers')
        if secondary_ids is not None:
            resolved_secondary_ids = []
            for sid in secondary_ids:
                sec_user = _resolve_engineer_user(sid)
                if sec_user and sec_user.id != engineer.id and sec_user.id not in resolved_secondary_ids:
                    if TenantUser.objects.filter(user=sec_user, tenant=request.tenant, is_active=True).exists():
                        resolved_secondary_ids.append(sec_user.id)
            ticket.secondary_engineers.set(resolved_secondary_ids)

        ticket.save(update_fields=['assigned_engineer', 'status', 'updated_at'])

        serializer = ServiceTicketSerializer(ticket, context={'request': request})
        return Response({
            "message": f"Ticket assigned to {engineer.get_full_name() or engineer.username}",
            "ticket": serializer.data
        })


# ─────────────────────────────────────────────────────────────────────────────
# 4. ServiceVisitViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for Service Visit logs completed by field engineers.
    Filters:
      - ?status=DRAFT
      - ?engineer=uuid
      - ?ticket=uuid
    Employee role:
      - Only see and manage their own visits.
    Custom actions:
      - POST /api/field_service/visits/{id}/submit/ (DRAFT -> SUBMITTED)
      - POST /api/field_service/visits/{id}/approve/ (Manager only: SUBMITTED -> APPROVED)
      - POST /api/field_service/visits/{id}/reject/ (Manager only: SUBMITTED -> REJECTED)
    """
    queryset = ServiceVisit.objects.all().select_related(
        'ticket', 'service_contract', 'engineer', 'approved_by'
    ).prefetch_related('instruments', 'spares_consumed', 'photos', 'ticket__secondary_engineers')
    serializer_class = ServiceVisitSerializer
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        """Use lighter list serializer for collection listings."""
        if self.action == 'list':
            return ServiceVisitListSerializer
        return ServiceVisitSerializer

    def get_queryset(self):
        queryset = super().get_queryset().select_related(
            'ticket', 'service_contract', 'engineer', 'approved_by'
        ).prefetch_related('instruments', 'spares_consumed', 'photos', 'ticket__secondary_engineers')

        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            queryset = queryset.filter(
                Q(engineer=self.request.user) |
                Q(ticket__assigned_engineer=self.request.user) |
                Q(ticket__secondary_engineers=self.request.user)
            ).distinct()

        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status__iexact=status_param)

        engineer_id = self.request.query_params.get('engineer')
        if engineer_id:
            queryset = queryset.filter(engineer_id=engineer_id)

        ticket_id = self.request.query_params.get('ticket')
        if ticket_id:
            queryset = queryset.filter(ticket_id=ticket_id)

        return queryset

    def perform_create(self, serializer):
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            serializer.save(
                tenant=self.request.tenant,
                engineer=self.request.user
            )
        else:
            engineer = serializer.validated_data.get('engineer') or self.request.user
            serializer.save(
                tenant=self.request.tenant,
                engineer=engineer
            )

    def perform_update(self, serializer):
        instance = self.get_object()
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            if instance.engineer != self.request.user:
                raise PermissionDenied("You can only update your own visits.")
            if instance.ticket and instance.ticket.status == 'CLOSED':
                raise PermissionDenied("Cannot modify visits for a closed ticket.")

        serializer.save()

    @action(detail=True, methods=['post'], url_path='submit')
    def submit(self, request, pk=None):
        """
        Transition service visit status: DRAFT -> SUBMITTED.
        Field engineers can submit their own visits for manager review.
        """
        visit = self.get_object()
        tenant_user = _get_tenant_user(request)

        if tenant_user and tenant_user.role == 'employee' and visit.engineer != request.user:
            raise PermissionDenied("You can only submit your own service visits.")

        if visit.status not in ('DRAFT', 'REJECTED'):
            raise ValidationError(
                f"Cannot submit visit with status '{visit.status}'. Only DRAFT or REJECTED visits can be submitted."
            )

        visit.status = 'SUBMITTED'
        visit.save(update_fields=['status', 'updated_at'])

        serializer = ServiceVisitSerializer(visit, context={'request': request})
        return Response({
            "message": f"Service visit {visit.visit_number} submitted for approval.",
            "visit": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='approve')
    @transaction.atomic
    def approve(self, request, pk=None):
        """
        Manager only: transition SUBMITTED -> APPROVED.
        Updates ServiceContract man_days_consumed, approved_by, and approved_at.
        """
        _require_manager_role(request, "approve service visits")
        visit = self.get_object()

        if visit.status not in ('SUBMITTED', 'COMPLETED'):
            raise ValidationError(
                f"Cannot approve visit with status '{visit.status}'. Only logged/submitted visits can be approved."
            )

        now = timezone.now()
        visit.status = 'APPROVED'
        visit.approved_by = request.user
        visit.approved_at = now
        visit.rejection_reason = ''
        visit.save(update_fields=['status', 'approved_by', 'approved_at', 'rejection_reason', 'updated_at'])

        # Contract entitlement consumption and EXHAUSTED status transition are handled
        # atomically by the post_save signal update_contract_on_visit_approval.

        serializer = ServiceVisitSerializer(visit, context={'request': request})
        return Response({
            "message": f"Service visit {visit.visit_number} approved successfully.",
            "visit": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        """
        Manager only: transition SUBMITTED -> REJECTED with rejection_reason.
        """
        _require_manager_role(request, "reject service visits")
        visit = self.get_object()

        if visit.status not in ('SUBMITTED', 'COMPLETED'):
            raise ValidationError(
                f"Cannot reject visit with status '{visit.status}'. Only logged/submitted visits can be rejected."
            )

        rejection_reason = request.data.get('rejection_reason', '').strip()
        if not rejection_reason:
            raise ValidationError({"rejection_reason": "Rejection reason is required when rejecting a visit."})

        visit.status = 'REJECTED'
        visit.rejection_reason = rejection_reason
        visit.save(update_fields=['status', 'rejection_reason', 'updated_at'])

        serializer = ServiceVisitSerializer(visit, context={'request': request})
        return Response({
            "message": f"Service visit {visit.visit_number} rejected.",
            "visit": serializer.data
        })


# ─────────────────────────────────────────────────────────────────────────────
# 5. ServiceDocumentViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceDocumentViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for Service Documentation control (reports, calibration certificates, drawings).
    Supports list, create, retrieve, and delete.
    Filters:
      - ?ticket=uuid
      - ?visit=uuid
      - ?contract=uuid
      - ?doc_type=X
    """
    queryset = ServiceDocument.objects.all().select_related(
        'ticket', 'visit', 'contract', 'uploaded_by'
    )
    serializer_class = ServiceDocumentSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        queryset = super().get_queryset().select_related('ticket', 'visit', 'contract', 'uploaded_by')

        ticket_id = self.request.query_params.get('ticket')
        if ticket_id:
            queryset = queryset.filter(ticket_id=ticket_id)

        visit_id = self.request.query_params.get('visit')
        if visit_id:
            queryset = queryset.filter(visit_id=visit_id)

        contract_id = self.request.query_params.get('contract')
        if contract_id:
            queryset = queryset.filter(contract_id=contract_id)

        doc_type = self.request.query_params.get('doc_type')
        if doc_type:
            queryset = queryset.filter(doc_type__iexact=doc_type)

        return queryset

    def perform_create(self, serializer):
        serializer.save(
            tenant=self.request.tenant,
            uploaded_by=self.request.user
        )


# ─────────────────────────────────────────────────────────────────────────────
# 6. ServiceVisitPhotoViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitPhotoViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for uploading and listing site photos captured during service visits.
    Filter:
      - ?visit=uuid
    """
    queryset = ServiceVisitPhoto.objects.all().select_related('visit')
    serializer_class = ServiceVisitPhotoSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        # ServiceVisitPhoto is tenant-isolated via related visit
        queryset = ServiceVisitPhoto.objects.filter(visit__tenant=self.request.tenant).select_related('visit')

        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            queryset = queryset.filter(visit__engineer=self.request.user)

        visit_id = self.request.query_params.get('visit')
        if visit_id:
            queryset = queryset.filter(visit_id=visit_id)

        return queryset

    def perform_create(self, serializer):
        visit = serializer.validated_data.get('visit')
        if visit and visit.tenant != self.request.tenant:
            raise PermissionDenied("Cannot attach photo to a visit belonging to another organization.")

        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee' and visit and visit.engineer != self.request.user:
            raise PermissionDenied("You can only add photos to your own service visits.")

        serializer.save()


# ─────────────────────────────────────────────────────────────────────────────
# 7. OpenSiteViewSet (Installation / Commissioning Sites Tracking)
# ─────────────────────────────────────────────────────────────────────────────

class OpenSiteViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for managing Open Sites (field installation/commissioning tracking).
    Managers can view rolled-up dispatches and raise ServiceTickets directly.
    """
    queryset = OpenSite.objects.all()
    serializer_class = OpenSiteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = super().get_queryset().select_related(
            'customer',
            'order',
            'primary_back_order',
            'linked_ticket',
            'linked_ticket__assigned_engineer',
            'created_by',
        ).prefetch_related('dispatches', 'linked_ticket__secondary_engineers')

        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status__iexact=status_param)

        region = self.request.query_params.get('region')
        if region:
            queryset = queryset.filter(region__iexact=region)

        customer_id = self.request.query_params.get('customer')
        if customer_id:
            queryset = queryset.filter(customer_id=customer_id)

        order_id = self.request.query_params.get('order')
        if order_id:
            queryset = queryset.filter(order_id=order_id)

        search = self.request.query_params.get('search')
        if search:
            queryset = queryset.filter(
                Q(site_number__icontains=search) |
                Q(site_name__icontains=search) |
                Q(site_city__icontains=search) |
                Q(site_address__icontains=search) |
                Q(customer__company_name__icontains=search)
            )

        return queryset

    def perform_create(self, serializer):
        serializer.save(
            tenant=self.request.tenant,
            created_by=self.request.user
        )

    @action(detail=True, methods=['post'], url_path='raise-ticket')
    def raise_ticket(self, request, pk=None):
        """
        Transition an OpenSite to TICKET_RAISED by creating a linked ServiceTicket.
        Payload may provide:
          - ticket_type (default INSTALLATION)
          - priority (default MEDIUM)
          - assigned_engineer (user id)
          - problem_description
          - sla_deadline
        """
        site = self.get_object()

        if site.status == 'CLOSED':
            raise ValidationError("Cannot raise a ticket for an already closed site.")

        ticket_type = request.data.get('ticket_type', 'INSTALLATION')
        priority = request.data.get('priority', 'MEDIUM')
        assigned_engineer_id = request.data.get('assigned_engineer') or request.data.get('assigned_engineer_id')

        if assigned_engineer_id:
            resolved_lead = _resolve_engineer_user(assigned_engineer_id)
            assigned_engineer_id = resolved_lead.id if resolved_lead else None

        secondary_ids = request.data.get('secondary_engineers') or []
        resolved_secondary_ids = []
        for sid in secondary_ids:
            sec_user = _resolve_engineer_user(sid)
            if sec_user and sec_user.id != assigned_engineer_id and sec_user.id not in resolved_secondary_ids:
                resolved_secondary_ids.append(sec_user.id)

        problem_description = request.data.get(
            'problem_description',
            f"On-site installation and commissioning for site {site.site_number} ({site.customer.company_name})."
        )
        sla_deadline = request.data.get('sla_deadline') or None

        with transaction.atomic():
            ticket = ServiceTicket.objects.create(
                tenant=request.tenant,
                customer=site.customer,
                site_location=site.site_address,
                region=site.region,
                ticket_type=ticket_type,
                priority=priority,
                intake_channel='INTERNAL',
                problem_description=problem_description,
                assigned_engineer_id=assigned_engineer_id if assigned_engineer_id else None,
                status='ASSIGNED' if assigned_engineer_id else 'UNASSIGNED',
                sla_deadline=sla_deadline,
                open_site=site,
                created_by=request.user
            )

            if resolved_secondary_ids:
                ticket.secondary_engineers.set(resolved_secondary_ids)

            site.linked_ticket = ticket
            site.status = 'TICKET_RAISED'
            site.save(update_fields=['linked_ticket', 'status', 'updated_at'])

        ticket.refresh_from_db()
        ticket_data = ServiceTicketSerializer(ticket, context={'request': request}).data
        site_data = OpenSiteSerializer(site, context={'request': request}).data

        return Response({
            'message': f"Service Ticket {ticket.ticket_number} created successfully.",
            'ticket': ticket_data,
            'open_site': site_data
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='close')
    def close_site(self, request, pk=None):
        """Mark OpenSite as closed."""
        site = self.get_object()
        site.status = 'CLOSED'
        site.closed_at = timezone.now()
        notes = request.data.get('closure_remarks') or request.data.get('notes')
        if notes:
            site.notes = f"{site.notes}\n{notes}".strip() if site.notes else notes
        site.save(update_fields=['status', 'closed_at', 'notes', 'updated_at'])

        return Response(OpenSiteSerializer(site, context={'request': request}).data)

    @action(detail=True, methods=['post'], url_path='close-site')
    def close_site_alias(self, request, pk=None):
        """Alias for close endpoint."""
        return self.close_site(request, pk=pk)


# ─────────────────────────────────────────────────────────────────────────────
# 8. ProfitabilityReportView / ProfitabilityReportViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ProfitabilityReportViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    Standalone ViewSet for Field Service Profitability Reports.
    Aggregates active contracts, approved visit labor and spare costs, and calculates
    gross profit and margin percent.
    Filters:
      - ?region=X
      - ?customer=uuid
      - ?margin_below=0 (red-flag threshold filter)
    Returns:
      List ordered by margin_percent ascending (worst margin first).
    """
    queryset = ServiceContract.objects.all()
    serializer_class = ProfitabilityReportSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'head', 'options']

    def list(self, request, *args, **kwargs):
        report_items = calculate_profitability_report(
            tenant=request.tenant,
            user=request.user,
            query_params=request.query_params
        )
        data = serialize_profitability_report(report_items, request)
        return Response(data)


# Alias for flexible routing / imports
ProfitabilityReportView = ProfitabilityReportViewSet


# ─────────────────────────────────────────────────────────────────────────────
# 13. ServiceRequirementViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceRequirementViewSet(ModelPermissionMixin, TenantModelViewSet):
    queryset = ServiceRequirement.objects.all().select_related(
        'visit', 'ticket', 'ticket__customer', 'product', 'created_by', 'decided_by', 'created_service_enquiry'
    )
    serializer_class = ServiceRequirementSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset()
        visit_id = self.request.query_params.get('visit')
        if visit_id:
            qs = qs.filter(visit_id=visit_id)
        ticket_id = self.request.query_params.get('ticket')
        if ticket_id:
            qs = qs.filter(ticket_id=ticket_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        urgency = self.request.query_params.get('urgency')
        if urgency:
            qs = qs.filter(urgency=urgency)
        return qs

    @action(detail=True, methods=['post'], url_path='decide')
    @transaction.atomic
    def decide(self, request, pk=None):
        """
        Manager review for on-site requirement:
          - APPROVE_FREE: Covered under warranty/AMC -> routes to dispatch
          - APPROVE_BILLABLE: Auto-creates a ServiceEnquiry linked to this requirement & visit
          - REJECT: Denies with reason
          - INFO_REQUESTED: Asks engineer for more details
        """
        _require_manager_role(request, "review and decide on field service requirements")
        req = self.get_object()

        decision = (request.data.get('decision') or request.data.get('action') or '').strip().upper()
        valid_decisions = ('APPROVE_FREE', 'APPROVE_BILLABLE', 'REJECT', 'INFO_REQUESTED')
        if decision not in valid_decisions:
            raise ValidationError({
                'decision': f"Invalid decision '{decision}'. Choose from: {', '.join(valid_decisions)}."
            })

        notes = request.data.get('manager_notes', '').strip()
        req.manager_decision = decision
        req.manager_notes = notes
        req.decided_by = request.user
        req.decided_at = timezone.now()

        if decision == 'APPROVE_FREE':
            req.status = 'APPROVED_FREE'
            req.save()
            msg = f"Requirement {req.requirement_number} approved as free supply under warranty/contract."
            return Response({
                "message": msg,
                "detail": msg,
                "requirement": ServiceRequirementSerializer(req, context={'request': request}).data
            })

        elif decision == 'APPROVE_BILLABLE':
            req.status = 'APPROVED_BILLABLE'

            customer = None
            if req.visit and req.visit.ticket:
                customer = req.visit.ticket.customer
            elif req.ticket:
                customer = req.ticket.customer

            if not customer:
                raise ValidationError("Cannot create ServiceEnquiry: Customer not associated with this requirement's ticket/visit.")

            engineer_name = req.visit.engineer.get_full_name() or req.visit.engineer.username if req.visit and req.visit.engineer else 'Field Engineer'
            visit_num = req.visit.visit_number if req.visit else 'On-site visit'
            scope_desc = (
                f"Spares requirement flagged during {visit_num} by {engineer_name}.\n"
                f"Part: {req.part_no or 'N/A'} - {req.description} (Qty: {req.quantity} {req.unit})\n"
                f"Reason: {req.reason or 'Not specified'}\n"
                f"Manager Note: {notes}"
            )

            enquiry = ServiceEnquiry.objects.create(
                tenant=req.tenant,
                customer=customer,
                subject=f"Spares / Replacement: {req.description} ({req.part_no or 'Ad-hoc'})",
                origin='VISIT_REQUIREMENT',
                linked_ticket=req.ticket or (req.visit.ticket if req.visit else None),
                linked_visit=req.visit,
                linked_contract=req.visit.service_contract if req.visit else None,
                linked_requirement=req,
                service_type='SPARES_SUPPLY',
                site_address=req.visit.ticket.site_location if req.visit and req.visit.ticket else '',
                region=req.visit.ticket.region if req.visit and req.visit.ticket else (customer.region or 'WEST'),
                scope_of_work=scope_desc,
                priority='HIGH' if req.urgency in ('HIGH', 'CRITICAL') else 'MEDIUM',
                status='NEW',
                assigned_to=req.visit.engineer if req.visit and req.visit.engineer else None,
                created_by=request.user
            )

            req.created_service_enquiry = enquiry
            req.save()

            msg = f"Requirement {req.requirement_number} approved as billable. Generated Service Enquiry {enquiry.enquiry_number}."
            serializer_ctx = {'request': request}
            return Response({
                "message": msg,
                "detail": msg,
                "requirement": ServiceRequirementSerializer(req, context=serializer_ctx).data,
                "service_enquiry": ServiceEnquirySerializer(enquiry, context=serializer_ctx).data,
                "enquiry": ServiceEnquirySerializer(enquiry, context=serializer_ctx).data
            })

        elif decision == 'REJECT':
            if not notes:
                raise ValidationError({'manager_notes': 'Notes/reason required when rejecting a requirement.'})
            req.status = 'REJECTED'
            req.save()
            msg = f"Requirement {req.requirement_number} rejected."
            return Response({
                "message": msg,
                "detail": msg,
                "requirement": ServiceRequirementSerializer(req, context={'request': request}).data
            })

        elif decision == 'INFO_REQUESTED':
            req.status = 'INFO_REQUESTED'
            req.save()
            msg = f"Requirement {req.requirement_number} returned to engineer for clarification."
            return Response({
                "message": msg,
                "detail": msg,
                "requirement": ServiceRequirementSerializer(req, context={'request': request}).data
            })


# ─────────────────────────────────────────────────────────────────────────────
# 14. ServiceEnquiryViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceEnquiryViewSet(ModelPermissionMixin, TenantModelViewSet):
    queryset = ServiceEnquiry.objects.all().select_related(
        'customer', 'poc', 'assigned_to', 'created_by',
        'linked_ticket', 'linked_visit', 'linked_contract', 'linked_requirement'
    ).prefetch_related('quotations')
    serializer_class = ServiceEnquirySerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset()
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        origin = self.request.query_params.get('origin')
        if origin:
            qs = qs.filter(origin=origin)
        region = self.request.query_params.get('region')
        if region:
            qs = qs.filter(region=region)
        service_type = self.request.query_params.get('service_type')
        if service_type:
            qs = qs.filter(service_type=service_type)
        assigned_to = self.request.query_params.get('assigned_to')
        if assigned_to:
            qs = qs.filter(assigned_to_id=assigned_to)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(enquiry_number__icontains=search) |
                Q(subject__icontains=search) |
                Q(customer__company_name__icontains=search) |
                Q(site_city__icontains=search)
            )
        return qs

    @action(detail=True, methods=['post'], url_path='generate-quotation')
    @transaction.atomic
    def generate_quotation(self, request, pk=None):
        """
        Initializes a draft ServiceQuotation from this ServiceEnquiry.
        Pre-populates service lines or product/spare lines if linked to a requirement.
        """
        enquiry = self.get_object()

        # Enforce single quotation per enquiry rule
        if enquiry.quotations.exists():
            existing_quotation = enquiry.quotations.first()
            return Response({
                "message": f"A service quotation ({existing_quotation.quotation_number}) has already been generated for this enquiry.",
                "quotation": ServiceQuotationSerializer(existing_quotation, context={'request': request}).data,
                "quotation_id": str(existing_quotation.id),
                "quotation_number": existing_quotation.quotation_number
            }, status=status.HTTP_400_BAD_REQUEST)

        quotation = ServiceQuotation.objects.create(
            tenant=enquiry.tenant,
            enquiry=enquiry,
            quotation_date=timezone.now().date(),
            currency=enquiry.currency or 'INR',
            scope_of_work=enquiry.scope_of_work,
            review_status='UNDER_REVIEW',
            visibility='INTERNAL',
            client_status='DRAFT',
            created_by=request.user
        )

        if enquiry.linked_requirement:
            req = enquiry.linked_requirement
            ServiceQuotationLineItem.objects.create(
                quotation=quotation,
                line_type='PRODUCT_SPARE' if req.requirement_type in ('SPARE', 'CONSUMABLE', 'ACCESSORY') else 'SERVICE',
                product=req.product,
                part_no=req.part_no,
                item_name=req.description,
                description=f"Requirement ref: {req.requirement_number}. {req.reason}",
                quantity=req.quantity,
                unit=req.unit,
                unit_price=Decimal('0'),
                tax_percent=Decimal('18.0')
            )
        elif enquiry.service_type:
            ServiceQuotationLineItem.objects.create(
                quotation=quotation,
                line_type='SERVICE',
                service_type=enquiry.service_type,
                billing_unit='MANDAY',
                billing_frequency='ONE_TIME',
                man_days=Decimal('1.0'),
                item_name=enquiry.subject or f"{enquiry.get_service_type_display()} Service",
                description=enquiry.scope_of_work or 'Service execution on site',
                instruments_covered=enquiry.instruments_covered or [],
                quantity=Decimal('1.0'),
                unit='MANDAY',
                unit_price=Decimal('0'),
                tax_percent=Decimal('18.0')
            )

        quotation.recalculate_totals()

        if enquiry.status == 'NEW':
            enquiry.status = 'QUOTED'
            enquiry.save(update_fields=['status', 'updated_at'])

        return Response({
            "message": f"Generated draft Service Quotation {quotation.quotation_number} from enquiry {enquiry.enquiry_number}.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data,
            "quotation_id": str(quotation.id),
            "quotation_number": quotation.quotation_number
        }, status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
# 15. ServiceQuotationViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceQuotationViewSet(ModelPermissionMixin, TenantModelViewSet):
    queryset = ServiceQuotation.objects.all().select_related(
        'enquiry', 'enquiry__customer', 'created_by'
    ).prefetch_related('line_items')
    serializer_class = ServiceQuotationSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get_queryset(self):
        qs = super().get_queryset()
        enquiry_id = self.request.query_params.get('enquiry')
        if enquiry_id:
            qs = qs.filter(enquiry_id=enquiry_id)
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(enquiry__customer_id=customer_id)
        review_status = self.request.query_params.get('review_status')
        if review_status:
            qs = qs.filter(review_status=review_status)
        client_status = self.request.query_params.get('client_status')
        if client_status:
            qs = qs.filter(client_status=client_status)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(quotation_number__icontains=search) |
                Q(enquiry__customer__company_name__icontains=search) |
                Q(enquiry__enquiry_number__icontains=search)
            )
        return qs

    @action(detail=True, methods=['post'], url_path='submit-review')
    def submit_review(self, request, pk=None):
        quotation = self.get_object()
        quotation.review_status = 'UNDER_REVIEW'
        quotation.save(update_fields=['review_status', 'updated_at'])
        return Response({
            "message": f"Quotation {quotation.quotation_number} submitted for manager review.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        _require_manager_role(request, "approve service quotations")
        quotation = self.get_object()
        quotation.review_status = 'APPROVED'
        quotation.visibility = 'EXTERNAL'
        quotation.client_status = 'DRAFT'
        quotation.manager_remark = request.data.get('manager_remark', '')
        quotation.save(update_fields=['review_status', 'visibility', 'client_status', 'manager_remark', 'updated_at'])
        return Response({
            "message": f"Quotation {quotation.quotation_number} approved.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        _require_manager_role(request, "reject service quotations")
        quotation = self.get_object()
        remark = request.data.get('manager_remark', '').strip()
        if not remark:
            raise ValidationError({'manager_remark': 'Manager remark is required when rejecting a quotation.'})
        quotation.review_status = 'REJECTED'
        quotation.manager_remark = remark
        quotation.rejected_at = timezone.now()
        quotation.visibility = 'INTERNAL'
        quotation.save(update_fields=['review_status', 'manager_remark', 'rejected_at', 'visibility', 'updated_at'])
        return Response({
            "message": f"Quotation {quotation.quotation_number} rejected.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='send-to-client')
    def send_to_client(self, request, pk=None):
        quotation = self.get_object()
        if quotation.review_status != 'APPROVED':
            raise ValidationError("Quotation must be approved by manager before sending to client.")
        quotation.client_status = 'SENT'
        quotation.save(update_fields=['client_status', 'updated_at'])
        return Response({
            "message": f"Quotation {quotation.quotation_number} marked as sent to client.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='mark-negotiating')
    def mark_negotiating(self, request, pk=None):
        quotation = self.get_object()
        quotation.client_status = 'UNDER_NEGOTIATION'
        quotation.save(update_fields=['client_status', 'updated_at'])
        return Response({
            "message": f"Quotation {quotation.quotation_number} moved to under negotiation.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='mark-accepted')
    def mark_accepted(self, request, pk=None):
        quotation = self.get_object()
        quotation.client_status = 'ACCEPTED'
        po_number = request.data.get('po_number')
        if po_number is not None:
            quotation.po_number = str(po_number).strip()
        po_date = request.data.get('po_date')
        if po_date is not None and str(po_date).strip() != '':
            quotation.po_date = po_date
        quotation.save(update_fields=['client_status', 'po_number', 'po_date', 'updated_at'])

        if quotation.enquiry and quotation.enquiry.status not in ('PO_RECEIVED', 'CLOSED'):
            quotation.enquiry.status = 'PO_RECEIVED'
            quotation.enquiry.save(update_fields=['status', 'updated_at'])

        return Response({
            "message": f"Quotation {quotation.quotation_number} accepted by client.",
            "quotation": ServiceQuotationSerializer(quotation, context={'request': request}).data
        })

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser], url_path='upload_po')
    def upload_po(self, request, pk=None):
        quotation = self.get_object()
        file_obj = request.FILES.get('po_file') or request.FILES.get('file')
        if not file_obj:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)
        quotation.po_attachment = file_obj
        quotation.save(update_fields=['po_attachment', 'updated_at'])
        if hasattr(quotation, 'soa') and quotation.soa and not quotation.soa.po_attachment:
            quotation.soa.po_attachment = file_obj
            quotation.soa.save(update_fields=['po_attachment', 'updated_at'])
        url = request.build_absolute_uri(quotation.po_attachment.url) if quotation.po_attachment else None
        return Response({
            "message": "PO attachment uploaded successfully.",
            "po_attachment_url": url,
            "po_attachment_name": quotation.po_attachment.name.split('/')[-1] if quotation.po_attachment else None
        })

    @action(detail=True, methods=["delete"], url_path='po-attachment')
    def delete_po_attachment(self, request, pk=None):
        quotation = self.get_object()
        if quotation.po_attachment:
            quotation.po_attachment.delete(save=False)
            quotation.po_attachment = None
            quotation.save(update_fields=['po_attachment', 'updated_at'])
        return Response({"message": "PO attachment deleted successfully."})

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser], url_path='upload_file')
    def upload_file(self, request, pk=None):
        quotation = self.get_object()
        if 'file' not in request.FILES:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)
        attachment = ServiceQuotationAttachment.objects.create(
            quotation=quotation,
            file=request.FILES['file']
        )
        serializer = ServiceQuotationAttachmentSerializer(attachment, context={'request': request})
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def attachments(self, request, pk=None):
        quotation = self.get_object()
        serializer = ServiceQuotationAttachmentSerializer(quotation.attachments.all(), many=True, context={'request': request})
        return Response(serializer.data)

    @action(detail=True, methods=["delete"], url_path="attachments/(?P<attachment_id>[^/.]+)")
    def delete_attachment(self, request, pk=None, attachment_id=None):
        quotation = self.get_object()
        try:
            attachment = quotation.attachments.get(id=attachment_id)
            attachment.file.delete(save=False)
            attachment.delete()
            return Response(status=status.HTTP_204_NO_CONTENT)
        except ServiceQuotationAttachment.DoesNotExist:
            return Response({"error": "Attachment not found"}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=True, methods=['post'], url_path='generate-soa')
    @transaction.atomic
    def generate_soa(self, request, pk=None):
        """
        Generate ServiceOA (Order Acknowledgement) from an approved ServiceQuotation.
        Mirrors quotation lines into SOA lines.
        """
        quotation = self.get_object()
        if quotation.review_status != 'APPROVED':
            raise ValidationError("Cannot generate Service OA: Quotation is not approved.")

        po_num = request.data.get('po_number')
        if po_num:
            quotation.po_number = str(po_num).strip()
        po_dt = request.data.get('po_date')
        if po_dt and str(po_dt).strip() != '':
            quotation.po_date = po_dt
        quotation.client_status = 'ACCEPTED'
        quotation.save(update_fields=['po_number', 'po_date', 'client_status', 'updated_at'])

        if hasattr(quotation, 'soa') and quotation.soa:
            soa = quotation.soa
            return Response({
                "id": str(soa.id),
                "soa_id": str(soa.id),
                "soa_number": soa.soa_number,
                "status": soa.status,
                "message": f"Service OA {soa.soa_number} already exists for this quotation.",
                "soa": ServiceOASerializer(soa, context={'request': request}).data
            })

        customer = quotation.enquiry.customer
        billing_snap = {
            'company_name': customer.company_name,
            'address': getattr(customer, 'billing_address', ''),
            'gst_number': getattr(customer, 'gst_number', ''),
            'contact_person': quotation.enquiry.poc_name,
            'contact_phone': quotation.enquiry.poc_phone,
            'contact_email': quotation.enquiry.poc_email,
        }
        shipping_snap = {
            'company_name': customer.company_name,
            'address': quotation.enquiry.site_address or getattr(customer, 'shipping_address', ''),
            'city': quotation.enquiry.site_city,
            'region': quotation.enquiry.region or customer.region or 'WEST',
        }

        soa = ServiceOA.objects.create(
            tenant=quotation.tenant,
            quotation=quotation,
            customer=customer,
            po_number=quotation.po_number or request.data.get('po_number', ''),
            po_date=quotation.po_date or request.data.get('po_date', None),
            po_attachment=quotation.po_attachment if quotation.po_attachment else None,
            billing_snapshot=billing_snap,
            shipping_snapshot=shipping_snap,
            currency=quotation.currency,
            exchange_rate=quotation.exchange_rate,
            service_total=quotation.service_total,
            spare_total=quotation.spare_total,
            tax_amount=quotation.tax_amount,
            grand_total=quotation.grand_total,
            status='PENDING',
            created_by=request.user
        )

        for q_line in quotation.line_items.all():
            ServiceOALineItem.objects.create(
                soa=soa,
                quotation_line_item=q_line,
                line_type=q_line.line_type,
                service_type=q_line.service_type,
                billing_unit=q_line.billing_unit,
                billing_frequency=q_line.billing_frequency,
                man_days=q_line.man_days,
                instruments_covered=q_line.instruments_covered,
                sac_code=q_line.sac_code,
                product=q_line.product,
                part_no=q_line.part_no,
                hsn_code=q_line.hsn_code,
                item_name=q_line.item_name,
                description=q_line.description,
                quantity=q_line.quantity,
                unit=q_line.unit,
                unit_price=q_line.unit_price,
                tax_percent=q_line.tax_percent,
                tax_amount=q_line.tax_amount,
                line_total=q_line.line_total
            )

        return Response({
            "id": str(soa.id),
            "soa_id": str(soa.id),
            "soa_number": soa.soa_number,
            "status": soa.status,
            "message": f"Generated Service OA {soa.soa_number} from Quotation {quotation.quotation_number}.",
            "soa": ServiceOASerializer(soa, context={'request': request}).data
        }, status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
# 16. ServiceOAViewSet
# ─────────────────────────────────────────────────────────────────────────────

class ServiceOAViewSet(ModelPermissionMixin, TenantModelViewSet):
    queryset = ServiceOA.objects.all().select_related(
        'quotation', 'customer', 'created_by'
    ).prefetch_related('line_items', 'service_contracts')
    serializer_class = ServiceOASerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset()
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(soa_number__icontains=search) |
                Q(customer__company_name__icontains=search) |
                Q(po_number__icontains=search)
            )
        return qs

    @action(detail=True, methods=['post'], url_path='confirm')
    @transaction.atomic
    def confirm(self, request, pk=None):
        """
        Confirm Service OA:
          - Transitions status: PENDING/DRAFT -> CONFIRMED
          - Explicitly spawns one ServiceContract per service line item!
          - Eliminates all heuristic guessing from signals.
        """
        soa = self.get_object()
        if soa.status == 'CONFIRMED':
            return Response({
                "message": f"Service OA {soa.soa_number} is already confirmed.",
                "soa": ServiceOASerializer(soa, context={'request': request}).data
            })

        soa.status = 'CONFIRMED'
        soa.save(update_fields=['status', 'updated_at'])

        # Explicitly spawn ServiceContracts
        service_lines = soa.line_items.filter(line_type='SERVICE')
        created_contracts = []

        for line in service_lines:
            existing = ServiceContract.objects.filter(service_oa_line_item=line).first()
            if not existing:
                contract = ServiceContract.objects.create(
                    tenant=soa.tenant,
                    service_oa=soa,
                    service_oa_line_item=line,
                    customer=soa.customer,
                    service_type=line.service_type or 'AMC',
                    billing_unit=line.billing_unit or 'MANDAY',
                    billing_frequency=line.billing_frequency or 'ONE_TIME',
                    total_man_days_sold=line.man_days if line.man_days > 0 else line.quantity,
                    contract_value=line.line_total,
                    region=soa.shipping_snapshot.get('region') or soa.customer.region or 'WEST',
                    instruments_covered=line.instruments_covered or [],
                    sac_code=line.sac_code or '',
                    status='ACTIVE'
                )
                created_contracts.append(contract.contract_number)

        return Response({
            "message": f"Service OA {soa.soa_number} confirmed successfully. Spawned {len(created_contracts)} service contracts.",
            "contracts_created": created_contracts,
            "soa": ServiceOASerializer(soa, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        _require_manager_role(request, "cancel service order acknowledgements")
        soa = self.get_object()
        reason = request.data.get('cancellation_reason', '').strip()
        if not reason:
            raise ValidationError({'cancellation_reason': 'Cancellation reason is required.'})

        soa.status = 'CANCELLED'
        soa.is_cancelled = True
        soa.cancellation_reason = reason
        soa.cancelled_at = timezone.now()
        soa.save(update_fields=['status', 'is_cancelled', 'cancellation_reason', 'cancelled_at', 'updated_at'])

        return Response({
            "message": f"Service OA {soa.soa_number} cancelled.",
            "soa": ServiceOASerializer(soa, context={'request': request}).data
        })



# Alias for flexible routing / imports
ProfitabilityReportView = ProfitabilityReportViewSet


class ServiceInvoiceViewSet(ModelPermissionMixin, TenantModelViewSet):
    """
    ViewSet for managing Field Service GST Tax Invoices.
    Supports generation from Service OA, Service Contracts, and completed Service Visits.
    """
    queryset = ServiceInvoice.objects.all().select_related(
        'customer', 'service_oa', 'service_contract',
        'service_ticket', 'service_visit', 'created_by'
    ).prefetch_related('line_items')
    serializer_class = ServiceInvoiceSerializer
    permission_classes = [IsAuthenticated]

    def check_permissions(self, request):
        tenant_user = _get_tenant_user(request)
        if tenant_user and tenant_user.role in ['manager', 'employee', 'admin']:
            super(ModelPermissionMixin, self).check_permissions(request)
            return
        super().check_permissions(request)

    def get_queryset(self):
        qs = super().get_queryset()
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)

        status_param = self.request.query_params.get('status')
        if status_param and status_param != 'ALL':
            qs = qs.filter(status=status_param)

        soa_id = self.request.query_params.get('service_oa')
        if soa_id:
            qs = qs.filter(service_oa_id=soa_id)

        contract_id = self.request.query_params.get('service_contract')
        if contract_id:
            qs = qs.filter(service_contract_id=contract_id)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                Q(invoice_number__icontains=search) |
                Q(customer__company_name__icontains=search) |
                Q(po_number__icontains=search)
            )
        return qs

    def perform_create(self, serializer):
        serializer.save(
            tenant=self.request.tenant,
            created_by=self.request.user
        )

    @action(detail=False, methods=['get'], url_path='prefill')
    def prefill(self, request):
        """
        Pre-fills invoice payload from a source entity (SOA, CONTRACT, or VISIT).
        """
        source_type = request.query_params.get('source_type')
        source_id = request.query_params.get('source_id')

        if not source_id or not source_type:
            return Response(
                {"detail": "Both source_type and source_id are required."},
                status=status.HTTP_400_BAD_REQUEST
            )

        data = {
            'source_type': source_type,
            'source_id': source_id,
            'line_items': [],
        }

        if source_type == 'SOA':
            soa = ServiceOA.objects.filter(id=source_id, tenant=request.tenant).first()
            if not soa:
                return Response({"detail": "Service OA not found."}, status=status.HTTP_404_NOT_FOUND)

            cust = soa.customer
            cust_bill_fallback, cust_ship_fallback = _get_customer_address_snapshots(cust)

            data['customer'] = str(soa.customer_id)
            data['customer_name'] = cust.company_name if cust else ''
            data['service_oa'] = str(soa.id)
            data['soa_number'] = soa.soa_number
            data['invoice_type'] = 'SOA_BILLING'
            data['po_number'] = soa.po_number or ''
            data['po_date'] = str(soa.po_date) if soa.po_date else ''

            bill_to = dict(soa.billing_snapshot or {})
            for k, v in cust_bill_fallback.items():
                if not bill_to.get(k):
                    bill_to[k] = v

            ship_to = dict(soa.shipping_snapshot or {})
            for k, v in cust_ship_fallback.items():
                if not ship_to.get(k):
                    ship_to[k] = v

            data['bill_to'] = bill_to
            data['ship_to'] = ship_to
            data['state_code'] = bill_to.get('state', '') or bill_to.get('state_code', '')
            data['place_of_supply'] = bill_to.get('city', '') or bill_to.get('state', '')
            data['contact_name'] = bill_to.get('contact_person', '')
            data['contact_phone'] = bill_to.get('contact_phone', '')
            data['contact_email'] = bill_to.get('contact_email', '')
            data['currency'] = soa.currency
            data['exchange_rate'] = str(soa.exchange_rate)

            lines = []
            for item in soa.line_items.all():
                lines.append({
                    'service_oa_line_item': str(item.id),
                    'line_type': item.line_type,
                    'service_type': item.service_type,
                    'item_name': item.item_name,
                    'description': item.description,
                    'sac_code': item.sac_code or ('9987' if item.line_type == 'SERVICE' else ''),
                    'hsn_code': item.hsn_code or ('8421' if item.line_type != 'SERVICE' else ''),
                    'quantity': str(item.quantity),
                    'unit': item.unit,
                    'unit_price': str(item.unit_price),
                    'tax_percent': str(item.tax_percent),
                    'line_total': str(item.line_total),
                })
            data['line_items'] = lines

        elif source_type == 'CONTRACT':
            contract = ServiceContract.objects.filter(id=source_id, tenant=request.tenant).first()
            if not contract:
                return Response({"detail": "Service Contract not found."}, status=status.HTTP_404_NOT_FOUND)

            cust = contract.customer
            cust_bill_fallback, cust_ship_fallback = _get_customer_address_snapshots(cust)

            data['customer'] = str(contract.customer_id)
            data['customer_name'] = cust.company_name if cust else ''
            data['service_contract'] = str(contract.id)
            data['contract_number'] = contract.contract_number
            if contract.service_oa:
                data['service_oa'] = str(contract.service_oa_id)
                data['soa_number'] = contract.service_oa.soa_number
                data['po_number'] = contract.service_oa.po_number or ''
                data['po_date'] = str(contract.service_oa.po_date) if contract.service_oa.po_date else ''

            data['invoice_type'] = 'CONTRACT_AMC'
            data['bill_to'] = cust_bill_fallback
            data['ship_to'] = cust_ship_fallback
            data['state_code'] = cust_bill_fallback.get('state', '')
            data['place_of_supply'] = cust_bill_fallback.get('city', '') or cust_bill_fallback.get('state', '')
            data['contact_name'] = cust_bill_fallback.get('contact_person', '')
            data['contact_phone'] = cust_bill_fallback.get('contact_phone', '')
            data['contact_email'] = cust_bill_fallback.get('contact_email', '')

            data['line_items'] = [{
                'service_contract': str(contract.id),
                'line_type': 'SERVICE',
                'service_type': contract.service_type,
                'item_name': f"{contract.get_service_type_display()} — {contract.billing_frequency.capitalize()} Installment",
                'description': f"Covering {len(contract.instruments_covered)} instruments. Contract ref: {contract.contract_number}",
                'sac_code': contract.sac_code or '9987',
                'hsn_code': '',
                'quantity': '1',
                'unit': contract.billing_unit or 'LOT',
                'unit_price': str(contract.contract_value),
                'tax_percent': '18.00',
                'line_total': str(contract.contract_value),
            }]

        elif source_type == 'VISIT':
            visit = ServiceVisit.objects.filter(id=source_id, tenant=request.tenant).first()
            if not visit:
                return Response({"detail": "Service Visit not found."}, status=status.HTTP_404_NOT_FOUND)

            cust = None
            if visit.ticket and visit.ticket.customer:
                cust = visit.ticket.customer
            elif visit.service_contract:
                cust = visit.service_contract.customer

            if cust:
                cust_bill_fallback, cust_ship_fallback = _get_customer_address_snapshots(cust)
                data['customer'] = str(cust.id)
                data['customer_name'] = cust.company_name
                data['bill_to'] = cust_bill_fallback
                data['ship_to'] = cust_ship_fallback
                data['state_code'] = cust_bill_fallback.get('state', '')
                data['place_of_supply'] = cust_bill_fallback.get('city', '') or cust_bill_fallback.get('state', '')
                data['contact_name'] = cust_bill_fallback.get('contact_person', '')
                data['contact_phone'] = cust_bill_fallback.get('contact_phone', '')
                data['contact_email'] = cust_bill_fallback.get('contact_email', '')

            data['service_visit'] = str(visit.id)
            data['visit_number'] = visit.visit_number
            if visit.ticket:
                data['service_ticket'] = str(visit.ticket_id)
                data['ticket_number'] = visit.ticket.ticket_number
            if visit.service_contract:
                data['service_contract'] = str(visit.service_contract_id)
                data['contract_number'] = visit.service_contract.contract_number

            data['invoice_type'] = 'VISIT_COMPLETION'

            lines = [{
                'line_type': 'SERVICE',
                'service_type': visit.ticket.ticket_type if visit.ticket else 'BREAKDOWN',
                'item_name': f"Field Service Visit Charge — {visit.visit_number}",
                'description': visit.work_performed or 'On-site engineering visit & testing',
                'sac_code': '9987',
                'hsn_code': '',
                'quantity': str(visit.man_days_consumed if visit.man_days_consumed > 0 else 1),
                'unit': 'DAYS',
                'unit_price': '6500.00',
                'tax_percent': '18.00',
                'line_total': str((visit.man_days_consumed if visit.man_days_consumed > 0 else 1) * Decimal('6500.00')),
            }]

            for spare in visit.spares_consumed.all():
                unit_price = spare.unit_sell_price if spare.unit_sell_price > 0 else spare.unit_cost_price
                qty = spare.quantity or Decimal('1.00')
                lines.append({
                    'line_type': 'PRODUCT_SPARE',
                    'service_type': '',
                    'item_name': spare.product.name if spare.product else (spare.part_no or 'Spare Part'),
                    'description': spare.description or f"Part No: {spare.part_no or '—'}",
                    'sac_code': '',
                    'hsn_code': getattr(spare.product, 'hsn_code', '8421') if spare.product else '8421',
                    'quantity': str(qty),
                    'unit': 'NOS',
                    'unit_price': str(unit_price),
                    'tax_percent': '18.00',
                    'line_total': str(qty * unit_price),
                })
            data['line_items'] = lines

        return Response(data)

    @action(detail=True, methods=['post'], url_path='confirm')
    @transaction.atomic
    def confirm(self, request, pk=None):
        """
        Confirm Service Invoice:
          - Transitions status from DRAFT -> CONFIRMED
          - Recalculates final totals
        """
        invoice = self.get_object()
        if invoice.status == 'CONFIRMED':
            return Response({
                "message": f"Service Invoice {invoice.invoice_number} is already confirmed.",
                "invoice": ServiceInvoiceSerializer(invoice, context={'request': request}).data
            })

        invoice.status = 'CONFIRMED'
        invoice.save(update_fields=['status', 'updated_at'])
        invoice.recalculate_totals()

        # ERP Finance Integration (safe hook)
        try:
            from apps.finance.models_erp import ErpDocument, ErpDocType, ErpDocStatus
            # Check if an ErpDocument already exists
            ErpDocument.objects.get_or_create(
                tenant=invoice.tenant,
                doc_type=ErpDocType.SALES_INVOICE,
                erp_id=str(invoice.id),
                defaults={
                    'erp_number': invoice.invoice_number,
                    'doc_date': invoice.invoice_date,
                    'party_name': invoice.customer.company_name,
                    'amount': invoice.grand_total,
                    'status': ErpDocStatus.WAITING,
                    'created_by': request.user,
                }
            )
        except Exception:
            pass

        return Response({
            "message": f"Service Invoice {invoice.invoice_number} confirmed successfully.",
            "invoice": ServiceInvoiceSerializer(invoice, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        """
        Cancel Service Invoice.
        """
        invoice = self.get_object()
        reason = request.data.get('reason', '')
        invoice.status = 'CANCELLED'
        invoice.is_cancelled = True
        invoice.cancellation_reason = reason
        invoice.cancelled_at = timezone.now()
        invoice.save(update_fields=['status', 'is_cancelled', 'cancellation_reason', 'cancelled_at', 'updated_at'])

        return Response({
            "message": f"Service Invoice {invoice.invoice_number} cancelled.",
            "invoice": ServiceInvoiceSerializer(invoice, context={'request': request}).data
        })
