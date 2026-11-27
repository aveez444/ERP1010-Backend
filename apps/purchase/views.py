# apps/purchase/views.py

from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.viewsets import TenantModelViewSet
from apps.accounts.models import TenantUser

from .models import (
    PurchaseIndent, RFQ, RFQVendor,
    VendorQuotation, PurchaseOrder, GRN, VendorInvoice, VendorDebitNote,
)
from .serializers import (
    PurchaseIndentSerializer, RFQSerializer,
    VendorQuotationSerializer, PurchaseOrderSerializer,
    GRNSerializer, VendorInvoiceSerializer, VendorDebitNoteSerializer,
)
from . import services


# ─────────────────────────────────────────────────────────────────────────────
# Shared helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_tenant_user(request):
    return TenantUser.objects.filter(
        user=request.user, tenant=request.tenant
    ).first()


def _require_manager(request):
    tu = _get_tenant_user(request)
    if not tu or tu.role != 'manager':
        raise PermissionDenied("Only managers can perform this action.")


def _filter_by_status(qs, params, field_name='status'):
    status_list = params.getlist(field_name)
    if status_list:
        statuses = []
        for s in status_list:
            for item in s.split(','):
                cleaned = item.strip().upper()
                if cleaned:
                    statuses.append(cleaned)
        if statuses:
            return qs.filter(**{f'{field_name}__in': statuses})
    return qs


# ─────────────────────────────────────────────────────────────────────────────
# Purchase Indent (MRN)
# ─────────────────────────────────────────────────────────────────────────────

class PurchaseIndentViewSet(TenantModelViewSet):
    """
    Filters: ?status= ?indent_type= ?department= ?raised_by=<user_id>
    """
    serializer_class   = PurchaseIndentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = PurchaseIndent.objects.filter(
            tenant=self.request.tenant
        ).select_related('raised_by', 'approved_by').prefetch_related('items__item')

        params = self.request.query_params
        tu = _get_tenant_user(self.request)

        # Employees see indents they raised, or any indent submitted/approved for procurement
        if tu and tu.role == 'employee':
            from django.db.models import Q
            qs = qs.filter(Q(raised_by=self.request.user) | Q(status__in=['SUBMITTED', 'APPROVED', 'FULFILLED']))

        qs = _filter_by_status(qs, params, 'status')
        if params.get('indent_type'):
            qs = qs.filter(indent_type=params['indent_type'].upper())
        if params.get('department'):
            qs = qs.filter(department__icontains=params['department'])

        return qs.order_by('-created_at')

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        """DRAFT → SUBMITTED"""
        indent = self.get_object()
        if indent.status != 'DRAFT':
            raise ValidationError({"detail": "Only DRAFT indents can be submitted."})
        indent.status = 'SUBMITTED'
        indent.save(update_fields=['status'])
        return Response(PurchaseIndentSerializer(indent, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """SUBMITTED → APPROVED. Manager only."""
        _require_manager(request)
        indent = self.get_object()
        if indent.status != 'SUBMITTED':
            raise ValidationError({"detail": "Only SUBMITTED indents can be approved."})
        indent.status      = 'APPROVED'
        indent.approved_by = request.user
        indent.approved_at = timezone.now()
        indent.save(update_fields=['status', 'approved_by', 'approved_at'])
        return Response(PurchaseIndentSerializer(indent, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        indent = self.get_object()
        if indent.status in ('FULFILLED', 'CANCELLED'):
            raise ValidationError({"detail": f"Cannot cancel an indent in {indent.status} status."})
        indent.status = 'CANCELLED'
        indent.save(update_fields=['status'])
        return Response({"message": f"Indent {indent.indent_number} cancelled."})


# ─────────────────────────────────────────────────────────────────────────────
# RFQ
# ─────────────────────────────────────────────────────────────────────────────

class RFQViewSet(TenantModelViewSet):
    serializer_class   = RFQSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = RFQ.objects.filter(
            tenant=self.request.tenant
        ).select_related('created_by', 'indent').prefetch_related(
            'items__item', 'rfq_vendors__vendor'
        )
        qs = _filter_by_status(qs, self.request.query_params, 'status')
        return qs.order_by('-created_at')

    @action(detail=True, methods=['post'])
    def send(self, request, pk=None):
        """
        DRAFT → SENT.
        Validates minimum vendor count (PurchaseSettings.rfq_min_vendors).
        Marks all RFQVendor records with sent_at.
        """
        rfq = self.get_object()
        if rfq.status != 'DRAFT':
            raise ValidationError({"detail": "Only DRAFT RFQs can be sent."})

        # Check minimum vendors
        from apps.vendors.models import PurchaseSettings
        settings = PurchaseSettings.objects.filter(tenant=request.tenant).first()
        min_vendors = settings.rfq_min_vendors if settings else 3

        vendor_count = rfq.rfq_vendors.count()
        if vendor_count < min_vendors:
            raise ValidationError({
                "detail": f"At least {min_vendors} vendors required before sending. "
                          f"Currently {vendor_count} added."
            })

        now = timezone.now()
        rfq.rfq_vendors.all().update(sent_at=now, status='SENT')
        rfq.status = 'SENT'
        rfq.save(update_fields=['status'])

        # TODO: trigger email to each vendor with RFQ PDF attachment
        # from apps.documents.tasks import send_rfq_email
        # send_rfq_email.delay(rfq.id)

        return Response(RFQSerializer(rfq, context={'request': request}).data)

    @action(detail=True, methods=['get'], url_path='comparative-statement')
    def comparative_statement(self, request, pk=None):
        """
        GET /purchase/rfqs/{id}/comparative-statement/
        Returns vendor quotations side-by-side with L1/L2/L3 ranking per line item.
        """
        rfq = self.get_object()
        data = services.get_comparative_statement(rfq)
        return Response(data)


# ─────────────────────────────────────────────────────────────────────────────
# Vendor Quotation
# ─────────────────────────────────────────────────────────────────────────────

class VendorQuotationViewSet(TenantModelViewSet):
    serializer_class   = VendorQuotationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = VendorQuotation.objects.filter(
            tenant=self.request.tenant
        ).select_related('vendor', 'rfq').prefetch_related('items__rfq_item__item')

        if self.request.query_params.get('rfq'):
            qs = qs.filter(rfq__id=self.request.query_params['rfq'])
        qs = _filter_by_status(qs, self.request.query_params, 'status')

        return qs.order_by('-created_at')

    @action(detail=True, methods=['post'])
    def select(self, request, pk=None):
        """
        Select this quotation. Manager only.
        If not L1 (lowest price), selection_justification is mandatory.
        Marks all other quotations for the same RFQ as REJECTED.
        """
        _require_manager(request)
        quotation = self.get_object()
        rfq       = quotation.rfq

        # Check if L1
        cheapest = (
            VendorQuotation.objects
            .filter(rfq=rfq, status__in=['RECEIVED', 'SHORTLISTED'])
            .order_by('total_value')
            .first()
        )
        is_l1 = (cheapest and cheapest.id == quotation.id)

        if not is_l1:
            justification = (request.data.get('selection_justification') or '').strip()
            if not justification:
                raise ValidationError({
                    "selection_justification":
                        "Justification is required when selecting a non-L1 vendor."
                })
            quotation.selection_justification = justification

        # Reject others
        VendorQuotation.objects.filter(rfq=rfq).exclude(id=quotation.id).update(
            status='REJECTED', is_selected=False
        )

        quotation.status      = 'SELECTED'
        quotation.is_selected = True
        quotation.save(update_fields=['status', 'is_selected', 'selection_justification'])

        rfq.status = 'CLOSED'
        rfq.save(update_fields=['status'])

        return Response(VendorQuotationSerializer(quotation, context={'request': request}).data)


# ─────────────────────────────────────────────────────────────────────────────
# Purchase Order
# ─────────────────────────────────────────────────────────────────────────────

class PurchaseOrderViewSet(TenantModelViewSet):
    serializer_class   = PurchaseOrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = PurchaseOrder.objects.filter(
            tenant=self.request.tenant
        ).select_related('vendor', 'rfq', 'quotation', 'created_by', 'approved_by'
                         ).prefetch_related('items__item')

        params = self.request.query_params
        qs = _filter_by_status(qs, params, 'status')
        if params.get('vendor'):
            qs = qs.filter(vendor__id=params['vendor'])

        return qs.order_by('-created_at')

    @action(detail=True, methods=['post'], url_path='submit-for-approval')
    def submit_for_approval(self, request, pk=None):
        """DRAFT → PENDING_APPROVAL"""
        po = self.get_object()
        if po.status != 'DRAFT':
            raise ValidationError({"detail": "Only DRAFT POs can be submitted for approval."})
        if not po.items.exists():
            raise ValidationError({"detail": "Cannot submit a PO with no line items."})
        po.status = 'PENDING_APPROVAL'
        po.save(update_fields=['status'])
        return Response(PurchaseOrderSerializer(po, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """PENDING_APPROVAL → APPROVED. Manager only (acting as GM for now)."""
        _require_manager(request)
        po = self.get_object()
        if po.status != 'PENDING_APPROVAL':
            raise ValidationError({"detail": "Only PENDING_APPROVAL POs can be approved."})
        po.status      = 'APPROVED'
        po.approved_by = request.user
        po.approved_at = timezone.now()
        po.save(update_fields=['status', 'approved_by', 'approved_at'])
        return Response(PurchaseOrderSerializer(po, context={'request': request}).data)

    @action(detail=True, methods=['post'], url_path='send-to-vendor')
    def send_to_vendor(self, request, pk=None):
        """APPROVED → SENT. Triggers email with PO PDF."""
        _require_manager(request)
        po = self.get_object()
        if po.status != 'APPROVED':
            raise ValidationError({"detail": "Only APPROVED POs can be sent."})
        po.status = 'SENT'
        po.save(update_fields=['status'])

        # TODO: trigger email with PDF
        # from apps.documents.tasks import send_po_email
        # send_po_email.delay(po.id)

        return Response(PurchaseOrderSerializer(po, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require_manager(request)
        po     = self.get_object()
        reason = (request.data.get('reason') or '').strip()
        if po.status in ('RECEIVED', 'CANCELLED'):
            raise ValidationError({"detail": f"Cannot cancel a PO in {po.status} status."})
        if not reason:
            raise ValidationError({"reason": "Cancellation reason is required."})
        po.status           = 'CANCELLED'
        po.cancelled_reason = reason
        po.save(update_fields=['status', 'cancelled_reason'])
        return Response({"message": f"PO {po.po_number} cancelled."})

    @action(detail=True, methods=['get'])
    def pdf(self, request, pk=None):
        """
        GET /purchase/purchase-orders/{id}/pdf/
        Generates PO PDF via pdf_engine and returns as download.
        """
        po = self.get_object()
        try:
            from django.template.loader import render_to_string
            from apps.documents.pdf_engine import generate_quotation_pdf
            from django.http import HttpResponse

            context = {
                'po': po,
                'items': po.items.select_related('item').all(),
                'vendor': po.vendor,
                'tenant': request.tenant,
            }
            html         = render_to_string('documents/purchase_order.html', context)
            base_url     = request.build_absolute_uri('/')
            letterhead   = getattr(request.tenant, 'letterhead_pdf', None)
            pdf_bytes    = generate_quotation_pdf(html, base_url, letterhead)

            response = HttpResponse(pdf_bytes, content_type='application/pdf')
            response['Content-Disposition'] = f'attachment; filename="{po.po_number}.pdf"'
            return response
        except Exception as e:
            return Response({"error": str(e)}, status=500)


# ─────────────────────────────────────────────────────────────────────────────
# GRN
# ─────────────────────────────────────────────────────────────────────────────

class GRNViewSet(TenantModelViewSet):
    serializer_class   = GRNSerializer
    permission_classes = [IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        qs = GRN.objects.filter(
            tenant=self.request.tenant
        ).select_related('po', 'vendor', 'warehouse', 'received_by'
                         ).prefetch_related('items__item', 'items__po_item')

        params = self.request.query_params
        qs = _filter_by_status(qs, params, 'status')
        if params.get('vendor'):
            qs = qs.filter(vendor__id=params['vendor'])
        if params.get('po'):
            qs = qs.filter(po__id=params['po'])

        return qs.order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant)

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        """DRAFT → QC_PENDING: goods are taken into quarantine stock (batch / heat no. recorded)."""
        grn = self.get_object()
        try:
            services.submit_grn(grn, request.user)
        except services.PurchaseError as exc:
            raise ValidationError({"detail": str(exc)})
        grn.refresh_from_db()
        return Response(GRNSerializer(grn, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def inspect(self, request, pk=None):
        """
        QC_PENDING → STOCK_UPDATED. Body: {"items": [{"id": .., "accepted_qty": .., "rejected_qty": .., "rejection_reason": ..}]}
        Accepted → stores, rejected → rejected location + an open debit note.
        """
        grn = self.get_object()
        try:
            services.inspect_grn(grn, request.data.get('items') or [], request.user)
        except services.PurchaseError as exc:
            raise ValidationError({"detail": str(exc)})
        grn.refresh_from_db()
        return Response(GRNSerializer(grn, context={'request': request}).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require_manager(request)
        grn = self.get_object()
        if grn.status != 'DRAFT':
            raise ValidationError({"detail": "Only a draft GRN can be cancelled. Received goods are corrected with a debit note or stock adjustment."})
        grn.status = 'CANCELLED'
        grn.save(update_fields=['status'])
        return Response({"message": f"GRN {grn.grn_number} cancelled."})


# ─────────────────────────────────────────────────────────────────────────────
# Vendor Invoice
# ─────────────────────────────────────────────────────────────────────────────

class VendorInvoiceViewSet(TenantModelViewSet):
    serializer_class   = VendorInvoiceSerializer
    permission_classes = [IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        qs = VendorInvoice.objects.filter(
            tenant=self.request.tenant
        ).select_related('vendor', 'po', 'grn', 'approved_by')

        params = self.request.query_params
        qs = _filter_by_status(qs, params, 'match_status')
        qs = _filter_by_status(qs, params, 'payment_status')
        if params.get('vendor'):
            qs = qs.filter(vendor__id=params['vendor'])

        return qs.order_by('-created_at')

    @action(detail=True, methods=['post'], url_path='three-way-match')
    def three_way_match(self, request, pk=None):
        """
        POST /purchase/vendor-invoices/{id}/three-way-match/
        Compares PO value, GRN accepted value, and invoice amount.
        """
        invoice = self.get_object()
        result  = services.three_way_match(invoice)
        return Response(result)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """Approve a MATCHED invoice for payment. Manager only."""
        _require_manager(request)
        invoice = self.get_object()
        if invoice.match_status not in ('MATCHED',):
            raise ValidationError({
                "detail": "Only MATCHED invoices can be approved. Run three-way match first."
            })
        invoice.match_status = 'APPROVED'
        invoice.approved_by  = request.user
        invoice.save(update_fields=['match_status', 'approved_by'])

        return Response(VendorInvoiceSerializer(invoice, context={'request': request}).data)
    
    @action(detail=True, methods=['get'], url_path='open-debit-notes')
    def open_debit_notes(self, request, pk=None):
        """Open debit notes of this bill's vendor, ready to be adjusted."""
        invoice = self.get_object()
        notes = VendorDebitNote.objects.filter(tenant=request.tenant, vendor=invoice.vendor, status='OPEN')
        return Response(VendorDebitNoteSerializer(notes, many=True, context={'request': request}).data)

    @action(detail=True, methods=['post'], url_path='adjust-debit-note')
    def adjust_debit_note(self, request, pk=None):
        """Body: {"debit_note": id}. Reduces the amount payable on this bill."""
        invoice = self.get_object()
        note = VendorDebitNote.objects.filter(tenant=request.tenant, id=request.data.get('debit_note')).first()
        if not note:
            raise ValidationError({"debit_note": "Choose an open debit note."})
        try:
            services.adjust_debit_note(note, invoice)
        except services.PurchaseError as exc:
            raise ValidationError({"detail": str(exc)})
        invoice.refresh_from_db()
        return Response(VendorInvoiceSerializer(invoice, context={'request': request}).data)


# ─────────────────────────────────────────────────────────────────────────────
# Vendor Debit Note (ERP1010)
# ─────────────────────────────────────────────────────────────────────────────

class VendorDebitNoteViewSet(TenantModelViewSet):
    serializer_class   = VendorDebitNoteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = VendorDebitNote.objects.filter(tenant=self.request.tenant).select_related(
            'vendor', 'grn', 'grn_item__item', 'adjusted_invoice', 'created_by')
        params = self.request.query_params
        qs = _filter_by_status(qs, params, 'status')
        if params.get('vendor'):
            qs = qs.filter(vendor__id=params['vendor'])
        if params.get('reason'):
            qs = qs.filter(reason=params['reason'])
        return qs.order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.status != 'OPEN':
            raise ValidationError({"detail": "Only an open debit note can be changed."})
        serializer.save()

    def perform_destroy(self, instance):
        raise ValidationError({"detail": "Debit notes are not deleted. Cancel it instead."})

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require_manager(request)
        note = self.get_object()
        if note.status != 'OPEN':
            raise ValidationError({"detail": "Only an open debit note can be cancelled."})
        note.status = 'CANCELLED'
        note.save(update_fields=['status'])
        return Response(VendorDebitNoteSerializer(note, context={'request': request}).data)

    @action(detail=True, methods=['post'], url_path='return-goods')
    def return_goods(self, request, pk=None):
        """Rejected goods physically sent back to the vendor: stock out of the rejected location."""
        note = self.get_object()
        try:
            services.return_rejected_goods(note, request.user)
        except services.PurchaseError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response(VendorDebitNoteSerializer(note, context={'request': request}).data)
