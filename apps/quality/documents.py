"""
Data for the React print documents (no PDF engine on the server: the browser prints / saves the PDF).

    certificate_payload(cert)   test certificate: lines, results, heat-number traceability, QR code to verify it
    lot_report_payload(lot)     inspection report of one lot
    verify_payload(cert)        what the public verification page may show
"""
import base64
import io
from decimal import Decimal

from django.conf import settings

from .models import CertStatus, CertType, QualitySettings
from .services import traceability

TITLES = {
    CertType.EN10204_31: ('Inspection Certificate', 'EN 10204 : 2004 — Type 3.1'),
    CertType.EN10204_22: ('Test Report', 'EN 10204 : 2004 — Type 2.2'),
    CertType.HYDRO: ('Hydrostatic Test Certificate', 'Pressure / leak test'),
    CertType.COC: ('Certificate of Conformity', ''),
}


def _s(v):
    if v is None:
        return ''
    if isinstance(v, Decimal):
        return f"{v.normalize():f}"
    return str(v)


def _name(u):
    return (u.get_full_name() or u.username) if u else ''


def company_header(tenant):
    """Same company fields the other React documents use (DocumentHeader)."""
    from apps.documents.views import _logo_data_uri
    lh = getattr(tenant, 'letterhead', None)
    g = lambda f: (getattr(lh, f, '') or '') if lh else ''
    return {
        'company_name': g('company_name') or tenant.company_name, 'company_address': g('company_address') or tenant.company_address,
        'company_city': g('company_city'), 'company_state': g('company_state'), 'company_pincode': g('company_pincode'),
        'company_phone': g('company_phone'), 'company_email': g('company_email'),
        'company_gstin': g('company_gstin') or tenant.gstin, 'company_pan': g('company_pan'),
        'accent_color': g('accent_color') or '#122C41', 'logo_uri': _logo_data_uri(tenant),
    }


def verify_url(cert):
    return f"{settings.FRONTEND_URL.rstrip('/')}/verify/certificate/{cert.verification_token}"


def qr_data_uri(text):
    try:
        import qrcode
        img = qrcode.make(text, box_size=6, border=1)
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')
    except Exception:
        return ''


def _result_row(r):
    return {'sequence': r.sequence, 'name': r.name, 'kind': r.kind, 'unit': r.unit, 'requirement': r.requirement,
            'actual': r.actual_text, 'result': r.result, 'method': r.method, 'is_critical': r.is_critical,
            'instrument': r.instrument.code if r.instrument_id else '', 'remarks': r.remarks,
            'readings': r.readings if r.kind == 'MEASURE' else []}


def certificate_payload(cert):
    st = QualitySettings.for_tenant(cert.tenant)
    title, subtitle = TITLES.get(cert.cert_type, ('Certificate', ''))
    lines, trace, pressure, others, inspectors = [], [], [], [], set()
    for l in cert.lines.select_related('item', 'item__unit', 'batch', 'lot__inspected_by', 'lot__work_order'):
        lot = l.lot
        if lot.inspected_by_id:
            inspectors.add(_name(lot.inspected_by))
        heats = traceability(l.batch)
        for t in heats:
            trace.append({**t, 'line': l.sequence})
        lines.append({'sequence': l.sequence, 'part_no': l.item.part_no, 'description': l.description or l.item.name,
                      'drawing_no': l.item.drawing_no, 'drawing_rev': l.item.drawing_rev, 'quantity': _s(l.quantity),
                      'unit': l.item.unit.symbol if l.item.unit_id else '', 'batch_no': l.batch.batch_no if l.batch_id else '',
                      'heat_nos': sorted({t['heat_no'] for t in heats if t['heat_no']}), 'serial_nos': l.serial_nos,
                      'lot_no': lot.lot_no, 'work_order': lot.work_order.wo_number if lot.work_order_id else '',
                      'inspected_on': lot.decided_at.date().isoformat() if lot.decided_at else ''})
        ncr_nos = ', '.join(n.ncr_no for n in lot.ncrs.all())
        for r in lot.results.select_related('instrument').filter(on_certificate=True):
            row = {**_result_row(r), 'line': l.sequence, 'part_no': l.item.part_no, 'lot_no': lot.lot_no}
            if r.result == 'FAIL' and lot.decision == 'PARTIAL':
                # The certificate covers the accepted pieces only: report the conforming readings.
                if r.kind == 'MEASURE':
                    ok = [n for n in r.numbers() if (r.lower_limit is None or n >= r.lower_limit) and
                          (r.upper_limit is None or n <= r.upper_limit)]
                    if ok:
                        u = f" {r.unit}" if r.unit else ''
                        lo, hi = min(ok), max(ok)
                        row['actual'] = (f"{_s(lo)}{u}" if lo == hi else f"{_s(lo)} – {_s(hi)}{u}") + f" (n={len(ok)})"
                row['result'] = 'PASS'
                row['remarks'] = f"Non-conforming pieces removed{' (' + ncr_nos + ')' if ncr_nos else ''}"
            (pressure if r.kind == 'PRESSURE' else others).append(row)
    show_results = cert.cert_type != CertType.COC
    return {
        **company_header(cert.tenant),
        'certificate': {
            'id': str(cert.pk), 'cert_no': cert.cert_no, 'cert_type': cert.cert_type, 'title': title, 'subtitle': subtitle,
            'status': cert.status, 'issue_date': cert.issue_date.isoformat(), 'customer_name': cert.customer_name,
            'customer_po_ref': cert.customer_po_ref, 'sales_order_ref': cert.sales_order_ref, 'standard_ref': cert.standard_ref,
            'remarks': cert.remarks, 'statement': st.certificate_statement,
            'signatory_name': cert.signatory_name or st.authorised_signatory, 'signatory_designation': cert.signatory_designation or st.signatory_designation,
            'issued_at': cert.issued_at.isoformat() if cert.issued_at else None, 'issued_by': _name(cert.issued_by),
            'revoked_reason': cert.revoked_reason, 'replaces': cert.replaces.cert_no if cert.replaces_id else '',
            'inspectors': sorted(i for i in inspectors if i),
        },
        'lines': lines,
        'results': others if show_results and cert.cert_type != CertType.HYDRO else [],
        'pressure_tests': pressure if show_results else [],
        'traceability': trace,
        'verify_url': verify_url(cert) if cert.status != CertStatus.DRAFT else '',
        'qr_uri': qr_data_uri(verify_url(cert)) if cert.status != CertStatus.DRAFT else '',
        'verification_code': cert.verification_token[:10].upper() if cert.status != CertStatus.DRAFT else '',
    }


def lot_report_payload(lot):
    return {
        **company_header(lot.tenant),
        'lot': {
            'id': str(lot.pk), 'lot_no': lot.lot_no, 'stage': lot.get_stage_display(), 'origin': lot.get_origin_display(),
            'status': lot.status, 'part_no': lot.item.part_no, 'item_name': lot.item.name,
            'drawing_no': lot.item.drawing_no, 'drawing_rev': lot.item.drawing_rev,
            'batch_no': lot.batch.batch_no if lot.batch_id else '', 'heat_no': lot.batch.heat_no if lot.batch_id else '',
            'quantity': _s(lot.quantity), 'unit': lot.unit, 'sample_size': _s(lot.sample_size),
            'source_ref': lot.source_ref, 'customer_ref': lot.customer_ref,
            'vendor': lot.vendor.name if lot.vendor_id else '',
            'plan': f"{lot.plan.get_stage_display()} plan rev {lot.plan.revision}" if lot.plan_id else 'No inspection plan',
            'standard_ref': lot.plan.standard_ref if lot.plan_id else '',
            'decision': lot.get_decision_display() if lot.decision else '', 'accepted_qty': _s(lot.accepted_qty),
            'rejected_qty': _s(lot.rejected_qty), 'decision_remarks': lot.decision_remarks,
            'inspected_by': _name(lot.inspected_by), 'decided_by': _name(lot.decided_by),
            'decided_at': lot.decided_at.isoformat() if lot.decided_at else None, 'created_at': lot.created_at.isoformat(),
        },
        'results': [_result_row(r) for r in lot.results.select_related('instrument')],
        'instruments': sorted({(r.instrument.code, r.instrument.name, r.instrument.calibration_due_on.isoformat() if r.instrument.calibration_due_on else '')
                               for r in lot.results.select_related('instrument') if r.instrument_id}),
        'ncrs': [{'ncr_no': n.ncr_no, 'quantity': _s(n.quantity), 'description': n.description,
                  'disposition': n.get_disposition_display() if n.disposition else 'Pending'} for n in lot.ncrs.all()],
        'traceability': traceability(lot.batch),
    }


def verify_payload(cert):
    title, subtitle = TITLES.get(cert.cert_type, ('Certificate', ''))
    lh = getattr(cert.tenant, 'letterhead', None)
    return {
        'valid': cert.status == CertStatus.ISSUED, 'status': cert.status, 'cert_no': cert.cert_no,
        'title': title, 'subtitle': subtitle, 'issue_date': cert.issue_date.isoformat(),
        'company_name': (getattr(lh, 'company_name', '') if lh else '') or cert.tenant.company_name,
        'customer_name': cert.customer_name, 'customer_po_ref': cert.customer_po_ref,
        'signatory_name': cert.signatory_name, 'signatory_designation': cert.signatory_designation,
        'revoked_reason': cert.revoked_reason if cert.status == CertStatus.REVOKED else '',
        'lines': [{'part_no': l.item.part_no, 'description': l.description, 'quantity': _s(l.quantity),
                   'batch_no': l.batch.batch_no if l.batch_id else ''} for l in cert.lines.select_related('item', 'batch')],
    }
