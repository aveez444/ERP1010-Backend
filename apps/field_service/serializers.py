# apps/field_service/serializers.py

"""
Serializers for Field Service Module in ApoCorp ERP.

Follows ApoCorp multi-tenant patterns:
- Explicit field definitions with ModelSerializer
- Flat IDs for write payloads, nested representations for read queries
- Dynamic computation of engineer cost rates, contract entitlement, visit costs,
  and profitability analysis
- Atomic nested transactions for ServiceVisit (instruments, spares, photos)
"""

from decimal import Decimal
from django.contrib.auth.models import User
from django.db import transaction
from rest_framework import serializers

from .models import (
    EngineerProfile, ServiceContract, ServiceTicket,
    ServiceVisit, ServiceVisitInstrument, ServiceVisitSpare,
    ServiceDocument, ServiceVisitPhoto, OpenSite,
    ServiceRequirement, ServiceEnquiry,
    ServiceQuotation, ServiceQuotationLineItem, ServiceQuotationAttachment,
    ServiceOA, ServiceOALineItem,
    ServiceInvoice, ServiceInvoiceLineItem,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helper Serializer: User Summary
# ─────────────────────────────────────────────────────────────────────────────

class UserSummarySerializer(serializers.ModelSerializer):
    """Lightweight read-only representation for user assignments and creators."""

    full_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = User
        fields = ['id', 'username', 'first_name', 'last_name', 'email', 'full_name']
        read_only_fields = fields

    def get_full_name(self, obj):
        return obj.get_full_name() or obj.username


# ─────────────────────────────────────────────────────────────────────────────
# 1. EngineerProfileSerializer
# ─────────────────────────────────────────────────────────────────────────────

class EngineerProfileSerializer(serializers.ModelSerializer):
    """
    Serializer for EngineerProfile including user info, region allocation,
    skill tiers, dynamic cost rates, and workload metrics.
    """

    user = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        required=False,
    )
    user_detail = UserSummarySerializer(source='user', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    email = serializers.CharField(source='user.email', read_only=True)
    full_name = serializers.SerializerMethodField(read_only=True)

    effective_daily_rate = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True
    )
    active_ticket_count = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = EngineerProfile
        fields = [
            'id',
            'tenant',
            'user',
            'user_detail',
            'username',
            'first_name',
            'last_name',
            'email',
            'full_name',
            'employee_code',
            'primary_region',
            'secondary_regions',
            'skill_level',
            'base_daily_rate',
            'region_allowance',
            'hourly_overtime_rate',
            'effective_daily_rate',
            'skills',
            'phone',
            'is_active_field_engineer',
            'active_ticket_count',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'employee_code',
            'effective_daily_rate',
            'active_ticket_count',
            'created_at',
            'updated_at',
        ]

    def get_full_name(self, obj):
        if obj.user:
            return obj.user.get_full_name() or obj.user.username
        return ''

    def get_active_ticket_count(self, obj):
        """Returns annotated count from viewset queryset, falling back to query."""
        if hasattr(obj, 'active_ticket_count'):
            return obj.active_ticket_count
        if hasattr(obj, 'user') and obj.user:
            return obj.user.assigned_tickets.filter(
                status__in=['ASSIGNED', 'IN_PROGRESS']
            ).count()
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# 2. ServiceContractSerializer (Detail)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceContractSerializer(serializers.ModelSerializer):
    """
    Full detail serializer for ServiceContract, including full entitlement,
    order/customer linkages, instruments covered, and SAC code.
    """

    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_code', read_only=True)
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    service_type_display = serializers.CharField(source='get_service_type_display', read_only=True)
    billing_unit_display = serializers.CharField(source='get_billing_unit_display', read_only=True)
    billing_frequency_display = serializers.CharField(source='get_billing_frequency_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    remaining_man_days = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    is_overrun = serializers.BooleanField(read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    ticket_id = serializers.SerializerMethodField(read_only=True)
    ticket_number = serializers.SerializerMethodField(read_only=True)
    ticket_status = serializers.SerializerMethodField(read_only=True)
    has_ticket = serializers.SerializerMethodField(read_only=True)
    assigned_engineer_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceContract
        fields = [
            'id',
            'tenant',
            'contract_number',
            'order',
            'order_number',
            'oa_line_item',
            'service_oa',
            'service_oa_line_item',
            'customer',
            'customer_name',
            'customer_code',
            'service_type',
            'service_type_display',
            'billing_unit',
            'billing_unit_display',
            'billing_frequency',
            'billing_frequency_display',
            'total_man_days_sold',
            'man_days_consumed',
            'remaining_man_days',
            'is_overrun',
            'is_expired',
            'contract_value',
            'start_date',
            'end_date',
            'region',
            'instruments_covered',
            'sac_code',
            'status',
            'status_display',
            'ticket_id',
            'ticket_number',
            'ticket_status',
            'has_ticket',
            'assigned_engineer_name',
            'created_at',
            'updated_at',
        ]

    def get_ticket_id(self, obj):
        ticket = obj.tickets.first()
        return str(ticket.id) if ticket else None

    def get_ticket_number(self, obj):
        ticket = obj.tickets.first()
        return ticket.ticket_number if ticket else None

    def get_ticket_status(self, obj):
        ticket = obj.tickets.first()
        return ticket.status if ticket else None

    def get_has_ticket(self, obj):
        return obj.tickets.exists()

    def get_assigned_engineer_name(self, obj):
        ticket = obj.tickets.first()
        if ticket and ticket.assigned_engineer:
            return ticket.assigned_engineer.get_full_name() or ticket.assigned_engineer.username
        return None
        read_only_fields = [
            'id',
            'tenant',
            'contract_number',
            'remaining_man_days',
            'is_overrun',
            'is_expired',
            'created_at',
            'updated_at',
        ]


# ─────────────────────────────────────────────────────────────────────────────
# 3. ServiceContractListSerializer (List)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceContractListSerializer(serializers.ModelSerializer):
    """Lighter version of ServiceContract serializer for list views."""

    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_code', read_only=True)
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    service_type_display = serializers.CharField(source='get_service_type_display', read_only=True)
    billing_unit_display = serializers.CharField(source='get_billing_unit_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    remaining_man_days = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    is_overrun = serializers.BooleanField(read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    ticket_id = serializers.SerializerMethodField(read_only=True)
    ticket_number = serializers.SerializerMethodField(read_only=True)
    ticket_status = serializers.SerializerMethodField(read_only=True)
    has_ticket = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceContract
        fields = [
            'id',
            'contract_number',
            'order',
            'order_number',
            'service_oa',
            'customer',
            'customer_name',
            'customer_code',
            'service_type',
            'service_type_display',
            'billing_unit',
            'billing_unit_display',
            'total_man_days_sold',
            'man_days_consumed',
            'remaining_man_days',
            'contract_value',
            'region',
            'status',
            'status_display',
            'ticket_id',
            'ticket_number',
            'ticket_status',
            'has_ticket',
            'start_date',
            'end_date',
            'is_overrun',
            'is_expired',
            'created_at',
        ]

    def get_ticket_id(self, obj):
        ticket = obj.tickets.first()
        return str(ticket.id) if ticket else None

    def get_ticket_number(self, obj):
        ticket = obj.tickets.first()
        return ticket.ticket_number if ticket else None

    def get_ticket_status(self, obj):
        ticket = obj.tickets.first()
        return ticket.status if ticket else None

    def get_has_ticket(self, obj):
        return obj.tickets.exists()
        read_only_fields = fields


# ─────────────────────────────────────────────────────────────────────────────
# 4. ServiceTicketSerializer (Detail / CRUD)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceTicketSerializer(serializers.ModelSerializer):
    """
    Full CRUD serializer for ServiceTicket with customer details,
    primary and secondary engineer assignments, contract linkage, and SLA monitoring.
    """

    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_code', read_only=True)
    contract_number = serializers.CharField(
        source='service_contract.contract_number', read_only=True, allow_null=True
    )
    open_site_number = serializers.CharField(
        source='open_site.site_number', read_only=True, allow_null=True
    )

    assigned_engineer_name = serializers.SerializerMethodField(read_only=True)
    assigned_engineer_detail = UserSummarySerializer(source='assigned_engineer', read_only=True)

    secondary_engineers = serializers.PrimaryKeyRelatedField(
        many=True, queryset=User.objects.all(), required=False
    )
    secondary_engineers_detail = UserSummarySerializer(
        source='secondary_engineers', many=True, read_only=True
    )

    created_by_name = serializers.SerializerMethodField(read_only=True)
    is_sla_breached = serializers.BooleanField(read_only=True)
    ticket_type_display = serializers.CharField(source='get_ticket_type_display', read_only=True)
    priority_display = serializers.CharField(source='get_priority_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = ServiceTicket
        fields = [
            'id',
            'tenant',
            'ticket_number',
            'service_contract',
            'contract_number',
            'open_site',
            'open_site_number',
            'customer',
            'customer_name',
            'customer_code',
            'site_location',
            'region',
            'intake_channel',
            'ticket_type',
            'ticket_type_display',
            'priority',
            'priority_display',
            'sla_deadline',
            'is_sla_breached',
            'assigned_engineer',
            'assigned_engineer_name',
            'assigned_engineer_detail',
            'secondary_engineers',
            'secondary_engineers_detail',
            'problem_description',
            'remote_support_notes',
            'resolution_summary',
            'rejection_reason',
            'status',
            'status_display',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'ticket_number',
            'is_sla_breached',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def validate(self, attrs):
        service_contract = attrs.get('service_contract')
        if service_contract:
            existing = ServiceTicket.objects.filter(service_contract=service_contract)
            if self.instance:
                existing = existing.exclude(pk=self.instance.pk)
            existing_ticket = existing.first()
            if existing_ticket:
                raise serializers.ValidationError({
                    "service_contract": f"A service ticket ({existing_ticket.ticket_number}) already exists for contract {service_contract.contract_number}. Each service contract can only have 1 ticket."
                })
        return attrs

    def get_assigned_engineer_name(self, obj):
        if obj.assigned_engineer:
            return obj.assigned_engineer.get_full_name() or obj.assigned_engineer.username
        return None

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def create(self, validated_data):
        request = self.context.get('request')
        if request and request.user and not validated_data.get('created_by'):
            validated_data['created_by'] = request.user
        return super().create(validated_data)


# ─────────────────────────────────────────────────────────────────────────────
# 5. ServiceTicketListSerializer (List)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceTicketListSerializer(serializers.ModelSerializer):
    """Lighter version of ServiceTicket serializer for fast list views."""

    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_code', read_only=True)
    contract_number = serializers.CharField(
        source='service_contract.contract_number', read_only=True, allow_null=True
    )
    open_site_number = serializers.CharField(
        source='open_site.site_number', read_only=True, allow_null=True
    )
    assigned_engineer_name = serializers.SerializerMethodField(read_only=True)
    secondary_engineers = serializers.PrimaryKeyRelatedField(
        many=True, read_only=True
    )
    secondary_engineers_detail = UserSummarySerializer(
        source='secondary_engineers', many=True, read_only=True
    )
    ticket_type_display = serializers.CharField(source='get_ticket_type_display', read_only=True)
    priority_display = serializers.CharField(source='get_priority_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    is_sla_breached = serializers.BooleanField(read_only=True)

    class Meta:
        model = ServiceTicket
        fields = [
            'id',
            'ticket_number',
            'service_contract',
            'contract_number',
            'open_site',
            'open_site_number',
            'customer',
            'customer_name',
            'customer_code',
            'site_location',
            'region',
            'intake_channel',
            'ticket_type',
            'ticket_type_display',
            'priority',
            'priority_display',
            'sla_deadline',
            'is_sla_breached',
            'assigned_engineer',
            'assigned_engineer_name',
            'secondary_engineers',
            'secondary_engineers_detail',
            'rejection_reason',
            'status',
            'status_display',
            'created_at',
        ]
        read_only_fields = fields

    def validate(self, attrs):
        service_contract = attrs.get('service_contract')
        if service_contract:
            existing = ServiceTicket.objects.filter(service_contract=service_contract)
            if self.instance:
                existing = existing.exclude(pk=self.instance.pk)
            existing_ticket = existing.first()
            if existing_ticket:
                raise serializers.ValidationError({
                    "service_contract": f"A service ticket ({existing_ticket.ticket_number}) already exists for contract {service_contract.contract_number}. Each service contract can only have 1 ticket."
                })
        return attrs

    def get_assigned_engineer_name(self, obj):
        if obj.assigned_engineer:
            return obj.assigned_engineer.get_full_name() or obj.assigned_engineer.username
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 5b. OpenSiteSerializer (Field Service Installation / Commissioning Sites)
# ─────────────────────────────────────────────────────────────────────────────

class OpenSiteSerializer(serializers.ModelSerializer):
    """
    Serializer for OpenSite (installation / commissioning site tracking).
    Renders customer information, order, linked dispatches, products summary,
    and linked service ticket status.
    """
    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_code', read_only=True)
    order_number = serializers.CharField(source='order.order_number', read_only=True, allow_null=True)
    primary_back_order_number = serializers.CharField(
        source='primary_back_order.back_order_number', read_only=True, allow_null=True
    )
    dispatches_details = serializers.SerializerMethodField()
    dispatches_count = serializers.SerializerMethodField()
    linked_ticket_number = serializers.CharField(
        source='linked_ticket.ticket_number', read_only=True, allow_null=True
    )
    linked_ticket_status = serializers.CharField(
        source='linked_ticket.status', read_only=True, allow_null=True
    )
    linked_ticket_assigned_engineer = serializers.SerializerMethodField()
    linked_ticket_secondary_engineers = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    region_display = serializers.CharField(source='get_region_display', read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = OpenSite
        fields = [
            'id', 'tenant', 'site_number', 'customer', 'customer_name', 'customer_code',
            'site_name', 'site_address', 'site_city', 'region', 'region_display',
            'status', 'status_display', 'order', 'order_number',
            'primary_back_order', 'primary_back_order_number',
            'dispatches', 'dispatches_count', 'dispatches_details',
            'products_summary',
            'contact_person', 'contact_phone', 'contact_email',
            'target_visit_date', 'linked_ticket', 'linked_ticket_number',
            'linked_ticket_status', 'linked_ticket_assigned_engineer',
            'linked_ticket_secondary_engineers',
            'notes', 'created_by', 'created_by_name',
            'created_at', 'updated_at', 'closed_at'
        ]
        read_only_fields = [
            'id', 'tenant', 'site_number', 'created_by', 'created_at', 'updated_at'
        ]

    def get_linked_ticket_assigned_engineer(self, obj):
        if obj.linked_ticket and obj.linked_ticket.assigned_engineer:
            eng = obj.linked_ticket.assigned_engineer
            return eng.get_full_name() or eng.username
        return None

    def get_linked_ticket_secondary_engineers(self, obj):
        if obj.linked_ticket:
            return [
                {
                    'id': u.id,
                    'username': u.username,
                    'full_name': u.get_full_name() or u.username,
                    'email': u.email,
                }
                for u in obj.linked_ticket.secondary_engineers.all()
            ]
        return []

    def get_dispatches_count(self, obj):
        return obj.dispatches.count()

    def get_dispatches_details(self, obj):
        return [
            {
                'id': str(bo.id),
                'back_order_number': bo.back_order_number,
                'status': bo.status,
                'expected_dispatch_date': bo.expected_dispatch_date,
            }
            for bo in obj.dispatches.all()
        ]

    def get_created_by_name(self, obj):
        if obj.created_by:
            full_name = f"{obj.created_by.first_name} {obj.created_by.last_name}".strip()
            return full_name or obj.created_by.username
        return None

    def create(self, validated_data):
        request = self.context.get('request')
        if request and request.user and not validated_data.get('created_by'):
            validated_data['created_by'] = request.user
        return super().create(validated_data)



# ─────────────────────────────────────────────────────────────────────────────
# 6. ServiceVisitInstrumentSerializer (Nested under ServiceVisit)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitInstrumentSerializer(serializers.ModelSerializer):
    """
    Serializer for instruments/analyzers serviced or calibrated during a visit.
    Supports calibration status, test readings, and remarks.
    """

    id = serializers.UUIDField(required=False)
    visit = serializers.PrimaryKeyRelatedField(
        queryset=ServiceVisit.objects.all(),
        required=False,
        allow_null=True,
    )
    calibration_status_display = serializers.CharField(
        source='get_calibration_status_display', read_only=True
    )

    class Meta:
        model = ServiceVisitInstrument
        fields = [
            'id',
            'visit',
            'instrument_tag',
            'analyzer_type',
            'serial_number',
            'calibration_status',
            'calibration_status_display',
            'test_readings',
            'remarks',
        ]


# ─────────────────────────────────────────────────────────────────────────────
# 7. ServiceVisitSpareSerializer (Nested under ServiceVisit)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitSpareSerializer(serializers.ModelSerializer):
    """
    Serializer for spare parts consumed during a visit.
    billing_mode is strictly REQUIRED (no default - engineer must explicitly choose).
    """

    id = serializers.UUIDField(required=False)
    visit = serializers.PrimaryKeyRelatedField(
        queryset=ServiceVisit.objects.all(),
        required=False,
        allow_null=True,
    )
    product_name = serializers.CharField(source='product.name', read_only=True, default=None)
    billing_mode = serializers.ChoiceField(
        choices=ServiceVisitSpare.BILLING_MODE_CHOICES,
        required=True,
        allow_blank=False,
        error_messages={
            'required': 'Billing mode is required. Engineer must explicitly select either "INCLUDED_IN_CONTRACT" or "BILLABLE_EXTRA".',
            'invalid_choice': 'Invalid billing mode selected. Must be "INCLUDED_IN_CONTRACT" or "BILLABLE_EXTRA".',
        }
    )
    billing_mode_display = serializers.CharField(
        source='get_billing_mode_display', read_only=True
    )
    line_cost = serializers.SerializerMethodField(read_only=True)
    line_sell = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceVisitSpare
        fields = [
            'id',
            'visit',
            'product',
            'product_name',
            'part_no',
            'description',
            'quantity',
            'unit_cost_price',
            'unit_sell_price',
            'billing_mode',
            'billing_mode_display',
            'line_cost',
            'line_sell',
            'back_order_item',
        ]

    def get_line_cost(self, obj):
        qty = obj.quantity or Decimal('0')
        cost = obj.unit_cost_price or Decimal('0')
        return round(float(qty) * float(cost), 2)

    def get_line_sell(self, obj):
        qty = obj.quantity or Decimal('0')
        sell = obj.unit_sell_price or Decimal('0')
        return round(float(qty) * float(sell), 2)

    def validate(self, attrs):
        billing_mode = attrs.get('billing_mode') or getattr(self.instance, 'billing_mode', None)
        if not billing_mode:
            raise serializers.ValidationError({
                'billing_mode': 'Billing mode is required. Engineer must explicitly select either "INCLUDED_IN_CONTRACT" or "BILLABLE_EXTRA".'
            })
        return attrs


# ─────────────────────────────────────────────────────────────────────────────
# 8. ServiceVisitPhotoSerializer (File Upload for Site Photos)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitPhotoSerializer(serializers.ModelSerializer):
    """Serializer for photo uploads captured by field engineers on-site."""

    id = serializers.UUIDField(required=False)
    visit = serializers.PrimaryKeyRelatedField(
        queryset=ServiceVisit.objects.all(),
        required=False,
        allow_null=True,
    )
    image_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceVisitPhoto
        fields = [
            'id',
            'visit',
            'image',
            'image_url',
            'caption',
            'uploaded_at',
        ]
        read_only_fields = ['uploaded_at']

    def get_image_url(self, obj):
        request = self.context.get('request')
        if obj.image:
            if request:
                return request.build_absolute_uri(obj.image.url)
            return obj.image.url
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 9. ServiceVisitSerializer (Detail + Nested Writable)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitSerializer(serializers.ModelSerializer):
    """
    Full detail serializer for ServiceVisit, supporting nested creation and updates
    for instruments, consumed spares, and site photos. Computes overall visit cost.
    """

    ticket_number = serializers.CharField(source='ticket.ticket_number', read_only=True)
    customer_name = serializers.CharField(source='ticket.customer.company_name', read_only=True)
    contract_number = serializers.CharField(
        source='service_contract.contract_number', read_only=True, allow_null=True
    )

    engineer = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), required=False, allow_null=True
    )
    engineer_name = serializers.SerializerMethodField(read_only=True)
    engineer_detail = UserSummarySerializer(source='engineer', read_only=True)
    secondary_engineers_detail = serializers.SerializerMethodField(read_only=True)
    approved_by_name = serializers.SerializerMethodField(read_only=True)

    status_display = serializers.CharField(source='get_status_display', read_only=True)
    customer_signature_url = serializers.SerializerMethodField(read_only=True)
    visit_cost = serializers.SerializerMethodField(read_only=True)

    # Nested child serializers
    instruments = ServiceVisitInstrumentSerializer(many=True, required=False)
    spares_consumed = ServiceVisitSpareSerializer(many=True, required=False)
    photos = ServiceVisitPhotoSerializer(many=True, required=False)

    class Meta:
        model = ServiceVisit
        fields = [
            'id',
            'tenant',
            'visit_number',
            'ticket',
            'ticket_number',
            'service_contract',
            'contract_number',
            'customer_name',
            'engineer',
            'engineer_name',
            'engineer_detail',
            'secondary_engineers_detail',
            'check_in_time',
            'check_out_time',
            'check_in_location',
            'work_performed',
            'technical_findings',
            'man_days_consumed',
            'travel_hours',
            'travel_cost',
            'other_expenses',
            'status',
            'status_display',
            'approved_by',
            'approved_by_name',
            'approved_at',
            'rejection_reason',
            'customer_signature',
            'customer_signature_url',
            'customer_poc_name',
            'customer_rating',
            'customer_feedback',
            'visit_cost',
            'instruments',
            'spares_consumed',
            'photos',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'visit_number',
            'service_contract',
            'visit_cost',
            'approved_by',
            'approved_at',
            'created_at',
            'updated_at',
        ]

    def get_engineer_name(self, obj):
        if obj.engineer:
            return obj.engineer.get_full_name() or obj.engineer.username
        return None

    def get_secondary_engineers_detail(self, obj):
        if obj.ticket:
            return [
                {
                    'id': u.id,
                    'username': u.username,
                    'full_name': u.get_full_name() or u.username,
                    'email': u.email,
                }
                for u in obj.ticket.secondary_engineers.all()
            ]
        return []

    def get_approved_by_name(self, obj):
        if obj.approved_by:
            return obj.approved_by.get_full_name() or obj.approved_by.username
        return None

    def get_customer_signature_url(self, obj):
        request = self.context.get('request')
        if obj.customer_signature:
            if request:
                return request.build_absolute_uri(obj.customer_signature.url)
            return obj.customer_signature.url
        return None

    def get_visit_cost(self, obj):
        try:
            return round(float(obj.visit_cost), 2)
        except Exception:
            return 0.00

    def validate_man_days_consumed(self, value):
        if value is not None:
            if value > Decimal('1.50'):
                raise serializers.ValidationError(
                    "A single visit log cannot exceed 1.5 man-days (max 12 hours). "
                    "For multi-day on-site work, please create a separate visit log for each day."
                )
            if value < Decimal('0.25'):
                raise serializers.ValidationError(
                    "Man-days consumed must be at least 0.25 (2 hours)."
                )
        return value

    @transaction.atomic
    def create(self, validated_data):
        instruments_data = validated_data.pop('instruments', [])
        spares_data = validated_data.pop('spares_consumed', [])
        photos_data = validated_data.pop('photos', [])

        # Default engineer to requesting user if not explicitly passed
        request = self.context.get('request')
        if request and request.user and not validated_data.get('engineer'):
            validated_data['engineer'] = request.user

        visit = ServiceVisit.objects.create(**validated_data)

        # Create nested instruments
        for inst_data in instruments_data:
            inst_data.pop('visit', None)
            inst_data.pop('id', None)
            ServiceVisitInstrument.objects.create(visit=visit, **inst_data)

        # Create nested spares
        for spare_data in spares_data:
            spare_data.pop('visit', None)
            spare_data.pop('id', None)
            ServiceVisitSpare.objects.create(visit=visit, **spare_data)

        # Create nested photos if provided
        for photo_data in photos_data:
            photo_data.pop('visit', None)
            photo_data.pop('id', None)
            ServiceVisitPhoto.objects.create(visit=visit, **photo_data)

        return visit

    @transaction.atomic
    def update(self, instance, validated_data):
        instruments_data = validated_data.pop('instruments', None)
        spares_data = validated_data.pop('spares_consumed', None)
        photos_data = validated_data.pop('photos', None)

        # Update visit fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        # Handle nested instruments
        if instruments_data is not None:
            existing_instruments = {str(item.id): item for item in instance.instruments.all()}
            kept_instrument_ids = set()

            for inst_data in instruments_data:
                inst_id = str(inst_data.get('id', ''))
                if inst_id and inst_id in existing_instruments:
                    inst_obj = existing_instruments[inst_id]
                    for k, v in inst_data.items():
                        if k not in ('id', 'visit'):
                            setattr(inst_obj, k, v)
                    inst_obj.save()
                    kept_instrument_ids.add(inst_id)
                else:
                    inst_data_clean = {k: v for k, v in inst_data.items() if k not in ('id', 'visit')}
                    new_inst = ServiceVisitInstrument.objects.create(visit=instance, **inst_data_clean)
                    kept_instrument_ids.add(str(new_inst.id))

            instance.instruments.exclude(id__in=kept_instrument_ids).delete()

        # Handle nested spares
        if spares_data is not None:
            existing_spares = {str(item.id): item for item in instance.spares_consumed.all()}
            kept_spare_ids = set()

            for spare_data in spares_data:
                spare_id = str(spare_data.get('id', ''))
                if spare_id and spare_id in existing_spares:
                    spare_obj = existing_spares[spare_id]
                    for k, v in spare_data.items():
                        if k not in ('id', 'visit'):
                            setattr(spare_obj, k, v)
                    spare_obj.save()
                    kept_spare_ids.add(spare_id)
                else:
                    spare_data_clean = {k: v for k, v in spare_data.items() if k not in ('id', 'visit')}
                    new_spare = ServiceVisitSpare.objects.create(visit=instance, **spare_data_clean)
                    kept_spare_ids.add(str(new_spare.id))

            instance.spares_consumed.exclude(id__in=kept_spare_ids).delete()

        # Handle nested photos
        if photos_data is not None:
            for photo_data in photos_data:
                photo_id = str(photo_data.get('id', ''))
                if not photo_id:
                    photo_data_clean = {k: v for k, v in photo_data.items() if k not in ('id', 'visit')}
                    ServiceVisitPhoto.objects.create(visit=instance, **photo_data_clean)

        return instance


# ─────────────────────────────────────────────────────────────────────────────
# 10. ServiceVisitListSerializer (List)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceVisitListSerializer(serializers.ModelSerializer):
    """Lighter version of ServiceVisit serializer for list views."""

    ticket_number = serializers.CharField(source='ticket.ticket_number', read_only=True)
    customer_name = serializers.CharField(source='ticket.customer.company_name', read_only=True)
    contract_number = serializers.CharField(
        source='service_contract.contract_number', read_only=True, allow_null=True
    )
    engineer_name = serializers.SerializerMethodField(read_only=True)
    secondary_engineers_detail = serializers.SerializerMethodField(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    visit_cost = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceVisit
        fields = [
            'id',
            'visit_number',
            'ticket',
            'ticket_number',
            'customer_name',
            'service_contract',
            'contract_number',
            'engineer',
            'engineer_name',
            'secondary_engineers_detail',
            'check_in_time',
            'check_out_time',
            'man_days_consumed',
            'travel_hours',
            'travel_cost',
            'status',
            'status_display',
            'customer_rating',
            'visit_cost',
            'created_at',
        ]
        read_only_fields = fields

    def get_engineer_name(self, obj):
        if obj.engineer:
            return obj.engineer.get_full_name() or obj.engineer.username
        return None

    def get_secondary_engineers_detail(self, obj):
        if obj.ticket:
            return [
                {
                    'id': u.id,
                    'username': u.username,
                    'full_name': u.get_full_name() or u.username,
                    'email': u.email,
                }
                for u in obj.ticket.secondary_engineers.all()
            ]
        return []

    def get_visit_cost(self, obj):
        try:
            return round(float(obj.visit_cost), 2)
        except Exception:
            return 0.00


# ─────────────────────────────────────────────────────────────────────────────
# 11. ServiceDocumentSerializer (Documentation Control Module)
# ─────────────────────────────────────────────────────────────────────────────

class ServiceDocumentSerializer(serializers.ModelSerializer):
    """
    Serializer for service documents attached to tickets, visits, or contracts.
    Supports file uploads, revisions, and metadata control.
    """

    ticket_number = serializers.CharField(
        source='ticket.ticket_number', read_only=True, allow_null=True
    )
    visit_number = serializers.CharField(
        source='visit.visit_number', read_only=True, allow_null=True
    )
    contract_number = serializers.CharField(
        source='contract.contract_number', read_only=True, allow_null=True
    )
    doc_type_display = serializers.CharField(
        source='get_doc_type_display', read_only=True
    )
    uploaded_by_name = serializers.SerializerMethodField(read_only=True)
    file_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceDocument
        fields = [
            'id',
            'tenant',
            'ticket',
            'ticket_number',
            'visit',
            'visit_number',
            'contract',
            'contract_number',
            'doc_type',
            'doc_type_display',
            'doc_number',
            'title',
            'revision',
            'file',
            'file_url',
            'is_customer_accessible',
            'uploaded_by',
            'uploaded_by_name',
            'created_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'doc_number',
            'uploaded_by',
            'created_at',
        ]

    def get_uploaded_by_name(self, obj):
        if obj.uploaded_by:
            return obj.uploaded_by.get_full_name() or obj.uploaded_by.username
        return None

    def get_file_url(self, obj):
        request = self.context.get('request')
        if obj.file:
            if request:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None

    def validate(self, attrs):
        ticket = attrs.get('ticket') or getattr(self.instance, 'ticket', None)
        visit = attrs.get('visit') or getattr(self.instance, 'visit', None)
        contract = attrs.get('contract') or getattr(self.instance, 'contract', None)
        if not (ticket or visit or contract):
            raise serializers.ValidationError(
                "A service document must be associated with at least one parent: ticket, visit, or contract."
            )
        return attrs

    def create(self, validated_data):
        request = self.context.get('request')
        if request and request.user and not validated_data.get('uploaded_by'):
            validated_data['uploaded_by'] = request.user
        return super().create(validated_data)


# ─────────────────────────────────────────────────────────────────────────────
# 12. ProfitabilityReportSerializer (Read-only Profitability View)
# ─────────────────────────────────────────────────────────────────────────────

class ProfitabilityReportSerializer(serializers.Serializer):
    """
    Read-only serializer for service contract profitability analysis.
    Supports either pre-aggregated query dictionaries or ServiceContract model instances.
    """

    contract_id = serializers.UUIDField(read_only=True, required=False)
    contract_number = serializers.CharField(read_only=True)
    customer_name = serializers.CharField(read_only=True)
    service_type = serializers.CharField(read_only=True)
    contract_value = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    total_cost = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    gross_profit = serializers.DecimalField(max_digits=15, decimal_places=2, read_only=True)
    margin_percent = serializers.DecimalField(max_digits=6, decimal_places=2, read_only=True)
    total_visits = serializers.IntegerField(read_only=True)
    man_days_sold = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    man_days_consumed = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    is_overrun = serializers.BooleanField(read_only=True)

    def to_representation(self, instance):
        if isinstance(instance, dict):
            return super().to_representation(instance)

        # Handle ServiceContract model instance
        contract_value = float(instance.contract_value or 0)
        total_cost = getattr(instance, 'total_cost', None)
        if total_cost is None:
            if hasattr(instance, 'visits'):
                total_cost = sum(float(v.visit_cost) for v in instance.visits.all())
            else:
                total_cost = 0.0
        else:
            total_cost = float(total_cost)

        gross_profit = contract_value - total_cost
        margin_percent = (gross_profit / contract_value * 100.0) if contract_value > 0 else 0.0

        total_visits = getattr(
            instance, 'total_visits',
            instance.visits.count() if hasattr(instance, 'visits') else 0
        )

        customer_name = ''
        if hasattr(instance, 'customer') and instance.customer:
            customer_name = getattr(instance.customer, 'company_name', '')

        data = {
            'contract_id': instance.id,
            'contract_number': instance.contract_number,
            'customer_name': customer_name,
            'service_type': instance.service_type,
            'contract_value': Decimal(str(round(contract_value, 2))),
            'total_cost': Decimal(str(round(total_cost, 2))),
            'gross_profit': Decimal(str(round(gross_profit, 2))),
            'margin_percent': Decimal(str(round(margin_percent, 2))),
            'total_visits': total_visits,
            'man_days_sold': instance.total_man_days_sold,
            'man_days_consumed': instance.man_days_consumed,
            'is_overrun': instance.is_overrun,
        }
        return super().to_representation(data)


# ─────────────────────────────────────────────────────────────────────────────
# 13. ServiceRequirementSerializer
# ─────────────────────────────────────────────────────────────────────────────

class ServiceRequirementSerializer(serializers.ModelSerializer):
    visit_number = serializers.CharField(source='visit.visit_number', read_only=True)
    ticket_number = serializers.CharField(source='ticket.ticket_number', read_only=True)
    ticket_id = serializers.UUIDField(source='ticket.id', read_only=True)
    customer_name = serializers.CharField(source='visit.ticket.customer.company_name', read_only=True)
    created_by_name = serializers.SerializerMethodField(read_only=True)
    decided_by_name = serializers.SerializerMethodField(read_only=True)
    spawned_enquiry_number = serializers.CharField(
        source='created_service_enquiry.enquiry_number', read_only=True, allow_null=True
    )
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    urgency_display = serializers.CharField(source='get_urgency_display', read_only=True)
    suggested_coverage_display = serializers.CharField(
        source='get_suggested_coverage_display', read_only=True
    )
    requirement_type_display = serializers.CharField(
        source='get_requirement_type_display', read_only=True
    )

    class Meta:
        model = ServiceRequirement
        fields = [
            'id',
            'tenant',
            'requirement_number',
            'visit',
            'visit_number',
            'ticket',
            'ticket_id',
            'ticket_number',
            'customer_name',
            'product',
            'part_no',
            'description',
            'requirement_type',
            'requirement_type_display',
            'quantity',
            'unit',
            'urgency',
            'urgency_display',
            'reason',
            'suggested_coverage',
            'suggested_coverage_display',
            'status',
            'status_display',
            'manager_decision',
            'manager_notes',
            'decided_by',
            'decided_by_name',
            'decided_at',
            'created_service_enquiry',
            'spawned_enquiry_number',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'requirement_number',
            'created_by',
            'decided_by',
            'decided_at',
            'created_service_enquiry',
            'created_at',
            'updated_at',
        ]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, 'copy') else dict(data)

        # Map frontend aliases to model fields if present
        if 'part_or_item_name' in data and not data.get('description'):
            data['description'] = data['part_or_item_name']
        if 'part_number' in data and not data.get('part_no'):
            data['part_no'] = data['part_number']
        if 'req_type' in data and not data.get('requirement_type'):
            data['requirement_type'] = data['req_type']
        if 'reason_needed' in data and not data.get('reason'):
            data['reason'] = data['reason_needed']

        # Map urgency aliases
        urgency = data.get('urgency')
        if urgency:
            urgency_map = {
                'URGENT': 'HIGH',
                'CRITICAL_STOPPAGE': 'CRITICAL',
            }
            data['urgency'] = urgency_map.get(str(urgency).upper(), str(urgency).upper())

        return super().to_internal_value(data)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        # Frontend-compatible aliases
        ret['req_number'] = ret.get('requirement_number')
        ret['part_or_item_name'] = ret.get('description')
        ret['part_number'] = ret.get('part_no')
        ret['req_type'] = ret.get('requirement_type')
        ret['reason_needed'] = ret.get('reason')
        if instance.created_service_enquiry:
            ret['service_enquiry_number'] = instance.created_service_enquiry.enquiry_number
            ret['service_enquiry_id'] = str(instance.created_service_enquiry_id)
        else:
            ret['service_enquiry_number'] = None
            ret['service_enquiry_id'] = None
        return ret

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def get_decided_by_name(self, obj):
        if obj.decided_by:
            return obj.decided_by.get_full_name() or obj.decided_by.username
        return None

    def create(self, validated_data):
        request = self.context.get('request')
        if request and request.user and not validated_data.get('created_by'):
            validated_data['created_by'] = request.user
        if not validated_data.get('ticket') and validated_data.get('visit'):
            validated_data['ticket'] = validated_data['visit'].ticket
        return super().create(validated_data)


# ─────────────────────────────────────────────────────────────────────────────
# 14. ServiceEnquirySerializer
# ─────────────────────────────────────────────────────────────────────────────

class ServiceEnquirySerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    poc_display = serializers.CharField(source='poc_name', read_only=True)
    assigned_to_name = serializers.SerializerMethodField(read_only=True)
    created_by_name = serializers.SerializerMethodField(read_only=True)
    linked_ticket_number = serializers.CharField(
        source='linked_ticket.ticket_number', read_only=True, allow_null=True
    )
    linked_visit_number = serializers.CharField(
        source='linked_visit.visit_number', read_only=True, allow_null=True
    )
    linked_contract_number = serializers.CharField(
        source='linked_contract.contract_number', read_only=True, allow_null=True
    )
    linked_requirement_number = serializers.CharField(
        source='linked_requirement.requirement_number', read_only=True, allow_null=True
    )
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    origin_display = serializers.CharField(source='get_origin_display', read_only=True)
    service_type_display = serializers.CharField(source='get_service_type_display', read_only=True)
    priority_display = serializers.CharField(source='get_priority_display', read_only=True)
    quotations_count = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceEnquiry
        fields = [
            'id',
            'tenant',
            'enquiry_number',
            'enquiry_date',
            'customer',
            'customer_name',
            'poc',
            'poc_display',
            'poc_name',
            'poc_email',
            'poc_phone',
            'poc_designation',
            'subject',
            'origin',
            'origin_display',
            'linked_ticket',
            'linked_ticket_number',
            'linked_visit',
            'linked_visit_number',
            'linked_contract',
            'linked_contract_number',
            'linked_requirement',
            'linked_requirement_number',
            'service_type',
            'service_type_display',
            'site_address',
            'site_city',
            'region',
            'instruments_covered',
            'scope_of_work',
            'priority',
            'priority_display',
            'status',
            'status_display',
            'assigned_to',
            'assigned_to_name',
            'due_date',
            'estimated_value',
            'currency',
            'rejection_reason',
            'notes',
            'quotations_count',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'enquiry_number',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def get_assigned_to_name(self, obj):
        if obj.assigned_to:
            return obj.assigned_to.get_full_name() or obj.assigned_to.username
        return None

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def get_quotations_count(self, obj):
        return obj.quotations.count()

    def create(self, validated_data):
        request = self.context.get('request')
        if request and request.user and not validated_data.get('created_by'):
            validated_data['created_by'] = request.user
        return super().create(validated_data)


# ─────────────────────────────────────────────────────────────────────────────
# 15. ServiceQuotationLineItemSerializer & ServiceQuotationSerializer
# ─────────────────────────────────────────────────────────────────────────────

class ServiceQuotationLineItemSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)
    product_name = serializers.CharField(source='product.name', read_only=True, allow_null=True)
    line_type_display = serializers.CharField(source='get_line_type_display', read_only=True)
    service_type_display = serializers.CharField(source='get_service_type_display', read_only=True)
    billing_unit_display = serializers.CharField(source='get_billing_unit_display', read_only=True)

    class Meta:
        model = ServiceQuotationLineItem
        fields = [
            'id',
            'quotation',
            'line_type',
            'line_type_display',
            'service_type',
            'service_type_display',
            'billing_unit',
            'billing_unit_display',
            'billing_frequency',
            'man_days',
            'instruments_covered',
            'sac_code',
            'product',
            'product_name',
            'part_no',
            'hsn_code',
            'item_name',
            'description',
            'quantity',
            'unit',
            'unit_price',
            'tax_percent',
            'tax_amount',
            'line_total',
        ]
        read_only_fields = ['quotation', 'tax_amount', 'line_total']


class ServiceQuotationAttachmentSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()
    file_name = serializers.SerializerMethodField()
    file_size = serializers.SerializerMethodField()

    class Meta:
        model = ServiceQuotationAttachment
        fields = ['id', 'file', 'file_url', 'file_name', 'file_size', 'uploaded_at']
        read_only_fields = ['id', 'uploaded_at']

    def get_file_url(self, obj):
        request = self.context.get('request')
        if obj.file:
            if request:
                return request.build_absolute_uri(obj.file.url)
            return obj.file.url
        return None

    def get_file_name(self, obj):
        if obj.file:
            return obj.file.name.split('/')[-1]
        return None

    def get_file_size(self, obj):
        try:
            return obj.file.size
        except Exception:
            return None


class ServiceQuotationSerializer(serializers.ModelSerializer):
    line_items = ServiceQuotationLineItemSerializer(many=True, required=False)
    attachments = ServiceQuotationAttachmentSerializer(many=True, read_only=True)
    enquiry_number = serializers.CharField(source='enquiry.enquiry_number', read_only=True)
    enquiry_subject = serializers.CharField(source='enquiry.subject', read_only=True)
    customer_name = serializers.CharField(source='enquiry.customer.company_name', read_only=True)
    customer_id = serializers.UUIDField(source='enquiry.customer.id', read_only=True)
    created_by_name = serializers.SerializerMethodField(read_only=True)
    review_status_display = serializers.CharField(source='get_review_status_display', read_only=True)
    client_status_display = serializers.CharField(source='get_client_status_display', read_only=True)
    soa_number = serializers.SerializerMethodField(read_only=True)
    soa_id = serializers.SerializerMethodField(read_only=True)
    po_attachment_url = serializers.SerializerMethodField(read_only=True)
    po_attachment_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceQuotation
        fields = [
            'id',
            'tenant',
            'quotation_number',
            'enquiry',
            'enquiry_number',
            'enquiry_subject',
            'customer_name',
            'customer_id',
            'quotation_date',
            'valid_till_date',
            'po_number',
            'po_date',
            'po_attachment',
            'po_attachment_url',
            'po_attachment_name',
            'review_status',
            'review_status_display',
            'visibility',
            'client_status',
            'client_status_display',
            'manager_remark',
            'rejected_at',
            'currency',
            'exchange_rate',
            'service_total',
            'spare_total',
            'tax_amount',
            'grand_total',
            'commercial_terms',
            'scope_of_work',
            'exclusions',
            'payment_terms',
            'warranty_terms',
            'notes',
            'soa_number',
            'soa_id',
            'line_items',
            'attachments',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'quotation_number',
            'service_total',
            'spare_total',
            'tax_amount',
            'grand_total',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def get_soa_number(self, obj):
        if hasattr(obj, 'soa') and obj.soa:
            return obj.soa.soa_number
        return None

    def get_soa_id(self, obj):
        if hasattr(obj, 'soa') and obj.soa:
            return str(obj.soa.id)
        return None

    def get_po_attachment_url(self, obj):
        request = self.context.get('request')
        if obj.po_attachment:
            if request:
                return request.build_absolute_uri(obj.po_attachment.url)
            return obj.po_attachment.url
        return None

    def get_po_attachment_name(self, obj):
        if obj.po_attachment:
            return obj.po_attachment.name.split('/')[-1]
        return None

    @transaction.atomic
    def create(self, validated_data):
        enquiry = validated_data.get('enquiry')
        if enquiry and enquiry.quotations.exists():
            raise serializers.ValidationError({
                "enquiry": f"A service quotation already exists for enquiry {enquiry.enquiry_number}. Each enquiry can have only 1 quotation."
            })
        line_items_data = validated_data.pop('line_items', [])
        request = self.context.get('request')
        if request and request.user and not validated_data.get('created_by'):
            validated_data['created_by'] = request.user
        if not validated_data.get('tenant') and enquiry and hasattr(enquiry, 'tenant'):
            validated_data['tenant'] = enquiry.tenant

        quotation = ServiceQuotation.objects.create(**validated_data)

        for item_data in line_items_data:
            item_clean = {k: v for k, v in item_data.items() if k not in ('id', 'quotation')}
            ServiceQuotationLineItem.objects.create(quotation=quotation, **item_clean)

        quotation.recalculate_totals()

        if enquiry and enquiry.status == 'NEW':
            enquiry.status = 'QUOTED'
            enquiry.save(update_fields=['status', 'updated_at'])

        return quotation

    @transaction.atomic
    def update(self, instance, validated_data):
        line_items_data = validated_data.pop('line_items', None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if line_items_data is not None:
            if hasattr(instance, '_prefetched_objects_cache'):
                instance._prefetched_objects_cache.pop('line_items', None)

            existing_items = {str(item.id): item for item in instance.line_items.all()}
            kept_ids = set()

            for item_data in line_items_data:
                item_id = str(item_data.get('id', '')) if item_data.get('id') else ''
                if item_id and item_id in existing_items:
                    item_obj = existing_items[item_id]
                    for k, v in item_data.items():
                        if k not in ('id', 'quotation'):
                            setattr(item_obj, k, v)
                    item_obj.save()
                    kept_ids.add(item_id)
                else:
                    item_clean = {k: v for k, v in item_data.items() if k not in ('id', 'quotation')}
                    new_item = ServiceQuotationLineItem.objects.create(quotation=instance, **item_clean)
                    kept_ids.add(str(new_item.id))

            instance.line_items.exclude(id__in=kept_ids).delete()

            if hasattr(instance, '_prefetched_objects_cache'):
                instance._prefetched_objects_cache.pop('line_items', None)

            instance.recalculate_totals()

            if hasattr(instance, '_prefetched_objects_cache'):
                instance._prefetched_objects_cache.pop('line_items', None)

        return instance


# ─────────────────────────────────────────────────────────────────────────────
# 16. ServiceOALineItemSerializer & ServiceOASerializer
# ─────────────────────────────────────────────────────────────────────────────

class ServiceOALineItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.name', read_only=True, allow_null=True)
    line_type_display = serializers.CharField(source='get_line_type_display', read_only=True)
    service_type_display = serializers.CharField(source='get_service_type_display', read_only=True)
    billing_unit_display = serializers.CharField(source='get_billing_unit_display', read_only=True)

    class Meta:
        model = ServiceOALineItem
        fields = [
            'id',
            'soa',
            'quotation_line_item',
            'line_type',
            'line_type_display',
            'service_type',
            'service_type_display',
            'billing_unit',
            'billing_unit_display',
            'billing_frequency',
            'man_days',
            'instruments_covered',
            'sac_code',
            'product',
            'product_name',
            'part_no',
            'hsn_code',
            'item_name',
            'description',
            'quantity',
            'unit',
            'unit_price',
            'tax_percent',
            'tax_amount',
            'line_total',
        ]
        read_only_fields = ['id', 'soa', 'tax_amount', 'line_total']


class ServiceOASerializer(serializers.ModelSerializer):
    line_items = ServiceOALineItemSerializer(many=True, required=False)
    quotation_number = serializers.CharField(source='quotation.quotation_number', read_only=True)
    quotation_id = serializers.UUIDField(source='quotation.id', read_only=True)
    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    created_by_name = serializers.SerializerMethodField(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    contracts_count = serializers.SerializerMethodField(read_only=True)
    po_attachment_url = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ServiceOA
        fields = [
            'id',
            'tenant',
            'soa_number',
            'quotation',
            'quotation_id',
            'quotation_number',
            'customer',
            'customer_name',
            'po_number',
            'po_date',
            'po_attachment',
            'po_attachment_url',
            'billing_snapshot',
            'shipping_snapshot',
            'currency',
            'exchange_rate',
            'service_total',
            'spare_total',
            'tax_amount',
            'grand_total',
            'status',
            'status_display',
            'is_cancelled',
            'cancellation_reason',
            'cancelled_at',
            'notes',
            'contracts_count',
            'line_items',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'soa_number',
            'service_total',
            'spare_total',
            'tax_amount',
            'grand_total',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    def get_contracts_count(self, obj):
        return obj.service_contracts.count()

    def get_po_attachment_url(self, obj):
        request = self.context.get('request')
        if obj.po_attachment:
            if request:
                return request.build_absolute_uri(obj.po_attachment.url)
            return obj.po_attachment.url
        return None



class ServiceInvoiceLineItemSerializer(serializers.ModelSerializer):
    line_type_display = serializers.CharField(source='get_line_type_display', read_only=True)
    service_oa_line_item_name = serializers.CharField(source='service_oa_line_item.item_name', read_only=True, allow_null=True)
    service_contract_number = serializers.CharField(source='service_contract.contract_number', read_only=True, allow_null=True)

    class Meta:
        model = ServiceInvoiceLineItem
        fields = [
            'id',
            'invoice',
            'service_oa_line_item',
            'service_oa_line_item_name',
            'service_contract',
            'service_contract_number',
            'line_type',
            'line_type_display',
            'service_type',
            'item_name',
            'description',
            'sac_code',
            'hsn_code',
            'quantity',
            'unit',
            'unit_price',
            'tax_percent',
            'tax_amount',
            'line_total',
        ]
        read_only_fields = ['id', 'invoice', 'tax_amount', 'line_total']

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, 'copy') else dict(data)
        for fk in ['service_oa_line_item', 'service_contract']:
            if fk in data and (data[fk] == '' or data[fk] is None):
                data[fk] = None
        return super().to_internal_value(data)


class ServiceInvoiceSerializer(serializers.ModelSerializer):
    line_items = ServiceInvoiceLineItemSerializer(many=True, required=False)
    customer_name = serializers.CharField(source='customer.company_name', read_only=True)
    customer_email = serializers.CharField(source='customer.email', read_only=True, allow_null=True)
    customer_phone = serializers.CharField(source='customer.phone', read_only=True, allow_null=True)
    created_by_name = serializers.SerializerMethodField(read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    invoice_type_display = serializers.CharField(source='get_invoice_type_display', read_only=True)
    soa_number = serializers.CharField(source='service_oa.soa_number', read_only=True, allow_null=True)
    contract_number = serializers.CharField(source='service_contract.contract_number', read_only=True, allow_null=True)
    ticket_number = serializers.CharField(source='service_ticket.ticket_number', read_only=True, allow_null=True)
    visit_number = serializers.CharField(source='service_visit.visit_number', read_only=True, allow_null=True)

    class Meta:
        model = ServiceInvoice
        fields = [
            'id',
            'tenant',
            'invoice_number',
            'customer',
            'customer_name',
            'customer_email',
            'customer_phone',
            'service_oa',
            'soa_number',
            'service_contract',
            'contract_number',
            'service_ticket',
            'ticket_number',
            'service_visit',
            'visit_number',
            'invoice_type',
            'invoice_type_display',
            'po_number',
            'po_date',
            'invoice_date',
            'payment_due_date',
            'bill_to',
            'ship_to',
            'place_of_supply',
            'state_code',
            'contact_name',
            'contact_phone',
            'contact_email',
            'currency',
            'exchange_rate',
            'taxable_amount',
            'cgst_amount',
            'sgst_amount',
            'igst_amount',
            'tax_amount',
            'round_off',
            'grand_total',
            'status',
            'status_display',
            'is_cancelled',
            'cancellation_reason',
            'cancelled_at',
            'notes',
            'payment_terms',
            'line_items',
            'created_by',
            'created_by_name',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'invoice_number',
            'taxable_amount',
            'cgst_amount',
            'sgst_amount',
            'igst_amount',
            'tax_amount',
            'round_off',
            'grand_total',
            'created_by',
            'created_at',
            'updated_at',
        ]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, 'copy') else dict(data)
        for date_field in ['po_date', 'payment_due_date', 'invoice_date']:
            if date_field in data and (data[date_field] == '' or data[date_field] is None):
                data[date_field] = None
        for fk_field in ['service_oa', 'service_contract', 'service_ticket', 'service_visit']:
            if fk_field in data and (data[fk_field] == '' or data[fk_field] is None):
                data[fk_field] = None
        return super().to_internal_value(data)

    def get_created_by_name(self, obj):
        if obj.created_by:
            return obj.created_by.get_full_name() or obj.created_by.username
        return None

    @transaction.atomic
    def create(self, validated_data):
        lines_data = validated_data.pop('line_items', [])
        invoice = ServiceInvoice.objects.create(**validated_data)
        for line in lines_data:
            ServiceInvoiceLineItem.objects.create(invoice=invoice, **line)
        invoice.recalculate_totals()
        return invoice

    @transaction.atomic
    def update(self, instance, validated_data):
        lines_data = validated_data.pop('line_items', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if lines_data is not None:
            instance.line_items.all().delete()
            for line in lines_data:
                ServiceInvoiceLineItem.objects.create(invoice=instance, **line)
            instance.recalculate_totals()

        return instance
