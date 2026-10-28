from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied
from django.utils import timezone
from django.db.models import Q, Count
from core.viewsets import TenantModelViewSet
from rest_framework.parsers import MultiPartParser, FormParser
from core.mixins import ModelPermissionMixin
from core.listing import OptionalPagination
from apps.accounts.models import TenantUser
from .models import Quotation, QuotationAttachment
from .serializers import QuotationSerializer, QuotationListSerializer, QuotationAttachmentSerializer
from .serializers import QuotationSerializer, QuotationListSerializer, QuotationAttachmentSerializer
import os
from django.core.files.base import ContentFile


class QuotationViewSet(ModelPermissionMixin, TenantModelViewSet):

    queryset = Quotation.objects.select_related(
        'enquiry', 'enquiry__customer', 'enquiry__poc', 'enquiry__assigned_to',
        'enquiry__created_by', 'enquiry__sales_rep', 'enquiry__regional_manager',
        'enquiry__proposal_engineer'
    ).all()
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = OptionalPagination

    def get_serializer_class(self):
        if self.action == 'list':
            return QuotationListSerializer
        return QuotationSerializer

    def get_queryset(self):
        queryset = super().get_queryset()

        if self.action == 'list':
            queryset = queryset.prefetch_related('enquiry__customer__pocs')
        elif self.action == 'retrieve':
            queryset = queryset.prefetch_related(
                'line_items', 'follow_ups', 'attachments',
                'enquiry__customer__pocs', 'enquiry__customer__addresses',
            )

        tenant_user = TenantUser.objects.filter(
            user=self.request.user,
            tenant=self.request.tenant
        ).first()

        # Employees see quotations of enquiries where they are assigned, created_by, sales_rep, regional_manager, or proposal_engineer
        if tenant_user and tenant_user.role == "employee":
            queryset = queryset.filter(
                Q(enquiry__assigned_to=self.request.user) |
                Q(enquiry__created_by=self.request.user) |
                Q(enquiry__sales_rep=self.request.user) |
                Q(enquiry__regional_manager=self.request.user) |
                Q(enquiry__proposal_engineer=self.request.user)
            ).distinct()

        if self.action == 'list':
            queryset = queryset.select_related(
                'enquiry', 'enquiry__customer', 'enquiry__poc',
                'enquiry__assigned_to', 'enquiry__created_by',
                'enquiry__sales_rep', 'enquiry__regional_manager',
                'enquiry__proposal_engineer'
            ).prefetch_related(
                'enquiry__customer__pocs', 'enquiry__customer__addresses'
            )

        return queryset

    def filter_queryset(self, queryset):
        """
        Server-side filters for the list screens (all optional):
          ?visibility=INTERNAL|EXTERNAL   ?search= quotation no. / company   ?location= city, state, country
          ?contact= phone or email   ?created_date=YYYY-MM-DD   ?review_status=   ?client_status=
        """
        queryset = super().filter_queryset(queryset)
        if self.action != 'list':
            return queryset
        p = self.request.query_params

        if p.get('visibility'):
            queryset = queryset.filter(visibility=p['visibility'])
        if p.get('search', '').strip():
            s = p['search'].strip()
            queryset = queryset.filter(Q(quotation_number__icontains=s) | Q(enquiry__customer__company_name__icontains=s))
        if p.get('location', '').strip():
            loc = p['location'].strip()
            queryset = queryset.filter(
                Q(enquiry__customer__city__icontains=loc) | Q(enquiry__customer__state__icontains=loc) |
                Q(enquiry__customer__country__icontains=loc)
            )
        if p.get('contact', '').strip():
            c = p['contact'].strip()
            from apps.customers.models import CustomerPOC
            poc_customers = CustomerPOC.objects.filter(Q(phone__icontains=c) | Q(email__icontains=c)).values('customer_id')
            queryset = queryset.filter(
                Q(enquiry__customer__telephone_primary__icontains=c) | Q(enquiry__customer__email__icontains=c) |
                Q(enquiry__customer_id__in=poc_customers)
            )
        if p.get('created_date'):
            queryset = queryset.filter(created_at__date=p['created_date'])
        if p.get('review_status'):
            queryset = queryset.filter(review_status=p['review_status'])
        if p.get('client_status'):
            queryset = queryset.filter(client_status=p['client_status'])
        return queryset.order_by('-created_at', '-id')

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is None:
            return Response(self.get_serializer(queryset, many=True).data)
        response = self.get_paginated_response(self.get_serializer(page, many=True).data)
        # Status counts for the filtered set, so screens can show totals without loading every row
        counts = queryset.order_by().aggregate(
            under_review=Count('id', filter=Q(review_status='UNDER_REVIEW')),
            approved=Count('id', filter=Q(review_status='APPROVED')),
            rejected=Count('id', filter=Q(review_status='REJECTED')),
            accepted=Count('id', filter=Q(client_status='ACCEPTED')),
            negotiation=Count('id', filter=Q(client_status='UNDER_NEGOTIATION')),
        )
        response.data['status_counts'] = counts
        return response

    def perform_create(self, serializer):
        # Save the quotation
        quotation = serializer.save(tenant=self.request.tenant)
        
        # Now copy any default documents if specified in default_docs_to_copy
        default_docs_to_copy = self.request.data.get('default_docs_to_copy', [])
        if default_docs_to_copy:
            try:
                from apps.documents.models import TenantLetterhead
                lh = TenantLetterhead.objects.get(tenant=self.request.tenant)
                
                # Mapping of ID/key to (Document Name, file field)
                mappings = {
                    'profile': ('Company Profile', lh.default_company_profile),
                    'capability': ('Manufacturing Capability and Quality Assurance', lh.default_manufacturing_capability),
                    'references': ('Customer & Project References', lh.default_customer_references),
                }
                
                for doc_id in default_docs_to_copy:
                    if doc_id in mappings:
                        doc_name, field = mappings[doc_id]
                        if field:
                            # Read file content
                            field.open()
                            content = field.read()
                            field.close()
                            
                            # Create new QuotationAttachment
                            attachment = QuotationAttachment(quotation=quotation)
                            orig_filename = os.path.basename(field.name)
                            # Clean filename if it already starts with category name
                            clean_filename = orig_filename
                            if orig_filename.startswith(f"{doc_name} - "):
                                clean_filename = orig_filename[len(f"{doc_name} - "):]
                            
                            new_filename = f"{doc_name} - {clean_filename}"
                            attachment.file.save(
                                new_filename,
                                ContentFile(content),
                                save=True
                            )
            except TenantLetterhead.DoesNotExist:
                pass
            except Exception as e:
                print("Error copying default documents:", e)

    def perform_update(self, serializer):
        # Save the quotation
        quotation = serializer.save()
        
        # Now copy any default documents if specified in default_docs_to_copy
        default_docs_to_copy = self.request.data.get('default_docs_to_copy', [])
        if default_docs_to_copy:
            try:
                from apps.documents.models import TenantLetterhead
                lh = TenantLetterhead.objects.get(tenant=self.request.tenant)
                
                # Mapping of ID/key to (Document Name, file field)
                mappings = {
                    'profile': ('Company Profile', lh.default_company_profile),
                    'capability': ('Manufacturing Capability and Quality Assurance', lh.default_manufacturing_capability),
                    'references': ('Customer & Project References', lh.default_customer_references),
                }
                
                for doc_id in default_docs_to_copy:
                    if doc_id in mappings:
                        doc_name, field = mappings[doc_id]
                        if field:
                            # Read file content
                            field.open()
                            content = field.read()
                            field.close()
                            
                            # Create new QuotationAttachment
                            attachment = QuotationAttachment(quotation=quotation)
                            orig_filename = os.path.basename(field.name)
                            # Clean filename if it already starts with category name
                            clean_filename = orig_filename
                            if orig_filename.startswith(f"{doc_name} - "):
                                clean_filename = orig_filename[len(f"{doc_name} - "):]
                            
                            new_filename = f"{doc_name} - {clean_filename}"
                            attachment.file.save(
                                new_filename,
                                ContentFile(content),
                                save=True
                            )
            except TenantLetterhead.DoesNotExist:
                pass
            except Exception as e:
                print("Error copying default documents in update:", e)

    def _require_manager(self, request):
        tenant_user = TenantUser.objects.filter(
            user=request.user,
            tenant=request.tenant
        ).first()
        if not tenant_user or tenant_user.role != "manager":
            raise PermissionDenied("Only managers are allowed to perform this action")

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        quotation = self.get_object()
        self._require_manager(request)

        quotation.review_status = "APPROVED"
        quotation.visibility = "EXTERNAL"
        quotation.client_status = "DRAFT"  # ← ADD THIS
        quotation.save(update_fields=["review_status", "visibility", "client_status"])

        return Response({"message": "Quotation approved"})

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        quotation = self.get_object()
        self._require_manager(request)

        quotation.review_status = "REJECTED"
        quotation.manager_remark = request.data.get("manager_remark", "")
        quotation.rejected_at = timezone.now()
        quotation.visibility = "INTERNAL"
        quotation.save(update_fields=["review_status", "manager_remark", "rejected_at", "visibility"])

        return Response({"message": "Quotation rejected"})

    @action(detail=True, methods=["post"])
    def send_to_client(self, request, pk=None):
        quotation = self.get_object()

        if quotation.review_status != "APPROVED":
            return Response({"error": "Quotation must be approved first"}, status=400)

        quotation.client_status = "SENT"
        quotation.save(update_fields=["client_status"])

        return Response({"message": "Quotation sent to client"})

    # The client's answer, set from the external quotation page ("Under negotiation / Accepted / Rejected" buttons).
    # These were in the first version of the ERP and went missing later while the screens kept calling them.
    @action(detail=True, methods=["post"])
    def mark_negotiating(self, request, pk=None):
        quotation = self.get_object()
        quotation.client_status = "UNDER_NEGOTIATION"
        quotation.save(update_fields=["client_status"])
        return Response({"message": "Marked as under negotiation"})

    @action(detail=True, methods=["post"])
    def mark_accepted(self, request, pk=None):
        quotation = self.get_object()
        quotation.client_status = "ACCEPTED"
        quotation.save(update_fields=["client_status"])
        return Response({"message": "Quotation accepted by client"})

    @action(detail=True, methods=["post"])
    def mark_rejected(self, request, pk=None):
        quotation = self.get_object()
        quotation.client_status = "REJECTED_BY_CLIENT"
        fields = ["client_status"]
        remark = request.data.get("remark") or request.data.get("reason")
        if remark:
            quotation.manager_remark = remark
            fields.append("manager_remark")
        quotation.save(update_fields=fields)
        return Response({"message": "Quotation rejected by client"})

    @action(detail=False, methods=["get"])
    def dashboard_stats(self, request):
        qs = Quotation.objects.all()
        if hasattr(request, 'tenant') and request.tenant:
            qs = qs.filter(tenant=request.tenant)

        tenant_user = TenantUser.objects.filter(
            user=self.request.user,
            tenant=self.request.tenant
        ).first()

        if tenant_user and tenant_user.role == "employee":
            qs = qs.filter(
                Q(enquiry__assigned_to=self.request.user) |
                Q(enquiry__created_by=self.request.user) |
                Q(enquiry__sales_rep=self.request.user) |
                Q(enquiry__regional_manager=self.request.user) |
                Q(enquiry__proposal_engineer=self.request.user)
            ).distinct()

        from django.db.models import Case, When, IntegerField, Count
        agg = qs.aggregate(
            under_review=Count(Case(When(review_status="UNDER_REVIEW", then=1), output_field=IntegerField())),
            approved=Count(Case(When(review_status="APPROVED", then=1), output_field=IntegerField())),
            rejected=Count(Case(When(review_status="REJECTED", then=1), output_field=IntegerField())),
            quoted=Count(Case(When(client_status="SENT", then=1), output_field=IntegerField())),
            negotiation=Count(Case(When(client_status="UNDER_NEGOTIATION", then=1), output_field=IntegerField())),
            accepted=Count(Case(When(client_status="ACCEPTED", then=1), output_field=IntegerField())),
        )

        return Response({
            "under_review": agg["under_review"] or 0,
            "approved":     agg["approved"] or 0,
            "rejected":     agg["rejected"] or 0,
            "quoted":       agg["quoted"] or 0,
            "negotiation":  agg["negotiation"] or 0,
            "accepted":     agg["accepted"] or 0,
        })

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def upload_file(self, request, pk=None):
        quotation = self.get_object()

        if 'file' not in request.FILES:
            return Response({"error": "No file provided"}, status=400)

        attachment = QuotationAttachment.objects.create(
            quotation=quotation,
            file=request.FILES['file']
        )

        serializer = QuotationAttachmentSerializer(attachment)
        return Response(serializer.data, status=201)

    @action(detail=True, methods=["get"])
    def attachments(self, request, pk=None):
        quotation = self.get_object()
        serializer = QuotationAttachmentSerializer(quotation.attachments.all(), many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["delete"], url_path="attachments/(?P<attachment_id>[^/.]+)")
    def delete_attachment(self, request, pk=None, attachment_id=None):
        quotation = self.get_object()
        try:
            attachment = quotation.attachments.get(id=attachment_id)
            attachment.file.delete()
            attachment.delete()
            return Response(status=204)
        except QuotationAttachment.DoesNotExist:
            return Response({"error": "Attachment not found"}, status=404)

    @action(detail=True, methods=["post"])
    def mark_negotiating(self, request, pk=None):
        """Move quotation to UNDER_NEGOTIATION"""
        quotation = self.get_object()
        quotation.client_status = "UNDER_NEGOTIATION"
        quotation.save(update_fields=["client_status"])
        return Response({"message": "Marked as under negotiation"})

    @action(detail=True, methods=["post"])
    def mark_accepted(self, request, pk=None):
        """Client accepted the quotation"""
        quotation = self.get_object()
        quotation.client_status = "ACCEPTED"
        quotation.save(update_fields=["client_status"])
        return Response({"message": "Quotation accepted by client"})

    @action(detail=True, methods=["post"])
    def mark_rejected(self, request, pk=None):
        """Client rejected the quotation"""
        quotation = self.get_object()
        quotation.client_status = "REJECTED_BY_CLIENT"
        quotation.manager_remark = request.data.get("remark", "")  # Optional: add rejection reason
        quotation.save(update_fields=["client_status", "manager_remark"])
        return Response({"message": "Quotation rejected by client"})        

    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser, FormParser])
    def upload_po(self, request, pk=None):
        """
        Upload a PO file attachment for a quotation
        """
        quotation = self.get_object()
        
        if 'po_file' not in request.FILES:
            return Response({"error": "No PO file provided"}, status=400)
        
        po_file = request.FILES['po_file']
        
        # Validate file type (optional)
        allowed_types = ['application/pdf', 'image/jpeg', 'image/png', 'application/msword', 
                        'application/vnd.openxmlformats-officedocument.wordprocessingml.document']
        if po_file.content_type not in allowed_types:
            return Response({
                "error": "Invalid file type. Allowed: PDF, JPEG, PNG, DOC, DOCX"
            }, status=400)
        
        # Validate file size (optional) - 10MB max
        if po_file.size > 10 * 1024 * 1024:
            return Response({"error": "File size exceeds 10MB limit"}, status=400)
        
        # Delete old PO attachment if it exists
        if quotation.po_attachment:
            try:
                quotation.po_attachment.delete(save=False)
            except Exception:
                pass
        
        # Save new PO file
        quotation.po_attachment = po_file
        quotation.save(update_fields=['po_attachment'])

        # Sync PO attachment to OA if an OrderAcknowledgement exists
        if hasattr(quotation, 'oa') and quotation.oa:
            try:
                quotation.oa.po_attachment = quotation.po_attachment
                quotation.oa.save(update_fields=['po_attachment'])
            except Exception:
                pass
        
        return Response({
            "message": "PO file uploaded successfully",
            "po_attachment_url": self.get_serializer(quotation).get_po_attachment_url(quotation)
        })
    
    @action(detail=True, methods=["delete"], url_path="po-attachment")
    def delete_po_attachment(self, request, pk=None):
        """
        Delete the PO attachment for a quotation
        """
        quotation = self.get_object()
        
        if not quotation.po_attachment:
            return Response({"error": "No PO attachment found"}, status=404)
        
        try:
            quotation.po_attachment.delete(save=False)
            quotation.po_attachment = None
            quotation.save(update_fields=['po_attachment'])

            # Sync deletion to OA if an OrderAcknowledgement exists
            if hasattr(quotation, 'oa') and quotation.oa:
                try:
                    if quotation.oa.po_attachment:
                        try:
                            quotation.oa.po_attachment.delete(save=False)
                        except Exception:
                            pass
                    quotation.oa.po_attachment = None
                    quotation.oa.save(update_fields=['po_attachment'])
                except Exception:
                    pass

            return Response({"message": "PO attachment deleted successfully"}, status=204)
        except Exception as e:
            return Response({"error": str(e)}, status=400)

# apps/quotations/views.py - update perform_update method

    def perform_update(self, serializer):
        """
        Controls who can update quotations.
        Only managers can update quotations not assigned to them.
        Employees can only update quotations assigned to them.
        """
        quotation = self.get_object()
        current_user = self.request.user
        
        # Get tenant user role
        tenant_user = TenantUser.objects.filter(
            user=current_user,
            tenant=self.request.tenant
        ).first()
        
        # Check if employee is trying to update someone else's quotation
        if tenant_user and tenant_user.role == "employee":
            enq = quotation.enquiry
            allowed_users = [enq.assigned_to, enq.created_by, enq.sales_rep, enq.regional_manager]
            if current_user not in allowed_users:
                raise PermissionDenied(
                    "You can only update quotations assigned to or created by your team."
                )
        
        # Check if this is an update to an already approved quotation
        is_approved = quotation.review_status == "APPROVED"
        
        if is_approved:
            # Get all fields being updated
            update_fields = set(self.request.data.keys())
            
            # Fields that should NOT reset approval (metadata only)
            # These are safe updates: PO number, PO date, manager remark, and follow-ups
            non_reset_fields = {'po_number', 'po_date', 'manager_remark', 'follow_ups'}
            
            # Check if there are any fields being updated that are NOT in non_reset_fields
            significant_updates = update_fields - non_reset_fields
            
            if significant_updates:
                # Any update other than PO number, remark, or follow-ups resets approval
                serializer.save(
                    review_status="UNDER_REVIEW",
                    visibility="INTERNAL",
                    client_status="DRAFT"
                )
                quotation.enquiry.status = "NEGOTIATION"
                quotation.enquiry.save(update_fields=["status"])
            else:
                # Only PO number, PO date, remark, or follow-ups updated - keep approval status
                serializer.save()
        elif quotation.review_status == "REJECTED":
            # Any update to a rejected quotation resets it to UNDER_REVIEW so it can be re-reviewed
            serializer.save(
                review_status="UNDER_REVIEW",
                visibility="INTERNAL",
                client_status="DRAFT"
            )
            quotation.enquiry.status = "NEGOTIATION"
            quotation.enquiry.save(update_fields=["status"])
        else:
            # Quotation is not approved, normal update
            serializer.save()