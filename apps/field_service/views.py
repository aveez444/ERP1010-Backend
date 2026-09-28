# apps/field_service/views.py

from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser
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
    ServiceDocument, ServiceVisitPhoto,
)
from .serializers import (
    EngineerProfileSerializer,
    ServiceContractSerializer, ServiceContractListSerializer,
    ServiceTicketSerializer, ServiceTicketListSerializer,
    ServiceVisitSerializer, ServiceVisitListSerializer,
    ServiceDocumentSerializer, ServiceVisitPhotoSerializer,
    ProfitabilityReportSerializer,
)


def _get_tenant_user(request):
    """Safely fetch TenantUser for the current user and tenant."""
    return TenantUser.objects.filter(
        user=request.user,
        tenant=request.tenant
    ).first()


def _require_manager_role(request, action_description="perform this action"):
    """Enforce manager-only access."""
    tenant_user = _get_tenant_user(request)
    if not tenant_user or tenant_user.role != 'manager':
        raise PermissionDenied(f"Only managers are allowed to {action_description}.")
    return tenant_user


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
        # Sum cost of all APPROVED visits for this contract
        approved_visits = [v for v in contract.visits.all() if v.status == 'APPROVED']
        total_cost = Decimal('0.00')
        for visit in approved_visits:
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
        # Auto-provision EngineerProfile for any active tenant employee who doesn't have one yet
        if hasattr(self.request, 'tenant') and self.request.tenant:
            tenant_employees = TenantUser.objects.filter(
                tenant=self.request.tenant,
                is_active=True
            ).select_related('user')

            for tu in tenant_employees:
                if not EngineerProfile.objects.filter(user=tu.user, tenant=self.request.tenant).exists():
                    EngineerProfile.objects.create(
                        user=tu.user,
                        tenant=self.request.tenant,
                        primary_region='WEST',
                        skill_level='MID',
                        base_daily_rate=Decimal('2500.00'),
                        region_allowance=Decimal('500.00'),
                        is_active_field_engineer=True,
                    )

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

    def perform_update(self, serializer):
        instance = self.get_object()
        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            if instance.user != self.request.user:
                raise PermissionDenied("You can only update your own engineer profile.")
        serializer.save()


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

        return queryset

    def perform_create(self, serializer):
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
        serializer.save()

    @action(detail=True, methods=['post'], url_path='assign')
    def assign(self, request, pk=None):
        """
        Assign an engineer to this ticket and update status to ASSIGNED.
        Payload:
          - assigned_engineer / engineer: User UUID (required)
          - secondary_engineers: array of User UUIDs (optional)
        """
        ticket = self.get_object()
        engineer_id = request.data.get('assigned_engineer') or request.data.get('engineer')
        if not engineer_id:
            raise ValidationError({"assigned_engineer": "Engineer ID is required."})

        from django.contrib.auth.models import User
        try:
            engineer = User.objects.get(id=engineer_id)
        except (User.DoesNotExist, ValueError):
            raise ValidationError({"assigned_engineer": "Engineer user not found."})

        # Ensure target engineer belongs to current tenant
        if not TenantUser.objects.filter(user=engineer, tenant=request.tenant, is_active=True).exists():
            raise ValidationError({"assigned_engineer": "User is not an active member of this organization."})

        ticket.assigned_engineer = engineer
        ticket.status = 'ASSIGNED'

        secondary_ids = request.data.get('secondary_engineers')
        if secondary_ids is not None:
            ticket.secondary_engineers.set(secondary_ids)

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
    ).prefetch_related('instruments', 'spares_consumed', 'photos')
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
        ).prefetch_related('instruments', 'spares_consumed', 'photos')

        tenant_user = _get_tenant_user(self.request)
        if tenant_user and tenant_user.role == 'employee':
            queryset = queryset.filter(engineer=self.request.user)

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

        if instance.status in ('APPROVED', 'SUBMITTED'):
            raise PermissionDenied(
                f"Cannot modify visit with status '{instance.status}'. Only DRAFT or REJECTED visits can be edited."
            )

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

        if visit.status != 'SUBMITTED':
            raise ValidationError(
                f"Cannot approve visit with status '{visit.status}'. Only SUBMITTED visits can be approved."
            )

        now = timezone.now()
        visit.status = 'APPROVED'
        visit.approved_by = request.user
        visit.approved_at = now
        visit.rejection_reason = ''
        visit.save(update_fields=['status', 'approved_by', 'approved_at', 'rejection_reason', 'updated_at'])

        # Update contract entitlement consumption
        if visit.service_contract:
            contract = ServiceContract.objects.select_for_update().get(id=visit.service_contract_id)
            contract.man_days_consumed = (contract.man_days_consumed or Decimal('0')) + (visit.man_days_consumed or Decimal('0'))
            contract.save()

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

        if visit.status != 'SUBMITTED':
            raise ValidationError(
                f"Cannot reject visit with status '{visit.status}'. Only SUBMITTED visits can be rejected."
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
# 7. ProfitabilityReportView / ProfitabilityReportViewSet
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
