# apps/logistics/serializers.py

from rest_framework import serializers
from django.db import transaction
from django.utils import timezone
from decimal import Decimal
from .models import (
    SalesInvoice,
    SalesInvoiceLineItem,
    PackagingSlip,
    PackagingItem,
    DeliveryChallan,
    BackOrder,
    BackOrderLineItem,
    ShortSupplyItem,
)
from apps.orders.models import OALineItem
from .einvoice_models import EInvoiceRecord


# ─────────────────────────────────────────────────────────────────────────────
# SalesInvoiceLineItem
# ─────────────────────────────────────────────────────────────────────────────

class SalesInvoiceLineItemSerializer(serializers.ModelSerializer):
    # Add read-only display fields
    product_description = serializers.CharField(source='oa_line_item.description', read_only=True)
    part_number = serializers.CharField(source='oa_line_item.part_no', read_only=True)
    
    class Meta:
        model = SalesInvoiceLineItem
        exclude = ('invoice',)
        read_only_fields = ('oa_line_item',)  # Set by system, not user

# ─────────────────────────────────────────────────────────────────────────────
# BackOrderLineItem Serializer
# ─────────────────────────────────────────────────────────────────────────────

CONFIRMED_DISPATCH_STATUSES = ['INVOICED', 'IN_TRANSIT', 'DELIVERED', 'COMPLETED']


def dispatched_elsewhere_subquery():
    """
    Per BackOrderLineItem: quantity of the same OA line already dispatched by OTHER confirmed back orders.
    Used as an annotation on prefetched line items so available_quantity needs no query per row.
    """
    from django.db.models import OuterRef, Subquery, Sum
    return Subquery(
        BackOrderLineItem.objects.filter(
            oa_line_item=OuterRef('oa_line_item'),
            back_order__status__in=CONFIRMED_DISPATCH_STATUSES,
            back_order__isnull=False,
        ).exclude(back_order=OuterRef('back_order'))
        .order_by().values('oa_line_item').annotate(total=Sum('quantity_dispatching')).values('total')
    )


class BackOrderLineItemSerializer(serializers.ModelSerializer):
    """Serializer for items in a dispatch request"""
    
    # Read-only display fields
    line_item_description = serializers.CharField(source='oa_line_item.description', read_only=True)
    product_name = serializers.CharField(source='oa_line_item.product_name_snapshot', read_only=True)
    available_quantity = serializers.SerializerMethodField()
    
    class Meta:
        model = BackOrderLineItem
        fields = [
            'id', 'oa_line_item', 'line_item_description', 'product_name',
            'quantity_dispatching', 'available_quantity',
            'job_code', 'customer_part_no', 'part_no',
            'description', 'hsn_code', 'unit', 'unit_price',
            'tax_group_code', 'tax_percent'
        ]
    
    def get_available_quantity(self, obj):
        """Calculate remaining quantity for this OA line item"""
        if not obj.oa_line_item_id:
            return 0
        
        oa_line = obj.oa_line_item
        total_qty = oa_line.quantity  # Keep as Decimal
        
        # Sum already dispatched from confirmed backorders (EXCLUDING current)
        from django.db import models
        from decimal import Decimal

        if hasattr(obj, 'dispatched_elsewhere'):
            # Pre-computed by the list query (see dispatched_elsewhere_subquery)
            dispatched = obj.dispatched_elsewhere or Decimal('0')
            remaining = total_qty - dispatched
            return float(remaining) if remaining else 0

        dispatched_result = BackOrderLineItem.objects.filter(
            oa_line_item=oa_line,
            back_order__status__in=['INVOICED', 'IN_TRANSIT', 'DELIVERED', 'COMPLETED'],
            back_order__isnull=False
        ).exclude(back_order=obj.back_order).aggregate(
            total=models.Sum('quantity_dispatching')
        )['total']
        
        dispatched = dispatched_result or Decimal('0')
        
        remaining = total_qty - dispatched
        # Convert to float for JSON serialization if needed, but return as Decimal
        return float(remaining) if remaining else 0
        
        
    # In apps/logistics/serializers.py - BackOrderLineItemSerializer.validate()

    def validate(self, data):
        """Prevent overshipping AND auto-populate missing tax fields"""
        oa_line_item = data.get('oa_line_item')
        quantity = data.get('quantity_dispatching')
        
        if not oa_line_item or not quantity:
            return data
        
        # FIX: Keep as Decimal, don't convert to float
        total_qty = oa_line_item.quantity  # This should already be Decimal
        
        # Get already dispatched (also Decimal)
        from django.db import models
        dispatched_result = BackOrderLineItem.objects.filter(
            oa_line_item=oa_line_item,
            back_order__status__in=['INVOICED', 'IN_TRANSIT', 'DELIVERED', 'COMPLETED']
        ).aggregate(total=models.Sum('quantity_dispatching'))['total']
        
        dispatched = dispatched_result or Decimal('0')
        
        # FIX: Ensure quantity is Decimal
        if isinstance(quantity, (int, float)):
            quantity = Decimal(str(quantity))
        
        remaining = total_qty - dispatched
        
        if quantity > remaining:
            raise serializers.ValidationError(
                f"Cannot dispatch {quantity}. Only {remaining} remaining for {oa_line_item.description or oa_line_item.product_name_snapshot}"
            )
        
        # NEW: Auto-populate tax fields from OALineItem if not provided
        if 'tax_percent' not in data or data.get('tax_percent') == 0:
            data['tax_percent'] = oa_line_item.tax_percent
        
        if 'tax_group_code' not in data or not data.get('tax_group_code'):
            data['tax_group_code'] = oa_line_item.tax_group_code
        
        if 'unit_price' not in data or not data.get('unit_price'):
            data['unit_price'] = oa_line_item.unit_price
        
        if 'unit' not in data or not data.get('unit'):
            data['unit'] = oa_line_item.unit
        
        return data

# ─────────────────────────────────────────────────────────────────────────────
# ShortSupplyItem Serializer
# ─────────────────────────────────────────────────────────────────────────────

class ShortSupplyItemSerializer(serializers.ModelSerializer):
    back_order_number = serializers.CharField(source='back_order.back_order_number', read_only=True)
    customer_name = serializers.SerializerMethodField()
    order_number = serializers.CharField(source='back_order.order.order_number', read_only=True)
    fulfilled_by_number = serializers.CharField(
        source='fulfilled_by_backorder.back_order_number',
        read_only=True,
        allow_null=True
    )
    resolved_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ShortSupplyItem
        fields = [
            'id', 'tenant', 'short_supply_number', 'back_order', 'back_order_number',
            'order_number', 'customer_name', 'oa_line_item',
            'item_name', 'description', 'short_quantity', 'unit',
            'expected_fulfillment_date', 'status',
            'fulfilled_by_backorder', 'fulfilled_by_number',
            'resolved_at', 'resolved_by', 'resolved_by_name',
            'notes', 'created_at', 'updated_at'
        ]
        read_only_fields = ('tenant', 'short_supply_number', 'created_at', 'updated_at')

    def get_customer_name(self, obj):
        try:
            return obj.back_order.order.oa.quotation.enquiry.customer.company_name
        except Exception:
            return ''

    def get_resolved_by_name(self, obj):
        if obj.resolved_by:
            full_name = f"{obj.resolved_by.first_name} {obj.resolved_by.last_name}".strip()
            return full_name or obj.resolved_by.username
        return ''


# ─────────────────────────────────────────────────────────────────────────────
# BackOrder Serializer
# ─────────────────────────────────────────────────────────────────────────────

class BackOrderSerializer(serializers.ModelSerializer):
    """Main BackOrder serializer with nested line items and full context"""
    
    line_items = BackOrderLineItemSerializer(many=True, required=False)
    short_supplies = ShortSupplyItemSerializer(many=True, read_only=True)
    linked_open_sites = serializers.SerializerMethodField()
    
    # Read-only display fields from Order and OA
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    invoice_number = serializers.CharField(source='invoice.invoice_number', read_only=True, allow_null=True)
    total_quantity = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()
    
    # ADD THESE MISSING FIELDS
    entity_name = serializers.SerializerMethodField()
    po_number = serializers.SerializerMethodField()
    oa_number = serializers.SerializerMethodField()
    order_category = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()
    exchange_rate = serializers.SerializerMethodField()
    order_stage = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    shipping_city = serializers.SerializerMethodField()
    
    # Dispatch progress fields
    order_total_quantity = serializers.SerializerMethodField()
    total_shipped_before = serializers.SerializerMethodField()
    remaining_after = serializers.SerializerMethodField()
    total_dispatching_quantity = serializers.SerializerMethodField()
    
    # Invoice status from order
    invoice_status = serializers.SerializerMethodField()
    
    # Created by info
    created_by_name = serializers.SerializerMethodField()
    
    # Invoices linked through back_order
    invoices = serializers.SerializerMethodField()
    
    class Meta:
        model = BackOrder
        fields = '__all__'
        read_only_fields = (
            'tenant', 'back_order_number', 'created_at', 'updated_at'
        )
    
    def get_total_quantity(self, obj):
        """Sum of all line item quantities in this backorder"""
        total = sum(float(item.quantity_dispatching) for item in obj.line_items.all())
        return total
    
    def get_customer_name(self, obj):
        try:
            return obj.order.oa.quotation.enquiry.customer.company_name
        except Exception:
            return ''
    
    def get_entity_name(self, obj):
        """Get customer/entity name"""
        try:
            return obj.order.oa.quotation.enquiry.customer.company_name
        except Exception:
            return ''
    
    def get_po_number(self, obj):
        """Get PO number from quotation"""
        try:
            return obj.order.oa.quotation.po_number or ''
        except Exception:
            return ''
    
    def get_oa_number(self, obj):
        """Get OA number"""
        try:
            return obj.order.oa.oa_number
        except Exception:
            return ''
    
    def get_order_category(self, obj):
        """Get order category (DOMESTIC/INTERNATIONAL)"""
        try:
            return obj.order.order_category
        except Exception:
            return ''
    
    def get_currency(self, obj):
        """Get currency"""
        try:
            return obj.order.currency
        except Exception:
            return 'INR'
    
    def get_exchange_rate(self, obj):
        """Get exchange rate"""
        try:
            return float(obj.order.exchange_rate) if obj.order.exchange_rate else 1.0
        except Exception:
            return 1.0
    
    def get_order_stage(self, obj):
        """Get order stage (PLANNING, ENGINEERING, etc.)"""
        try:
            return obj.order.stage
        except Exception:
            return ''
    
    def get_location(self, obj):
        """Get location from shipping address"""
        try:
            shipping = obj.order.oa.shipping_snapshot
            if shipping and shipping.get('address_line'):
                return shipping.get('address_line', '')
        except Exception:
            pass
        return ''
    
    def get_shipping_city(self, obj):
        """Get shipping city"""
        # You may need to extract city from address or add a city field
        return self.get_location(obj)
    
    def get_order_total_quantity(self, obj):
        """Get total quantity from OA line items"""
        try:
            oa = obj.order.oa
            total = sum(float(item.quantity) for item in oa.line_items.all())
            return total
        except Exception:
            return 0
    
    def get_total_shipped_before(self, obj):
        """Get total quantity shipped before this dispatch"""
        try:
            order = obj.order
            total_shipped = 0
            # Sum from all backorders except current one
            # (filtered in Python so a prefetched order.back_orders needs no extra query)
            for bo in order.back_orders.all():
                if bo.status not in CONFIRMED_DISPATCH_STATUSES or bo.id == obj.id:
                    continue
                for item in bo.line_items.all():
                    total_shipped += float(item.quantity_dispatching)
            return total_shipped
        except Exception:
            return 0
    
    def get_remaining_after(self, obj):
        """Get remaining quantity after this dispatch"""
        try:
            total = self.get_order_total_quantity(obj)
            shipped_before = self.get_total_shipped_before(obj)
            this_dispatch = self.get_total_quantity(obj)
            remaining = total - (shipped_before + this_dispatch)
            return max(0, remaining)
        except Exception:
            return 0
    
    def get_total_dispatching_quantity(self, obj):
        """Alias for total_quantity"""
        return self.get_total_quantity(obj)
    
    def get_invoice_status(self, obj):
        """Get invoice status from order"""
        try:
            return obj.order.invoice_status
        except Exception:
            return 'NOT_INVOICED'
    
    def get_created_by_name(self, obj):
        """Get created by user full name or username"""
        if obj.created_by:
            full_name = f"{obj.created_by.first_name} {obj.created_by.last_name}".strip()
            return full_name or obj.created_by.username
        return ''

    def get_linked_open_sites(self, obj):
        """Get linked open sites summary"""
        try:
            sites = obj.linked_open_sites.all()
            return [
                {
                    'id': str(s.id),
                    'site_number': s.site_number,
                    'site_name': s.site_name,
                    'site_city': s.site_city,
                    'status': s.status,
                    'linked_ticket_number': s.linked_ticket.ticket_number if s.linked_ticket else None,
                }
                for s in sites
            ]
        except Exception:
            return []
    
    def get_invoices(self, obj):
        """Get invoices linked to this backorder"""
        try:
            if hasattr(obj, 'invoice') and obj.invoice:
                from .serializers import SalesInvoiceSerializer
                # Always return a list, even for single invoice
                return [SalesInvoiceSerializer(obj.invoice).data]
        except Exception as e:
            # Log error if needed
            pass
        return []
    
    def create(self, validated_data):
        """Create BackOrder with line items, short supplies, and open site tracking"""
        line_items_data = validated_data.pop('line_items', [])
        
        if not line_items_data:
            raise serializers.ValidationError({"line_items": "At least one line item is required"})
        
        # CRITICAL: Get tenant from context
        request = self.context.get('request')
        if request and hasattr(request, 'tenant'):
            validated_data['tenant'] = request.tenant
        if request and request.user and not validated_data.get('created_by'):
            validated_data['created_by'] = request.user
        
        # Extract extra payload data for short supply and open site tracking
        initial_data = getattr(self, 'initial_data', {})
        short_supplies_data = initial_data.get('short_supplies') or validated_data.pop('short_supplies', [])
        site_details = initial_data.get('site_details', {})
        fulfilling_ids = initial_data.get('fulfilling_short_supply_ids', [])
        requires_site_visit = initial_data.get('requires_site_visit')
        if requires_site_visit is not None:
            validated_data['requires_site_visit'] = bool(requires_site_visit)

        # CRITICAL: Ensure order is a UUID string or instance
        from apps.orders.models import Order
        
        order_id = validated_data.get('order')
        if order_id and isinstance(order_id, str):
            try:
                order = Order.objects.get(id=order_id)
                validated_data['order'] = order
            except Order.DoesNotExist:
                raise serializers.ValidationError({"order": f"Order with id {order_id} not found"})
        
        # Validate each line item quantity doesn't exceed available
        from decimal import Decimal
        
        enriched_line_items = []
        for item_data in line_items_data:
            oa_line = item_data.get('oa_line_item')
            qty = item_data.get('quantity_dispatching')
            
            if not oa_line or not qty:
                continue
                
            # Convert to Decimal if needed
            if isinstance(qty, (int, float)):
                qty = Decimal(str(qty))
            
            # Auto-populate fields from OALineItem if not provided
            if 'unit_price' not in item_data or not item_data['unit_price']:
                item_data['unit_price'] = oa_line.unit_price
            
            if 'unit' not in item_data or not item_data['unit']:
                item_data['unit'] = oa_line.unit or 'NOS'
            
            if 'description' not in item_data or not item_data['description']:
                item_data['description'] = oa_line.description or ''
            
            if 'part_no' not in item_data or not item_data['part_no']:
                item_data['part_no'] = oa_line.part_no or ''
            
            if 'hsn_code' not in item_data or not item_data['hsn_code']:
                item_data['hsn_code'] = oa_line.hsn_code or ''
            
            if 'tax_percent' not in item_data or item_data['tax_percent'] == 0:
                item_data['tax_percent'] = oa_line.tax_percent or Decimal('0')
            
            if 'tax_group_code' not in item_data or not item_data['tax_group_code']:
                item_data['tax_group_code'] = oa_line.tax_group_code or ''
            
            if 'job_code' not in item_data or not item_data['job_code']:
                item_data['job_code'] = oa_line.job_code or ''
            
            if 'customer_part_no' not in item_data or not item_data['customer_part_no']:
                item_data['customer_part_no'] = oa_line.customer_part_no or ''
            
            # Calculate available quantity
            total_qty = oa_line.quantity
            
            already_dispatched_result = BackOrderLineItem.objects.filter(
                oa_line_item=oa_line,
                back_order__status__in=['INVOICED', 'IN_TRANSIT', 'DELIVERED', 'COMPLETED']
            ).aggregate(total=models.Sum('quantity_dispatching'))['total']
            
            already_dispatched = already_dispatched_result or Decimal('0')
            available = total_qty - already_dispatched
            
            if qty > available:
                raise serializers.ValidationError(
                    f"Cannot dispatch {qty} of '{oa_line.description}'. Only {available} remaining."
                )
            
            enriched_line_items.append(item_data)
        
        # Create the backorder
        back_order = BackOrder.objects.create(**validated_data)
        
        # Create line items with enriched data
        for item_data in enriched_line_items:
            if 'quantity_dispatching' in item_data:
                qty = item_data['quantity_dispatching']
                if isinstance(qty, (int, float)):
                    item_data['quantity_dispatching'] = Decimal(str(qty))
            
            BackOrderLineItem.objects.create(back_order=back_order, **item_data)

        # 1. Process short supplies if provided
        if short_supplies_data and isinstance(short_supplies_data, list):
            from apps.orders.models import OALineItem
            for ss in short_supplies_data:
                oa_line_item_id = ss.get('oa_line_item') or ss.get('oa_line_item_id')
                oa_line = None
                if oa_line_item_id:
                    oa_line = OALineItem.objects.filter(id=oa_line_item_id).first()
                item_name = ss.get('item_name') or (oa_line.description if oa_line else 'Short Supply Item')
                qty = ss.get('short_quantity', 1)
                try:
                    qty = Decimal(str(qty))
                except Exception:
                    qty = Decimal('1')
                ShortSupplyItem.objects.create(
                    tenant=back_order.tenant,
                    back_order=back_order,
                    oa_line_item=oa_line,
                    item_name=item_name,
                    description=ss.get('description', ''),
                    short_quantity=qty,
                    unit=ss.get('unit', oa_line.unit if oa_line else 'NOS'),
                    expected_fulfillment_date=ss.get('expected_fulfillment_date') or None,
                    notes=ss.get('notes', ''),
                    status='PENDING'
                )

        # 2. Process fulfilling existing short supplies if IDs provided
        if fulfilling_ids and isinstance(fulfilling_ids, list):
            ShortSupplyItem.objects.filter(
                id__in=fulfilling_ids,
                tenant=back_order.tenant
            ).update(
                status='FULFILLED',
                fulfilled_by_backorder=back_order,
                resolved_at=timezone.now(),
                resolved_by=request.user if request and request.user else None
            )

        # 3. Process Open Site tracking if requires_site_visit is True
        if back_order.requires_site_visit:
            self._handle_open_site_rollup(back_order, site_details, request)
        
        return back_order

    def _handle_open_site_rollup(self, back_order, site_details, request):
        """Roll up multiple dispatches for the same customer/site into OpenSite"""
        from apps.field_service.models import OpenSite
        order = back_order.order
        customer = None
        try:
            customer = order.oa.quotation.enquiry.customer
        except Exception:
            pass

        if not customer:
            return

        shipping_snapshot = (order.oa.shipping_snapshot or {}) if hasattr(order, 'oa') and order.oa else {}
        site_address = (
            site_details.get('site_address') or 
            shipping_snapshot.get('address_line') or 
            getattr(customer, 'address', '') or 
            'Client Site Location'
        )
        site_city = (
            site_details.get('site_city') or 
            shipping_snapshot.get('city') or 
            getattr(customer, 'city', '') or 
            ''
        )
        region = (
            site_details.get('region') or 
            getattr(customer, 'region', 'WEST')
        )
        contact_person = (
            site_details.get('contact_person') or 
            shipping_snapshot.get('contact_name') or 
            getattr(customer, 'contact_person', '') or 
            ''
        )
        contact_phone = (
            site_details.get('contact_phone') or 
            shipping_snapshot.get('contact_number') or 
            getattr(customer, 'phone', '') or 
            ''
        )
        contact_email = (
            site_details.get('contact_email') or 
            shipping_snapshot.get('contact_email') or 
            getattr(customer, 'email', '') or 
            ''
        )

        # Collect line items summary from this dispatch
        new_items = []
        for line in back_order.line_items.all():
            new_items.append({
                'back_order_number': back_order.back_order_number,
                'description': line.description or line.customer_part_no or 'Product Item',
                'quantity': float(line.quantity_dispatching),
                'unit': line.unit or 'NOS',
                'dispatch_date': str(back_order.expected_dispatch_date or timezone.localdate())
            })

        # Match active OpenSite for this customer & tenant
        active_site = (
            OpenSite.objects.filter(
                tenant=back_order.tenant,
                customer=customer,
                order=order,
                status__in=['OPEN', 'TICKET_RAISED']
            ).first()
        )

        if not active_site and site_address:
            active_site = OpenSite.objects.filter(
                tenant=back_order.tenant,
                customer=customer,
                status__in=['OPEN', 'TICKET_RAISED']
            ).first()

        if active_site:
            active_site.dispatches.add(back_order)
            existing_summary = list(active_site.products_summary or [])
            active_site.products_summary = existing_summary + new_items
            if site_details.get('target_visit_date'):
                active_site.target_visit_date = site_details['target_visit_date']
            if site_details.get('notes'):
                active_site.notes = f"{active_site.notes}\n{site_details['notes']}".strip()
            active_site.save()
        else:
            site = OpenSite.objects.create(
                tenant=back_order.tenant,
                customer=customer,
                site_name=site_details.get('site_name') or f"{customer.company_name} Site",
                site_address=site_address,
                site_city=site_city,
                region=region,
                order=order,
                primary_back_order=back_order,
                products_summary=new_items,
                contact_person=contact_person,
                contact_phone=contact_phone,
                contact_email=contact_email,
                target_visit_date=site_details.get('target_visit_date') or None,
                notes=site_details.get('notes', ''),
                created_by=request.user if request and request.user else None
            )
            site.dispatches.add(back_order)
    
    def update(self, instance, validated_data):
        """Only allow updates when PENDING"""
        if instance.status != 'PENDING':
            raise serializers.ValidationError(
                f"Cannot update BackOrder in '{instance.status}' status. Only PENDING can be edited."
            )
        
        line_items_data = validated_data.pop('line_items', None)
        
        # Update scalar fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        # Replace line items if provided
        if line_items_data is not None:
            instance.line_items.all().delete()
            for item_data in line_items_data:
                BackOrderLineItem.objects.create(back_order=instance, **item_data)
        
        return instance

# ─────────────────────────────────────────────────────────────────────────────
# PackagingItem
# ─────────────────────────────────────────────────────────────────────────────

class PackagingItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = PackagingItem
        exclude = ('packaging_slip',)


# ─────────────────────────────────────────────────────────────────────────────
# PackagingSlip
# ─────────────────────────────────────────────────────────────────────────────

class PackagingSlipSerializer(serializers.ModelSerializer):
    items = PackagingItemSerializer(many=True, required=False)
    
    # Read-only display fields
    invoice_number = serializers.CharField(source='invoice.invoice_number', read_only=True)
    invoice_date = serializers.DateField(source='invoice.invoice_date', read_only=True)
    po_number = serializers.CharField(source='invoice.po_number', read_only=True)
    po_date = serializers.DateField(source='invoice.po_date', read_only=True)
    
    class Meta:
        model = PackagingSlip
        fields = '__all__'
        read_only_fields = (
            'tenant', 'packing_list_number', 'created_at',
        )
    
    def create(self, validated_data):
        items_data = validated_data.pop('items', [])
        
        slip = PackagingSlip.objects.create(**validated_data)
        
        for idx, item in enumerate(items_data, start=1):
            item.setdefault('serial_number', idx)
            item['packing_list_number'] = slip.packing_list_number
            PackagingItem.objects.create(packaging_slip=slip, **item)
        
        return slip
    
    def update(self, instance, validated_data):
        items_data = validated_data.pop('items', None)
        
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        if items_data is not None:
            instance.items.all().delete()
            for idx, item in enumerate(items_data, start=1):
                item.setdefault('serial_number', idx)
                item['packing_list_number'] = instance.packing_list_number
                PackagingItem.objects.create(packaging_slip=instance, **item)
        
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# DeliveryChallan
# ─────────────────────────────────────────────────────────────────────────────

class DeliveryChallanSerializer(serializers.ModelSerializer):
    # Read-only display fields
    invoice_number = serializers.CharField(source='invoice.invoice_number', read_only=True)
    
    class Meta:
        model = DeliveryChallan
        fields = '__all__'
        read_only_fields = (
            'tenant', 'challan_number', 'created_at',
        )
    
    def create(self, validated_data):
        invoice = validated_data.get('invoice')
        
        # Auto-populate bill_to and ship_to from invoice if not provided
        if not validated_data.get('bill_to') and invoice:
            validated_data['bill_to'] = invoice.bill_to
        if not validated_data.get('ship_to') and invoice:
            validated_data['ship_to'] = invoice.ship_to
        
        return DeliveryChallan.objects.create(**validated_data)
    
    def update(self, instance, validated_data):
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        return instance


# ─────────────────────────────────────────────────────────────────────────────
# SalesInvoice (with BackOrder support)
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# E-Invoice status (nested, read-only) — lets the frontend know whether to
# show "Generate", "Cancel", or the IRN/QR details without a separate fetch.
# ─────────────────────────────────────────────────────────────────────────────

class EInvoiceStatusSerializer(serializers.ModelSerializer):
    class Meta:
        model = EInvoiceRecord
        fields = ['status', 'irn', 'ack_no', 'ack_date', 'can_cancel', 'error_message']


class SalesInvoiceSerializer(serializers.ModelSerializer):
    line_items = SalesInvoiceLineItemSerializer(many=True, required=False)
    
        # ADD THESE TWO LINES - to include packaging slip and delivery challan
    packaging_slip = PackagingSlipSerializer(read_only=True)
    delivery_challan = DeliveryChallanSerializer(read_only=True)

    # E-invoice status — SerializerMethodField (not a nested serializer field
    # bound directly to the reverse OneToOne) because accessing invoice.einvoice
    # raises EInvoiceRecord.DoesNotExist when no IRN has been generated yet;
    # DRF's default attribute lookup does not catch that, so a direct nested
    # field here would 500 on every un-invoiced SalesInvoice.
    einvoice = serializers.SerializerMethodField()

    def get_einvoice(self, obj):
        try:
            return EInvoiceStatusSerializer(obj.einvoice).data
        except EInvoiceRecord.DoesNotExist:
            return None

    # Read-only context fields
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    oa_number = serializers.CharField(source='order.oa.oa_number', read_only=True)
    quotation_number = serializers.CharField(source='order.oa.quotation.quotation_number', read_only=True)
    customer_name = serializers.CharField(source='order.oa.quotation.enquiry.customer.company_name', read_only=True)
    customer_gst = serializers.CharField(source='order.oa.quotation.enquiry.customer.gst_number', read_only=True)
    order_category = serializers.CharField(source='order.order_category', read_only=True)
    
    # BackOrder info
    back_order_number = serializers.CharField(source='back_order.back_order_number', read_only=True)
    
    class Meta:
        model = SalesInvoice
        fields = '__all__'
        read_only_fields = (
            'tenant', 'invoice_number', 'created_at', 'updated_at',
        )
    
    def _recalculate_totals(self, line_items_data):
        net = Decimal('0')
        tax = Decimal('0')
        for item in line_items_data:
            qty = Decimal(str(item.get('quantity') or 0))
            price = Decimal(str(item.get('unit_price') or 0))
            tax_pct = Decimal(str(item.get('tax_percent') or 0))
            line_excl = qty * price
            line_tax = round(line_excl * (tax_pct / 100), 2)
            item['tax_amount'] = float(line_tax)
            item['total'] = float(line_excl + line_tax)
            net += line_excl
            tax += line_tax
        return float(net), float(tax), float(net + tax)
    
    def create(self, validated_data):
        line_items_data = validated_data.pop('line_items', [])
        
        net, tax, grand = self._recalculate_totals(line_items_data)
        validated_data['net_amount'] = net
        validated_data['tax_amount'] = tax
        validated_data['grand_total'] = grand
        
        invoice = SalesInvoice.objects.create(**validated_data)
        
        for item in line_items_data:
            SalesInvoiceLineItem.objects.create(invoice=invoice, **item)
        
        # Update order invoice status
        self._update_order_invoice_status(invoice.order)
        
        return invoice
    
    def update(self, instance, validated_data):
        line_items_data = validated_data.pop('line_items', None)
        
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        
        if line_items_data is not None:
            net, tax, grand = self._recalculate_totals(line_items_data)
            instance.net_amount = net
            instance.tax_amount = tax
            instance.grand_total = grand
        
        instance.save()
        
        if line_items_data is not None:
            instance.line_items.all().delete()
            for item in line_items_data:
                SalesInvoiceLineItem.objects.create(invoice=instance, **item)
        
        self._update_order_invoice_status(instance.order)
        
        return instance
    
    def _update_order_invoice_status(self, order):
        """
        Keeps Order.invoice_status in sync after every invoice save.
        Now checks actual shipped quantities via BackOrders.
        """
        if not order:
            return
        
        oa = order.oa
        if not oa:
            order.invoice_status = 'NOT_INVOICED'
            order.save(update_fields=['invoice_status'])
            return
        
        total_qty = Decimal('0')
        shipped_qty = Decimal('0')
        
        # Get totals from OA line items
        for oa_line in oa.line_items.all():
            total_qty += oa_line.quantity
        
        # Get shipped from confirmed backorders
        for backorder in order.back_orders.filter(status__in=['INVOICED', 'IN_TRANSIT', 'DELIVERED', 'COMPLETED']):
            for item in backorder.line_items.all():
                shipped_qty += item.quantity_dispatching
        
        if shipped_qty == 0:
            order.invoice_status = 'NOT_INVOICED'
        elif shipped_qty >= total_qty:
            order.invoice_status = 'FULLY_INVOICED'
        else:
            order.invoice_status = 'PARTIALLY_INVOICED'
        
        order.save(update_fields=['invoice_status'])


# ─────────────────────────────────────────────────────────────────────────────
# Pending Invoice List Serializer
# ─────────────────────────────────────────────────────────────────────────────

class PendingInvoiceListSerializer(serializers.Serializer):
    """Read-only serializer. Source is Order queryset."""
    order_id = serializers.UUIDField(source='id')
    order_number = serializers.CharField()
    order_category = serializers.CharField()
    invoice_status = serializers.CharField()
    stage = serializers.CharField()
    status = serializers.CharField()
    
    po_number = serializers.SerializerMethodField()
    entity_name = serializers.SerializerMethodField()
    net_amount = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()
    
    def get_po_number(self, obj):
        try:
            return obj.oa.quotation.po_number or ''
        except Exception:
            return ''
    
    def get_entity_name(self, obj):
        try:
            return obj.oa.quotation.enquiry.customer.company_name
        except Exception:
            return ''
    
    def get_net_amount(self, obj):
        try:
            return str(obj.oa.total_value)
        except Exception:
            return '0'
    
    def get_currency(self, obj):
        try:
            return obj.oa.currency
        except Exception:
            return 'INR'


# ─────────────────────────────────────────────────────────────────────────────
# Dispatch Summary Serializer (for Order)
# ─────────────────────────────────────────────────────────────────────────────

class DispatchSummaryLineSerializer(serializers.Serializer):
    oa_line_item_id = serializers.CharField()
    description = serializers.CharField()
    part_no = serializers.CharField()
    total_quantity = serializers.FloatField()
    shipped_quantity = serializers.FloatField()
    remaining_quantity = serializers.FloatField()
    unit = serializers.CharField()
    unit_price = serializers.FloatField()
    dispatches = serializers.ListField(child=serializers.DictField())


class DispatchSummarySerializer(serializers.Serializer):
    order_id = serializers.UUIDField()
    order_number = serializers.CharField()
    order_category = serializers.CharField()
    invoice_status = serializers.CharField()
    total_quantity = serializers.FloatField()
    shipped_quantity = serializers.FloatField()
    completion_percentage = serializers.FloatField()
    line_items = DispatchSummaryLineSerializer(many=True)


# Import for model aggregation
from django.db import models