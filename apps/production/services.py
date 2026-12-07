"""
Work-order postings. Each public function is one transaction; stock moves only through apps.stock.services.

    create_work_order / resize_draft / set_operation / release / cancel
    shortage(wo) / create_child_orders(wo)
    issue_material / return_material          stores ⇄ WIP, batch by batch
    log_production                            shift log on an in-house operation
    receive_output                            finished pieces in; material consumed from WIP (standard per piece)
    create_job_work_order                     outside step of the routing → job-work order (apps.jobwork)
    on_job_work_challan / on_job_work_receipt hooks called by apps.jobwork
    close_work_order                          leftover WIP material written off; cost card frozen
    cost_card(wo)                             standard vs actual, material usage and yield
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.engineering.models import BOM, BOMStatus, ManufacturingSettings, OperationMode
from apps.engineering.services import item_unit_cost
from apps.stock import services as stock
from apps.stock.models import BatchSource, MovementType, StockBalance, WarehouseKind

from .models import (MaterialMovement, MaterialMovementLine, MovementKind, OpMode, ProductionLog, ProductionReceipt,
                     WOMaterial, WOMaterialBatch, WOOperation, WOStatus, WorkOrder)

Q2, Q3, Q4, Q6 = Decimal('0.01'), Decimal('0.001'), Decimal('0.0001'), Decimal('0.000001')
ZERO = Decimal(0)


class ProductionError(Exception):
    pass


def _d(v):
    if v in (None, ''):
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _ref(obj, no):
    return {'type': obj.__class__.__name__.upper(), 'id': obj.pk, 'no': no}


def wip_location(tenant):
    return stock.default_warehouse(tenant, WarehouseKind.WIP)


# ───────────────────────────── create / plan
def active_bom(tenant, item):
    return BOM.objects.filter(tenant=tenant, item=item, status=BOMStatus.ACTIVE).first()


@transaction.atomic
def create_work_order(tenant, item, quantity, user=None, **fields):
    quantity = _d(quantity)
    if quantity <= 0:
        raise ProductionError("Quantity must be more than zero.")
    if not item.is_manufactured:
        raise ProductionError(f"{item.part_no} is not a manufactured item.")
    bom = active_bom(tenant, item)
    if not bom:
        raise ProductionError(f"{item.part_no} has no active BOM. Activate a BOM revision first.")
    oh = ManufacturingSettings.for_tenant(tenant).overhead_percent
    wo = WorkOrder.objects.create(
        tenant=tenant, wo_number=stock.next_doc_no(tenant, 'WO', WorkOrder, 'wo_number'), item=item, bom=bom,
        quantity=quantity, created_by=user,
        issue_from=fields.get('issue_from') or stock.default_warehouse(tenant),
        output_to=fields.get('output_to') or stock.default_warehouse(
            tenant, WarehouseKind.FINISHED if item.item_type == 'FINISHED' else WarehouseKind.STORES),
        **{k: v for k, v in fields.items() if k in ('priority', 'planned_start', 'planned_end', 'parent', 'sales_order_ref', 'remarks')})
    bq = _d(bom.quantity) or Decimal(1)
    memo = {}
    for line in bom.lines.select_related('component'):
        per = (_d(line.quantity) / bq).quantize(Q6)
        unit, _ = item_unit_cost(line.component, oh, memo, set())
        WOMaterial.objects.create(work_order=wo, sequence=line.sequence, item=line.component, qty_per_piece=per,
                                  scrap_percent=line.scrap_percent, std_rate=_d(unit).quantize(Q4),
                                  required_qty=_required(quantity, per, line.scrap_percent))
    for op in bom.operations.select_related('work_centre'):
        WOOperation.objects.create(
            work_order=wo, bom_operation=op, sequence=op.sequence, name=op.name, process_type=op.process_type,
            mode=OpMode.JOB_WORK if op.mode == OperationMode.JOB_WORK else OpMode.IN_HOUSE,
            can_outsource=op.mode == OperationMode.EITHER, work_centre=op.work_centre,
            std_minutes_per_piece=op.std_minutes_per_piece,
            hourly_rate=op.work_centre.hourly_rate if op.work_centre_id else 0,
            vendor=op.default_vendor, job_work_rate=op.job_work_rate, instructions=op.instructions)
    return wo


def _required(qty, per, scrap):
    return (qty * per * (1 + _d(scrap) / 100)).quantize(Q3, ROUND_HALF_UP)


@transaction.atomic
def resize_draft(wo, quantity):
    if wo.status != WOStatus.DRAFT:
        raise ProductionError("Quantity can only be changed while the work order is a draft.")
    quantity = _d(quantity)
    if quantity <= 0:
        raise ProductionError("Quantity must be more than zero.")
    wo.quantity = quantity
    wo.save(update_fields=['quantity', 'updated_at'])
    for m in wo.materials.all():
        m.required_qty = _required(quantity, m.qty_per_piece, m.scrap_percent)
        m.save(update_fields=['required_qty'])
    return wo


@transaction.atomic
def set_operation(op, *, mode=None, vendor=None, job_work_rate=None, work_centre=None, std_minutes_per_piece=None):
    wo = op.work_order
    if wo.status not in (WOStatus.DRAFT, WOStatus.RELEASED):
        raise ProductionError("Operations can be changed only before production starts.")
    if op.logs.exists() or op.job_work_orders.exists():
        raise ProductionError("This step already has work recorded against it.")
    if mode is not None and mode != op.mode:
        if not op.can_outsource:
            raise ProductionError(f"Op {op.sequence} is fixed as {op.get_mode_display().lower()} in the BOM.")
        op.mode = mode
    if vendor is not None:
        op.vendor = vendor
    if job_work_rate is not None:
        op.job_work_rate = _d(job_work_rate)
    if work_centre is not None:
        op.work_centre = work_centre
        op.hourly_rate = work_centre.hourly_rate
    if std_minutes_per_piece is not None:
        op.std_minutes_per_piece = _d(std_minutes_per_piece)
    op.save()
    if wo.status == WOStatus.RELEASED:
        validate_routing(wo)
    return op


def routing_shape(wo):
    """('none'|'in_house'|'trailing_jw'|'all_jw', ops) — see the module docstring of models.py."""
    ops = list(wo.operations.all())
    if not ops:
        return 'none', ops
    modes = [o.mode for o in ops]
    if all(m == OpMode.JOB_WORK for m in modes):
        return 'all_jw', ops
    if all(m == OpMode.IN_HOUSE for m in modes):
        return 'in_house', ops
    first_jw = modes.index(OpMode.JOB_WORK)
    if all(m == OpMode.JOB_WORK for m in modes[first_jw:]):
        return 'trailing_jw', ops
    return 'invalid', ops


def validate_routing(wo):
    shape, ops = routing_shape(wo)
    if shape == 'invalid':
        bad = [o for i, o in enumerate(ops) if o.mode == OpMode.JOB_WORK and any(x.mode == OpMode.IN_HOUSE for x in ops[i + 1:])]
        raise ProductionError(
            f"Op {bad[0].sequence} ({bad[0].name}) is job work with in-house steps after it. Do it in-house on this order, "
            "or make the stage before it a semi-finished item with its own BOM.")
    for o in ops:
        if o.mode == OpMode.JOB_WORK and not o.vendor_id:
            raise ProductionError(f"Op {o.sequence} ({o.name}) is job work: choose the job worker.")
    if shape == 'all_jw' and not main_material(wo):
        raise ProductionError("A fully outsourced order needs a stocked material to send.")
    return shape


def main_material(wo):
    """The material that goes out for job work (largest quantity per piece among stocked materials)."""
    mats = [m for m in wo.materials.select_related('item') if m.item.is_stockable]
    return max(mats, key=lambda m: m.qty_per_piece, default=None)


@transaction.atomic
def release(wo, user=None):
    if wo.status != WOStatus.DRAFT:
        raise ProductionError("Only draft work orders can be released.")
    validate_routing(wo)
    wo.status = WOStatus.RELEASED
    wo.released_by, wo.released_at = user, timezone.now()
    wo.save(update_fields=['status', 'released_by', 'released_at', 'updated_at'])
    return wo


@transaction.atomic
def cancel(wo):
    if wo.status not in (WOStatus.DRAFT, WOStatus.RELEASED):
        raise ProductionError("Only draft or released work orders without any postings can be cancelled.")
    if wo.material_movements.exists() or wo.logs.exists() or wo.job_work_orders.exclude(status='CANCELLED').exists():
        raise ProductionError("Material or work has been posted. Return the material and close the order instead.")
    wo.status = WOStatus.CANCELLED
    wo.save(update_fields=['status', 'updated_at'])
    return wo


def available_in_stores(tenant, item):
    return (StockBalance.objects.filter(tenant=tenant, item=item, warehouse__kind=WarehouseKind.STORES)
            .aggregate(q=Sum('quantity'))['q'] or ZERO)


def shortage(wo):
    rows = []
    for m in wo.materials.select_related('item'):
        if not m.item.is_stockable:
            continue
        avail = available_in_stores(wo.tenant, m.item)
        need = m.to_issue
        short = max(need - avail, ZERO)
        open_child = (WorkOrder.objects.filter(tenant=wo.tenant, parent=wo, item=m.item)
                      .exclude(status__in=[WOStatus.CANCELLED, WOStatus.CLOSED]).aggregate(q=Sum('quantity'))['q'] or ZERO)
        can_make = m.item.is_manufactured and active_bom(wo.tenant, m.item) is not None
        rows.append({'material_id': m.pk, 'item_id': str(m.item_id), 'part_no': m.item.part_no, 'name': m.item.name,
                     'item_type': m.item.item_type, 'required': m.required_qty, 'issued': m.issued_qty, 'to_issue': need,
                     'available': avail, 'short': short, 'can_make': can_make, 'child_orders_qty': open_child,
                     'action': ('make' if can_make else 'buy') if short > 0 else ''})
    return rows


@transaction.atomic
def create_child_orders(wo, user=None):
    """Draft work orders for every manufactured material that is short (net of open child orders)."""
    made = []
    for r in shortage(wo):
        qty = r['short'] - r['child_orders_qty']
        if r['can_make'] and qty > 0:
            from apps.products.models import Product
            item = Product.objects.get(pk=r['item_id'])
            made.append(create_work_order(wo.tenant, item, qty.quantize(Q3), user, parent=wo, priority=wo.priority,
                                          planned_end=wo.planned_start, sales_order_ref=wo.sales_order_ref,
                                          remarks=f"For {wo.wo_number}"))
    return made


def _mark_in_progress(wo):
    if wo.status == WOStatus.RELEASED:
        wo.status = WOStatus.IN_PROGRESS
        wo.save(update_fields=['status', 'updated_at'])


def _require_active(wo):
    if wo.status not in (WOStatus.RELEASED, WOStatus.IN_PROGRESS, WOStatus.COMPLETED):
        raise ProductionError(f"{wo.wo_number} is {wo.get_status_display().lower()}: release it first." if wo.status == WOStatus.DRAFT
                              else f"{wo.wo_number} is {wo.get_status_display().lower()}.")


# ───────────────────────────── material
@transaction.atomic
def issue_material(wo, lines, *, warehouse=None, user=None, posted_on=None, remarks=''):
    """lines: [{material (WOMaterial), batch (optional), quantity}]. Stores → WIP."""
    wo = WorkOrder.objects.select_for_update().get(pk=wo.pk)
    _require_active(wo)
    src = warehouse or wo.issue_from or stock.default_warehouse(wo.tenant)
    wip = wip_location(wo.tenant)
    lines = [l for l in lines if _d(l.get('quantity')) > 0]
    if not lines:
        raise ProductionError("Enter the quantity to issue.")
    mv = MaterialMovement.objects.create(tenant=wo.tenant, doc_no=stock.next_doc_no(wo.tenant, 'MI', MaterialMovement),
                                         work_order=wo, kind=MovementKind.ISSUE, warehouse=src,
                                         posted_on=posted_on or timezone.localdate(), remarks=remarks, created_by=user)
    for l in lines:
        m = WOMaterial.objects.select_for_update().get(pk=l['material'].pk)
        if m.work_order_id != wo.pk:
            raise ProductionError("Material belongs to another work order.")
        qty, batch = _d(l['quantity']), l.get('batch')
        try:
            out, _ = stock.transfer(wo.tenant, m.item, src, wip, qty, batch=batch, mtype=MovementType.ISSUE,
                                    ref=_ref(mv, mv.doc_no), user=user, remarks=f"Issued to {wo.wo_number}")
        except stock.StockError as e:
            raise ProductionError(str(e))
        MaterialMovementLine.objects.create(movement=mv, material=m, batch=batch, quantity=qty, rate=out.rate)
        m.issued_qty += qty
        m.save(update_fields=['issued_qty'])
        mb, _ = WOMaterialBatch.objects.get_or_create(material=m, batch=batch)
        mb.issued_qty += qty
        mb.save(update_fields=['issued_qty'])
    _mark_in_progress(wo)
    return mv


def at_job_worker(wo, material):
    """Pieces of this material sent to job workers on this order and not yet back."""
    from apps.jobwork.models import ChallanLine, ChallanStatus
    lines = ChallanLine.objects.filter(challan__order__work_order=wo, item=material.item,
                                       challan__status__in=[ChallanStatus.OPEN, ChallanStatus.PARTIAL])
    return sum((l.pending for l in lines), ZERO)


@transaction.atomic
def return_material(wo, lines, *, warehouse=None, user=None, posted_on=None, remarks=''):
    """lines: [{material, batch, quantity}]. WIP → stores (unused material)."""
    wo = WorkOrder.objects.select_for_update().get(pk=wo.pk)
    if wo.status in (WOStatus.CLOSED, WOStatus.CANCELLED, WOStatus.DRAFT):
        raise ProductionError(f"{wo.wo_number} is {wo.get_status_display().lower()}.")
    dst = warehouse or wo.issue_from or stock.default_warehouse(wo.tenant)
    wip = wip_location(wo.tenant)
    lines = [l for l in lines if _d(l.get('quantity')) > 0]
    if not lines:
        raise ProductionError("Enter the quantity to return.")
    mv = MaterialMovement.objects.create(tenant=wo.tenant, doc_no=stock.next_doc_no(wo.tenant, 'MR', MaterialMovement),
                                         work_order=wo, kind=MovementKind.RETURN, warehouse=dst,
                                         posted_on=posted_on or timezone.localdate(), remarks=remarks, created_by=user)
    for l in lines:
        m = WOMaterial.objects.select_for_update().get(pk=l['material'].pk)
        qty, batch = _d(l['quantity']), l.get('batch')
        mb = WOMaterialBatch.objects.select_for_update().filter(material=m, batch=batch).first()
        if mb is None or qty > mb.in_wip:
            raise ProductionError(f"{m.item.part_no}{' / ' + batch.batch_no if batch else ''}: only "
                                  f"{(mb.in_wip if mb else ZERO).normalize():f} of this order is in WIP.")
        try:
            out, _ = stock.transfer(wo.tenant, m.item, wip, dst, qty, batch=batch, mtype=MovementType.RETURN,
                                    ref=_ref(mv, mv.doc_no), user=user, remarks=f"Returned from {wo.wo_number}")
        except stock.StockError as e:
            raise ProductionError(str(e))
        MaterialMovementLine.objects.create(movement=mv, material=m, batch=batch, quantity=qty, rate=out.rate)
        m.returned_qty += qty
        m.save(update_fields=['returned_qty'])
        mb.returned_qty += qty
        mb.save(update_fields=['returned_qty'])
    return mv


def _consume(wo, m, qty, ref, user, remarks):
    """Take `qty` of material m out of WIP for this order, oldest batch first. Returns (value, [batches])."""
    wip = wip_location(wo.tenant)
    left, value, used = qty, ZERO, []
    for mb in WOMaterialBatch.objects.select_for_update().filter(material=m).order_by('first_issued_at', 'id'):
        if left <= 0:
            break
        take = min(left, mb.in_wip)
        if take <= 0:
            continue
        try:
            mv = stock.issue(wo.tenant, m.item, wip, take, batch=mb.batch, mtype=MovementType.PRODUCTION, ref=ref,
                             user=user, remarks=remarks)
        except stock.StockError as e:
            raise ProductionError(f"{e} (some of this order's {m.item.part_no} may be at a job worker).")
        value += -mv.value
        mb.consumed_qty += take
        mb.save(update_fields=['consumed_qty'])
        if mb.batch_id:
            used.append((mb.batch, take))
        left -= take
    if left > 0:
        raise ProductionError(f"Issue more {m.item.part_no}: {qty.normalize():f} needed, only "
                              f"{(qty - left).normalize():f} of this order is in WIP.")
    m.consumed_qty += qty
    m.consumed_value += value
    m.save(update_fields=['consumed_qty', 'consumed_value'])
    return value, used


# ───────────────────────────── shop floor
def in_house_ops(wo):
    return [o for o in wo.operations.all() if o.mode == OpMode.IN_HOUSE]


def _op_limit(wo, op):
    """How many pieces may have passed this in-house step: what the previous in-house step passed."""
    ops = in_house_ops(wo)
    i = [o.pk for o in ops].index(op.pk)
    return wo.quantity if i == 0 else ops[i - 1].good_qty


@transaction.atomic
def log_production(op, data, user=None):
    """data: log_date, shift, operator, work_centre, minutes, good_qty, reject_qty, reject_reason, remarks"""
    op = WOOperation.objects.select_for_update(of=('self',)).select_related('work_order', 'work_centre').get(pk=op.pk)
    wo = op.work_order
    _require_active(wo)
    if op.mode != OpMode.IN_HOUSE:
        raise ProductionError(f"Op {op.sequence} is done by a job worker: record it through job work.")
    good, rej, mins = _d(data.get('good_qty')), _d(data.get('reject_qty')), _d(data.get('minutes'))
    if min(good, rej, mins) < 0:
        raise ProductionError("Numbers cannot be negative.")
    if good == 0 and rej == 0 and mins == 0:
        raise ProductionError("Enter pieces made or time spent.")
    if rej > 0 and not (data.get('reject_reason') or '').strip():
        raise ProductionError("Give a reason for the rejected pieces.")
    limit = _op_limit(wo, op)
    if op.good_qty + op.reject_qty + good + rej > limit:
        raise ProductionError(f"Op {op.sequence}: only {(limit - op.good_qty - op.reject_qty).normalize():f} more pieces "
                              f"can pass this step ({'order quantity' if limit == wo.quantity else 'passed by the previous step'}).")
    wc = data.get('work_centre') or op.work_centre
    rate = _d(wc.hourly_rate) if wc else _d(op.hourly_rate)
    log = ProductionLog.objects.create(
        tenant=wo.tenant, operation=op, work_order=wo, log_date=data.get('log_date') or timezone.localdate(),
        shift=data.get('shift') or 'GENERAL', operator=data.get('operator'), work_centre=wc, minutes=mins,
        good_qty=good, reject_qty=rej, reject_reason=(data.get('reject_reason') or '')[:255],
        remarks=(data.get('remarks') or '')[:255], created_by=user)
    op.good_qty += good
    op.reject_qty += rej
    op.actual_minutes += mins
    op.actual_cost += (mins / 60 * rate).quantize(Q2, ROUND_HALF_UP)
    op.save(update_fields=['good_qty', 'reject_qty', 'actual_minutes', 'actual_cost'])
    _mark_in_progress(wo)
    return log


@transaction.atomic
def delete_log(log):
    """Undo a shift log entered by mistake (only if later steps still have room)."""
    op = WOOperation.objects.select_for_update().get(pk=log.operation_id)
    wo = op.work_order
    if wo.status in (WOStatus.CLOSED, WOStatus.CANCELLED):
        raise ProductionError("The work order is closed.")
    ops = in_house_ops(wo)
    i = [o.pk for o in ops].index(op.pk)
    nxt = ops[i + 1] if i + 1 < len(ops) else None
    passed_on = (nxt.good_qty + nxt.reject_qty) if nxt else received_from_last_op(wo)
    if op.good_qty - log.good_qty < passed_on:
        raise ProductionError("Later steps already used these pieces; correct those first.")
    rate = _d(log.work_centre.hourly_rate) if log.work_centre_id else _d(op.hourly_rate)
    op.good_qty -= log.good_qty
    op.reject_qty -= log.reject_qty
    op.actual_minutes -= log.minutes
    op.actual_cost -= (log.minutes / 60 * rate).quantize(Q2, ROUND_HALF_UP)
    op.save(update_fields=['good_qty', 'reject_qty', 'actual_minutes', 'actual_cost'])
    log.delete()


def received_from_last_op(wo):
    agg = wo.receipts.aggregate(g=Sum('good_qty'), s=Sum('scrap_qty'))
    return (agg['g'] or ZERO) + (agg['s'] or ZERO)


@transaction.atomic
def receive_output(wo, data, user=None):
    """
    data: receipt_date, good_qty, scrap_qty, scrap_reason, warehouse, batch_no, remarks
    Consumes material from WIP at the BOM quantity per piece (good + scrap) and brings in the good pieces at
    material value + standard in-house conversion + overhead.
    """
    wo = WorkOrder.objects.select_for_update().get(pk=wo.pk)
    _require_active(wo)
    shape, ops = routing_shape(wo)
    if shape == 'all_jw':
        raise ProductionError("This order is made entirely by job workers: finished pieces come in through job-work receipts.")
    good, scrap = _d(data.get('good_qty')), _d(data.get('scrap_qty'))
    if good < 0 or scrap < 0 or good + scrap <= 0:
        raise ProductionError("Enter the good pieces (and any rejected at final inspection).")
    if scrap > 0 and not (data.get('scrap_reason') or '').strip():
        raise ProductionError("Give a reason for the rejected pieces.")
    ih = in_house_ops(wo)
    done_before = received_from_last_op(wo)
    if ih:
        avail = ih[-1].good_qty - done_before
        if good + scrap > avail:
            raise ProductionError(f"Only {avail.normalize():f} pieces have passed the last in-house step "
                                  f"(op {ih[-1].sequence} {ih[-1].name}). Log production first.")
    elif done_before + good + scrap > wo.quantity * Decimal('1.10'):
        raise ProductionError("That is more than the order quantity.")

    if shape == 'trailing_jw':
        wh = wip_location(wo.tenant)              # waits in WIP for the outside step (e.g. painting)
    else:
        wh = data.get('warehouse') or wo.output_to or stock.default_warehouse(wo.tenant)
    qc_destination = None
    if shape != 'trailing_jw' and good > 0:
        from apps.quality.services import final_inspection_required
        if final_inspection_required(wo.tenant, wo.item):   # wait in quarantine; the QC decision moves them on
            qc_destination, wh = wh, stock.default_warehouse(wo.tenant, WarehouseKind.QUARANTINE)
    rc = ProductionReceipt.objects.create(
        tenant=wo.tenant, receipt_number=stock.next_doc_no(wo.tenant, 'PR', ProductionReceipt, 'receipt_number'),
        work_order=wo, receipt_date=data.get('receipt_date') or timezone.localdate(), good_qty=good, scrap_qty=scrap,
        scrap_reason=(data.get('scrap_reason') or '')[:255], warehouse=wh, remarks=(data.get('remarks') or '')[:255],
        created_by=user)
    ref = _ref(rc, rc.receipt_number)
    pieces = good + scrap
    material = bought = ZERO
    used_batches, main = [], main_material(wo)
    main_heats = set()
    for m in wo.materials.select_related('item'):
        if not m.item.is_stockable:
            continue
        need = (m.qty_per_piece * pieces).quantize(Q3, ROUND_HALF_UP)
        if need <= 0:
            continue
        val, used = _consume(wo, m, need, ref, user, f"Used in {wo.wo_number} ({rc.receipt_number})")
        material += val
        if not m.item.is_manufactured:
            bought += val
        used_batches += [b for b, _ in used]
        if main and m.pk == main.pk:
            main_heats |= {b.heat_no or b.batch_no for b, _ in used}
    conversion = sum((o.std_cost_per_piece for o in ih), ZERO) * pieces
    oh = _d(ManufacturingSettings.for_tenant(wo.tenant).overhead_percent) / 100
    overhead = (bought + conversion) * oh
    total = material + conversion + overhead
    batch = None
    if good > 0:
        unit = (total / good).quantize(Q4, ROUND_HALF_UP)
        if wo.item.tracking == 'BATCH':
            bno = (data.get('batch_no') or '').strip() or f"{wo.wo_number}-{wo.receipts.count():02d}"
            batch = stock.get_or_create_batch(wo.tenant, wo.item, bno,
                                              heat_no=next(iter(main_heats)) if len(main_heats) == 1 else '',
                                              source=BatchSource.PRODUCTION, received_on=rc.receipt_date)
            if used_batches:
                batch.parents.add(*{b.pk for b in used_batches})
        try:
            stock.receive(wo.tenant, wo.item, wh, good, unit, batch=batch, mtype=MovementType.PRODUCTION, ref=ref,
                          user=user, remarks=f"Made on {wo.wo_number}")
        except stock.StockError as e:
            raise ProductionError(str(e))
    else:
        unit = ZERO
    rc.batch, rc.unit_cost = batch, unit
    rc.material_value, rc.conversion_value, rc.overhead_value = material.quantize(Q2), conversion.quantize(Q2), overhead.quantize(Q2)
    rc.save(update_fields=['batch', 'unit_cost', 'material_value', 'conversion_value', 'overhead_value'])
    if qc_destination is not None:
        from apps.quality.services import on_production_receipt
        on_production_receipt(rc, qc_destination, user)
    refresh_progress(wo)
    return rc


# ───────────────────────────── job work steps
@transaction.atomic
def create_job_work_order(op, *, quantity=None, vendor=None, rate=None, expected_return_date=None, user=None):
    from apps.jobwork.models import JobWorkOrder, JobWorkSettings
    from apps.jobwork.services import next_jwo_number
    op = WOOperation.objects.select_related('work_order', 'process_type').get(pk=op.pk)
    wo = op.work_order
    _require_active(wo)
    if op.mode != OpMode.JOB_WORK:
        raise ProductionError(f"Op {op.sequence} is in-house.")
    shape, ops = routing_shape(wo)
    jw_ops = [o for o in ops if o.mode == OpMode.JOB_WORK]
    if shape == 'all_jw' and op.pk == jw_ops[0].pk:
        m = main_material(wo)
        inp = m.item                            # casting → machined part
        default_qty = wo.quantity
    else:
        inp = wo.item                           # same item: painting / plating after the in-house steps
        prev = ops[[o.pk for o in ops].index(op.pk) - 1]
        default_qty = prev.good_qty if prev.mode == OpMode.JOB_WORK else received_from_last_op(wo)
    vendor = vendor or op.vendor
    if not vendor:
        raise ProductionError("Choose the job worker.")
    qty = _d(quantity) if quantity not in (None, '') else max(default_qty - _sent_on_op(op), ZERO)
    if qty <= 0:
        raise ProductionError("Nothing is ready for this step yet.")
    st = JobWorkSettings.for_tenant(wo.tenant)
    jwo = JobWorkOrder.objects.create(
        tenant=wo.tenant, jwo_number=next_jwo_number(wo.tenant), vendor=vendor, process_type=op.process_type,
        bom_operation=op.bom_operation, input_item=inp, output_item=wo.item, quantity=qty,
        rate=_d(rate) if rate not in (None, '') else op.job_work_rate, tax_pct=st.default_tax_pct,
        expected_return_date=expected_return_date, work_order=wo, wo_operation=op, work_order_ref=wo.wo_number,
        instructions=op.instructions, created_by=user)
    _mark_in_progress(wo)
    return jwo


def _sent_on_op(op):
    from apps.jobwork.models import ChallanLine, ChallanStatus
    return (ChallanLine.objects.filter(challan__order__wo_operation=op).exclude(challan__status=ChallanStatus.CANCELLED)
            .aggregate(q=Sum('quantity'))['q'] or ZERO)


def on_job_work_challan(challan):
    wo = challan.order.work_order
    if wo:
        _mark_in_progress(wo)


def on_job_work_receipt(receipt):
    """A linked job-work receipt: update material use (if it converted our material), the step and the order."""
    order = receipt.order
    wo = WorkOrder.objects.select_for_update().get(pk=order.work_order_id)
    if order.input_item_id != order.output_item_id:
        m = wo.materials.filter(item_id=order.input_item_id).first()
        if m:
            for rl in receipt.lines.select_related('challan_line__batch'):
                used = rl.good_qty + rl.loss_qty
                gone = rl.jw_reject_qty + rl.material_reject_qty
                mb, _ = WOMaterialBatch.objects.get_or_create(material=m, batch=rl.challan_line.batch)
                mb.consumed_qty += used
                mb.written_off_qty += gone
                mb.save(update_fields=['consumed_qty', 'written_off_qty'])
                m.consumed_qty += used
                m.consumed_value += rl.material_value
                m.written_off_qty += gone
                m.written_off_value += (gone * rl.challan_line.rate).quantize(Q2)
            m.save(update_fields=['consumed_qty', 'consumed_value', 'written_off_qty', 'written_off_value'])
    if order.wo_operation_id:
        refresh_job_work_op(WOOperation.objects.get(pk=order.wo_operation_id))
    refresh_progress(wo)


def refresh_job_work_op(op):
    from apps.jobwork.models import ReceiptLine
    agg = ReceiptLine.objects.filter(receipt__order__wo_operation=op).aggregate(
        g=Sum('good_qty'), j=Sum('jw_reject_qty'), m=Sum('material_reject_qty'), l=Sum('loss_qty'), c=Sum('charge'))
    op.good_qty = agg['g'] or ZERO
    op.reject_qty = (agg['j'] or ZERO) + (agg['m'] or ZERO) + (agg['l'] or ZERO)
    op.actual_cost = agg['c'] or ZERO
    op.save(update_fields=['good_qty', 'reject_qty', 'actual_cost'])


def refresh_progress(wo):
    shape, ops = routing_shape(wo)
    if shape in ('trailing_jw', 'all_jw'):
        last = ops[-1]
        refresh_job_work_op(last)
        completed = last.good_qty
        scrapped = sum((o.reject_qty for o in ops), ZERO) + (wo.receipts.aggregate(s=Sum('scrap_qty'))['s'] or ZERO)
    else:
        agg = wo.receipts.aggregate(g=Sum('good_qty'), s=Sum('scrap_qty'))
        completed = agg['g'] or ZERO
        scrapped = (agg['s'] or ZERO) + sum((o.reject_qty for o in ops), ZERO)
    wo.completed_qty, wo.scrapped_qty = completed, scrapped
    fields = ['completed_qty', 'scrapped_qty', 'updated_at']
    if wo.status in (WOStatus.RELEASED, WOStatus.IN_PROGRESS) and completed >= wo.quantity:
        wo.status = WOStatus.COMPLETED
        fields.append('status')
    elif wo.status == WOStatus.COMPLETED and completed < wo.quantity:
        wo.status = WOStatus.IN_PROGRESS
        fields.append('status')
    wo.save(update_fields=fields)
    return wo


# ───────────────────────────── close & costing
def pending_at_job_workers(wo):
    from apps.jobwork.models import ChallanLine, ChallanStatus
    lines = ChallanLine.objects.filter(challan__order__work_order=wo, challan__status__in=[ChallanStatus.OPEN, ChallanStatus.PARTIAL])
    return sum((l.pending for l in lines), ZERO)


def leftovers(wo):
    """Material of this order still lying in WIP, batch by batch."""
    out = []
    for m in wo.materials.select_related('item'):
        for mb in m.batches.select_related('batch'):
            if mb.in_wip > 0:
                out.append({'material': m.pk, 'part_no': m.item.part_no, 'name': m.item.name,
                            'batch': str(mb.batch_id) if mb.batch_id else None,
                            'batch_no': mb.batch.batch_no if mb.batch_id else '', 'quantity': mb.in_wip,
                            'value': (mb.in_wip * _d(m.item.average_cost)).quantize(Q2)})
    return out


class LeftoverMaterial(ProductionError):
    def __init__(self, rows):
        self.rows = rows
        names = ', '.join(f"{r['quantity'].normalize():f} × {r['part_no']}" for r in rows[:5])
        super().__init__(f"Material is still in WIP for this order ({names}). Return what is reusable to stores, "
                         "then close; whatever is left is written off as excess use.")


@transaction.atomic
def close_work_order(wo, user=None, write_off=False):
    """
    Material still in WIP for this order must be returned first, or written off as excess use / process loss
    (write_off=True). Open job-work orders of this order are closed. The cost card is frozen.
    """
    wo = WorkOrder.objects.select_for_update().get(pk=wo.pk)
    if wo.status not in (WOStatus.RELEASED, WOStatus.IN_PROGRESS, WOStatus.COMPLETED):
        raise ProductionError(f"{wo.wo_number} is {wo.get_status_display().lower()}.")
    pend = pending_at_job_workers(wo)
    if pend > 0:
        raise ProductionError(f"{pend.normalize():f} pieces of this order are still with job workers. Receive them first.")
    rows = leftovers(wo)
    if rows and not write_off:
        raise LeftoverMaterial(rows)
    wip = wip_location(wo.tenant)
    ref = {'type': 'WORKORDER', 'id': wo.pk, 'no': wo.wo_number}
    for m in wo.materials.select_related('item'):
        for mb in WOMaterialBatch.objects.select_for_update().filter(material=m):
            left = mb.in_wip
            if left <= 0:
                continue
            try:
                mv = stock.issue(wo.tenant, m.item, wip, left, batch=mb.batch, mtype=MovementType.SCRAP, ref=ref, user=user,
                                 remarks=f"Excess use / process loss on {wo.wo_number} (written off at close)")
            except stock.StockError as e:
                raise ProductionError(f"{e} — find or return it before closing.")
            mb.written_off_qty += left
            mb.save(update_fields=['written_off_qty'])
            m.written_off_qty += left
            m.written_off_value += -mv.value
        m.save(update_fields=['written_off_qty', 'written_off_value'])
    for jwo in wo.job_work_orders.filter(status='OPEN'):
        jwo.status = 'CLOSED'
        jwo.save(update_fields=['status', 'updated_at'])
    refresh_progress(wo)
    wo.status = WOStatus.CLOSED
    wo.closed_by, wo.closed_at = user, timezone.now()
    wo.cost_card = _jsonable(cost_card(wo))
    wo.save(update_fields=['status', 'closed_by', 'closed_at', 'cost_card', 'updated_at'])
    return wo


def _jsonable(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, dict):
        return {k: _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    return o


def _pct(a, b):
    return (a * 100 / b).quantize(Q2) if b else None


def cost_card(wo):
    """
    Standard (for the good pieces made) against actual so far.
    Material: actual = consumed + written off. Conversion: logged minutes × rate. Job work: charges on receipts.
    Overhead: same % and base as the BOM cost roll-up (bought material + conversion + job work).
    """
    good = _d(wo.completed_qty)
    oh = _d(ManufacturingSettings.for_tenant(wo.tenant).overhead_percent) / 100
    mats, std_mat, act_mat, std_bought, act_bought = [], ZERO, ZERO, ZERO, ZERO
    for m in wo.materials.select_related('item').prefetch_related('batches__batch'):
        std_qty = (m.qty_per_piece * (1 + m.scrap_percent / 100) * good).quantize(Q3)
        net_qty = (m.qty_per_piece * good).quantize(Q3)
        used = m.consumed_qty + m.written_off_qty
        s_val = (std_qty * m.std_rate).quantize(Q2)
        a_val = (m.consumed_value + m.written_off_value).quantize(Q2)
        std_mat += s_val
        act_mat += a_val
        if not m.item.is_manufactured:
            std_bought += s_val
            act_bought += a_val
        mats.append({
            'material_id': m.pk, 'part_no': m.item.part_no, 'name': m.item.name, 'qty_per_piece': m.qty_per_piece,
            'scrap_percent': m.scrap_percent, 'required': m.required_qty, 'issued': m.issued_qty, 'returned': m.returned_qty,
            'consumed': m.consumed_qty, 'written_off': m.written_off_qty, 'in_wip': m.in_wip,
            'net_need': net_qty, 'std_qty': std_qty, 'used': used, 'usage_variance': used - std_qty,
            'usage_variance_pct': _pct(used - std_qty, std_qty), 'yield_pct': _pct(net_qty, used),
            'std_rate': m.std_rate, 'std_value': s_val, 'actual_value': a_val, 'variance': a_val - s_val,
            'batches': [{'batch_no': b.batch.batch_no if b.batch else '', 'heat_no': b.batch.heat_no if b.batch else '',
                         'issued': b.issued_qty, 'consumed': b.consumed_qty, 'returned': b.returned_qty,
                         'written_off': b.written_off_qty, 'in_wip': b.in_wip} for b in m.batches.all()],
        })
    ops, std_conv, act_conv, std_jw, act_jw = [], ZERO, ZERO, ZERO, ZERO
    prev_good = None
    for o in wo.operations.select_related('work_centre', 'vendor'):
        s = (o.std_cost_per_piece * good).quantize(Q2)
        std_mins = (o.std_minutes_per_piece * (o.good_qty + o.reject_qty)).quantize(Q2) if o.mode == OpMode.IN_HOUSE else None
        if o.mode == OpMode.JOB_WORK:
            std_jw += s
            act_jw += o.actual_cost
        else:
            std_conv += s
            act_conv += o.actual_cost
        processed = o.good_qty + o.reject_qty
        ops.append({
            'sequence': o.sequence, 'name': o.name, 'mode': o.mode,
            'where': (o.work_centre.code if o.work_centre_id else '') if o.mode == OpMode.IN_HOUSE else (o.vendor.name if o.vendor_id else ''),
            'good': o.good_qty, 'rejected': o.reject_qty, 'yield_pct': _pct(o.good_qty, processed),
            'std_minutes': std_mins, 'actual_minutes': o.actual_minutes if o.mode == OpMode.IN_HOUSE else None,
            'efficiency_pct': _pct(std_mins, o.actual_minutes) if std_mins and o.actual_minutes else None,
            'std_cost': s, 'actual_cost': o.actual_cost, 'variance': o.actual_cost - s,
        })
        prev_good = o.good_qty
    std_oh = ((std_bought + std_conv + std_jw) * oh).quantize(Q2)
    act_oh = ((act_bought + act_conv + act_jw) * oh).quantize(Q2)
    std_total = std_mat + std_conv + std_jw + std_oh
    act_total = act_mat + act_conv + act_jw + act_oh
    from apps.purchase.models import VendorDebitNote
    jw_receipts = [r.receipt_number for jwo in wo.job_work_orders.all() for r in jwo.receipts.all()]
    recovered = (VendorDebitNote.objects.filter(tenant=wo.tenant, source_ref__in=jw_receipts).exclude(status='CANCELLED')
                 .aggregate(a=Sum('amount'))['a'] or ZERO) if jw_receipts else ZERO
    return {
        'wo_number': wo.wo_number, 'status': wo.status, 'quantity': wo.quantity, 'good': good, 'scrapped': wo.scrapped_qty,
        'output_yield_pct': _pct(good, good + _d(wo.scrapped_qty)), 'completion_pct': _pct(good, wo.quantity),
        'overhead_percent': oh * 100, 'final': wo.status == WOStatus.CLOSED,
        'materials': mats, 'operations': ops,
        'summary': [
            {'head': 'Material', 'standard': std_mat, 'actual': act_mat, 'variance': act_mat - std_mat},
            {'head': 'In-house conversion', 'standard': std_conv, 'actual': act_conv, 'variance': act_conv - std_conv},
            {'head': 'Job work', 'standard': std_jw, 'actual': act_jw, 'variance': act_jw - std_jw},
            {'head': 'Overhead', 'standard': std_oh, 'actual': act_oh, 'variance': act_oh - std_oh},
            {'head': 'Total', 'standard': std_total, 'actual': act_total, 'variance': act_total - std_total},
        ],
        'per_piece': {'standard': (std_total / good).quantize(Q2) if good else None,
                      'actual': (act_total / good).quantize(Q2) if good else None},
        'recovered_from_job_workers': recovered,
    }


# ───────────────────────────── reports
def material_yield(tenant, date_from=None, date_to=None, item=None):
    """
    Material use against the BOM across work orders, by finished item and material, and by heat / batch.
    Uses closed orders (final figures) plus open ones with output so far.
    """
    qs = WorkOrder.objects.filter(tenant=tenant, status__in=[WOStatus.IN_PROGRESS, WOStatus.COMPLETED, WOStatus.CLOSED])
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)
    if item:
        qs = qs.filter(item_id=item)
    by_item, by_batch = {}, {}
    for wo in qs.select_related('item').prefetch_related('materials__item', 'materials__batches__batch'):
        good = _d(wo.completed_qty)
        for m in wo.materials.all():
            key = (str(wo.item_id), str(m.item_id))
            net = m.qty_per_piece * good
            allowed = net * (1 + m.scrap_percent / 100)
            used = m.consumed_qty + m.written_off_qty
            r = by_item.setdefault(key, {'item': wo.item.part_no, 'item_name': wo.item.name, 'material': m.item.part_no,
                                         'material_name': m.item.name, 'orders': 0, 'good': ZERO, 'net_need': ZERO,
                                         'allowed': ZERO, 'used': ZERO, 'excess_value': ZERO, 'scrap_percent': m.scrap_percent})
            r['orders'] += 1
            r['good'] += good
            r['net_need'] += net
            r['allowed'] += allowed
            r['used'] += used
            if used > allowed and used:
                avg = (m.consumed_value + m.written_off_value) / used
                r['excess_value'] += (used - allowed) * avg
            for b in m.batches.all():
                if not b.batch_id:
                    continue
                bk = str(b.batch_id)
                br = by_batch.setdefault(bk, {'material': m.item.part_no, 'batch_no': b.batch.batch_no, 'heat_no': b.batch.heat_no,
                                              'orders': set(), 'issued': ZERO, 'returned': ZERO, 'consumed': ZERO,
                                              'written_off': ZERO, 'pieces_made': ZERO})
                br['orders'].add(wo.wo_number)
                br['issued'] += b.issued_qty
                br['returned'] += b.returned_qty
                br['consumed'] += b.consumed_qty
                br['written_off'] += b.written_off_qty
                if m.qty_per_piece:
                    br['pieces_made'] += b.consumed_qty / m.qty_per_piece
    items = []
    for r in by_item.values():
        r['yield_pct'] = _pct(r['net_need'], r['used'])
        r['excess_pct'] = _pct(r['used'] - r['allowed'], r['allowed'])
        r['excess_value'] = r['excess_value'].quantize(Q2)
        r['net_need'] = r['net_need'].quantize(Q3)
        r['allowed'] = r['allowed'].quantize(Q3)
        items.append(r)
    batches = []
    for r in by_batch.values():
        net_issued = r['issued'] - r['returned']
        r['orders'] = sorted(r['orders'])
        r['pieces_made'] = r['pieces_made'].quantize(Q3)
        r['yield_pct'] = _pct(r['consumed'], net_issued)
        batches.append(r)
    items.sort(key=lambda r: (r['yield_pct'] if r['yield_pct'] is not None else 999))
    batches.sort(key=lambda r: (r['yield_pct'] if r['yield_pct'] is not None else 999))
    return {'by_item': items, 'by_batch': batches}
