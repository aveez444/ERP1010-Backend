# apps/documents/pdf_engine.py
#
# Two-stage PDF generation:
#   Stage 1 — Playwright (headless Chromium) renders quotation HTML → content PDF
#   Stage 2 — PyMuPDF overlays content PDF on every page of the tenant's
#              letterhead PDF (their blank-centre stationery).
#
# Fixed standard margins (mm) — tell tenants to design within these:
#   Top    : 45 mm   (header + logo must fit here)
#   Bottom : 28 mm   (footer must fit here)
#   Left   : 18 mm
#   Right  : 18 mm
#
# If a tenant has not yet uploaded a letterhead PDF, Stage 2 is skipped
# and the content-only PDF is returned — still fully professional.
#
# INSTALL:
#   pip install playwright pymupdf
#   playwright install chromium          ← one-time, downloads ~170 MB

from __future__ import annotations

import io
from decimal import Decimal

# ── Fixed layout constants ────────────────────────────────────────────────────

MARGIN_TOP_MM    = 58
MARGIN_BOTTOM_MM = 28
MARGIN_LEFT_MM   = 18
MARGIN_RIGHT_MM  = 18

# ─────────────────────────────────────────────────────────────────────────────
# Amount-in-words  (Indian numbering system)
# ─────────────────────────────────────────────────────────────────────────────

_ONES = [
    '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight',
    'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen',
    'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen',
]
_TENS = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty',
         'Sixty', 'Seventy', 'Eighty', 'Ninety']


def _words_lt_1000(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + (f' {_ONES[n % 10]}' if n % 10 else '')
    return (_ONES[n // 100] + ' Hundred'
            + (f' {_words_lt_1000(n % 100)}' if n % 100 else ''))


def amount_in_words(amount: Decimal, currency: str = 'INR') -> str:
    try:
        amount = Decimal(str(amount))
    except Exception:
        return ''

    integer_part = int(amount)
    paise_part   = int(round((amount - integer_part) * 100))

    if integer_part == 0:
        words = 'Zero'
    else:
        parts  = []
        crore  = integer_part // 10_000_000
        lakh   = (integer_part % 10_000_000) // 100_000
        thou   = (integer_part % 100_000)     // 1_000
        rest   = integer_part % 1_000

        if crore: parts.append(f'{_words_lt_1000(crore)} Crore')
        if lakh:  parts.append(f'{_words_lt_1000(lakh)} Lakh')
        if thou:  parts.append(f'{_words_lt_1000(thou)} Thousand')
        if rest:  parts.append(_words_lt_1000(rest))
        words = ' '.join(parts)

    suffix = 'Rupees' if currency == 'INR' else currency
    result = f'{words} {suffix}'
    if paise_part:
        result += f' and {_words_lt_1000(paise_part)} Paise'
    return result + ' Only'


# ─────────────────────────────────────────────────────────────────────────────
# GST split helper
# ─────────────────────────────────────────────────────────────────────────────

def split_gst(line_items, customer_state: str, company_state: str):
    """
    Intra-state  → CGST + SGST (each = total_tax / 2)
    Inter-state  → IGST = total_tax

    Returns (cgst, sgst, igst, cgst_rate, sgst_rate, igst_rate) as Decimal.
    """
    total_tax = sum(
        Decimal(str(getattr(item, 'tax_amount', 0) or 0))
        for item in line_items
    )
    subtotal = sum(
        Decimal(str(getattr(item, 'quantity', 0) or 0)) *
        Decimal(str(getattr(item, 'unit_price', 0) or 0))
        for item in line_items
    )

    eff_rate = (
        ((total_tax / subtotal) * 100).quantize(Decimal('0.01'))
        if subtotal else Decimal('0')
    )

    cust  = (customer_state or '').strip().lower()
    comp  = (company_state  or '').strip().lower()
    intra = bool(cust and comp and cust == comp)

    if intra:
        half      = (total_tax / 2).quantize(Decimal('0.01'))
        half_rate = (eff_rate / 2).quantize(Decimal('0.01'))
        return half, half, Decimal('0'), half_rate, half_rate, Decimal('0')
    else:
        return Decimal('0'), Decimal('0'), total_tax, Decimal('0'), Decimal('0'), eff_rate


# ─────────────────────────────────────────────────────────────────────────────
# Stage 1: HTML → content PDF bytes via Playwright (headless Chromium)
# ─────────────────────────────────────────────────────────────────────────────

def render_content_pdf(html: str, base_url: str) -> bytes:
    """
    Renders the HTML string to a PDF using a headless Chromium browser.

    The @page margins in your quotation.html CSS are respected exactly
    as they are — Playwright/Chromium honours @page rules natively.

    base_url is used to resolve any relative asset URLs (fonts, images)
    in the HTML. For Django, pass request.build_absolute_uri('/').
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ImportError(
            'Playwright not installed.\n'
            'Run: pip install playwright && playwright install chromium'
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(
            # These args are required when running inside a container /
            # Azure App Service sandbox (no GPU, no sandbox process).
            # They are safe to use on local dev too.
            args=[
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage',
                '--disable-gpu',
            ]
        )
        page = browser.new_page()

        # Use goto() with a data URI — works on all Playwright versions.
        # Inject a <base> tag so relative asset URLs resolve against base_url.
        import base64
        if '<head>' in html:
            html = html.replace('<head>', f'<head><base href="{base_url}">', 1)
        encoded = base64.b64encode(html.encode('utf-8')).decode('ascii')
        page.goto(f'data:text/html;base64,{encoded}', wait_until='networkidle')

        pdf_bytes = page.pdf(
            format='A4',
            print_background=True,   # renders background colours & images
            # Margins are already declared in @page CSS inside quotation.html.
            # Setting margin here to 0 lets the CSS @page rule take full control
            # and avoids double-margin. If you ever remove the @page block from
            # the HTML, uncomment the lines below instead.
            margin={
                'top':    '0mm',
                'bottom': '0mm',
                'left':   '0mm',
                'right':  '0mm',
            },
        )

        browser.close()

    return pdf_bytes

# ─────────────────────────────────────────────────────────────────────────────
# Stage 2: overlay content PDF onto letterhead PDF via PyMuPDF
# ─────────────────────────────────────────────────────────────────────────────

MM_TO_PT = 2.834645  # 1 mm in PDF points


def overlay_on_letterhead(content_pdf_bytes: bytes,
                           letterhead_pdf_bytes: bytes | None,
                           badge_image_bytes: bytes | None = None,
                           badge_rect_mm: tuple | None = None,
                           cont_logo_bytes: bytes | None = None,
                           cont_logo_rect_mm: tuple | None = None) -> bytes:
    """
    Stamp the letterhead only on the FIRST page of the content PDF.
    Subsequent pages are emitted as-is (plain content, no letterhead).

    badge_image_bytes / badge_rect_mm (optional):
        Stamps an extra image onto page 1 on top of the letterhead — used for
        the TUV certification badge, which must land in the blank strip of the
        printed letterhead header between the company logo and address block.
        badge_rect_mm is (x0, y0, x1, y1) measured in millimetres from the
        top-left of the page. Placing it here rather than in the HTML keeps it
        independent of the document's text flow and @page margins.

    cont_logo_bytes / cont_logo_rect_mm (optional):
        The mirror image of the above for the CONTINUATION pages (2 onwards),
        which carry no letterhead. Stamps a small logo into the top margin so
        the later pages are still identifiable as company stationery. Same
        millimetres-from-top-left convention. The rect must fit inside the
        template's @page margin-top or the logo will sit over the text.

    letterhead_pdf_bytes may be None, in which case page 1 is emitted plain —
    useful when only the continuation logo is wanted.
    """
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise ImportError('PyMuPDF not installed. Run: pip install pymupdf')

    lh_doc      = (fitz.open(stream=letterhead_pdf_bytes, filetype='pdf')
                   if letterhead_pdf_bytes else None)
    content_doc = fitz.open(stream=content_pdf_bytes,    filetype='pdf')
    out_doc     = fitz.open()

    for page_idx in range(len(content_doc)):
        content_page = content_doc[page_idx]
        page_rect    = content_page.rect

        out_page = out_doc.new_page(width=page_rect.width, height=page_rect.height)

        if page_idx == 0 and lh_doc is not None and len(lh_doc) > 0:
            # Page 1 only: letterhead as background, content on top.
            #
            # show_pdf_page() keeps the letterhead's aspect ratio and centres
            # it in the target rect. When the letterhead's paper size differs
            # from the content's — the tenant stationery is US Letter
            # (612x792) while the documents render as A4 (595x842) — that
            # centring splits the leftover height evenly and pushes the
            # printed header ~12.6mm down the page. Stationery belongs at the
            # top of the sheet, so anchor it there and let the slack fall at
            # the bottom, which is blank anyway.
            lh_rect = lh_doc[0].rect
            lh_scale = min(page_rect.width / lh_rect.width,
                           page_rect.height / lh_rect.height)
            lh_w = lh_rect.width * lh_scale
            lh_h = lh_rect.height * lh_scale
            lh_x0 = page_rect.x0 + (page_rect.width - lh_w) / 2
            out_page.show_pdf_page(
                fitz.Rect(lh_x0, page_rect.y0, lh_x0 + lh_w, page_rect.y0 + lh_h),
                lh_doc, 0,
            )

            if badge_image_bytes and badge_rect_mm:
                x0, y0, x1, y1 = (v * MM_TO_PT for v in badge_rect_mm)
                out_page.insert_image(
                    fitz.Rect(x0, y0, x1, y1),
                    stream=badge_image_bytes,
                    keep_proportion=True,
                    overlay=True,
                )

        elif page_idx > 0 and cont_logo_bytes and cont_logo_rect_mm:
            # Continuation pages: small logo in the top margin, no letterhead.
            x0, y0, x1, y1 = (v * MM_TO_PT for v in cont_logo_rect_mm)
            out_page.insert_image(
                fitz.Rect(x0, y0, x1, y1),
                stream=cont_logo_bytes,
                keep_proportion=True,
                overlay=True,
            )

        # All pages: content
        out_page.show_pdf_page(page_rect, content_doc, page_idx)

    buf = io.BytesIO()
    out_doc.save(buf)
    buf.seek(0)
    return buf.getvalue()


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────

def generate_quotation_pdf(html: str,
                            base_url: str,
                            letterhead_pdf_file,
                            badge_image_bytes: bytes | None = None,
                            badge_rect_mm: tuple | None = None,
                            cont_logo_bytes: bytes | None = None,
                            cont_logo_rect_mm: tuple | None = None) -> bytes:
    """
    Full pipeline:
      1. Render HTML → content PDF (Playwright / headless Chromium)
      2. If letterhead_pdf_file is provided → read it into memory and
         overlay the content PDF onto it (PyMuPDF).
         Otherwise → return content-only PDF.

    letterhead_pdf_file can be:
      - None / falsy          → skip overlay, return content-only PDF
      - A Django FieldFile    → opened and read() here
      - Raw bytes             → used directly (for testing)

    badge_image_bytes / badge_rect_mm are forwarded to overlay_on_letterhead()
    to stamp an extra image (the TUV badge) into the letterhead header on
    page 1. Ignored when there is no letterhead to overlay.

    cont_logo_bytes / cont_logo_rect_mm are likewise forwarded, to stamp a
    small logo in the top margin of pages 2 onwards. These do not need a
    letterhead — a tenant without one still gets the continuation logo.

    Falls back to content-only PDF if overlay fails (logs a warning).
    """
    content_bytes = render_content_pdf(html, base_url)

    want_cont_logo = bool(cont_logo_bytes and cont_logo_rect_mm)

    if letterhead_pdf_file or want_cont_logo:
        try:
            # Works with any Django storage backend (local, Azure Blob, S3…)
            # by reading the file into memory rather than using .path
            lh_bytes = None
            if letterhead_pdf_file:
                if isinstance(letterhead_pdf_file, (bytes, bytearray)):
                    lh_bytes = bytes(letterhead_pdf_file)
                else:
                    letterhead_pdf_file.open('rb')
                    lh_bytes = letterhead_pdf_file.read()
                    letterhead_pdf_file.close()

            return overlay_on_letterhead(
                content_bytes, lh_bytes,
                badge_image_bytes=badge_image_bytes,
                badge_rect_mm=badge_rect_mm,
                cont_logo_bytes=cont_logo_bytes,
                cont_logo_rect_mm=cont_logo_rect_mm,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning(
                'Letterhead overlay failed: %s — returning content-only PDF.', exc
            )

    return content_bytes