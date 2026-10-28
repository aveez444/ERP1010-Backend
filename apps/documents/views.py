# apps/documents/views.py

import base64
import datetime
from pathlib import Path

from django.http import Http404, StreamingHttpResponse
from django.template.loader import render_to_string
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from decimal import Decimal

import fitz

from apps.quotations.models import Quotation
from apps.proforma.models import ProformaInvoice
from apps.orders.models import OrderAcknowledgement
from apps.logistics.models import SalesInvoice
from apps.field_service.models import ServiceInvoice
from apps.accounts.models import TenantUser
from .models import TenantLetterhead
from .pdf_engine import generate_quotation_pdf, split_gst, amount_in_words
from apps.logistics.views import build_invoice_context


_LOGO_PATH     = Path(__file__).resolve().parent / 'assets' / 'logo.jpeg'
_STRIP_PATH    = Path(__file__).resolve().parent / 'assets' / 'logostrip.png'
_TUV_LOGO_PATH = Path(__file__).resolve().parent / 'assets' / 'tuv_logo.png'
_ISO_LOGO_PATH = Path(__file__).resolve().parent / 'assets' / 'logo_iso.png'


def _file_data_uri(file_field_or_path) -> str:
    """Read an Image or PDF file and return a base64 image Data URI."""
    if not file_field_or_path:
        return ''
    try:
        is_path = isinstance(file_field_or_path, (str, Path))
        ext = Path(str(file_field_or_path)).suffix.lower().replace('.', '') if is_path else str(file_field_or_path.name).split('.')[-1].lower()

        if ext == 'pdf':
            import pymupdf
            if is_path:
                doc = pymupdf.open(str(file_field_or_path))
            else:
                try:
                    file_field_or_path.seek(0)
                except Exception:
                    pass
                doc = pymupdf.open(stream=file_field_or_path.read(), filetype='pdf')
            if len(doc) > 0:
                page = doc[0]
                pix = page.get_pixmap(dpi=150)
                png_bytes = pix.tobytes("png")
                encoded = base64.b64encode(png_bytes).decode('ascii')
                return f'data:image/png;base64,{encoded}'
            return ''
        else:
            if is_path:
                p = Path(file_field_or_path)
                if not p.exists():
                    return ''
                with p.open('rb') as fh:
                    raw_bytes = fh.read()
            else:
                try:
                    file_field_or_path.seek(0)
                except Exception:
                    pass
                with file_field_or_path.open('rb') as fh:
                    raw_bytes = fh.read()
            encoded = base64.b64encode(raw_bytes).decode('ascii')
            mime = 'image/png' if ext == 'png' else ('image/jpeg' if ext in ('jpg', 'jpeg') else 'image/png')
            return f'data:{mime};base64,{encoded}'
    except Exception:
        return ''


def _letterhead_strip_data_uri(tenant=None) -> str | None:
    if tenant and hasattr(tenant, 'letterhead') and tenant.letterhead and getattr(tenant.letterhead, 'letterhead_pdf', None):
        uri = _file_data_uri(tenant.letterhead.letterhead_pdf)
        if uri:
            return uri
    return None


def _logo_data_uri(tenant=None) -> str:
    """Read tenant uploaded logo and return it as a base64 data URI."""
    if tenant and hasattr(tenant, 'letterhead') and tenant.letterhead and getattr(tenant.letterhead, 'company_logo', None):
        try:
            return _file_data_uri(tenant.letterhead.company_logo)
        except Exception:
            pass
    if tenant and getattr(tenant, 'logo', None):
        try:
            return _file_data_uri(tenant.logo)
        except Exception:
            pass
    return ''


def _tuv_logo_bytes() -> bytes | None:
    """Raw bytes of the TUV certification badge, or None if unreadable."""
    try:
        with _TUV_LOGO_PATH.open('rb') as fh:
            return fh.read()
    except OSError:
        return None


def _iso_logo_bytes() -> bytes | None:
    """Raw bytes of the logo + ISO strip used on continuation pages."""
    try:
        with _ISO_LOGO_PATH.open('rb') as fh:
            return fh.read()
    except OSError:
        return None


def _tuv_logo_data_uri() -> str:
    """Read TUV logo and return base64 Data URI."""
    try:
        with _TUV_LOGO_PATH.open('rb') as fh:
            encoded = base64.b64encode(fh.read()).decode('ascii')
        return f'data:image/png;base64,{encoded}'
    except OSError:
        return ''


_COVER_PAGE_IMAGE_PATH = Path(__file__).resolve().parent / 'assets' / 'company_letterhead_content.jpg'


def _cover_page_image_data_uri() -> str:
    """Read the bundled quotation cover page image and return it as a base64 data URI."""
    try:
        with _COVER_PAGE_IMAGE_PATH.open('rb') as fh:
            encoded = base64.b64encode(fh.read()).decode('ascii')
        return f'data:image/jpeg;base64,{encoded}'
    except OSError:
        return ''


# Placement of the TUV badge on page 1, in millimetres from the page's
# top-left corner: (x0, y0, x1, y1).
#
# Measured off the rendered composite of the tenant letterhead:
#   • the header block ends at the rule at y 45.9mm
#   • the Steam Equipments logo sits at x 7..57mm, y 6.3..29mm
#   • the company address block starts at x≈135.7mm
# The badge is centred in the blank strip between them (centre x≈97mm) and
# vertically aligned with the logo (centre y≈20.4mm), 20mm tall. The PNG is
# 643x576 (aspect 1.116), so 20mm tall ≈ 22.3mm wide.
#
# These are page coordinates, not letterhead-relative ones, so they track the
# letterhead's placement in overlay_on_letterhead(). They were shifted up by
# 12.6mm when that function stopped vertically centring the Letter-sized
# letterhead on the A4 page — if the letterhead's placement changes again,
# these y values must move with it.
TUV_BADGE_RECT_MM = (85.85, 12.9, 108.15, 32.9)


# Placement of the logo + ISO strip on the quotation's continuation pages
# (page 2 onwards), which carry no letterhead. Same mm-from-top-left convention:
# (x0, y0, x1, y1) in millimetres from the page's top-left corner.
#
# ── This is the knob for the continuation logo's SIZE and POSITION. ──
# Left edge is flush with the 18mm text column so it lines up with the content
# below. logo_iso.png is 320x173 (aspect 1.850), so keep (x1-x0) ÷ (y1-y0) ≈ 1.85
# or the logo is fitted inside the rect and centred, leaving uneven gaps.
# Currently 35mm wide ≈ 19mm tall, occupying y 6..25mm.
#
# The gap BELOW the logo is not set here — it is whatever is left between y1 and
# the @page margin-top in quotation.html (30mm), i.e. ~5mm. Grow the logo past
# that margin and it will print over the body text, so raise the margin too.
QUOTATION_CONT_LOGO_RECT_MM = (18.0, 6.0, 53.0, 25.0)


# ─────────────────────────────────────────────────────────────────────────────
# Context builder - Quotation
# ─────────────────────────────────────────────────────────────────────────────

def _build_quotation_context(quotation: Quotation) -> dict:
    """Assemble every variable the quotation.html template needs."""

    enquiry = quotation.enquiry
    customer = enquiry.customer
    tenant = quotation.tenant

    # ── Letterhead config (optional) ─────────────────────────────────────
    try:
        lh = tenant.letterhead
    except TenantLetterhead.DoesNotExist:
        lh = None

    # Accent colour: letterhead setting → tenant default
    accent_color = (lh.accent_color if lh else None) or '#122C41'

    # Company info: letterhead setting → tenant model
    raw_company = (lh and lh.company_name) or getattr(tenant, 'company_name', '') or ''
    company_name = 'Steam Equipments Limited' if raw_company in ('Apocorp Technologies', '') else raw_company
    company_address = (lh and lh.company_address) or getattr(tenant, 'company_address', '') or ''
    company_city = (lh and lh.company_city) or ''
    company_phone = (lh and lh.company_phone) or ''
    company_email = (lh and lh.company_email) or ''
    company_gstin = (lh and lh.company_gstin) or getattr(tenant, 'gstin', '') or ''
    company_pan = (lh and lh.company_pan) or ''
    company_state = (lh and lh.company_state) or ''

    # ── Bank details ──────────────────────────────────────────────────────
    bank_name = (lh and lh.bank_name) or ''
    bank_account_name = (lh and lh.bank_account_name) or ''
    bank_branch = (lh and lh.bank_branch) or ''
    bank_account_number = (lh and lh.bank_account_number) or ''
    bank_ifsc = (lh and lh.bank_ifsc) or ''
    bank_micr = (lh and lh.bank_micr) or ''

    # ── Billing address ───────────────────────────────────────────────────
    billing_address = (
        customer.addresses.filter(address_type='BILLING', is_default=True).first()
        or customer.addresses.filter(address_type='BILLING').first()
    ) if customer else None

    # ── Customer POC ──────────────────────────────────────────────────────
    customer_poc = None
    if quotation.enquiry and (quotation.enquiry.poc_name or quotation.enquiry.poc):
        enq = quotation.enquiry
        class SimplePOC:
            def __init__(self, name, email, phone, designation):
                self.name = name
                self.email = email
                self.phone = phone
                self.designation = designation
        customer_poc = SimplePOC(
            name=enq.poc_name or (enq.poc.name if enq.poc else ''),
            email=enq.poc_email or (enq.poc.email if enq.poc else ''),
            phone=enq.poc_phone or (enq.poc.phone if enq.poc else ''),
            designation=enq.poc_designation or (enq.poc.designation if enq.poc else '')
        )
    elif customer:
        customer_poc = customer.pocs.filter(is_primary=True).first() or customer.pocs.first()

    # ── Line items ────────────────────────────────────────────────────────
    line_items_qs = quotation.line_items.all()
    line_items_ctx = []
    for item in line_items_qs:
        qty = Decimal(str(item.quantity or 0))
        price = Decimal(str(item.unit_price or 0))
        line_amount = qty * price
        line_items_ctx.append({
            'product_name_snapshot': item.product_name_snapshot,
            'description_snapshot': item.description_snapshot,
            'part_no': item.part_no,
            'customer_part_no': item.customer_part_no,
            'job_code': item.job_code,
            'hsn_snapshot': item.hsn_snapshot,
            'unit_snapshot': item.unit_snapshot,
            'quantity': item.quantity,
            'unit_price': item.unit_price,
            'line_amount': line_amount,
            'tax_percent': item.tax_percent,
            'tax_group_code': item.tax_group_code,
            'tax_amount': item.tax_amount,
            'line_total': item.line_total,
        })

    # ── GST split ─────────────────────────────────────────────────────────
    cgst, sgst, igst, cgst_rate, sgst_rate, igst_rate = split_gst(
        line_items_qs,
        customer_state=customer.state or '',
        company_state=company_state,
    )

    # ── Commercial terms ──────────────────────────────────────────────────
    try:
        terms = quotation.terms
    except Exception:
        terms = None

    # ── Date formatter ────────────────────────────────────────────────────
    def fmt_date(d):
        if not d:
            return '—'
        return d.strftime('%d %b %Y') if hasattr(d, 'strftime') else str(d)

    # ── Prepared by ───────────────────────────────────────────────────────
    prepared_by = ''
    assigned_user = (enquiry.assigned_to if enquiry else None) or (enquiry.created_by if enquiry else None)
    if assigned_user:
        full = f"{assigned_user.first_name or ''} {assigned_user.last_name or ''}".strip()
        prepared_by = full or assigned_user.username

    # Dynamically ensure quotation covering_letter_body displays current prepared_by name
    covering_body = quotation.covering_letter_body or ''
    if covering_body and prepared_by:
        import re
        covering_body = re.sub(
            r'(Name:\s*)([^\r\n]+)',
            rf'\g<1>{prepared_by}',
            covering_body
        )
        quotation.covering_letter_body = covering_body

    # ── Proposal Index Config ─────────────────────────────────────────────
    idx = quotation.proposal_index or {}
    proposal_index_ctx = {
        'company_profile': idx.get('Company Profile & Steam Equipments', True),
        'manufacturing_capability': idx.get('Manufacturing Capability & Quality Assurance', True),
        'customer_references': idx.get('Customer & Project References', True),
        'covering_letter': idx.get('Covering Letter', True),
        'scope_of_supply': idx.get('Scope of Supply & Scope Matrix', True),
        'technical_compliance': idx.get('Technical Compliance Matrix', True),
        'product_description': idx.get('Product Description', True),
        'price_schedule': idx.get('Price Schedule', True),
        'commercial_terms': idx.get('Commercial Terms & Conditions', True),
        'exclusions_deliverables': idx.get('Exclusions & List of Deliverables', True),
        'warranty_support': idx.get('Warranty Spares & After Sales Support', True),
        'escalation_matrix': idx.get('Escalation Matrix', True),
    }

    sections_order = [
        ('Company Profile & Steam Equipments', proposal_index_ctx['company_profile']),
        ('Manufacturing Capability & Quality Assurance', proposal_index_ctx['manufacturing_capability']),
        ('Customer & Project References', proposal_index_ctx['customer_references']),
        ('Covering Letter', proposal_index_ctx['covering_letter']),
        ('Scope of Supply & Scope Matrix', proposal_index_ctx['scope_of_supply']),
        ('Technical Compliance Matrix', proposal_index_ctx['technical_compliance']),
        ('Product Description', proposal_index_ctx['product_description']),
        ('Price Schedule', proposal_index_ctx['price_schedule']),
        ('Commercial Terms & Conditions', proposal_index_ctx['commercial_terms']),
        ('Exclusions & List of Deliverables', proposal_index_ctx['exclusions_deliverables']),
        ('Warranty Spares & After Sales Support', proposal_index_ctx['warranty_support']),
        ('Escalation Matrix', proposal_index_ctx['escalation_matrix']),
    ]
    checked_sections = [name for name, checked in sections_order if checked]

    return {
        'proposal_index': proposal_index_ctx,
        'checked_sections': checked_sections,
        # Branding
        'accent_color': accent_color,
        'is_draft': quotation.review_status != 'APPROVED',
        'logo_data_uri': _logo_data_uri(),
        'cover_page_image_data_uri': _cover_page_image_data_uri(),

        # Company / sender
        'company_name': company_name,
        'company_address': company_address,
        'company_city': company_city,
        'company_phone': company_phone,
        'company_email': company_email,
        'company_gstin': company_gstin,
        'company_pan': company_pan,

        # Bank details
        'bank_name': bank_name,
        'bank_account_name': bank_account_name,
        'bank_branch': bank_branch,
        'bank_account_number': bank_account_number,
        'bank_ifsc': bank_ifsc,
        'bank_micr': bank_micr,

        # Document meta
        'quotation': quotation,
        'quotation_date': fmt_date(quotation.created_at),
        'valid_till_date': fmt_date(quotation.valid_till_date),

        # Enquiry
        'enquiry': enquiry,
        'enquiry_date': fmt_date(enquiry.enquiry_date),

        # Customer
        'customer': customer,
        'billing_address': billing_address,
        'customer_poc': customer_poc,

        # Line items
        'line_items': line_items_ctx,

        # Tax split
        'cgst_amount': cgst,
        'sgst_amount': sgst,
        'igst_amount': igst,
        'cgst_rate': cgst_rate,
        'sgst_rate': sgst_rate,
        'igst_rate': igst_rate,

        # Terms
        'terms': terms,

        # Misc
        'prepared_by': prepared_by,
        'amount_in_words': amount_in_words(
            quotation.grand_total, quotation.currency
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Context builder - Proforma Invoice
# ─────────────────────────────────────────────────────────────────────────────

def _build_proforma_context(proforma: ProformaInvoice) -> dict:
    """Assemble every variable the proforma.html template needs."""

    order = proforma.order
    oa = order.oa if hasattr(order, 'oa') and order.oa else None
    quotation = oa.quotation if oa else None
    enquiry = quotation.enquiry if quotation else None
    customer = enquiry.customer if enquiry else None
    tenant = proforma.tenant

    # ── Letterhead config ─────────────────────────────────────────────────────
    try:
        lh = tenant.letterhead
    except TenantLetterhead.DoesNotExist:
        lh = None

    accent_color = (lh.accent_color if lh else None) or '#122C41'

    # Company info
    company_name = (lh and lh.company_name) or getattr(tenant, 'company_name', '') or ''
    company_address = (lh and lh.company_address) or getattr(tenant, 'company_address', '') or ''
    company_phone = (lh and lh.company_phone) or ''
    company_email = (lh and lh.company_email) or ''
    company_gstin = (lh and lh.company_gstin) or getattr(tenant, 'gstin', '') or ''
    company_pan = (lh and lh.company_pan) or ''
    company_state = (lh and lh.company_state) or ''

    # Bank details
    bank_name = (lh and lh.bank_name) or 'Bank Of India'
    bank_account_name = (lh and lh.bank_account_name) or 'Steam Equipments Limited'
    bank_branch = (lh and lh.bank_branch) or 'Wanawadi Branch, Pune - 411048'
    bank_account_number = (lh and lh.bank_account_number) or '052030150000017'
    bank_ifsc = (lh and lh.bank_ifsc) or 'BKID0000520'
    bank_micr = (lh and lh.bank_micr) or ''

    # Billing address
    billing_address = None
    if customer:
        billing_address = (
            customer.addresses.filter(address_type='BILLING', is_default=True).first()
            or customer.addresses.filter(address_type='BILLING').first()
        )

    # ── Line items ────────────────────────────────────────────────────────────
    line_items_qs = proforma.line_items.all()
    line_items_ctx = []
    sub_total = Decimal('0')
    total_tax = Decimal('0')

    for item in line_items_qs:
        qty = Decimal(str(item.quantity or 0))
        price = Decimal(str(item.unit_price or 0))
        amount = qty * price
        sub_total += amount
        total_tax += Decimal(str(item.tax_amount or 0))

        line_items_ctx.append({
            'job_code': item.job_code or '',
            'customer_part_no': item.customer_part_no or '',
            'part_no': item.part_no or '',
            'description': item.description or '',
            'hsn_code': item.hsn_code or '',
            'quantity': item.quantity,
            'unit': item.unit or 'NOS',
            'unit_price': item.unit_price,
            'amount': amount,
            'tax_percent': item.tax_percent,
            'tax_amount': item.tax_amount,
            'line_total': item.total,
        })

    # ── GST split ─────────────────────────────────────────────────────────────
    # Determine if intra-state or inter-state
    cust_state = (customer.state if customer else '').strip().lower() if customer else ''
    comp_state = (company_state or '').strip().lower()
    intra = bool(cust_state and comp_state and cust_state == comp_state)

    if intra:
        cgst = (total_tax / 2).quantize(Decimal('0.01'))
        sgst = (total_tax / 2).quantize(Decimal('0.01'))
        igst = Decimal('0')
        # Calculate effective rates
        eff_rate = ((total_tax / sub_total) * 100) if sub_total else Decimal('0')
        cgst_rate = (eff_rate / 2).quantize(Decimal('0.01'))
        sgst_rate = (eff_rate / 2).quantize(Decimal('0.01'))
        igst_rate = Decimal('0')
    else:
        cgst = Decimal('0')
        sgst = Decimal('0')
        igst = total_tax
        cgst_rate = Decimal('0')
        sgst_rate = Decimal('0')
        igst_rate = ((total_tax / sub_total) * 100) if sub_total else Decimal('0')
        igst_rate = igst_rate.quantize(Decimal('0.01'))

    # ── Prepared by ───────────────────────────────────────────────────────────
    prepared_by = ''
    assigned_user = (enquiry.assigned_to if enquiry else None) or (enquiry.created_by if enquiry else None)
    if assigned_user:
        full = f"{assigned_user.first_name or ''} {assigned_user.last_name or ''}".strip()
        prepared_by = full or assigned_user.username

    # ── Date formatter ────────────────────────────────────────────────────────
    def fmt_date(d):
        if not d:
            return '—'
        return d.strftime('%d %b %Y') if hasattr(d, 'strftime') else str(d)

    # ── Order references with safe fallbacks ──────────────────────────────────
    order_number = order.order_number if order else ''
    oa_number = oa.oa_number if oa else ''
    enquiry_number = enquiry.enquiry_number if enquiry else ''

    # ── Customer info with safe fallbacks ─────────────────────────────────────
    customer_name = customer.company_name if customer else ''
    customer_email = customer.email if customer else ''
    customer_phone = customer.telephone_primary if customer else ''
    customer_gstin = customer.gst_number if customer else ''

    return {
        # Branding
        'accent_color': accent_color,

        # Company / sender
        'company_name': company_name,
        'company_address': company_address,
        'company_phone': company_phone,
        'company_email': company_email,
        'company_gstin': company_gstin,
        'company_pan': company_pan,
        'company_state': company_state,

        # Bank details
        'bank_name': bank_name,
        'bank_account_name': bank_account_name,
        'bank_branch': bank_branch,
        'bank_account_number': bank_account_number,
        'bank_ifsc': bank_ifsc,
        'bank_micr': bank_micr,

        # Document info
        'proforma': proforma,
        'proforma_number': proforma.proforma_number,
        'invoice_date': fmt_date(proforma.invoice_date),
        'status': proforma.status,
        'currency': proforma.currency,

        # Order references
        'order_number': order_number,
        'oa_number': oa_number,
        'enquiry_number': enquiry_number,

        # Customer
        'customer_name': customer_name,
        'customer_email': customer_email,
        'customer_phone': customer_phone,
        'customer_gstin': customer_gstin,
        'billing_address': billing_address,

        # Line items
        'line_items': line_items_ctx,

        # Financials
        'sub_total': sub_total,
        'total_tax': total_tax,
        'total_amount': proforma.total_amount,
        'total_paid': proforma.total_paid,
        'total_receivable': proforma.total_receivable,

        # Deductions
        'ff_percentage': proforma.ff_percentage,
        'ff_amount': proforma.ff_amount,
        'discount_percentage': proforma.discount_percentage,
        'discount_amount': proforma.discount_amount,
        'advance_percentage': proforma.advance_percentage,
        'advance_amount': proforma.advance_amount,

        # GST split
        'cgst_amount': cgst,
        'sgst_amount': sgst,
        'igst_amount': igst,
        'cgst_rate': cgst_rate,
        'sgst_rate': sgst_rate,
        'igst_rate': igst_rate,

        # Misc
        'prepared_by': prepared_by,
        'amount_in_words': amount_in_words(proforma.total_receivable, proforma.currency),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Quotation PDF view
# ─────────────────────────────────────────────────────────────────────────────

class QuotationPDFView(APIView):
    """
    GET /api/documents/quotation/{id}/pdf/
        Returns the quotation as a PDF stamped onto the tenant's letterhead.

        ?download=true  → Content-Disposition: attachment  (browser download)
        (default)       → Content-Disposition: inline      (iframe preview)
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, pk):

        # 1. Fetch
        try:
            quotation = (
                Quotation.objects
                .select_related(
                    'enquiry',
                    'enquiry__customer',
                    'enquiry__assigned_to',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                    'enquiry__customer__addresses',
                )
                .get(pk=pk, tenant=request.tenant)
            )
        except Quotation.DoesNotExist:
            raise Http404

        # 2 & 3. Context + render HTML
        context = _build_quotation_context(quotation)
        html = render_to_string('documents/quotation.html', context)

        # 4 & 5. Generate PDF
        try:
            lh = quotation.tenant.letterhead
            letterhead_file = lh.letterhead_pdf if lh.letterhead_pdf else None
        except TenantLetterhead.DoesNotExist:
            letterhead_file = None

        try:
            pdf_bytes = generate_quotation_pdf(
                html=html,
                base_url=request.build_absolute_uri('/'),
                letterhead_pdf_file=letterhead_file,
                cont_logo_bytes=_iso_logo_bytes(),
                cont_logo_rect_mm=QUOTATION_CONT_LOGO_RECT_MM,
            )

            # Stitch/merge PDF attachments at the correct sequence index
            import fitz
            import os

            doc = fitz.open(stream=pdf_bytes, filetype='pdf')
            merged_doc = fitz.open()

            # Page 0 (Cover page) and Page 1 (Proposal Index)
            if len(doc) > 0:
                merged_doc.insert_pdf(doc, from_page=0, to_page=min(1, len(doc)-1))

            # Helper to get file bytes
            def get_file_bytes(field_file):
                try:
                    field_file.open('rb')
                    data = field_file.read()
                    field_file.close()
                    return data
                except Exception as e:
                    print(f"Error reading file {field_file}: {e}")
                    return None

            profile_att = None
            capability_att = None
            references_att = None
            custom_atts = []

            for att in quotation.attachments.all():
                filename = os.path.basename(att.file.name)
                filename_lower = filename.lower()
                filename_clean = filename_lower.replace('_', ' ').replace('  ', ' ')
                
                # Match company profile
                if "company_profile" in filename_lower or "company profile" in filename_clean:
                    profile_att = att
                # Match manufacturing capability
                elif "manufacturing_capability" in filename_lower or "manufacturing capability" in filename_clean:
                    capability_att = att
                # Match customer references
                elif "customer" in filename_lower and "reference" in filename_lower:
                    references_att = att
                # Match custom documents (which contain " - " or "_-_")
                elif " - " in filename or "_-_" in filename:
                    custom_atts.append(att)

            proposal_index_ctx = context['proposal_index']

            # 1. Company Profile
            if proposal_index_ctx.get('company_profile'):
                profile_file = None
                if profile_att:
                    profile_file = profile_att.file
                elif lh and lh.default_company_profile:
                    profile_file = lh.default_company_profile
                
                if profile_file:
                    try:
                        att_bytes = get_file_bytes(profile_file)
                        if att_bytes:
                            att_doc = fitz.open(stream=att_bytes, filetype='pdf')
                            merged_doc.insert_pdf(att_doc)
                    except Exception as exc:
                        print("Error merging company profile attachment:", exc)

            # 2. Manufacturing Capability
            if proposal_index_ctx.get('manufacturing_capability'):
                capability_file = None
                if capability_att:
                    capability_file = capability_att.file
                elif lh and lh.default_manufacturing_capability:
                    capability_file = lh.default_manufacturing_capability
                
                if capability_file:
                    try:
                        att_bytes = get_file_bytes(capability_file)
                        if att_bytes:
                            att_doc = fitz.open(stream=att_bytes, filetype='pdf')
                            merged_doc.insert_pdf(att_doc)
                    except Exception as exc:
                        print("Error merging manufacturing capability attachment:", exc)

            # 3. Customer & Project References
            if proposal_index_ctx.get('customer_references'):
                references_file = None
                if references_att:
                    references_file = references_att.file
                elif lh and lh.default_customer_references:
                    references_file = lh.default_customer_references
                
                if references_file:
                    try:
                        att_bytes = get_file_bytes(references_file)
                        if att_bytes:
                            att_doc = fitz.open(stream=att_bytes, filetype='pdf')
                            merged_doc.insert_pdf(att_doc)
                    except Exception as exc:
                        print("Error merging references attachment:", exc)

            # 3.5 Custom Quotation Documents
            for c_att in custom_atts:
                try:
                    att_bytes = get_file_bytes(c_att.file)
                    if att_bytes:
                        att_doc = fitz.open(stream=att_bytes, filetype='pdf')
                        merged_doc.insert_pdf(att_doc)
                except Exception as exc:
                    print("Error merging custom attachment:", exc)

            # 4. Insert the rest of the HTML pages (page 2 onwards)
            if len(doc) > 2:
                merged_doc.insert_pdf(doc, from_page=2, to_page=len(doc)-1)

            import io
            buf = io.BytesIO()
            merged_doc.save(buf)
            pdf_bytes = buf.getvalue()
            merged_doc.close()
            doc.close()

        except ImportError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except Exception as exc:
            return Response(
                {'error': f'PDF generation failed: {exc}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 6. Return
        filename = f"Quotation_{quotation.quotation_number}.pdf"
        as_download = request.query_params.get('download', 'false').lower() == 'true'
        disposition = 'attachment' if as_download else 'inline'

        response = StreamingHttpResponse(
            streaming_content=iter([pdf_bytes]),
            content_type='application/pdf',
        )
        response['Content-Disposition'] = (
            f'{disposition}; filename="{filename}"; '
            f"filename*=UTF-8''{filename}"
        )
        response['Content-Length'] = len(pdf_bytes)
        response['X-Frame-Options'] = 'SAMEORIGIN'
        response['Cache-Control'] = 'private, no-transform'
        return response


# ─────────────────────────────────────────────────────────────────────────────
# Proforma PDF view
# ─────────────────────────────────────────────────────────────────────────────

class ProformaPDFView(APIView):
    """
    GET /api/documents/proforma/{id}/pdf/
        Returns the proforma invoice as a PDF stamped onto the tenant's letterhead.

        ?download=true  → Content-Disposition: attachment (browser download)
        (default)       → Content-Disposition: inline (iframe preview)
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        # 1. Fetch proforma with all related data
        try:
            proforma = (
                ProformaInvoice.objects
                .select_related(
                    'order',
                    'order__oa',
                    'order__oa__quotation',
                    'order__oa__quotation__enquiry',
                    'order__oa__quotation__enquiry__customer',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                    'order__oa__quotation__enquiry__customer__addresses',
                )
                .get(pk=pk, tenant=request.tenant)
            )
        except ProformaInvoice.DoesNotExist:
            raise Http404

        # 2. Check permissions (employees can only view proformas assigned to them)
        tenant_user = TenantUser.objects.filter(
            user=request.user,
            tenant=request.tenant
        ).first()

        if tenant_user and tenant_user.role == 'employee':
            # Navigate safely through relations
            try:
                assigned_to = proforma.order.oa.quotation.enquiry.assigned_to
                if assigned_to and assigned_to != request.user:
                    raise PermissionDenied("You can only view proformas assigned to you.")
            except AttributeError:
                # If any relation is missing, employee can't view
                raise PermissionDenied("You don't have permission to view this proforma.")

        # 3. Build context and render HTML
        context = _build_proforma_context(proforma)
        html = render_to_string('documents/proforma.html', context)

        # 4. Get letterhead PDF if available
        try:
            lh = proforma.tenant.letterhead
            letterhead_file = lh.letterhead_pdf if lh and lh.letterhead_pdf else None
        except TenantLetterhead.DoesNotExist:
            letterhead_file = None

        # 5. Generate PDF
        try:
            pdf_bytes = generate_quotation_pdf(
                html=html,
                base_url=request.build_absolute_uri('/'),
                letterhead_pdf_file=letterhead_file,
            )
        except ImportError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except Exception as exc:
            return Response(
                {'error': f'PDF generation failed: {exc}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 6. Return PDF
        filename = f"Proforma_{proforma.proforma_number}.pdf"
        as_download = request.query_params.get('download', 'false').lower() == 'true'
        disposition = 'attachment' if as_download else 'inline'

        response = StreamingHttpResponse(
            streaming_content=iter([pdf_bytes]),
            content_type='application/pdf',
        )
        response['Content-Disposition'] = (
            f'{disposition}; filename="{filename}"; '
            f"filename*=UTF-8''{filename}"
        )
        response['Content-Length'] = len(pdf_bytes)
        response['X-Frame-Options'] = 'SAMEORIGIN'
        response['Cache-Control'] = 'private, no-transform'
        return response


# ─────────────────────────────────────────────────────────────────────────────
# Context builder - Order Acknowledgement
# ─────────────────────────────────────────────────────────────────────────────

def _build_oa_context(oa: OrderAcknowledgement) -> dict:
    """Assemble every variable the oa.html template needs."""

    quotation = oa.quotation
    enquiry = quotation.enquiry if quotation else None
    customer = enquiry.customer if enquiry else None
    tenant = oa.tenant

    # ── Letterhead config ─────────────────────────────────────────────────────
    try:
        lh = tenant.letterhead
    except TenantLetterhead.DoesNotExist:
        lh = None

    accent_color = (lh.accent_color if lh else None) or '#122C41'

    # Company info
    raw_company = (lh and lh.company_name) or getattr(tenant, 'company_name', '') or ''
    company_name = 'Steam Equipments Limited' if raw_company in ('Apocorp Technologies', '') else raw_company
    company_address = (lh and lh.company_address) or getattr(tenant, 'company_address', '') or ''
    company_phone = (lh and lh.company_phone) or ''
    company_email = (lh and lh.company_email) or ''
    company_gstin = (lh and lh.company_gstin) or getattr(tenant, 'gstin', '') or ''
    company_pan = (lh and lh.company_pan) or ''
    company_state = (lh and lh.company_state) or ''

    # Bank details
    bank_name = (lh and lh.bank_name) or 'Bank Of India'
    bank_account_name = (lh and lh.bank_account_name) or 'Steam Equipments Limited'
    bank_branch = (lh and lh.bank_branch) or 'Wanawadi Branch, Pune - 411048'
    bank_account_number = (lh and lh.bank_account_number) or '052030150000017'
    bank_ifsc = (lh and lh.bank_ifsc) or 'BKID0000520'
    bank_micr = (lh and lh.bank_micr) or ''

    # Billing address
    billing_address = None
    if customer:
        billing_address = (
            customer.addresses.filter(address_type='BILLING', is_default=True).first()
            or customer.addresses.filter(address_type='BILLING').first()
        )

    # ── Line items ────────────────────────────────────────────────────────────
    line_items_qs = oa.line_items.all()
    line_items_ctx = []
    sub_total = Decimal('0')
    total_tax = Decimal('0')

    for item in line_items_qs:
        qty = Decimal(str(item.quantity or 0))
        price = Decimal(str(item.unit_price or 0))
        amount = qty * price
        sub_total += amount
        total_tax += Decimal(str(item.tax_amount or 0))

        line_items_ctx.append({
            'job_code': item.job_code or '',
            'customer_part_no': item.customer_part_no or '',
            'part_no': item.part_no or '',
            'description': item.description or '',
            'hsn_code': item.hsn_code or '',
            'quantity': item.quantity,
            'unit': item.unit or 'NOS',
            'unit_price': item.unit_price,
            'amount': amount,
            'tax_percent': item.tax_percent,
            'tax_amount': item.tax_amount,
            'line_total': item.total,
        })

    # ── GST split ─────────────────────────────────────────────────────────────
    cust_state = (customer.state if customer else '').strip().lower() if customer else ''
    comp_state = (company_state or '').strip().lower()
    intra = bool(cust_state and comp_state and cust_state == comp_state)

    if intra:
        cgst = (total_tax / 2).quantize(Decimal('0.01'))
        sgst = (total_tax / 2).quantize(Decimal('0.01'))
        igst = Decimal('0')
        eff_rate = ((total_tax / sub_total) * 100) if sub_total else Decimal('0')
        cgst_rate = (eff_rate / 2).quantize(Decimal('0.01'))
        sgst_rate = (eff_rate / 2).quantize(Decimal('0.01'))
        igst_rate = Decimal('0')
    else:
        cgst = Decimal('0')
        sgst = Decimal('0')
        igst = total_tax
        cgst_rate = Decimal('0')
        sgst_rate = Decimal('0')
        igst_rate = ((total_tax / sub_total) * 100) if sub_total else Decimal('0')
        igst_rate = igst_rate.quantize(Decimal('0.01'))

    # ── Prepared by ───────────────────────────────────────────────────────────
    prepared_by = ''
    assigned_user = (enquiry.assigned_to if enquiry else None) or (enquiry.created_by if enquiry else None)
    if assigned_user:
        full = f"{assigned_user.first_name or ''} {assigned_user.last_name or ''}".strip()
        prepared_by = full or assigned_user.username

    # ── Date formatter ────────────────────────────────────────────────────────
    def fmt_date(d):
        if not d:
            return '—'
        return d.strftime('%d %b %Y') if hasattr(d, 'strftime') else str(d)

    oa_number = oa.oa_number or ''
    enquiry_number = enquiry.enquiry_number if enquiry else ''
    quotation_number = quotation.quotation_number if quotation else ''

    transport = oa.transport_details or {}
    billing_snap = oa.billing_snapshot or {}
    shipping_snap = oa.shipping_snapshot or {}

    # Order number uses the OD-prefixed format assigned when the OA is created
    # (see apps/orders/views.py). It is derived from the quotation number rather
    # than read from transport_details, because the OA detail screen used to
    # overwrite that stored value with the OA number — deriving keeps older
    # records correct too. Falls back to whatever is stored if there is no
    # quotation to derive from.
    order_no = (
        f"OD{quotation_number.replace('QT', '')}"
        if quotation_number
        else (transport.get('order_number') or oa_number)
    )
    commercial = getattr(oa, 'commercial_terms', None)
    q_terms = getattr(quotation, 'terms', None) if quotation else None

    # Helper to get field value with fallback
    def get_term(field_name, fallback_name=None):
        if not fallback_name:
            fallback_name = field_name
        # If commercial (OA terms) exists, get value from it
        if commercial and hasattr(commercial, field_name):
            val = getattr(commercial, field_name)
            if val not in (None, '', []):
                return val
        # Otherwise fallback to q_terms (Quotation terms)
        if q_terms and hasattr(q_terms, fallback_name):
            val = getattr(q_terms, fallback_name)
            if val not in (None, '', []):
                return val
        return None

    # Compile delivery string dynamically
    delivery_weeks = get_term('delivery_period_weeks')
    delivery_basis = get_term('delivery_basis')
    if delivery_weeks:
        delivery_str = f"Ordered material shall be made ready within {delivery_weeks} Weeks from {delivery_basis or ''}"
    else:
        delivery_str = get_term('delivery') or ''

    commercial_ctx = {
        'price_basis': get_term('price_basis'),
        'packing_forwarding': get_term('packing_forwarding'),
        'packing_extra_percentage': get_term('packing_extra_percentage'),
        'freight': get_term('freight_charges', 'freight'),
        'insurance': get_term('insurance'),
        'gst_terms': get_term('gst_terms'),
        'drawing_approval': get_term('drawing_approval'),
        'delivery': delivery_str,
        'inspection': get_term('inspection'),
        'dispatch_clearance': get_term('dispatch_clearance'),
        'test_certificate': get_term('test_certificate') or 'Required',
        'warranty': get_term('warranty'),
        'payment_terms': get_term('payment_terms'),
        'technical_spec_note': get_term('technical_spec_note'),
        'erection_guidelines': get_term('erection_guidelines'),
        'commissioning_support': get_term('commissioning_support'),
        'special_notes': get_term('special_notes') or [],
        'escalation_metrics': get_term('escalation_metrics') or [],
        'ld_clause': get_term('ld_clause') or 'Not Applicable',
        'validity': get_term('validity'),
        'remarks': get_term('remarks'),
        'price_validity': get_term('price_validity'),
        'po_cancellation': get_term('po_cancellation'),
        'ordering_info': get_term('ordering_info'),
        'force_majeure': get_term('force_majeure'),
        'cost_over_run': get_term('cost_over_run'),
        'late_delivery_charges': get_term('late_delivery_charges'),
        'country_origin_material_certs': get_term('country_origin_material_certs'),
    }

    return {
        # Branding
        'accent_color': accent_color,

        # Company / sender
        'company_name': company_name,
        'company_address': company_address,
        'company_phone': company_phone,
        'company_email': company_email,
        'company_gstin': company_gstin,
        'company_pan': company_pan,

        # Bank details
        'bank_name': bank_name,
        'bank_account_name': bank_account_name,
        'bank_branch': bank_branch,
        'bank_account_number': bank_account_number,
        'bank_ifsc': bank_ifsc,
        'bank_micr': bank_micr,

        # Document meta
        'oa': oa,
        'oa_number': oa_number,
        'order_no': order_no,
        'quotation_number': quotation_number,
        'enquiry_number': enquiry_number,
        'oa_date': fmt_date(oa.created_at),

        # Customer
        'customer': customer,
        'billing_address': billing_address,

        # Line items
        'line_items': line_items_ctx,
        'sub_total': sub_total,

        # Tax split
        'cgst_amount': cgst,
        'sgst_amount': sgst,
        'igst_amount': igst,
        'cgst_rate': cgst_rate,
        'sgst_rate': sgst_rate,
        'igst_rate': igst_rate,
        'total_tax': total_tax,
        'grand_total': (sub_total + total_tax),

        # Snapshot / related
        'transport': transport,
        'billing': billing_snap,
        'shipping': shipping_snap,
        'commercial': commercial_ctx,

        # Misc
        'prepared_by': prepared_by,
        'amount_in_words': amount_in_words(
            oa.total_value, oa.currency
        ),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Order Acknowledgement PDF view
# ─────────────────────────────────────────────────────────────────────────────

class OrderAcknowledgementPDFView(APIView):
    """
    GET /api/documents/oa/{id}/pdf/
        Returns the order acknowledgement as a PDF stamped onto the tenant's letterhead.

        ?download=true  → Content-Disposition: attachment (browser download)
        (default)       → Content-Disposition: inline (iframe preview)
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        # 1. Fetch OA with all related data
        try:
            oa = (
                OrderAcknowledgement.objects
                .select_related(
                    'quotation',
                    'quotation__terms',
                    'quotation__enquiry',
                    'quotation__enquiry__customer',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                    'quotation__enquiry__customer__addresses',
                )
                .get(pk=pk, tenant=request.tenant)
            )
        except OrderAcknowledgement.DoesNotExist:
            raise Http404

        # 2. Check permissions
        tenant_user = TenantUser.objects.filter(
            user=request.user,
            tenant=request.tenant
        ).first()

        if tenant_user and tenant_user.role == 'employee':
            try:
                assigned_to = oa.quotation.enquiry.assigned_to
                if assigned_to and assigned_to != request.user:
                    raise PermissionDenied("You can only view Order Acknowledgements assigned to you.")
            except AttributeError:
                raise PermissionDenied("You don't have permission to view this Order Acknowledgement.")

        # 3. Build context and render HTML
        context = _build_oa_context(oa)
        html = render_to_string('documents/oa.html', context)

        # 4. Get letterhead PDF if available
        try:
            lh = oa.tenant.letterhead
            letterhead_file = lh.letterhead_pdf if lh and lh.letterhead_pdf else None
        except TenantLetterhead.DoesNotExist:
            letterhead_file = None

        # 5. Generate PDF — the OA additionally carries the TUV certification
        #    badge stamped into the blank strip of the letterhead header.
        try:
            pdf_bytes = generate_quotation_pdf(
                html=html,
                base_url=request.build_absolute_uri('/'),
                letterhead_pdf_file=letterhead_file,
                badge_image_bytes=_tuv_logo_bytes(),
                badge_rect_mm=TUV_BADGE_RECT_MM,
            )
        except ImportError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except Exception as exc:
            return Response(
                {'error': f'PDF generation failed: {exc}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 6. Return PDF
        filename = f"OA_{oa.oa_number}.pdf"
        as_download = request.query_params.get('download', 'false').lower() == 'true'
        disposition = 'attachment' if as_download else 'inline'

        response = StreamingHttpResponse(
            streaming_content=iter([pdf_bytes]),
            content_type='application/pdf',
        )
        response['Content-Disposition'] = (
            f'{disposition}; filename="{filename}"; '
            f"filename*=UTF-8''{filename}"
        )
        response['Content-Length'] = len(pdf_bytes)
        response['X-Frame-Options'] = 'SAMEORIGIN'
        response['Cache-Control'] = 'private, no-transform'
        return response


# ─────────────────────────────────────────────────────────────────────────────
# Letterhead upload / retrieve
# ─────────────────────────────────────────────────────────────────────────────

_SCALAR_FIELDS = [
    'company_name', 'company_address', 'company_phone',
    'company_email', 'company_gstin', 'company_pan',
    'company_state', 'accent_color',
    # Bank details
    'bank_name', 'bank_account_name', 'bank_branch',
    'bank_account_number', 'bank_ifsc', 'bank_micr',
]

_LAYOUT_GUIDE = {
    'top_mm': 45,
    'bottom_mm': 28,
    'left_mm': 18,
    'right_mm': 18,
    'note': (
        'Design your letterhead PDF so the header fits within '
        'the top 45 mm and the footer within the bottom 28 mm. '
        'Leave the middle area completely blank — quotation '
        'content is stamped there automatically.'
    ),
}


class LetterheadView(APIView):
    """
    GET  /api/documents/letterhead/   → current config for this tenant
    POST /api/documents/letterhead/   → upload blank letterhead PDF + company info + bank details

    POST fields (all optional — save only what is provided):
        letterhead_pdf          — the blank A4 PDF file
        company_name
        company_address
        company_phone
        company_email
        company_gstin
        company_pan
        company_state           — used for CGST/SGST vs IGST calculation
        accent_color            — hex, e.g. #122C41
        bank_name
        bank_account_name
        bank_branch
        bank_account_number
        bank_ifsc
        bank_micr

    Standard layout rule (tell your tenants):
        Top 45 mm    → their header / logo
        Bottom 28 mm → their footer
        Left 18 mm   → gutter
        Right 18 mm  → gutter
        Middle       → leave completely blank — quotation content goes here
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get(self, request):
        try:
            lh = request.tenant.letterhead
        except TenantLetterhead.DoesNotExist:
            return Response({
                'configured': False,
                'layout_guide': _LAYOUT_GUIDE,
            })

        return Response({
            'configured': True,
            'id': lh.id,
            # Company info
            'company_name': lh.company_name,
            'company_address': lh.company_address,
            'company_phone': lh.company_phone,
            'company_email': lh.company_email,
            'company_gstin': lh.company_gstin,
            'company_pan': lh.company_pan,
            'company_state': lh.company_state,
            'accent_color': lh.accent_color,
            # Bank details
            'bank_name': lh.bank_name,
            'bank_account_name': lh.bank_account_name,
            'bank_branch': lh.bank_branch,
            'bank_account_number': lh.bank_account_number,
            'bank_ifsc': lh.bank_ifsc,
            'bank_micr': lh.bank_micr,
            # Letterhead PDF
            'has_letterhead_pdf': bool(lh.letterhead_pdf),
            'letterhead_pdf_url': (
                request.build_absolute_uri(lh.letterhead_pdf.url)
                if lh.letterhead_pdf else None
            ),
            # Default Quotation Documents
            'default_company_profile_url': (
                request.build_absolute_uri(lh.default_company_profile.url)
                if lh.default_company_profile else None
            ),
            'default_manufacturing_capability_url': (
                request.build_absolute_uri(lh.default_manufacturing_capability.url)
                if lh.default_manufacturing_capability else None
            ),
            'default_customer_references_url': (
                request.build_absolute_uri(lh.default_customer_references.url)
                if lh.default_customer_references else None
            ),
            'layout_guide': _LAYOUT_GUIDE,
        })

    def post(self, request):
        try:
            lh = request.tenant.letterhead
        except TenantLetterhead.DoesNotExist:
            lh = TenantLetterhead(tenant=request.tenant)

        for field in _SCALAR_FIELDS:
            if field in request.data:
                setattr(lh, field, request.data[field])

        if 'letterhead_pdf' in request.FILES:
            lh.letterhead_pdf = request.FILES['letterhead_pdf']

        lh.save()
        return Response({
            'success': True,
            'message': 'Letterhead saved successfully.',
            'layout_reminder': (
                'Ensure your letterhead PDF keeps the header within '
                'the top 45 mm, footer within the bottom 28 mm, and '
                'leaves the middle completely blank.'
            ),
        })


from .models import CompanyDocument
from .serializers import CompanyDocumentSerializer
from django.db.models import Q
from rest_framework.generics import ListCreateAPIView, RetrieveAPIView
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser


class CompanyDocumentListView(ListCreateAPIView):
    """
    API for listing repository documents and uploading new documents.
    Supports query parameters:
      - ?category=sales-marketing / customer-support / etc.
      - ?search=keyword
      - ?file_type=pdf / docx / etc.
    """
    serializer_class = CompanyDocumentSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        qs = CompanyDocument.objects.filter(is_active=True)
        if hasattr(self.request, 'tenant') and self.request.tenant:
            qs = qs.filter(tenant=self.request.tenant)
        elif 'x-tenant-id' in self.request.headers:
            qs = qs.filter(tenant_id=self.request.headers['x-tenant-id'])

        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category=category)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(Q(title__icontains=search) | Q(description__icontains=search))

        file_type = self.request.query_params.get('file_type')
        if file_type:
            qs = qs.filter(file_type__iexact=file_type)

        return qs.order_by('-created_at')

    def perform_create(self, serializer):
        tenant = None
        if hasattr(self.request, 'tenant') and self.request.tenant:
            tenant = self.request.tenant
        elif 'x-tenant-id' in self.request.headers:
            from apps.tenants.models import Tenant
            try:
                tenant = Tenant.objects.get(id=self.request.headers['x-tenant-id'])
            except Exception:
                pass
        
        if not tenant and hasattr(self.request.user, 'tenant'):
            tenant = self.request.user.tenant

        serializer.save(tenant=tenant)


class CompanyDocumentDetailView(RetrieveAPIView):
    """Read-only API for retrieving metadata of a single document."""
    serializer_class = CompanyDocumentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = CompanyDocument.objects.filter(is_active=True)
        if hasattr(self.request, 'tenant') and self.request.tenant:
            qs = qs.filter(tenant=self.request.tenant)
        elif 'x-tenant-id' in self.request.headers:
            qs = qs.filter(tenant_id=self.request.headers['x-tenant-id'])
        return qs


# ─────────────────────────────────────────────────────────────────────────────
# JSON Document Data API Views for Frontend Document Engine
# ─────────────────────────────────────────────────────────────────────────────

def _sanitize_val(val):
    if val is None:
        return None
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (datetime.date, datetime.datetime)):
        return val.isoformat()
    if isinstance(val, (int, float, str, bool)):
        return val
    if isinstance(val, dict):
        return {k: _sanitize_val(v) for k, v in val.items()}
    if isinstance(val, (list, tuple, set)):
        return [_sanitize_val(v) for v in val]
    return str(val)


def _serialize_quotation_payload(context: dict) -> dict:
    q = context.get('quotation')
    c = context.get('customer')
    poc = context.get('customer_poc')
    b = context.get('billing_address')
    t = context.get('terms')

    lh = None
    if q and hasattr(q, 'tenant') and hasattr(q.tenant, 'letterhead'):
        try:
            lh = q.tenant.letterhead
        except Exception:
            lh = None

    def get_state_code(gstin):
        if gstin and len(str(gstin)) >= 2 and str(gstin)[:2].isdigit():
            return str(gstin)[:2]
        return ''

    def get_pan(gstin, explicit_pan=None):
        if explicit_pan:
            return explicit_pan
        if gstin and len(str(gstin)) >= 12 and str(gstin)[:2].isdigit():
            return str(gstin)[2:12]
        return ''

    comp_gst = getattr(lh, 'company_gstin', None) or context.get('company_gstin') or ''
    cust_gst = getattr(c, 'gstin', '') if c else ''

    return {
        'company_name': _sanitize_val(getattr(lh, 'company_name', None) or context.get('company_name')),
        'company_address': _sanitize_val(getattr(lh, 'company_address', None) or context.get('company_address')),
        'company_city': _sanitize_val(getattr(lh, 'company_city', None) or context.get('company_city')),
        'company_pincode': _sanitize_val(getattr(lh, 'company_pincode', '') if lh else ''),
        'company_phone': _sanitize_val(getattr(lh, 'company_phone', None) or context.get('company_phone')),
        'company_email': _sanitize_val(getattr(lh, 'company_email', None) or context.get('company_email')),
        'company_gstin': _sanitize_val(comp_gst),
        'company_pan': _sanitize_val(getattr(lh, 'company_pan', None) or context.get('company_pan') or get_pan(comp_gst)),
        'company_state': _sanitize_val(getattr(lh, 'company_state', None) or context.get('company_state')),
        'company_state_code': get_state_code(comp_gst),
        'bank_name': _sanitize_val(getattr(lh, 'bank_name', None) or context.get('bank_name')),
        'bank_account_name': _sanitize_val(getattr(lh, 'bank_account_name', None) or context.get('bank_account_name')),
        'bank_branch': _sanitize_val(getattr(lh, 'bank_branch', None) or context.get('bank_branch')),
        'bank_account_number': _sanitize_val(getattr(lh, 'bank_account_number', None) or context.get('bank_account_number')),
        'bank_ifsc': _sanitize_val(getattr(lh, 'bank_ifsc', None) or context.get('bank_ifsc')),
        'bank_micr': _sanitize_val(getattr(lh, 'bank_micr', None) or context.get('bank_micr')),
        'accent_color': _sanitize_val(getattr(lh, 'accent_color', None) or context.get('accent_color')),
        'prepared_by': _sanitize_val(context.get('prepared_by')),
        'logo_uri': _logo_data_uri(tenant=q.tenant if (q and hasattr(q, 'tenant')) else None),
        'letterhead_strip_url': _letterhead_strip_data_uri(q.tenant if (q and hasattr(q, 'tenant')) else None),
        'letterhead_pdf_url': lh.letterhead_pdf.url if (lh and lh.letterhead_pdf) else None,
        'default_company_profile_url': lh.default_company_profile.url if (lh and lh.default_company_profile) else None,
        'default_manufacturing_capability_url': lh.default_manufacturing_capability.url if (lh and lh.default_manufacturing_capability) else None,
        'default_customer_references_url': lh.default_customer_references.url if (lh and lh.default_customer_references) else None,

        'quotation': {
            'id': str(q.id) if q and hasattr(q, 'id') else '',
            'quotation_number': getattr(q, 'quotation_number', '') if q else '',
            'created_at': _sanitize_val(getattr(q, 'created_at', None)) if q else None,
            'valid_till_date': _sanitize_val(getattr(q, 'valid_till_date', None)) if q else None,
            'subject': getattr(q, 'subject', '') if q else '',
            'quotation_type': getattr(q, 'quotation_type', '') if q else '',
            'po_number': getattr(q, 'po_number', '') if q else '',
            'po_date': _sanitize_val(getattr(q, 'po_date', None)) if q else None,
            'currency': getattr(q, 'currency', 'INR') if q else 'INR',
            'scope_of_supply': _sanitize_val(getattr(q, 'scope_of_supply', [])) if q else [],
            'scope_boundary_matrix': _sanitize_val(getattr(q, 'scope_boundary_matrix', {})) if q else {},
            'technical_compliance': _sanitize_val(getattr(q, 'technical_compliance', [])) if q else [],
            'exclusions_deliverables': _sanitize_val(getattr(q, 'exclusions_deliverables', {})) if q else {},
            'warranty_matrix': _sanitize_val(getattr(q, 'warranty_matrix', {})) if q else {},
            'recommended_spares': _sanitize_val(getattr(q, 'recommended_spares', [])) if q else [],
            'after_sales_support': _sanitize_val(getattr(q, 'after_sales_support', {})) if q else {},
            'proposal_index': _sanitize_val(getattr(q, 'proposal_index', {})) if q else {},
            'covering_letter_to': getattr(q, 'covering_letter_to', '') if q else '',
            'covering_letter_subject': getattr(q, 'covering_letter_subject', '') if q else '',
            'covering_letter_body': getattr(q, 'covering_letter_body', '') if q else '',
        } if q else {},

        'customer': {
            'company_name': getattr(c, 'company_name', '') if c else '',
            'state': getattr(c, 'state', '') if c else '',
            'gstin': cust_gst,
            'pan': getattr(c, 'pan', '') if (c and hasattr(c, 'pan')) else get_pan(cust_gst),
            'phone': getattr(c, 'phone', '') if (c and hasattr(c, 'phone')) else '',
            'email': getattr(c, 'email', '') if c else '',
            'state_code': get_state_code(cust_gst),
        },

        'customer_poc': {
            'name': getattr(poc, 'name', '') if poc else '',
            'designation': getattr(poc, 'designation', '') if poc else '',
            'phone': getattr(poc, 'phone', '') if poc else '',
            'email': getattr(poc, 'email', '') if poc else '',
        },

        'billing_address': {
            'address_line1': getattr(b, 'address_line1', '') if b else '',
            'address_line2': getattr(b, 'address_line2', '') if b else '',
            'city': getattr(b, 'city', '') if b else '',
            'state': getattr(b, 'state', '') if b else '',
            'pincode': getattr(b, 'pincode', '') if b else '',
        },

        'line_items': _sanitize_val(context.get('line_items', [])),
        'subtotal': _sanitize_val(getattr(q, 'total_amount', 0) if q else 0),
        'tax_total': _sanitize_val(getattr(q, 'tax_amount', 0) if q else 0),
        'grand_total': _sanitize_val(getattr(q, 'grand_total', 0) if q else 0),
        'amount_in_words': _sanitize_val(context.get('amount_in_words', '')),
        'cgst': _sanitize_val(context.get('cgst_amount', 0)),
        'sgst': _sanitize_val(context.get('sgst_amount', 0)),
        'igst': _sanitize_val(context.get('igst_amount', 0)),
        'cgst_rate': _sanitize_val(context.get('cgst_rate', 0)),
        'sgst_rate': _sanitize_val(context.get('sgst_rate', 0)),
        'igst_rate': _sanitize_val(context.get('igst_rate', 0)),

        'terms': {
            'price_basis': getattr(t, 'price_basis', '') if t else '',
            'packing_forwarding': getattr(t, 'packing_forwarding', '') if t else '',
            'packing_extra_percentage': _sanitize_val(getattr(t, 'packing_extra_percentage', None)) if t else None,
            'freight': getattr(t, 'freight', '') if t else '',
            'insurance': getattr(t, 'insurance', '') if t else '',
            'gst_terms': getattr(t, 'gst_terms', '') if t else '',
            'drawing_approval': getattr(t, 'drawing_approval', '') if t else '',
            'delivery': getattr(t, 'delivery', '') if t else '',
            'delivery_period_weeks': getattr(t, 'delivery_period_weeks', None) if t else None,
            'delivery_basis': getattr(t, 'delivery_basis', '') if t else '',
            'inspection': getattr(t, 'inspection', '') if t else '',
            'dispatch_clearance': getattr(t, 'dispatch_clearance', '') if t else '',
            'test_certificate': getattr(t, 'test_certificate', '') if t else '',
            'warranty': getattr(t, 'warranty', '') if t else '',
            'payment_terms': getattr(t, 'payment_terms', '') if t else '',
            'payment_milestones': _sanitize_val(getattr(t, 'payment_milestones', [])) if t else [],
            'advance_percentage': _sanitize_val(getattr(t, 'advance_percentage', 0)) if t else 0,
            'days_after_invoicing': getattr(t, 'days_after_invoicing', 0) if t else 0,
            'technical_spec_note': getattr(t, 'technical_spec_note', '') if t else '',
            'erection_guidelines': getattr(t, 'erection_guidelines', '') if t else '',
            'commissioning_support': getattr(t, 'commissioning_support', '') if t else '',
            'commissioning_visits': getattr(t, 'commissioning_visits', None) if t else None,
            'commissioning_days': getattr(t, 'commissioning_days', None) if t else None,
            'special_notes': _sanitize_val(getattr(t, 'special_notes', [])) if t else [],
            'directors_indemnity_percentage': _sanitize_val(getattr(t, 'directors_indemnity_percentage', None)) if t else None,
            'pbg_percentage': _sanitize_val(getattr(t, 'pbg_percentage', None)) if t else None,
            'abg_format': getattr(t, 'abg_format', '') if t else '',
            'pbg_format': getattr(t, 'pbg_format', '') if t else '',
            'sd_format': getattr(t, 'sd_format', '') if t else '',
            'ld_clause': getattr(t, 'ld_clause', '') if t else '',
            'price_validity': getattr(t, 'price_validity', '') if t else '',
            'po_cancellation': getattr(t, 'po_cancellation', '') if t else '',
            'ordering_info': getattr(t, 'ordering_info', '') if t else '',
            'force_majeure': getattr(t, 'force_majeure', '') if t else '',
            'cost_over_run': getattr(t, 'cost_over_run', '') if t else '',
            'late_delivery_charges': getattr(t, 'late_delivery_charges', '') if t else '',
            'country_origin_material_certs': getattr(t, 'country_origin_material_certs', '') if t else '',
            'escalation_metrics': _sanitize_val(getattr(t, 'escalation_metrics', [])) if t else [],
            'validity': getattr(t, 'validity', '') if t else '',
            'remarks': getattr(t, 'remarks', '') if t else '',
        } if t else {},

        'proposal_index': _sanitize_val(context.get('proposal_index', {})),
    }


def _serialize_proforma_payload(context: dict) -> dict:
    p = context.get('proforma')
    o = context.get('order')
    c = context.get('customer')
    b = context.get('billing_address')

    tenant = getattr(p, 'tenant', None) or (getattr(o, 'tenant', None) if o else None)
    lh = tenant.letterhead if (tenant and hasattr(tenant, 'letterhead')) else None

    return {
        'company_name': _sanitize_val(getattr(lh, 'company_name', None) or context.get('company_name')),
        'company_address': _sanitize_val(getattr(lh, 'company_address', None) or context.get('company_address')),
        'company_city': _sanitize_val(getattr(lh, 'company_city', None) or context.get('company_city')),
        'company_phone': _sanitize_val(getattr(lh, 'company_phone', None) or context.get('company_phone')),
        'company_email': _sanitize_val(getattr(lh, 'company_email', None) or context.get('company_email')),
        'company_gstin': _sanitize_val(getattr(lh, 'company_gstin', None) or context.get('company_gstin')),
        'company_pan': _sanitize_val(getattr(lh, 'company_pan', None) or context.get('company_pan')),
        'company_state': _sanitize_val(getattr(lh, 'company_state', None) or context.get('company_state')),
        'bank_name': _sanitize_val(getattr(lh, 'bank_name', None) or context.get('bank_name')),
        'bank_account_name': _sanitize_val(getattr(lh, 'bank_account_name', None) or context.get('bank_account_name')),
        'bank_branch': _sanitize_val(getattr(lh, 'bank_branch', None) or context.get('bank_branch')),
        'bank_account_number': _sanitize_val(getattr(lh, 'bank_account_number', None) or context.get('bank_account_number')),
        'bank_ifsc': _sanitize_val(getattr(lh, 'bank_ifsc', None) or context.get('bank_ifsc')),
        'bank_micr': _sanitize_val(getattr(lh, 'bank_micr', None) or context.get('bank_micr')),
        'accent_color': _sanitize_val(getattr(lh, 'accent_color', None) or context.get('accent_color')),
        'prepared_by': _sanitize_val(context.get('prepared_by')),
        'logo_uri': _logo_data_uri(tenant=tenant),
        'letterhead_strip_url': _letterhead_strip_data_uri(tenant=tenant),
        'letterhead_pdf_url': lh.letterhead_pdf.url if (lh and lh.letterhead_pdf) else None,

        'proforma': {
            'id': str(p.id) if p and hasattr(p, 'id') else '',
            'proforma_number': getattr(p, 'proforma_number', getattr(p, 'pi_number', '')) if p else '',
            'created_at': _sanitize_val(getattr(p, 'created_at', getattr(p, 'date', None))) if p else None,
            'customer_po_no': getattr(p, 'customer_po_no', '') if p else '',
            'customer_po_date': _sanitize_val(getattr(p, 'customer_po_date', None)) if p else None,
        } if p else {},

        'order': {
            'order_number': getattr(o, 'order_number', '') if o else '',
        } if o else {},

        'customer': {
            'company_name': getattr(c, 'company_name', '') if c else '',
            'gstin': getattr(c, 'gstin', '') if c else '',
            'email': getattr(c, 'email', '') if c else '',
        },

        'billing_address': {
            'address_line1': getattr(b, 'address_line1', '') if b else '',
            'address_line2': getattr(b, 'address_line2', '') if b else '',
            'city': getattr(b, 'city', '') if b else '',
            'state': getattr(b, 'state', '') if b else '',
            'pincode': getattr(b, 'pincode', '') if b else '',
        },

        'line_items': _sanitize_val(context.get('line_items', [])),
        'subtotal': _sanitize_val(context.get('subtotal', context.get('sub_total', 0))),
        'tax_total': _sanitize_val(context.get('tax_total', context.get('total_tax', 0))),
        'grand_total': _sanitize_val(context.get('grand_total', context.get('total_amount', 0))),
        'amount_in_words': _sanitize_val(context.get('amount_in_words', '')),
        'cgst': _sanitize_val(context.get('cgst', 0)),
        'sgst': _sanitize_val(context.get('sgst', 0)),
        'igst': _sanitize_val(context.get('igst', 0)),
        'cgst_rate': _sanitize_val(context.get('cgst_rate', 0)),
        'sgst_rate': _sanitize_val(context.get('sgst_rate', 0)),
        'igst_rate': _sanitize_val(context.get('igst_rate', 0)),
    }


def _serialize_oa_payload(context: dict) -> dict:
    oa = context.get('oa')
    q = context.get('quotation')
    c = context.get('customer')
    b = context.get('billing_address')

    tenant = getattr(oa, 'tenant', None) or (getattr(q, 'tenant', None) if q else None)
    lh = tenant.letterhead if (tenant and hasattr(tenant, 'letterhead')) else None

    return {
        'company_name': _sanitize_val(getattr(lh, 'company_name', None) or context.get('company_name')),
        'company_address': _sanitize_val(getattr(lh, 'company_address', None) or context.get('company_address')),
        'company_city': _sanitize_val(getattr(lh, 'company_city', None) or context.get('company_city')),
        'company_phone': _sanitize_val(getattr(lh, 'company_phone', None) or context.get('company_phone')),
        'company_email': _sanitize_val(getattr(lh, 'company_email', None) or context.get('company_email')),
        'company_gstin': _sanitize_val(getattr(lh, 'company_gstin', None) or context.get('company_gstin')),
        'company_pan': _sanitize_val(getattr(lh, 'company_pan', None) or context.get('company_pan')),
        'company_state': _sanitize_val(getattr(lh, 'company_state', None) or context.get('company_state')),
        'bank_name': _sanitize_val(getattr(lh, 'bank_name', None) or context.get('bank_name')),
        'bank_account_name': _sanitize_val(getattr(lh, 'bank_account_name', None) or context.get('bank_account_name')),
        'bank_branch': _sanitize_val(getattr(lh, 'bank_branch', None) or context.get('bank_branch')),
        'bank_account_number': _sanitize_val(getattr(lh, 'bank_account_number', None) or context.get('bank_account_number')),
        'bank_ifsc': _sanitize_val(getattr(lh, 'bank_ifsc', None) or context.get('bank_ifsc')),
        'bank_micr': _sanitize_val(getattr(lh, 'bank_micr', None) or context.get('bank_micr')),
        'accent_color': _sanitize_val(getattr(lh, 'accent_color', None) or context.get('accent_color')),
        'prepared_by': _sanitize_val(context.get('prepared_by')),
        'logo_uri': _logo_data_uri(tenant=tenant),
        'letterhead_strip_url': _letterhead_strip_data_uri(tenant=tenant),
        'letterhead_pdf_url': lh.letterhead_pdf.url if (lh and lh.letterhead_pdf) else None,

        'oa': {
            'id': str(oa.id) if oa and hasattr(oa, 'id') else '',
            'oa_number': getattr(oa, 'oa_number', '') if oa else '',
            'status': getattr(oa, 'status', '') if oa else '',
            'currency': getattr(oa, 'currency', 'INR') if oa else 'INR',
            'total_value': float(oa.total_value) if oa and getattr(oa, 'total_value', None) is not None else 0.0,
            'created_at': _sanitize_val(getattr(oa, 'created_at', getattr(oa, 'date', None))) if oa else None,
            'po_number': getattr(oa, 'po_number', '') if oa else '',
            'po_date': _sanitize_val(getattr(oa, 'po_date', None)) if oa else None,
            'delivery_date': _sanitize_val(getattr(oa, 'delivery_date', None)) if oa else None,
        } if oa else {},

        'order_no': _sanitize_val(context.get('order_no', '')),
        'oa_date': _sanitize_val(context.get('oa_date', '')),
        'quotation_number': _sanitize_val(context.get('quotation_number', '')),
        'enquiry_number': _sanitize_val(context.get('enquiry_number', '')),

        'quotation': {
            'quotation_number': getattr(q, 'quotation_number', '') if q else (context.get('quotation_number') or ''),
        } if (q or context.get('quotation_number')) else {},

        'customer': {
            'company_name': getattr(c, 'company_name', '') if c else '',
            'telephone_primary': getattr(c, 'telephone_primary', '') if c else '',
            'telephone_secondary': getattr(c, 'telephone_secondary', '') if c else '',
            'email': getattr(c, 'email', '') if c else '',
            'city': getattr(c, 'city', '') if c else '',
            'state': getattr(c, 'state', '') if c else '',
            'country': getattr(c, 'country', '') if c else '',
            'gst_number': getattr(c, 'gst_number', getattr(c, 'gstin', '')) if c else '',
            'pan_number': getattr(c, 'pan_number', getattr(c, 'pan', '')) if c else '',
        } if c else {},

        'billing_address': {
            'address_line1': getattr(b, 'address_line1', '') if b else '',
            'address_line2': getattr(b, 'address_line2', '') if b else '',
            'city': getattr(b, 'city', '') if b else '',
            'state': getattr(b, 'state', '') if b else '',
            'pincode': getattr(b, 'pincode', '') if b else '',
        },

        'billing': _sanitize_val(context.get('billing', {})),
        'shipping': _sanitize_val(context.get('shipping', {})),
        'transport': _sanitize_val(context.get('transport', {})),
        'commercial': _sanitize_val(context.get('commercial', {})),

        'line_items': _sanitize_val(context.get('line_items', [])),
        'subtotal': _sanitize_val(context.get('sub_total', context.get('subtotal', 0))),
        'tax_total': _sanitize_val(context.get('total_tax', context.get('tax_total', 0))),
        'grand_total': _sanitize_val(oa.total_value if oa and getattr(oa, 'total_value', None) is not None else context.get('grand_total', 0)),
        'amount_in_words': _sanitize_val(context.get('amount_in_words', '')),
        'cgst': _sanitize_val(context.get('cgst_amount', context.get('cgst', 0))),
        'sgst': _sanitize_val(context.get('sgst_amount', context.get('sgst', 0))),
        'igst': _sanitize_val(context.get('igst_amount', context.get('igst', 0))),
        'cgst_rate': _sanitize_val(context.get('cgst_rate', 0)),
        'sgst_rate': _sanitize_val(context.get('sgst_rate', 0)),
        'igst_rate': _sanitize_val(context.get('igst_rate', 0)),
    }


class QuotationDocumentDataView(APIView):
    """
    GET /api/documents/quotation/{id}/data/
    Returns full document context data for frontend React preview & printing.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        try:
            quotation = (
                Quotation.objects
                .select_related(
                    'enquiry',
                    'enquiry__customer',
                    'enquiry__assigned_to',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                    'enquiry__customer__addresses',
                )
                .get(pk=pk, tenant=request.tenant)
            )
        except Quotation.DoesNotExist:
            raise Http404

        context = _build_quotation_context(quotation)
        serialized_data = _serialize_quotation_payload(context)
        return Response(serialized_data, status=status.HTTP_200_OK)


class ProformaDocumentDataView(APIView):
    """
    GET /api/documents/proforma/{id}/data/
    Returns full document context data for frontend React preview & printing.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        try:
            proforma = (
                ProformaInvoice.objects
                .select_related(
                    'order',
                    'order__oa',
                    'order__oa__quotation',
                    'order__oa__quotation__enquiry',
                    'order__oa__quotation__enquiry__customer',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                    'order__oa__quotation__enquiry__customer__addresses',
                )
                .get(pk=pk, tenant=request.tenant)
            )
        except ProformaInvoice.DoesNotExist:
            raise Http404

        context = _build_proforma_context(proforma)
        serialized_data = _serialize_proforma_payload(context)
        return Response(serialized_data, status=status.HTTP_200_OK)


class OrderAcknowledgementDocumentDataView(APIView):
    """
    GET /api/documents/oa/{id}/data/
    Returns full document context data for frontend React preview & printing.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        try:
            oa = (
                OrderAcknowledgement.objects
                .select_related(
                    'quotation',
                    'quotation__enquiry',
                    'quotation__enquiry__assigned_to',
                    'quotation__enquiry__customer',
                    'quotation__terms',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                    'quotation__enquiry__customer__addresses',
                )
                .get(pk=pk, tenant=request.tenant)
            )
        except OrderAcknowledgement.DoesNotExist:
            raise Http404

        context = _build_oa_context(oa)
        serialized_data = _serialize_oa_payload(context)
        return Response(serialized_data, status=status.HTTP_200_OK)


def _serialize_invoice_payload(context: dict, lh=None) -> dict:
    inv = context.get('invoice')
    o = context.get('order')
    c = context.get('customer')
    b = context.get('bill_to') or {}
    s = context.get('ship_to') or {}

    def get_state_code(gstin):
        if gstin and len(str(gstin)) >= 2 and str(gstin)[:2].isdigit():
            return str(gstin)[:2]
        return ''

    def get_pan(gstin, explicit_pan=None):
        if explicit_pan:
            return explicit_pan
        if gstin and len(str(gstin)) >= 12 and str(gstin)[:2].isdigit():
            return str(gstin)[2:12]
        return ''

    company_gst = context.get('company_gstin') or ''
    cust_gstin = getattr(c, 'gst_number', '') or getattr(c, 'gstin', '') or ''
    cust_pan = getattr(c, 'pan_number', '') or getattr(c, 'pan', '') or ''
    cust_state = getattr(c, 'state', '') or 'Maharashtra'
    cust_city = getattr(c, 'city', '') or 'Pune'

    bill_to_data = {
        'company_name': b.get('company_name') or b.get('entity_name') or getattr(c, 'company_name', ''),
        'address_line': b.get('address_line') or b.get('address') or '',
        'city': b.get('city') or cust_city,
        'state': b.get('state') or cust_state,
        'state_code': b.get('state_code') or get_state_code(b.get('gstin') or cust_gstin) or '27',
        'gstin': b.get('gstin') or cust_gstin,
        'pan': b.get('pan') or cust_pan or get_pan(cust_gstin),
        'contact_person': b.get('contact_person') or getattr(inv, 'contact_name', ''),
        'contact_number': b.get('contact_number') or getattr(inv, 'contact_number', ''),
        'contact_email': b.get('contact_email') or getattr(inv, 'contact_email', ''),
    }

    ship_to_data = {
        'company_name': s.get('company_name') or s.get('entity_name') or bill_to_data['company_name'],
        'address_line': s.get('address_line') or s.get('address') or bill_to_data['address_line'],
        'city': s.get('city') or bill_to_data['city'],
        'state': s.get('state') or bill_to_data['state'],
        'state_code': s.get('state_code') or bill_to_data['state_code'],
        'gstin': s.get('gstin') or bill_to_data['gstin'],
        'contact_person': s.get('contact_person') or bill_to_data['contact_person'],
        'contact_number': s.get('contact_number') or bill_to_data['contact_number'],
        'contact_email': s.get('contact_email') or bill_to_data['contact_email'],
    }

    tenant = getattr(inv, 'tenant', None) or (getattr(o, 'tenant', None) if o else None)
    if not lh and tenant and hasattr(tenant, 'letterhead'):
        lh = tenant.letterhead

    raw_comp_name = str(getattr(lh, 'company_name', None) or context.get('company_name') or '').strip()
    clean_comp_name = raw_comp_name if raw_comp_name.lower() != 'apocorp' else ''
    comp_gst = getattr(lh, 'company_gstin', None) or company_gst

    return {
        'company_name': _sanitize_val(clean_comp_name),
        'company_address': _sanitize_val(getattr(lh, 'company_address', None) or context.get('company_address')),
        'company_city': _sanitize_val(getattr(lh, 'company_city', None) or context.get('company_city') or 'Pune'),
        'company_pincode': _sanitize_val(getattr(lh, 'company_pincode', '') if lh else '411048'),
        'company_phone': _sanitize_val(getattr(lh, 'company_phone', None) or context.get('company_phone')),
        'company_email': _sanitize_val(getattr(lh, 'company_email', None) or context.get('company_email')),
        'company_gstin': _sanitize_val(comp_gst),
        'company_pan': _sanitize_val(getattr(lh, 'company_pan', None) or context.get('company_pan') or get_pan(comp_gst)),
        'company_state': _sanitize_val(getattr(lh, 'company_state', None) or context.get('company_state') or 'Maharashtra'),
        'company_state_code': get_state_code(comp_gst) or '27',
        'bank_name': _sanitize_val(getattr(lh, 'bank_name', None) or context.get('bank_name') or 'Bank Of India'),
        'bank_account_name': _sanitize_val(getattr(lh, 'bank_account_name', None) or context.get('bank_account_name') or 'Steam Equipments Limited'),
        'bank_branch': _sanitize_val(getattr(lh, 'bank_branch', None) or context.get('bank_branch') or 'Wanawadi Branch, Pune - 411048'),
        'bank_account_number': _sanitize_val(getattr(lh, 'bank_account_number', None) or context.get('bank_account_number') or '052030150000017'),
        'bank_ifsc': _sanitize_val(getattr(lh, 'bank_ifsc', None) or context.get('bank_ifsc') or 'BKID0000520'),
        'bank_micr': _sanitize_val(getattr(lh, 'bank_micr', None) or context.get('bank_micr')),
        'accent_color': _sanitize_val(getattr(lh, 'accent_color', None) or context.get('accent_color') or '#122C41'),
        'prepared_by': _sanitize_val(context.get('prepared_by')),
        'logo_uri': _logo_data_uri(tenant=tenant),
        'letterhead_strip_url': _letterhead_strip_data_uri(tenant=tenant),
        'letterhead_pdf_url': lh.letterhead_pdf.url if (lh and lh.letterhead_pdf) else None,

        'invoice': {
            'id': str(inv.id) if inv and hasattr(inv, 'id') else '',
            'invoice_number': getattr(inv, 'invoice_number', '') if inv else '',
            'invoice_date': _sanitize_val(getattr(inv, 'invoice_date', None)) if inv else None,
            'status': getattr(inv, 'status', '') if inv else '',
            'po_number': getattr(inv, 'po_number', '') if inv else '',
            'po_date': _sanitize_val(getattr(inv, 'po_date', None)) if inv else None,
            'amd_number': getattr(inv, 'amd_number', '') if inv else '',
            'amd_date': _sanitize_val(getattr(inv, 'amd_date', None)) if inv else None,
            'payment_due_date': _sanitize_val(getattr(inv, 'payment_due_date', None)) if inv else None,
            'date_of_removal': _sanitize_val(getattr(inv, 'date_of_removal', None)) if inv else None,
            'time_of_removal': _sanitize_val(getattr(inv, 'time_of_removal', None)) if inv else None,
            'mode_of_transport': getattr(inv, 'mode_of_transport', '') if inv else '',
            'transporter': getattr(inv, 'transporter', '') if inv else '',
            'vehicle_number': getattr(inv, 'vehicle_number', '') if inv else '',
            'lr_number': getattr(inv, 'lr_number', '') if inv else '',
            'invoice_type': getattr(inv, 'invoice_type', 'TAX INVOICE') if inv else 'TAX INVOICE',
            'location': getattr(inv, 'location', '') if inv else '',
            'contact_name': getattr(inv, 'contact_name', '') if inv else '',
            'contact_number': getattr(inv, 'contact_number', '') or getattr(inv, 'contact_phone', ''),
            'contact_email': getattr(inv, 'contact_email', '') if inv else '',
            'place_of_supply': context.get('place_of_supply') or getattr(inv, 'place_of_supply', ''),
            'service_category': context.get('service_category', ''),
            'service_ref': context.get('service_ref', ''),
        } if inv else {},

        'order': {
            'order_number': getattr(o, 'order_number', '') if o else '',
            'currency': getattr(o, 'currency', 'INR') if o else 'INR',
        } if o else {},

        'oa_number': context.get('oa_number') or '',
        'back_order_number': context.get('back_order_number') or '',
        'is_service_invoice': bool(context.get('is_service_invoice', False)),

        'customer': {
            'company_name': getattr(c, 'company_name', '') if c else '',
            'gstin': cust_gstin,
            'pan': cust_pan,
            'email': getattr(c, 'email', '') if c else '',
        },

        'bill_to': bill_to_data,
        'ship_to': ship_to_data,

        'line_items': _sanitize_val(context.get('line_items', [])),
        'gst_rows': _sanitize_val(context.get('gst_rows', [])),
        'subtotal': _sanitize_val(context.get('net_amount', 0)),
        'tax_total': _sanitize_val(context.get('tax_amount', 0)),
        'grand_total': _sanitize_val(context.get('grand_total', 0)),
        'amount_in_words': _sanitize_val(context.get('amount_in_words', '')),
        'cgst': _sanitize_val(context.get('cgst_amount', 0)),
        'sgst': _sanitize_val(context.get('sgst_amount', 0)),
        'igst': _sanitize_val(context.get('igst_amount', 0)),
        'cgst_rate': _sanitize_val(context.get('cgst_rate', 0)),
        'sgst_rate': _sanitize_val(context.get('sgst_rate', 0)),
        'igst_rate': _sanitize_val(context.get('igst_rate', 0)),
    }




def build_service_invoice_context(service_invoice: ServiceInvoice) -> dict:
    """
    Build document context for a ServiceInvoice (Field Service / Customer Support),
    matching the schema expected by frontend React InvoiceDocument.
    """
    customer = service_invoice.customer
    tenant = service_invoice.tenant
    lh = getattr(tenant, 'letterhead', None)

    company_name    = (lh and lh.company_name) or (tenant.company_name if getattr(tenant, 'company_name', '').lower() != 'apocorp' else '') or "Steam Equipments Limited"
    company_address = (lh and lh.company_address) or getattr(tenant, 'company_address', '') or "No-44, Tiny Industrial Estate, Kondhwa Budruk, Pune - 411048"
    company_city    = (lh and lh.company_city)    or "Pune"
    company_phone   = (lh and lh.company_phone)   or ""
    company_email   = (lh and lh.company_email)   or ""
    company_gstin   = (lh and lh.company_gstin)   or getattr(tenant, 'gstin', '') or ""
    company_pan     = (lh and lh.company_pan)     or ""
    company_state   = (lh and lh.company_state)   or getattr(tenant, 'company_state', '') or "Maharashtra"

    bank_name           = (lh and lh.bank_name)           or "Bank Of India"
    bank_account_name   = (lh and lh.bank_account_name)   or "Steam Equipments Limited"
    bank_branch         = (lh and lh.bank_branch)         or "Wanawadi Branch, Pune - 411048"
    bank_account_number = (lh and lh.bank_account_number) or "052030150000017"
    bank_ifsc           = (lh and lh.bank_ifsc)           or "BKID0000520"
    bank_micr           = (lh and lh.bank_micr)           or ""

    line_items_qs = list(service_invoice.line_items.all())

    # Determine intra-state vs inter-state
    if service_invoice.igst_amount and service_invoice.igst_amount > 0:
        intra_state = False
    elif (service_invoice.cgst_amount and service_invoice.cgst_amount > 0) or (service_invoice.sgst_amount and service_invoice.sgst_amount > 0):
        intra_state = True
    else:
        bill_to_st = (service_invoice.bill_to or {}).get("state", "") or getattr(customer, "state", "") or ""
        cust_state = (service_invoice.state_code or bill_to_st or "").strip().lower()
        comp_state = (company_state or "").strip().lower()
        intra_state = bool(cust_state and comp_state and (cust_state == comp_state or cust_state.startswith("27") or "maharashtra" in cust_state))

    taxable_amount = Decimal(str(service_invoice.taxable_amount or 0))
    total_tax = Decimal(str(service_invoice.tax_amount or 0))

    if intra_state:
        cgst = Decimal(str(service_invoice.cgst_amount or 0))
        sgst = Decimal(str(service_invoice.sgst_amount or 0))
        if cgst == 0 and sgst == 0 and total_tax > 0:
            half = (total_tax / 2).quantize(Decimal("0.01"))
            cgst = half
            sgst = half
        igst = Decimal("0")
    else:
        cgst = Decimal("0")
        sgst = Decimal("0")
        igst = Decimal(str(service_invoice.igst_amount or 0)) or total_tax

    grand_total = Decimal(str(service_invoice.grand_total or (taxable_amount + cgst + sgst + igst)))

    # Compute effective tax rates
    eff_rate = ((total_tax / taxable_amount) * 100).quantize(Decimal("0.01")) if taxable_amount else Decimal("0")
    if intra_state:
        cgst_rate = (eff_rate / 2).quantize(Decimal("0.01"))
        sgst_rate = (eff_rate / 2).quantize(Decimal("0.01"))
        igst_rate = Decimal("0")
    else:
        cgst_rate = Decimal("0")
        sgst_rate = Decimal("0")
        igst_rate = eff_rate

    # Enrich line items
    enriched_items = []
    for item in line_items_qs:
        qty = Decimal(str(getattr(item, "quantity", 0) or 0))
        price = Decimal(str(getattr(item, "unit_price", 0) or 0))
        tax_pct = Decimal(str(getattr(item, "tax_percent", 0) or 0))

        line_taxable = (qty * price).quantize(Decimal("0.01"))
        line_tax_amt = Decimal(str(getattr(item, "tax_amount", 0) or 0))
        if line_tax_amt == 0 and tax_pct:
            line_tax_amt = (line_taxable * tax_pct / 100).quantize(Decimal("0.01"))
        total = (line_taxable + line_tax_amt).quantize(Decimal("0.01"))

        if intra_state:
            half_line = (line_tax_amt / 2).quantize(Decimal("0.01"))
            cgst_line = half_line
            sgst_line = half_line
            igst_line = Decimal("0")
        else:
            cgst_line = Decimal("0")
            sgst_line = Decimal("0")
            igst_line = line_tax_amt

        desc = item.item_name
        if item.description and item.description.strip() and item.description.strip() != item.item_name.strip():
            desc = f"{item.item_name} - {item.description}"

        code = item.sac_code or item.hsn_code or "9987"

        enriched_items.append({
            "job_code": item.service_type or "",
            "customer_part_no": "",
            "part_no": "",
            "description": desc,
            "hsn_code": code,
            "quantity": qty,
            "unit": getattr(item, "unit", "NOS") or "NOS",
            "unit_price": price,
            "tax_group_code": f"GST {tax_pct}%",
            "tax_percent": tax_pct,
            "taxable_amount": line_taxable,
            "cgst_amount": cgst_line,
            "sgst_amount": sgst_line,
            "igst_amount": igst_line,
            "tax_amount": line_tax_amt,
            "total": total,
        })

    # Build GST rows
    buckets = {}
    for item in line_items_qs:
        code = item.sac_code or item.hsn_code or "9987"
        qty = Decimal(str(getattr(item, "quantity", 0) or 0))
        price = Decimal(str(getattr(item, "unit_price", 0) or 0))
        tax_pct = Decimal(str(getattr(item, "tax_percent", 0) or 0))

        line_taxable = (qty * price).quantize(Decimal("0.01"))
        line_tax_amt = Decimal(str(getattr(item, "tax_amount", 0) or 0))
        if line_tax_amt == 0 and tax_pct:
            line_tax_amt = (line_taxable * tax_pct / 100).quantize(Decimal("0.01"))

        if code not in buckets:
            buckets[code] = {
                "taxable": Decimal("0.00"),
                "tax_total": Decimal("0.00"),
                "cgst": Decimal("0.00"),
                "sgst": Decimal("0.00"),
                "igst": Decimal("0.00"),
            }
        buckets[code]["taxable"] += line_taxable
        buckets[code]["tax_total"] += line_tax_amt
        if intra_state:
            half = (line_tax_amt / 2).quantize(Decimal("0.01"))
            buckets[code]["cgst"] += half
            buckets[code]["sgst"] += half
        else:
            buckets[code]["igst"] += line_tax_amt

    gst_rows = []
    for code, vals in buckets.items():
        row_taxable = vals["taxable"]
        row_tax = vals["tax_total"]
        row_rate = ((row_tax / row_taxable) * 100).quantize(Decimal("0.01")) if row_taxable else Decimal("0")
        c_rate = (row_rate / 2).quantize(Decimal("0.01")) if intra_state else Decimal("0")
        s_rate = (row_rate / 2).quantize(Decimal("0.01")) if intra_state else Decimal("0")
        i_rate = row_rate if not intra_state else Decimal("0")

        gst_rows.append({
            "hsn": code,
            "taxable": vals["taxable"],
            "cgst_rate": c_rate,
            "cgst": vals["cgst"],
            "sgst_rate": s_rate,
            "sgst": vals["sgst"],
            "igst_rate": i_rate,
            "igst": vals["igst"],
            "tax_total": vals["tax_total"],
        })

    order_ref = ""
    oa_ref = ""
    service_ref = ""
    if service_invoice.service_oa:
        oa_ref = getattr(service_invoice.service_oa, "oa_number", "")
        order_ref = oa_ref
        service_ref = f"Service OA: {oa_ref}"
    elif service_invoice.service_contract:
        order_ref = getattr(service_invoice.service_contract, "contract_number", "")
        service_ref = f"Contract: {order_ref}"
    elif service_invoice.service_ticket:
        order_ref = getattr(service_invoice.service_ticket, "ticket_number", "")
        service_ref = f"Ticket: {order_ref}"
    elif service_invoice.service_visit:
        order_ref = getattr(service_invoice.service_visit, "visit_number", "")
        service_ref = f"Visit: {order_ref}"

    bill_to = dict(service_invoice.bill_to or {})
    ship_to = dict(service_invoice.ship_to or {})
    if not ship_to or not any(ship_to.values()):
        ship_to = dict(bill_to)

    # State extraction fallback
    if not bill_to.get("state"):
        addr = str(bill_to.get("address") or bill_to.get("address_line") or "").lower()
        if "maharashtra" in addr or "pune" in addr or "mumbai" in addr:
            bill_to["state"] = "Maharashtra"
            bill_to["state_code"] = "27"
    if not ship_to.get("state") and bill_to.get("state"):
        ship_to["state"] = bill_to.get("state")
        ship_to["state_code"] = bill_to.get("state_code", "27")

    dummy_order = type('DummyOrder', (), {
        'order_number': order_ref or service_invoice.po_number or "—",
        'currency': service_invoice.currency or "INR",
        'tenant': tenant,
    })()

    category_name = (
        service_invoice.get_invoice_type_display()
        if hasattr(service_invoice, 'get_invoice_type_display')
        else service_invoice.invoice_type
    ) or 'Customer Support & Field Service'

    return {
        "invoice": service_invoice,
        "order": dummy_order,
        "customer": customer,
        "invoice_date": service_invoice.invoice_date,
        "payment_due_date": service_invoice.payment_due_date,
        "po_date": service_invoice.po_date,
        "oa_number": oa_ref,
        "order_number": dummy_order.order_number,
        "back_order_number": "",
        "company_name": company_name,
        "company_address": company_address,
        "company_phone": company_phone,
        "company_email": company_email,
        "company_gstin": company_gstin,
        "company_pan": company_pan,
        "company_state": company_state,
        "bank_name": bank_name,
        "bank_account_name": bank_account_name,
        "bank_branch": bank_branch,
        "bank_account_number": bank_account_number,
        "bank_ifsc": bank_ifsc,
        "bank_micr": bank_micr,
        "customer_name": getattr(customer, "company_name", ""),
        "bill_to": bill_to,
        "ship_to": ship_to,
        "line_items": enriched_items,
        "net_amount": taxable_amount,
        "cgst_amount": cgst,
        "sgst_amount": sgst,
        "igst_amount": igst,
        "cgst_rate": cgst_rate,
        "sgst_rate": sgst_rate,
        "igst_rate": igst_rate,
        "tax_amount": total_tax,
        "grand_total": grand_total,
        "gst_rows": gst_rows,
        "amount_in_words": amount_in_words(grand_total, service_invoice.currency or "INR"),
        "invoice_currency": service_invoice.currency or "INR",
        "prepared_by": "",
        "is_service_invoice": True,
        "service_ref": service_ref,
        "service_category": category_name,
        "place_of_supply": service_invoice.place_of_supply or bill_to.get("state", "Maharashtra"),
    }


class InvoiceDocumentDataView(APIView):
    """
    GET /api/documents/invoice/{id}/data/
    Returns full document context data for frontend React invoice preview & printing.
    Supports both logistics SalesInvoice and customer support ServiceInvoice.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        # 1. Try SalesInvoice
        try:
            invoice = (
                SalesInvoice.objects
                .select_related(
                    'order',
                    'order__oa',
                    'order__oa__quotation',
                    'order__oa__quotation__enquiry',
                    'order__oa__quotation__enquiry__customer',
                    'order__tenant__letterhead',
                    'back_order',
                )
                .prefetch_related(
                    'line_items',
                )
                .get(pk=pk, tenant=request.tenant)
            )
            context = build_invoice_context(invoice)
            context["prepared_by"] = request.user.get_full_name() or request.user.username

            lh = None
            try:
                lh = invoice.order.tenant.letterhead
            except Exception:
                pass

            serialized_data = _serialize_invoice_payload(context, lh=lh)
            return Response(serialized_data, status=status.HTTP_200_OK)
        except SalesInvoice.DoesNotExist:
            pass

        # 2. Try ServiceInvoice (Field Service / Customer Support)
        try:
            service_invoice = (
                ServiceInvoice.objects
                .select_related(
                    'customer',
                    'service_oa',
                    'service_contract',
                    'service_ticket',
                    'service_visit',
                    'tenant',
                    'tenant__letterhead',
                )
                .prefetch_related(
                    'line_items',
                )
                .get(pk=pk, tenant=request.tenant)
            )
            context = build_service_invoice_context(service_invoice)
            context["prepared_by"] = request.user.get_full_name() or request.user.username

            lh = None
            try:
                lh = service_invoice.tenant.letterhead
            except Exception:
                pass

            serialized_data = _serialize_invoice_payload(context, lh=lh)
            return Response(serialized_data, status=status.HTTP_200_OK)
        except ServiceInvoice.DoesNotExist:
            raise Http404("Invoice not found.")



