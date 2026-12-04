"""
Job-work postings. Each function is one transaction; stock moves only through apps.stock.services.

    create_challan(order, data, user)    goods out to the job worker's location (value unchanged, still ours)
    create_receipt(order, data, user)    goods back: good pieces become the output item at
                                         (input cost of good + process loss) + job-work charge, per good piece;
                                         job-worker rejects are written off and recovered by a debit note;
                                         material rejects go to rejected stock; unprocessed pieces go back
    cancel_challan(challan, user)        only while nothing has come back against it
    ageing(tenant) / stock_at_job_workers(tenant) / process_loss(tenant, ...)   reports
"""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.stock import services as stock
from apps.stock.models import BatchSource, MovementType, StockBalance, Warehouse, WarehouseKind

from .models import (ChallanLine, ChallanStatus, GoodsKind, JobWorkChallan, JobWorkOrder, JobWorkReceipt,
                     JobWorkSettings, JWOStatus, ReceiptLine)

Q2, Q3, Q4 = Decimal('0.01'), Decimal('0.001'), Decimal('0.0001')
ZERO = Decimal(0)


class JobWorkError(Exception):
    pass


def _d(v):
    if v in (None, ''):
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def next_jwo_number(tenant):
    return stock.next_doc_no(tenant, 'JWO', JobWorkOrder, 'jwo_number')


# ───────────────────────────── challan (goods out)
@transaction.atomic
def create_challan(order, data, user=None):
    """
    data: challan_date, from_warehouse (Warehouse, optional → default stores), goods_kind, vehicle_number,
          transporter, eway_bill_number, eway_bill_date, place_of_supply, remarks,
          lines: [{item, batch (optional), quantity}]
    """
    tenant = order.tenant
    if order.status != JWOStatus.OPEN:
        raise JobWorkError(f"{order.jwo_number} is {order.get_status_display().lower()}.")
    lines = data.get('lines') or []
    if not lines:
        raise JobWorkError("Add at least one line.")
    src = data.get('from_warehouse') or stock.default_warehouse(tenant)
    dst = stock.job_worker_location(tenant, order.vendor)
    if src.pk == dst.pk:
        raise JobWorkError("Goods are already at this job worker.")
    if src.kind in (WarehouseKind.REJECTED, WarehouseKind.SCRAP, WarehouseKind.QUARANTINE, WarehouseKind.JOB_WORKER):
        raise JobWorkError(f"Goods cannot be sent from {src.code} ({src.get_kind_display()}). "
                           "Receive them back from that job worker first.")

    challan = JobWorkChallan.objects.create(
        tenant=tenant, challan_number=stock.next_doc_no(tenant, 'JWC', JobWorkChallan, 'challan_number'),
        order=order, vendor=order.vendor, challan_date=data.get('challan_date') or timezone.localdate(),
        from_warehouse=src, to_warehouse=dst, goods_kind=data.get('goods_kind') or GoodsKind.INPUT,
        vehicle_number=data.get('vehicle_number', ''), transporter=data.get('transporter', ''),
        eway_bill_number=data.get('eway_bill_number', ''), eway_bill_date=data.get('eway_bill_date'),
        place_of_supply=data.get('place_of_supply', ''), remarks=data.get('remarks', ''), created_by=user)
    ref = {'type': 'JW_CHALLAN', 'id': challan.pk, 'no': challan.challan_number}

    sent_input = ZERO
    for ln in lines:
        item, batch, qty = ln['item'], ln.get('batch'), _d(ln.get('quantity'))
        if qty <= 0:
            raise JobWorkError(f"{item.part_no}: quantity must be more than zero.")
        try:
            out_line, _ = stock.transfer(tenant, item, src, dst, qty, batch=batch, mtype=MovementType.JOB_WORK, ref=ref,
                                         user=user, remarks=f"To job worker {order.vendor.name}")
        except stock.StockError as e:
            raise JobWorkError(str(e))
        rate = out_line.rate
        ChallanLine.objects.create(challan=challan, item=item, batch=batch, quantity=qty, rate=rate,
                                   value=(qty * rate).quantize(Q2, ROUND_HALF_UP),
                                   hsn_code=getattr(item, 'hsn_code', '') or '')
        if item.pk == order.input_item_id:
            sent_input += qty
    if order.work_order_id:
        from apps.production.services import on_job_work_challan
        on_job_work_challan(challan)
    return challan


@transaction.atomic
def cancel_challan(challan, user=None):
    challan = JobWorkChallan.objects.select_for_update().get(pk=challan.pk)
    if challan.status == ChallanStatus.CANCELLED:
        raise JobWorkError("Already cancelled.")
    if any(l.accounted > 0 for l in challan.lines.all()):
        raise JobWorkError("Goods have already come back against this challan; it cannot be cancelled.")
    ref = {'type': 'JW_CHALLAN', 'id': challan.pk, 'no': challan.challan_number}
    for l in challan.lines.all():
        try:
            stock.transfer(challan.tenant, l.item, challan.to_warehouse, challan.from_warehouse, l.quantity,
                           batch=l.batch, mtype=MovementType.JOB_WORK, ref=ref, user=user,
                           remarks=f"Challan {challan.challan_number} cancelled")
        except stock.StockError as e:
            raise JobWorkError(str(e))
    challan.status = ChallanStatus.CANCELLED
    challan.save(update_fields=['status'])
    return challan


def _refresh_challan_status(challan):
    if challan.status == ChallanStatus.CANCELLED:
        return
    lines = list(challan.lines.all())
    pending = sum((l.pending for l in lines), ZERO)
    accounted = sum((l.accounted for l in lines), ZERO)
    status = ChallanStatus.CLOSED if pending <= 0 else (ChallanStatus.PARTIAL if accounted > 0 else ChallanStatus.OPEN)
    if status != challan.status:
        challan.status = status
        challan.save(update_fields=['status'])


# ───────────────────────────── receipt (goods back)
def _output_batch(tenant, order, cl, receipt):
    """Keep the heat number with the pieces: output batch carries the input batch number and heat."""
    out_item = order.output_item
    if out_item.tracking != 'BATCH':
        return None
    if cl.batch and cl.item_id == out_item.pk:
        return cl.batch                       # same item (painting, plating …): same batch
    batch_no = cl.batch.batch_no if cl.batch else receipt.receipt_number
    batch = stock.get_or_create_batch(tenant, out_item, batch_no, heat_no=cl.batch.heat_no if cl.batch else '',
                                      mtc_ref=cl.batch.mtc_ref if cl.batch else '', supplier=order.vendor,
                                      source=BatchSource.JOB_WORK, received_on=receipt.receipt_date)
    if cl.batch:
        batch.parents.add(cl.batch)
    return batch


@transaction.atomic
def create_receipt(order, data, user=None):
    """
    data: receipt_date, to_warehouse (optional → stores), vendor_challan_number, vendor_challan_date,
          scrap_returned_kg, remarks,
          lines: [{challan_line (ChallanLine), good_qty, jw_reject_qty, material_reject_qty, loss_qty,
                   unprocessed_qty, reject_reason}]
    """
    from apps.purchase.models import DebitNoteReason, VendorDebitNote

    tenant = order.tenant
    if order.status == JWOStatus.CANCELLED:
        raise JobWorkError(f"{order.jwo_number} is cancelled.")
    jw_loc = stock.job_worker_location(tenant, order.vendor)
    to_wh = data.get('to_warehouse') or stock.default_warehouse(tenant)
    if to_wh.kind in (WarehouseKind.JOB_WORKER, WarehouseKind.SCRAP, WarehouseKind.QUARANTINE, WarehouseKind.REJECTED):
        raise JobWorkError("Good pieces go to stores, WIP or finished goods. To pass them to the next job worker, "
                           "receive them here and send them on a new challan.")
    lines = [l for l in (data.get('lines') or []) if any(
        _d(l.get(k)) for k in ('good_qty', 'jw_reject_qty', 'material_reject_qty', 'loss_qty', 'unprocessed_qty'))]
    if not lines:
        raise JobWorkError("Enter the quantities received.")

    receipt = JobWorkReceipt.objects.create(
        tenant=tenant, receipt_number=stock.next_doc_no(tenant, 'JWR', JobWorkReceipt, 'receipt_number'),
        order=order, vendor=order.vendor, receipt_date=data.get('receipt_date') or timezone.localdate(),
        vendor_challan_number=data.get('vendor_challan_number', ''), vendor_challan_date=data.get('vendor_challan_date'),
        to_warehouse=to_wh, scrap_returned_kg=_d(data.get('scrap_returned_kg')), remarks=data.get('remarks', ''),
        created_by=user)
    ref = {'type': 'JW_RECEIPT', 'id': receipt.pk, 'no': receipt.receipt_number}
    rej_wh = stock.default_warehouse(tenant, WarehouseKind.REJECTED)
    back_wh = stock.default_warehouse(tenant)
    rate = _d(order.rate)
    charge_total = ZERO
    touched = set()

    try:
        for ln in lines:
            cl = ChallanLine.objects.select_for_update(of=('self',)).select_related('challan', 'item', 'batch').get(pk=ln['challan_line'].pk)
            ch = cl.challan
            if ch.order_id != order.pk:
                raise JobWorkError(f"Challan {ch.challan_number} belongs to another job-work order.")
            if ch.status == ChallanStatus.CANCELLED:
                raise JobWorkError(f"Challan {ch.challan_number} is cancelled.")
            good, jwr, mr = _d(ln.get('good_qty')), _d(ln.get('jw_reject_qty')), _d(ln.get('material_reject_qty'))
            loss, unp = _d(ln.get('loss_qty')), _d(ln.get('unprocessed_qty'))
            if min(good, jwr, mr, loss, unp) < 0:
                raise JobWorkError("Quantities cannot be negative.")
            total = good + jwr + mr + loss + unp
            if total > cl.pending:
                raise JobWorkError(f"{ch.challan_number} / {cl.item.part_no}: {total.normalize():f} entered but only "
                                   f"{cl.pending.normalize():f} pending with the job worker.")
            if (jwr or mr) and not (ln.get('reject_reason') or '').strip():
                raise JobWorkError(f"{cl.item.part_no}: give a reason for the rejected pieces.")

            in_cost = _d(cl.item.average_cost)
            rl = ReceiptLine(receipt=receipt, challan_line=cl, good_qty=good, jw_reject_qty=jwr, material_reject_qty=mr,
                             loss_qty=loss, unprocessed_qty=unp, reject_reason=(ln.get('reject_reason') or '')[:255])

            # Good pieces (+ normal loss) are consumed; the output item comes in carrying their cost + charge
            if good > 0:
                issued = stock.issue(tenant, cl.item, jw_loc, good + loss, batch=cl.batch, mtype=MovementType.JOB_WORK,
                                     ref=ref, user=user,
                                     remarks=f"Converted by {order.vendor.name}" + (f" (incl. {loss.normalize():f} loss)" if loss else ''))
                material_value = -issued.value
                charge = (good * rate).quantize(Q2, ROUND_HALF_UP)
                out_rate = ((material_value + charge) / good).quantize(Q4, ROUND_HALF_UP)
                out_batch = _output_batch(tenant, order, cl, receipt)
                stock.receive(tenant, order.output_item, to_wh, good, out_rate, batch=out_batch,
                              mtype=MovementType.JOB_WORK, ref=ref, user=user,
                              remarks=f"Back from {order.vendor.name} ({ch.challan_number})")
                rl.output_batch, rl.output_rate, rl.charge, rl.material_value = out_batch, out_rate, charge, material_value
                charge_total += charge
            elif loss > 0:
                lost = stock.issue(tenant, cl.item, jw_loc, loss, batch=cl.batch, mtype=MovementType.SCRAP, ref=ref, user=user,
                                   remarks=f"Process loss at {order.vendor.name}")
                rl.material_value = -lost.value

            # Spoiled by the job worker: written off here, recovered from them by debit note
            if jwr > 0:
                stock.issue(tenant, cl.item, jw_loc, jwr, batch=cl.batch, mtype=MovementType.SCRAP, ref=ref, user=user,
                            remarks=f"Spoiled by job worker: {rl.reject_reason}")
                amount = (jwr * in_cost).quantize(Q2, ROUND_HALF_UP)
                if amount > 0:
                    rl.debit_note = VendorDebitNote.objects.create(
                        tenant=tenant, vendor=order.vendor, reason=DebitNoteReason.JOB_WORK, note_date=receipt.receipt_date,
                        source_ref=receipt.receipt_number, quantity=jwr, amount=amount, tax_pct=0,
                        remarks=f"{jwr.normalize():f} × {cl.item.part_no} spoiled ({rl.reject_reason}); "
                                f"challan {ch.challan_number}, JWO {order.jwo_number}",
                        created_by=user)

            # Our material was defective (e.g. casting porosity found while machining): back to rejected stock
            if mr > 0:
                stock.transfer(tenant, cl.item, jw_loc, rej_wh, mr, batch=cl.batch, mtype=MovementType.JOB_WORK, ref=ref,
                               user=user, remarks=f"Material defect found at {order.vendor.name}: {rl.reject_reason}")

            if unp > 0:
                dest = ch.from_warehouse if ch.from_warehouse.is_active else back_wh
                stock.transfer(tenant, cl.item, jw_loc, dest, unp, batch=cl.batch, mtype=MovementType.JOB_WORK, ref=ref,
                               user=user, remarks=f"Returned unprocessed by {order.vendor.name}")

            rl.save()
            cl.returned_good += good
            cl.returned_rejected += jwr + mr
            cl.returned_unprocessed += unp
            cl.lost += loss
            cl.save(update_fields=['returned_good', 'returned_rejected', 'returned_unprocessed', 'lost'])
            touched.add(ch.pk)
    except stock.StockError as e:
        raise JobWorkError(str(e))

    receipt.charge_amount = charge_total
    receipt.tax_amount = (charge_total * _d(order.tax_pct) / 100).quantize(Q2, ROUND_HALF_UP)
    receipt.save(update_fields=['charge_amount', 'tax_amount'])
    for ch in JobWorkChallan.objects.filter(pk__in=touched):
        _refresh_challan_status(ch)
    if order.work_order_id:
        from apps.production.services import on_job_work_receipt
        on_job_work_receipt(receipt)
    return receipt


def order_progress(order):
    lines = ChallanLine.objects.filter(challan__order=order).exclude(challan__status=ChallanStatus.CANCELLED)
    agg = lines.aggregate(sent=Sum('quantity'), good=Sum('returned_good'), rej=Sum('returned_rejected'),
                          unp=Sum('returned_unprocessed'), lost=Sum('lost'))
    sent = agg['sent'] or ZERO
    accounted = sum((agg[k] or ZERO for k in ('good', 'rej', 'unp', 'lost')), ZERO)
    return {
        'sent': sent, 'good': agg['good'] or ZERO, 'rejected': agg['rej'] or ZERO, 'unprocessed': agg['unp'] or ZERO,
        'lost': agg['lost'] or ZERO, 'pending': sent - accounted,
        'to_send': max(_d(order.quantity) - sent + (agg['unp'] or ZERO), ZERO),
    }


@transaction.atomic
def close_order(order):
    if order.status != JWOStatus.OPEN:
        raise JobWorkError("Only open orders can be closed.")
    p = order_progress(order)
    if p['pending'] > 0:
        raise JobWorkError(f"{p['pending'].normalize():f} pieces are still with the job worker. Receive them first.")
    order.status = JWOStatus.CLOSED
    order.save(update_fields=['status', 'updated_at'])
    return order


@transaction.atomic
def cancel_order(order):
    if order.status != JWOStatus.OPEN:
        raise JobWorkError("Only open orders can be cancelled.")
    if order.challans.exclude(status=ChallanStatus.CANCELLED).exists():
        raise JobWorkError("Goods have been sent on this order. Cancel the challans first or close the order.")
    order.status = JWOStatus.CANCELLED
    order.save(update_fields=['status', 'updated_at'])
    return order


# ───────────────────────────── ageing & reports
def limit_days(settings, goods_kind):
    return settings.capital_goods_limit_days if goods_kind == GoodsKind.CAPITAL else settings.input_limit_days


def ageing_level(settings, days, goods_kind):
    """ok / due (passed first reminder) / warning (passed the later reminders) / overdue (GST limit crossed)."""
    lim = limit_days(settings, goods_kind)
    if days >= lim:
        return 'overdue'
    marks = [d for d in settings.alert_day_list if d < lim]
    if goods_kind == GoodsKind.CAPITAL:   # scale the reminders to the 3-year limit
        marks = [int(d * lim / settings.input_limit_days) for d in settings.alert_day_list]
    passed = [d for d in marks if days >= d]
    if not passed:
        return 'ok'
    return 'warning' if len(passed) >= 2 else 'due'


def open_challan_rows(tenant, vendor=None):
    """One row per open challan line with what is still pending and its ageing."""
    st = JobWorkSettings.for_tenant(tenant)
    today = timezone.localdate()
    qs = (ChallanLine.objects.filter(challan__tenant=tenant, challan__status__in=[ChallanStatus.OPEN, ChallanStatus.PARTIAL])
          .select_related('challan', 'challan__vendor', 'challan__order', 'item', 'batch'))
    if vendor:
        qs = qs.filter(challan__vendor=vendor)
    rows = []
    for l in qs:
        pend = l.pending
        if pend <= 0:
            continue
        ch = l.challan
        days = (today - ch.challan_date).days
        lim = limit_days(st, ch.goods_kind)
        rows.append({
            'challan_id': str(ch.pk), 'challan_number': ch.challan_number, 'challan_date': ch.challan_date,
            'order_id': str(ch.order_id), 'jwo_number': ch.order.jwo_number,
            'vendor_id': str(ch.vendor_id), 'vendor_name': ch.vendor.name, 'goods_kind': ch.goods_kind,
            'line_id': l.pk, 'item_id': str(l.item_id), 'part_no': l.item.part_no, 'item_name': l.item.name,
            'batch_no': l.batch.batch_no if l.batch else '', 'heat_no': l.batch.heat_no if l.batch else '',
            'sent': l.quantity, 'pending': pend, 'rate': l.rate, 'pending_value': (pend * l.rate).quantize(Q2),
            'days_out': days, 'limit_days': lim, 'due_date': ch.challan_date + timedelta(days=lim),
            'days_left': lim - days, 'level': ageing_level(st, days, ch.goods_kind),
        })
    rows.sort(key=lambda r: -r['days_out'])
    return rows


def stock_at_job_workers(tenant):
    """Per job worker: pieces and value lying there (from the stock ledger) plus the oldest open challan."""
    bals = (StockBalance.objects.filter(tenant=tenant, warehouse__kind=WarehouseKind.JOB_WORKER, quantity__gt=0)
            .select_related('warehouse', 'warehouse__vendor', 'item', 'batch'))
    rows = {}
    for b in bals:
        v = b.warehouse.vendor
        key = str(v.pk) if v else str(b.warehouse_id)
        r = rows.setdefault(key, {'vendor_id': str(v.pk) if v else None, 'vendor_name': v.name if v else b.warehouse.name,
                                  'warehouse_id': str(b.warehouse_id), 'warehouse_code': b.warehouse.code,
                                  'items': [], 'quantity': ZERO, 'value': ZERO})
        val = (b.quantity * _d(b.item.average_cost)).quantize(Q2)
        r['items'].append({'item_id': str(b.item_id), 'part_no': b.item.part_no, 'item_name': b.item.name,
                           'batch_no': b.batch.batch_no if b.batch else '', 'quantity': b.quantity, 'value': val})
        r['quantity'] += b.quantity
        r['value'] += val
    ageing = open_challan_rows(tenant)
    for r in rows.values():
        mine = [a for a in ageing if a['vendor_id'] == r['vendor_id']]
        r['open_challans'] = len({a['challan_id'] for a in mine})
        r['oldest_days'] = max((a['days_out'] for a in mine), default=0)
        levels = [a['level'] for a in mine]
        r['worst_level'] = next((lv for lv in ('overdue', 'warning', 'due', 'ok') if lv in levels), 'ok')
    return sorted(rows.values(), key=lambda r: -r['value'])


def process_loss(tenant, date_from=None, date_to=None):
    """Per job worker and process: pieces processed and what was lost/rejected — the yield of each job worker."""
    qs = ReceiptLine.objects.filter(receipt__tenant=tenant).select_related('receipt__vendor', 'receipt__order__process_type')
    if date_from:
        qs = qs.filter(receipt__receipt_date__gte=date_from)
    if date_to:
        qs = qs.filter(receipt__receipt_date__lte=date_to)
    rows = {}
    for rl in qs:
        o = rl.receipt.order
        key = (str(rl.receipt.vendor_id), o.process_type_id)
        r = rows.setdefault(key, {'vendor_id': str(rl.receipt.vendor_id), 'vendor_name': rl.receipt.vendor.name,
                                  'process': o.process_type.name if o.process_type else '—',
                                  'processed': ZERO, 'good': ZERO, 'jw_reject': ZERO, 'material_reject': ZERO,
                                  'loss': ZERO, 'charges': ZERO, 'debit_notes': ZERO})
        r['processed'] += rl.good_qty + rl.jw_reject_qty + rl.material_reject_qty + rl.loss_qty
        r['good'] += rl.good_qty
        r['jw_reject'] += rl.jw_reject_qty
        r['material_reject'] += rl.material_reject_qty
        r['loss'] += rl.loss_qty
        r['charges'] += rl.charge
        if rl.debit_note_id:
            r['debit_notes'] += rl.debit_note.amount
    out = []
    for r in rows.values():
        p = r['processed']
        r['yield_pct'] = (r['good'] * 100 / p).quantize(Q2) if p else None
        r['jw_reject_pct'] = (r['jw_reject'] * 100 / p).quantize(Q2) if p else None
        r['loss_pct'] = (r['loss'] * 100 / p).quantize(Q2) if p else None
        out.append(r)
    return sorted(out, key=lambda r: (r['yield_pct'] if r['yield_pct'] is not None else 999))


def bill_expectation(invoice):
    """Job-work charges this bill should cover (receipts linked to it)."""
    agg = invoice.job_work_receipts.aggregate(c=Sum('charge_amount'), t=Sum('tax_amount'))
    return (agg['c'] or ZERO), (agg['t'] or ZERO)


# ───────────────────────────── ageing reminders
def send_ageing_alerts(tenant):
    """
    Notify the company's managers when an open challan crosses a reminder day (default 180/270/330)
    or the GST limit. Each step is sent once per challan. Safe to run as often as you like.
    Returns the number of notifications created.
    """
    from apps.accounts.models import TenantUser
    from apps.notifications.models import Notification, NotificationRecipient

    st = JobWorkSettings.for_tenant(tenant)
    managers = list(TenantUser.objects.filter(tenant=tenant, role='manager', is_active=True).values_list('user_id', flat=True))
    if not managers:
        return 0
    today = timezone.localdate()
    sent = 0
    challans = JobWorkChallan.objects.filter(tenant=tenant, status__in=[ChallanStatus.OPEN, ChallanStatus.PARTIAL]).select_related('vendor')
    for ch in challans:
        pending = sum((l.pending for l in ch.lines.all()), ZERO)
        if pending <= 0:
            continue
        days = (today - ch.challan_date).days
        lim = limit_days(st, ch.goods_kind)
        marks = st.alert_day_list
        if ch.goods_kind == GoodsKind.CAPITAL:
            marks = [int(d * lim / st.input_limit_days) for d in marks]
        steps = sorted({d for d in marks if d < lim} | {lim})
        crossed = [d for d in steps if days >= d and d > ch.last_alert_day]
        if not crossed:
            continue
        step = crossed[-1]
        due = ch.challan_date + timedelta(days=lim)
        if step >= lim:
            title = f"Job work overdue: {ch.challan_number} ({ch.vendor.name})"
            msg = (f"{pending.normalize():f} pcs sent on {ch.challan_date:%d-%m-%Y} have been with {ch.vendor.name} for "
                   f"{days} days, past the GST limit ({lim} days, {due:%d-%m-%Y}). If they do not come back they are "
                   f"treated as supplied to the job worker and GST is payable. Receive them or record what happened.")
            ntype = 'ALERT'
        else:
            title = f"Job work ageing: {ch.challan_number} is {days} days old"
            msg = (f"{pending.normalize():f} pcs are still with {ch.vendor.name} (challan {ch.challan_date:%d-%m-%Y}). "
                   f"They must come back by {due:%d-%m-%Y} ({lim - days} days left).")
            ntype = 'WARNING'
        n = Notification.objects.create(tenant=tenant, title=title[:255], message=msg, type=ntype,
                                        link=f"/manager/jobwork/challans/{ch.pk}")
        NotificationRecipient.objects.bulk_create(
            [NotificationRecipient(notification=n, user_id=u) for u in managers], ignore_conflicts=True)
        sent += 1
        ch.last_alert_day = step
        ch.save(update_fields=['last_alert_day'])
    return sent
