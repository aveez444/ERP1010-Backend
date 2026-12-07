"""
Quality postings. Each public function is one transaction; stock moves only through apps.stock.services.

    create_lot / on_grn_submitted / on_production_receipt / sync_grn     where inspection lots come from
    record_result                                                       results, judged against the limits
    decide                                                              usage decision: stock on, rejects out, NCR
    set_disposition / close_ncr                                         NCR: scrap / use as is / rework / return
    save_certificate / issue_certificate / revoke_certificate / reissue test certificates
    traceability(batch)                                                 heat numbers and MTCs behind a batch
"""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.stock import services as stock
from apps.stock.models import BatchSource, MovementType, WarehouseKind

from .models import (CertStatus, CertType, Certificate, CertificateLine, CharKind, Decision, Disposition, FinalInspection,
                     InspectionLot, InspectionPlan, LotOrigin, LotResult, LotStatus, NCRCategory, NCRStatus,
                     NonConformance, QualitySettings, ResultValue, Stage)

ZERO = Decimal(0)
CHAR_FIELDS = ('sequence', 'name', 'kind', 'unit', 'nominal', 'lower_limit', 'upper_limit', 'method', 'test_medium',
               'test_pressure', 'hold_seconds', 'is_critical', 'on_certificate')


class QualityError(Exception):
    pass


def _d(v, field='value'):
    if v in (None, ''):
        return None
    try:
        return v if isinstance(v, Decimal) else Decimal(str(v))
    except (InvalidOperation, ValueError):
        raise QualityError(f"{field}: '{v}' is not a number.")


def _q(v):
    return _d(v) or ZERO


def _fmt(v):
    return f"{Decimal(v).normalize():f}"


def _ref(obj, no):
    return {'type': obj.__class__.__name__.upper(), 'id': obj.pk, 'no': no}


# ───────────────────────────── plans and lots
def active_plan(tenant, item, stage):
    return InspectionPlan.objects.filter(tenant=tenant, item=item, stage=stage, is_active=True).first()


def create_lot(tenant, *, item, stage, origin, quantity, user=None, unit='', stock_factor=1, batch=None, warehouse=None,
               destination=None, grn_item=None, receipt=None, work_order=None, vendor=None, source_ref='', customer_ref='',
               due_on=None):
    qty = _q(quantity)
    if qty <= 0:
        raise QualityError("The quantity to inspect must be more than zero.")
    plan = active_plan(tenant, item, stage)
    lot = InspectionLot.objects.create(
        tenant=tenant, lot_no=stock.next_doc_no(tenant, 'QL', InspectionLot, 'lot_no'), stage=stage, origin=origin,
        item=item, batch=batch, quantity=qty, unit=unit or (item.unit.symbol if item.unit_id else ''),
        stock_factor=stock_factor, sample_size=plan.sample_size(qty) if plan else qty, plan=plan, warehouse=warehouse,
        destination=destination, grn_item=grn_item, receipt=receipt, work_order=work_order, vendor=vendor,
        source_ref=source_ref[:80], customer_ref=(customer_ref or '')[:80],
        due_on=due_on or timezone.localdate() + timedelta(days=2), created_by=user)
    if plan:
        LotResult.objects.bulk_create([LotResult(lot=lot, **{f: getattr(c, f) for f in CHAR_FIELDS})
                                       for c in plan.characteristics.all()])
    return lot


def on_grn_submitted(grn, user=None):
    """Called by apps.purchase when a GRN goes to quarantine: one incoming lot per stocked line."""
    from apps.purchase.services import _conv
    hold = stock.default_warehouse(grn.tenant, WarehouseKind.QUARANTINE)
    dest = grn.warehouse or stock.default_warehouse(grn.tenant)
    for gi in grn.items.select_related('item', 'batch'):
        if not gi.item.is_stockable or gi.inspection_lots.exists():
            continue
        create_lot(grn.tenant, item=gi.item, stage=Stage.INCOMING, origin=LotOrigin.GRN, quantity=gi.received_qty,
                   user=user, unit=gi.uom, stock_factor=_conv(gi.item), batch=gi.batch, warehouse=hold, destination=dest,
                   grn_item=gi, vendor=grn.vendor, source_ref=grn.grn_number,
                   due_on=grn.received_date + timedelta(days=2))


def sync_grn(grn, user=None):
    """Called by apps.purchase after a GRN was inspected on the GRN screen: close the lots it decided."""
    for lot in InspectionLot.objects.filter(grn_item__grn=grn, status__in=[LotStatus.OPEN, LotStatus.IN_PROGRESS]):
        gi = lot.grn_item
        _set_decision(lot, gi.accepted_qty, gi.rejected_qty, gi.rejection_reason or 'Decided on the GRN.', user)
        if gi.rejected_qty > 0:
            _raise_ncr(lot, gi.rejected_qty, NCRCategory.MATERIAL, gi.rejection_reason or 'Rejected at incoming inspection.', user)


def final_inspection_required(tenant, item):
    mode = QualitySettings.for_tenant(tenant).final_inspection
    if mode == FinalInspection.OFF:
        return False
    if mode == FinalInspection.ALL:
        return True
    return active_plan(tenant, item, Stage.FINAL) is not None


def on_production_receipt(rc, destination, user=None):
    """Called by apps.production after good pieces were received into quarantine."""
    wo = rc.work_order
    return create_lot(rc.tenant, item=wo.item, stage=Stage.FINAL, origin=LotOrigin.PRODUCTION, quantity=rc.good_qty,
                      user=user, batch=rc.batch, warehouse=stock.default_warehouse(rc.tenant, WarehouseKind.QUARANTINE),
                      destination=destination, receipt=rc, work_order=wo,
                      source_ref=f"{wo.wo_number} / {rc.receipt_number}", customer_ref=wo.sales_order_ref,
                      due_on=rc.receipt_date + timedelta(days=1))


# ───────────────────────────── results
def evaluate(r):
    """PASS / FAIL from what was recorded, or '' while incomplete."""
    if r.kind == CharKind.MEASURE:
        nums = r.numbers()
        if not nums:
            return ''
        lo, hi = r.lower_limit, r.upper_limit
        ok = all((lo is None or n >= lo) and (hi is None or n <= hi) for n in nums)
        return ResultValue.PASS if ok else ResultValue.FAIL
    if r.kind == CharKind.PRESSURE:
        if r.leak_found is None:
            return ''
        ok = not r.leak_found
        if r.test_pressure is not None and r.actual_pressure is not None and r.actual_pressure < r.test_pressure:
            ok = False
        if r.hold_seconds and r.actual_hold_seconds is not None and r.actual_hold_seconds < r.hold_seconds:
            ok = False
        return ResultValue.PASS if ok else ResultValue.FAIL
    if r.kind == CharKind.ATTRIBUTE:
        if r.defects is None:
            return ''
        return ResultValue.PASS if r.defects == 0 else ResultValue.FAIL
    return r.result  # TEXT: chosen by the inspector


@transaction.atomic
def record_result(res, data, user=None):
    """data: readings [..], pieces_checked, defects, actual_pressure, actual_hold_seconds, leak_found, text_value,
    result (TEXT only), instrument, remarks"""
    res = LotResult.objects.select_for_update(of=('self',)).select_related('lot').get(pk=res.pk)
    lot = res.lot
    if lot.status not in (LotStatus.OPEN, LotStatus.IN_PROGRESS):
        raise QualityError(f"{lot.lot_no} is {lot.get_status_display().lower()}.")
    inst = data.get('instrument')
    if inst is not None:
        st = QualitySettings.for_tenant(lot.tenant)
        if not inst.is_active:
            raise QualityError(f"Instrument {inst.code} is not in use.")
        if st.block_overdue_instruments and inst.calibration_status(st.calibration_alert_days) == 'OVERDUE':
            raise QualityError(f"Instrument {inst.code} was due for calibration on {inst.calibration_due_on:%d-%m-%Y}. "
                               "Calibrate it (or use another) before recording results with it.")
    res.instrument = inst
    if res.kind == CharKind.MEASURE:
        readings = data.get('readings') or []
        if isinstance(readings, str):
            readings = [x for x in readings.replace(';', ',').replace('\n', ',').split(',') if x.strip()]
        res.readings = [str(_d(x, res.name)) for x in readings]
    elif res.kind == CharKind.PRESSURE:
        res.actual_pressure = _d(data.get('actual_pressure'), 'Pressure')
        hs = data.get('actual_hold_seconds')
        res.actual_hold_seconds = int(hs) if hs not in (None, '') else None
        lf = data.get('leak_found')
        res.leak_found = None if lf in (None, '') else bool(lf) if not isinstance(lf, str) else lf.lower() in ('true', '1', 'yes')
    elif res.kind == CharKind.ATTRIBUTE:
        res.pieces_checked = _d(data.get('pieces_checked'), 'Pieces checked')
        res.defects = _d(data.get('defects'), 'Defects')
        if res.defects is not None and res.defects < 0:
            raise QualityError("Defects cannot be negative.")
    else:
        res.text_value = (data.get('text_value') or '')[:255]
        rv = data.get('result') or ''
        if rv not in ('', ResultValue.PASS, ResultValue.FAIL):
            raise QualityError("Result must be PASS or FAIL.")
        res.result = rv
    res.remarks = (data.get('remarks') or '')[:255]
    res.result = evaluate(res)
    res.recorded_by, res.recorded_at = user, timezone.now()
    res.save()
    if lot.status == LotStatus.OPEN:
        lot.status = LotStatus.IN_PROGRESS
    lot.inspected_by = lot.inspected_by or user
    lot.save(update_fields=['status', 'inspected_by', 'updated_at'])
    return res


def suggestion(lot):
    rs = list(lot.results.all())
    pending = [r.name for r in rs if not r.result]
    failed = [r.name for r in rs if r.result == ResultValue.FAIL]
    critical = [r.name for r in rs if r.result == ResultValue.FAIL and r.is_critical]
    return {'pending': pending, 'failed': failed, 'critical_failed': critical,
            'suggest': '' if pending else (Decision.REJECTED if critical else Decision.ACCEPTED)}


# ───────────────────────────── usage decision
def _set_decision(lot, acc, rej, remarks, user):
    lot.accepted_qty, lot.rejected_qty = acc, rej
    lot.decision = Decision.ACCEPTED if rej == 0 else Decision.REJECTED if acc == 0 else Decision.PARTIAL
    lot.decision_remarks = remarks
    lot.status = LotStatus.DECIDED
    lot.decided_by, lot.decided_at = user, timezone.now()
    lot.save(update_fields=['accepted_qty', 'rejected_qty', 'decision', 'decision_remarks', 'status', 'decided_by',
                            'decided_at', 'updated_at'])


def _raise_ncr(lot, qty, category, description, user, in_rejected=True):
    return NonConformance.objects.create(
        tenant=lot.tenant, ncr_no=stock.next_doc_no(lot.tenant, 'NCR', NonConformance, 'ncr_no'), lot=lot, stage=lot.stage,
        item=lot.item, batch=lot.batch, quantity=qty,
        stock_quantity=(qty * lot.stock_factor) if (in_rejected and lot.item.is_stockable) else ZERO,
        vendor=lot.vendor, work_order=lot.work_order, category=category or NCRCategory.OTHER,
        description=description, raised_by=user)


@transaction.atomic
def decide(lot, accepted, rejected, *, remarks='', user=None, category=None):
    lot = InspectionLot.objects.select_for_update(of=('self',)).select_related('item', 'grn_item__grn').get(pk=lot.pk)
    if lot.status not in (LotStatus.OPEN, LotStatus.IN_PROGRESS):
        raise QualityError(f"{lot.lot_no} is already {lot.get_status_display().lower()}.")
    acc, rej = _q(accepted), _q(rejected)
    if acc < 0 or rej < 0 or acc + rej != lot.quantity:
        raise QualityError(f"Accepted + rejected must equal the lot quantity ({_fmt(lot.quantity)}).")
    remarks = (remarks or '').strip()
    s = suggestion(lot)
    if s['pending'] and acc > 0:
        raise QualityError(f"Record the results first: {', '.join(s['pending'][:5])}.")
    if s['critical_failed'] and acc > 0 and not remarks:
        raise QualityError(f"Critical checks failed ({', '.join(s['critical_failed'][:3])}). To accept pieces anyway "
                           "(e.g. after 100% sorting), say why in the remarks.")
    if rej > 0 and not remarks:
        raise QualityError("Give the reason for the rejection.")
    _set_decision(lot, acc, rej, remarks, user)
    ref = _ref(lot, lot.lot_no)

    if lot.origin == LotOrigin.GRN and lot.grn_item_id:
        _finish_grn(lot.grn_item.grn, user)
    elif lot.warehouse_id and lot.item.is_stockable:
        dest = lot.destination or stock.default_warehouse(lot.tenant)
        rej_loc = stock.default_warehouse(lot.tenant, WarehouseKind.REJECTED)
        try:
            if acc > 0 and dest.pk != lot.warehouse_id:
                stock.transfer(lot.tenant, lot.item, lot.warehouse, dest, acc * lot.stock_factor, batch=lot.batch, ref=ref,
                               user=user, remarks=f"Accepted at {lot.get_stage_display().lower()} inspection")
            if rej > 0:
                stock.transfer(lot.tenant, lot.item, lot.warehouse, rej_loc, rej * lot.stock_factor, batch=lot.batch,
                               ref=ref, user=user, remarks=f"Rejected at inspection: {remarks}"[:255])
        except stock.StockError as e:
            raise QualityError(str(e))
    if rej > 0:
        moved = lot.origin == LotOrigin.GRN or bool(lot.warehouse_id)
        _raise_ncr(lot, rej, category, remarks, user, in_rejected=moved)
    return lot


def _finish_grn(grn, user):
    """When every lot of a GRN is decided, post the GRN inspection (stock, debit notes, PO status)."""
    from apps.purchase.services import PurchaseError, inspect_grn
    if grn.status != 'QC_PENDING':
        return
    lots = {lot.grn_item_id: lot for lot in InspectionLot.objects.filter(grn_item__grn=grn).exclude(status=LotStatus.CANCELLED)}
    if any(l.status != LotStatus.DECIDED for l in lots.values()):
        return
    results = []
    for gi in grn.items.all():
        lot = lots.get(gi.pk)
        if lot:
            results.append({'id': gi.pk, 'accepted_qty': lot.accepted_qty, 'rejected_qty': lot.rejected_qty,
                            'rejection_reason': lot.decision_remarks[:255]})
        else:   # services / lines without a lot are accepted as received
            results.append({'id': gi.pk, 'accepted_qty': gi.received_qty, 'rejected_qty': 0, 'rejection_reason': ''})
    try:
        inspect_grn(grn, results, user)
    except PurchaseError as e:
        raise QualityError(str(e))


@transaction.atomic
def cancel_lot(lot, user=None):
    if lot.origin != LotOrigin.MANUAL:
        raise QualityError("Lots from GRNs and work orders hold stock in quarantine: decide them instead.")
    if lot.status not in (LotStatus.OPEN, LotStatus.IN_PROGRESS):
        raise QualityError(f"{lot.lot_no} is {lot.get_status_display().lower()}.")
    lot.status = LotStatus.CANCELLED
    lot.save(update_fields=['status', 'updated_at'])
    return lot


# ───────────────────────────── NCR
@transaction.atomic
def set_disposition(ncr, disposition, remarks='', user=None):
    ncr = NonConformance.objects.select_for_update(of=('self',)).select_related('item', 'lot', 'lot__grn_item').get(pk=ncr.pk)
    if ncr.status != NCRStatus.OPEN:
        raise QualityError(f"{ncr.ncr_no} already has a disposition.")
    if disposition not in Disposition.values:
        raise QualityError("Choose the disposition.")
    if ncr.lot_id and ncr.lot.grn_item_id and ncr.lot.grn_item.grn.status == 'QC_PENDING':
        raise QualityError("The other lines of this GRN are still being inspected; the rejected goods reach the "
                           "rejected location once the whole GRN is decided.")
    ref = _ref(ncr, ncr.ncr_no)
    rej_loc = stock.default_warehouse(ncr.tenant, WarehouseKind.REJECTED)
    qty = ncr.stock_quantity
    try:
        if disposition == Disposition.SCRAP and qty > 0:
            stock.issue(ncr.tenant, ncr.item, rej_loc, qty, batch=ncr.batch, mtype=MovementType.SCRAP, ref=ref, user=user,
                        remarks=f"Scrapped on {ncr.ncr_no}")
        elif disposition == Disposition.USE_AS_IS and qty > 0:
            if not (remarks or '').strip():
                raise QualityError("A concession needs the approval / reason in the remarks.")
            dest = (ncr.lot.destination if ncr.lot_id and ncr.lot.destination_id else stock.default_warehouse(ncr.tenant))
            stock.transfer(ncr.tenant, ncr.item, rej_loc, dest, qty, batch=ncr.batch, ref=ref, user=user,
                           remarks=f"Used as is (concession) on {ncr.ncr_no}")
        elif disposition == Disposition.RETURN_TO_VENDOR:
            gi = ncr.lot.grn_item if ncr.lot_id else None
            if not gi:
                raise QualityError("Only material from a GRN can be returned to the vendor.")
            from apps.purchase.models import VendorDebitNote
            from apps.purchase.services import PurchaseError, return_rejected_goods
            note = VendorDebitNote.objects.filter(grn_item=gi, goods_returned=False).exclude(status='CANCELLED').first()
            if note:
                try:
                    return_rejected_goods(note, user)
                except PurchaseError as e:
                    raise QualityError(str(e))
    except stock.StockError as e:
        raise QualityError(str(e))
    ncr.disposition, ncr.disposition_remarks = disposition, (remarks or '').strip()
    ncr.status = NCRStatus.DISPOSITIONED
    ncr.dispositioned_by, ncr.dispositioned_at = user, timezone.now()
    ncr.save()
    return ncr


@transaction.atomic
def close_ncr(ncr, *, root_cause, corrective_action, preventive_action='', user=None):
    if ncr.status != NCRStatus.DISPOSITIONED:
        raise QualityError("Decide what happens to the material (disposition) before closing the NCR.")
    if not (root_cause or '').strip() or not (corrective_action or '').strip():
        raise QualityError("Root cause and corrective action are needed to close an NCR.")
    ncr.root_cause, ncr.corrective_action = root_cause.strip(), corrective_action.strip()
    ncr.preventive_action = (preventive_action or '').strip()
    ncr.status = NCRStatus.CLOSED
    ncr.closed_by, ncr.closed_at = user, timezone.now()
    ncr.save()
    return ncr


# ───────────────────────────── certificates
def certified_qty(lot, exclude=None):
    qs = CertificateLine.objects.filter(lot=lot).exclude(certificate__status=CertStatus.REVOKED)
    if exclude is not None:
        qs = qs.exclude(certificate=exclude)
    return qs.aggregate(q=Sum('quantity'))['q'] or ZERO


def certifiable_lots(tenant, item=None, customer_ref=None):
    qs = (InspectionLot.objects.filter(tenant=tenant, status=LotStatus.DECIDED, accepted_qty__gt=0,
                                       stage__in=[Stage.FINAL, Stage.IN_PROCESS])
          .select_related('item', 'batch', 'work_order').order_by('-decided_at'))
    if item:
        qs = qs.filter(item_id=item)
    if customer_ref:
        qs = qs.filter(customer_ref__icontains=customer_ref)
    out = []
    for lot in qs[:300]:
        left = lot.accepted_qty - certified_qty(lot)
        if left > 0:
            out.append((lot, left))
    return out


def _check_lines(cert, lines):
    if not lines:
        raise QualityError("Add at least one inspected lot.")
    for l in lines:
        lot, qty = l['lot'], _q(l['quantity'])
        if lot.tenant_id != cert.tenant_id:
            raise QualityError("Lot not found.")
        if lot.status != LotStatus.DECIDED or lot.accepted_qty <= 0:
            raise QualityError(f"{lot.lot_no}: only lots with accepted pieces can be certified.")
        left = lot.accepted_qty - certified_qty(lot, exclude=None if cert._state.adding else cert)
        if qty <= 0 or qty > left:
            raise QualityError(f"{lot.lot_no}: {_fmt(left)} accepted pieces are not yet on another certificate.")


@transaction.atomic
def save_certificate(cert, fields, lines, user=None):
    """Create (cert unsaved) or edit a draft. lines: [{lot, quantity, description, serial_nos}]."""
    if not cert._state.adding and cert.status != CertStatus.DRAFT:
        raise QualityError("Only draft certificates can be changed; revoke and reissue an issued one.")
    for k in ('cert_type', 'customer_name', 'customer_po_ref', 'sales_order_ref', 'standard_ref', 'issue_date', 'remarks',
              'signatory_name', 'signatory_designation'):
        if k in fields and fields[k] is not None:
            setattr(cert, k, fields[k])
    if cert._state.adding:
        cert.cert_no = stock.next_doc_no(cert.tenant, 'TC', Certificate, 'cert_no')
        cert.created_by = user
    if lines is not None:
        _check_lines(cert, lines)
    cert.save()
    if lines is not None:
        cert.lines.all().delete()
        for i, l in enumerate(lines, start=1):
            lot = l['lot']
            CertificateLine.objects.create(certificate=cert, sequence=i * 10, lot=lot, item=lot.item, batch=lot.batch,
                                           quantity=_q(l['quantity']), description=(l.get('description') or lot.item.name)[:255],
                                           serial_nos=l.get('serial_nos') or '')
    return cert


@transaction.atomic
def issue_certificate(cert, user=None):
    cert = Certificate.objects.select_for_update().get(pk=cert.pk)
    if cert.status != CertStatus.DRAFT:
        raise QualityError("Only a draft can be issued.")
    lines = list(cert.lines.select_related('lot'))
    _check_lines(cert, [{'lot': l.lot, 'quantity': l.quantity} for l in lines])
    if not cert.customer_name.strip():
        raise QualityError("Enter the customer.")
    for l in lines:
        rs = [r for r in l.lot.results.all() if r.on_certificate]
        if cert.cert_type == CertType.HYDRO and not any(r.kind == CharKind.PRESSURE and r.result == ResultValue.PASS for r in rs):
            raise QualityError(f"{l.lot.lot_no}: no passed pressure test is recorded for a hydro test certificate.")
        if cert.cert_type in (CertType.EN10204_31, CertType.EN10204_22) and not any(r.result for r in rs):
            raise QualityError(f"{l.lot.lot_no}: no test results to report on an EN 10204 certificate.")
    st = QualitySettings.for_tenant(cert.tenant)
    cert.signatory_name = cert.signatory_name or st.authorised_signatory or (user.get_full_name() if user else '')
    cert.signatory_designation = cert.signatory_designation or st.signatory_designation
    cert.status, cert.issued_by, cert.issued_at = CertStatus.ISSUED, user, timezone.now()
    cert.save()
    return cert


@transaction.atomic
def revoke_certificate(cert, reason, user=None):
    if cert.status != CertStatus.ISSUED:
        raise QualityError("Only an issued certificate can be revoked.")
    if not (reason or '').strip():
        raise QualityError("Give the reason for revoking it.")
    cert.status, cert.revoked_reason = CertStatus.REVOKED, reason.strip()[:255]
    cert.revoked_by, cert.revoked_at = user, timezone.now()
    cert.save()
    return cert


@transaction.atomic
def reissue(cert, user=None):
    """A new draft copying a revoked certificate (the old one stays on record as revoked)."""
    if cert.status != CertStatus.REVOKED:
        raise QualityError("Revoke the certificate first, then reissue it.")
    new = Certificate(tenant=cert.tenant, replaces=cert)
    fields = {k: getattr(cert, k) for k in ('cert_type', 'customer_name', 'customer_po_ref', 'sales_order_ref',
                                            'standard_ref', 'remarks')}
    fields['issue_date'] = timezone.localdate()
    lines = [{'lot': l.lot, 'quantity': l.quantity, 'description': l.description, 'serial_nos': l.serial_nos}
             for l in cert.lines.select_related('lot')]
    return save_certificate(new, fields, lines, user)


# ───────────────────────────── traceability
def traceability(batch):
    """Bought-in batches (heat no., MTC, supplier) that went into this batch, following production batches down."""
    if batch is None:
        return []
    seen, out, todo = set(), [], [batch]
    while todo:
        b = todo.pop()
        if b.pk in seen:
            continue
        seen.add(b.pk)
        parents = list(b.parents.select_related('item', 'supplier'))
        if b.source != BatchSource.PRODUCTION and (b.heat_no or b.mtc_ref or b is not batch):
            out.append({'part_no': b.item.part_no, 'item_name': b.item.name, 'batch_no': b.batch_no, 'heat_no': b.heat_no,
                        'mtc_ref': b.mtc_ref, 'supplier': b.supplier.name if b.supplier_id else '',
                        'has_mtc_file': bool(b.mtc_file)})
        todo.extend(parents)
    return sorted(out, key=lambda r: (r['part_no'], r['heat_no']))
