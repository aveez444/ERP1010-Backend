# apps/purchase/services.py
"""
Business logic for the Purchase module.
Views call these — never inline in the viewset.
"""

from decimal import Decimal
from django.utils import timezone


# ─────────────────────────────────────────────────────────────────────────────
# PO Approval routing
# ─────────────────────────────────────────────────────────────────────────────

def get_approval_required(po):
    """
    All POs require GM approval (flat rule — no value threshold tiers).
    PurchaseSettings.po_approval_threshold is stored for future use but
    currently always returns True.
    """
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Three-way match
# ─────────────────────────────────────────────────────────────────────────────

def three_way_match(invoice):
    """
    PO price × GRN quantity received = the bill (±₹1 for rounding).

    The vendor bills what was delivered. Pieces rejected at inspection are recovered through the
    debit note raised automatically, so net payable = bill − debit notes = accepted value.
    Without a GRN the bill is compared with the whole PO value. A job-work bill (no PO/GRN, linked to
    job-work receipts) is compared with good pieces × job-work rate on those receipts.
    Also flags GRN lines whose cost differs from the PO price.
    """
    TOLERANCE = Decimal('1.00')
    po, grn = invoice.po, invoice.grn
    discrepancies = []
    exp_taxable = exp_tax = Decimal('0')
    jw_receipts = list(invoice.job_work_receipts.all()) if hasattr(invoice, 'job_work_receipts') else []

    if grn:
        for gi in grn.items.select_related('po_item', 'item').all():
            if gi.po_item:
                price = Decimal(gi.po_item.unit_price) * (1 - Decimal(gi.po_item.discount_pct or 0) / 100)
                tax_pct = Decimal(gi.po_item.tax_pct or 0)
                if gi.unit_cost and abs(Decimal(gi.unit_cost) - price) > Decimal('0.01'):
                    discrepancies.append(f"{gi.item.part_no}: GRN cost {gi.unit_cost} differs from PO price {round(price, 2)}")
            else:
                price, tax_pct = Decimal(gi.unit_cost or 0), Decimal(0)
            line = Decimal(gi.received_qty) * price
            exp_taxable += line
            exp_tax += line * tax_pct / 100
    elif jw_receipts:
        # Job-work bill: good pieces × job-work rate on the receipts this bill covers
        for r in jw_receipts:
            exp_taxable += Decimal(r.charge_amount)
            exp_tax += Decimal(r.tax_amount)
    elif po:
        exp_taxable, exp_tax = Decimal(po.sub_total), Decimal(po.tax_amount)

    exp_taxable, exp_tax = round(exp_taxable, 2), round(exp_tax, 2)
    basis = 'GRN quantity × PO price' if grn else ('good pieces × job-work rate' if jw_receipts else 'PO value')
    if (po or grn or jw_receipts) and abs(Decimal(invoice.amount) - exp_taxable) > TOLERANCE:
        discrepancies.append(f"Amount before tax {invoice.amount} differs from expected {exp_taxable} "
                             f"({basis}), diff {abs(Decimal(invoice.amount) - exp_taxable)}")
    if (po or grn or jw_receipts) and abs(Decimal(invoice.tax_amount) - exp_tax) > TOLERANCE:
        discrepancies.append(f"Tax {invoice.tax_amount} differs from expected {exp_tax}")

    matched = not discrepancies
    invoice.match_status = 'MATCHED' if matched else 'MISMATCH'
    invoice.mismatch_notes = '\n'.join(discrepancies)
    invoice.save(update_fields=['match_status', 'mismatch_notes'])
    return {
        'matched': matched,
        'po_value': po.total_value if po else Decimal('0'),
        'expected_amount': exp_taxable,
        'expected_tax': exp_tax,
        'grn_value': exp_taxable,
        'invoice_amount': invoice.total_amount,
        'debit_notes': invoice.debit_note_amount,
        'net_payable': invoice.total_amount - invoice.debit_note_amount,
        'discrepancies': discrepancies,
        'match_status': invoice.match_status,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Comparative statement
# ─────────────────────────────────────────────────────────────────────────────

def get_comparative_statement(rfq):
    """
    Returns all vendor quotations for an RFQ side-by-side with L1/L2/L3
    ranking per line item (ranked by unit_price ASC).

    Structure:
    {
      rfq_number: "RFQ00001",
      vendors: [{vendor_code, vendor_name, quotation_id, delivery_days, total_value, is_selected}],
      items: [
        {
          item_code, item_name, required_qty, uom,
          quotes: [
            {vendor_code, unit_price, total_price, delivery_days, brand, rank, is_l1}
          ]
        }
      ],
      recommended_vendor: {vendor_code, vendor_name, reason}
    }
    """
    from .models import VendorQuotationItem, VendorQuotation

    # All vendors who responded
    vendors = (
        VendorQuotation.objects
        .filter(rfq=rfq)
        .select_related('vendor')
        .order_by('total_value')
    )

    vendor_list = [
        {
            'vendor_code':   v.vendor.vendor_code,
            'vendor_name':   v.vendor.name,
            'quotation_id':  str(v.id),
            'delivery_days': v.delivery_days,
            'total_value':   v.total_value,
            'is_selected':   v.is_selected,
            'status':        v.status,
        }
        for v in vendors
    ]

    # Per-item ranking
    item_rows = []
    for rfq_item in rfq.items.select_related('item').all():
        quotes = (
            VendorQuotationItem.objects
            .filter(rfq_item=rfq_item)
            .select_related('quotation__vendor')
            .order_by('unit_price')
        )
        quote_list = []
        for rank, q in enumerate(quotes, start=1):
            quote_list.append({
                'vendor_code':  q.quotation.vendor.vendor_code,
                'vendor_name':  q.quotation.vendor.name,
                'unit_price':   q.unit_price,
                'discount_pct': q.discount_pct,
                'tax_pct':      q.tax_pct,
                'total_price':  q.total_price,
                'delivery_days': q.delivery_days,
                'brand':        q.brand,
                'make':         q.make,
                'country_of_origin': q.country_of_origin,
                'rank':         rank,
                'is_l1':        rank == 1,
            })

        item_rows.append({
            'rfq_item_id':   rfq_item.id,
            'item_code':     rfq_item.item.part_no,
            'item_name':     rfq_item.item.name,
            'required_qty':  rfq_item.quantity,
            'uom':           rfq_item.uom,
            'specifications': rfq_item.specifications,
            'drawing_ref':   rfq_item.drawing_ref,
            'quotes':        quote_list,
        })

    # Recommend the L1 vendor (lowest total value across all items)
    recommended = None
    if vendor_list:
        l1 = vendor_list[0]  # already sorted by total_value ASC
        recommended = {
            'vendor_code': l1['vendor_code'],
            'vendor_name': l1['vendor_name'],
            'reason':      'Lowest total quoted value (L1)',
        }

    return {
        'rfq_number':         rfq.rfq_number,
        'rfq_status':         rfq.status,
        'required_delivery_date': rfq.required_delivery_date,
        'vendors':            vendor_list,
        'items':              item_rows,
        'recommended_vendor': recommended,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Update PO received quantities after GRN QC pass
# ─────────────────────────────────────────────────────────────────────────────

def update_po_receipt_status(grn):
    """
    Called from QC close (PASS) after stock is updated.
    Updates PurchaseOrderItem.received_qty and PO.status.
    """
    po = grn.po
    if not po or po.status == 'CANCELLED':
        return

    for grn_item in grn.items.filter(accepted_qty__gt=0).select_related('po_item'):
        if grn_item.po_item:
            grn_item.po_item.received_qty = (
                grn_item.po_item.received_qty + grn_item.accepted_qty
            )
            grn_item.po_item.save(update_fields=['received_qty'])

    # Recalculate PO status
    all_items    = po.items.all()
    fully_recvd  = all(i.received_qty >= i.quantity for i in all_items)
    partly_recvd = any(i.received_qty > 0 for i in all_items)

    if fully_recvd:
        po.status = 'RECEIVED'
    elif partly_recvd:
        po.status = 'PARTIALLY_RECEIVED'
    po.save(update_fields=['status'])

# ─────────────────────────────────────────────────────────────────────────────
# ERP1010: GRN → stock, incoming inspection, debit notes
# ─────────────────────────────────────────────────────────────────────────────
#
#   submit   DRAFT → QC_PENDING     goods received into QUARANTINE at cost (batch / heat no. created)
#            (if the company switched incoming QC off: straight to stores, status STOCK_UPDATED)
#   inspect  QC_PENDING → STOCK_UPDATED   accepted qty → stores, rejected qty → REJECTED location,
#            an OPEN debit note per rejected line, PO received quantities updated
#
# GRN quantities are in the PO / purchase unit; stock is kept in the item's stock unit
# (stock qty = GRN qty × item.purchase_conversion when the item has a separate purchase unit).

from django.db import transaction as _tx

from apps.stock import services as stock
from apps.stock.models import BatchSource, MovementType, WarehouseKind


class PurchaseError(Exception):
    pass


def _conv(item):
    return Decimal(item.purchase_conversion or 1) if item.purchase_unit_id else Decimal(1)


def _line_cost(gi):
    """Cost per purchase unit: the GRN's own cost, else the PO price after discount."""
    if gi.unit_cost and gi.unit_cost > 0:
        return Decimal(gi.unit_cost)
    if gi.po_item:
        return Decimal(gi.po_item.unit_price) * (1 - Decimal(gi.po_item.discount_pct or 0) / 100)
    return Decimal(gi.item.default_purchase_price or 0)


def _qc_enabled(tenant):
    from apps.vendors.models import PurchaseSettings
    ps = PurchaseSettings.objects.filter(tenant=tenant).first()
    return True if ps is None else bool(ps.grn_auto_qc)


def _ref(grn):
    return {'type': 'GRN', 'id': grn.id, 'no': grn.grn_number}


@_tx.atomic
def submit_grn(grn, user):
    if grn.status != 'DRAFT':
        raise PurchaseError("Only a draft GRN can be submitted.")
    lines = list(grn.items.select_related('item', 'po_item'))
    if not lines:
        raise PurchaseError("Add at least one item to the GRN.")
    qc = _qc_enabled(grn.tenant)
    target = stock.default_warehouse(grn.tenant, WarehouseKind.QUARANTINE) if qc else (
        grn.warehouse or stock.default_warehouse(grn.tenant))
    for n, gi in enumerate(lines, start=1):
        if gi.received_qty <= 0:
            raise PurchaseError(f"{gi.item.part_no}: received quantity must be more than zero.")
        if gi.po_item and gi.po_item.po_id != grn.po_id:
            raise PurchaseError(f"{gi.item.part_no}: the PO line does not belong to this GRN's PO.")
        cost = _line_cost(gi)
        gi.unit_cost = round(cost, 2)
        if gi.item.is_stockable:
            if gi.item.tracking == 'BATCH':
                gi.batch_number = (gi.batch_number or '').strip() or f"{grn.grn_number}-{n}"
                gi.batch = stock.get_or_create_batch(
                    grn.tenant, gi.item, gi.batch_number, heat_no=gi.heat_no, mtc_ref=gi.mtc_ref,
                    supplier=grn.vendor, source=BatchSource.PURCHASE, received_on=grn.received_date)
            conv = _conv(gi.item)
            try:
                stock.receive(grn.tenant, gi.item, target, gi.received_qty * conv, cost / conv, batch=gi.batch,
                              mtype=MovementType.RECEIPT, ref=_ref(grn), user=user)
            except stock.StockError as exc:
                raise PurchaseError(str(exc))
        if not qc:
            gi.accepted_qty, gi.rejected_qty = gi.received_qty, Decimal(0)
        gi.save()
    if qc:
        grn.status = 'QC_PENDING'
    else:
        grn.status = 'STOCK_UPDATED'
        grn.inspected_by, grn.inspected_at = user, timezone.now()
    grn.save()
    if not qc:
        update_po_receipt_status(grn)
    else:
        from apps.quality.services import on_grn_submitted   # one incoming inspection lot per stocked line
        on_grn_submitted(grn, user)
    return grn


@_tx.atomic
def inspect_grn(grn, results, user):
    """
    results: [{'id': grn_item_id, 'accepted_qty': x, 'rejected_qty': y, 'rejection_reason': '...'}]
    Every line must be inspected, and accepted + rejected must equal received.
    """
    if grn.status != 'QC_PENDING':
        raise PurchaseError("Only a GRN waiting for inspection can be inspected.")
    by_id = {str(r.get('id')): r for r in results or []}
    hold = stock.default_warehouse(grn.tenant, WarehouseKind.QUARANTINE)
    stores = grn.warehouse or stock.default_warehouse(grn.tenant)
    rejected_loc = stock.default_warehouse(grn.tenant, WarehouseKind.REJECTED)
    for gi in grn.items.select_related('item', 'po_item', 'batch'):
        r = by_id.get(str(gi.id))
        if r is None:
            raise PurchaseError(f"{gi.item.part_no}: inspection result missing.")
        acc, rej = Decimal(str(r.get('accepted_qty') or 0)), Decimal(str(r.get('rejected_qty') or 0))
        if acc < 0 or rej < 0 or acc + rej != gi.received_qty:
            raise PurchaseError(f"{gi.item.part_no}: accepted + rejected must equal the {gi.received_qty.normalize():f} received.")
        reason = (r.get('rejection_reason') or '').strip()
        if rej > 0 and not reason:
            raise PurchaseError(f"{gi.item.part_no}: give the rejection reason.")
        if gi.item.is_stockable:
            conv = _conv(gi.item)
            try:
                if acc > 0:
                    stock.transfer(grn.tenant, gi.item, hold, stores, acc * conv, batch=gi.batch, ref=_ref(grn),
                                   user=user, remarks='Accepted at incoming inspection')
                if rej > 0:
                    stock.transfer(grn.tenant, gi.item, hold, rejected_loc, rej * conv, batch=gi.batch, ref=_ref(grn),
                                   user=user, remarks=f'Rejected: {reason}')
            except stock.StockError as exc:
                raise PurchaseError(str(exc))
        gi.accepted_qty, gi.rejected_qty, gi.rejection_reason = acc, rej, reason
        gi.save(update_fields=['accepted_qty', 'rejected_qty', 'rejection_reason'])
        if rej > 0:
            from .models import VendorDebitNote
            VendorDebitNote.objects.create(
                tenant=grn.tenant, vendor=grn.vendor, reason='REJECTION', note_date=timezone.localdate(),
                grn=grn, grn_item=gi, quantity=rej, amount=round(rej * Decimal(gi.unit_cost), 2),
                tax_pct=gi.po_item.tax_pct if gi.po_item else 0,
                remarks=f"{gi.item.part_no}: {rej.normalize():f} rejected at inspection of {grn.grn_number} — {reason}",
                created_by=user)
    grn.status = 'STOCK_UPDATED'
    grn.inspected_by, grn.inspected_at = user, timezone.now()
    grn.save(update_fields=['status', 'inspected_by', 'inspected_at'])
    update_po_receipt_status(grn)
    from apps.quality.services import sync_grn   # close inspection lots decided here on the GRN screen
    sync_grn(grn, user)
    return grn


@_tx.atomic
def return_rejected_goods(note, user):
    """Send the rejected goods of a GRN debit note back to the vendor (stock out of the REJECTED location)."""
    if note.goods_returned:
        raise PurchaseError("These goods are already marked as returned.")
    gi = note.grn_item
    if not gi:
        raise PurchaseError("This debit note is not linked to a GRN line.")
    if gi.item.is_stockable:
        try:
            stock.issue(note.tenant, gi.item, stock.default_warehouse(note.tenant, WarehouseKind.REJECTED),
                        note.quantity * _conv(gi.item), batch=gi.batch, mtype=MovementType.RETURN,
                        ref={'type': 'DEBIT_NOTE', 'id': note.id, 'no': note.note_number}, user=user,
                        remarks=f"Returned to {note.vendor.name}")
        except stock.StockError as exc:
            raise PurchaseError(str(exc))
    note.goods_returned = True
    note.save(update_fields=['goods_returned'])
    return note


@_tx.atomic
def adjust_debit_note(note, invoice):
    """Set an open debit note off against one of the same vendor's bills."""
    if note.status != 'OPEN':
        raise PurchaseError("Only an open debit note can be adjusted.")
    if invoice.vendor_id != note.vendor_id:
        raise PurchaseError("The bill is from a different vendor.")
    if invoice.payment_status == 'PAID':
        raise PurchaseError("This bill is already paid.")
    if invoice.debit_note_amount + note.total_amount > invoice.total_amount:
        raise PurchaseError("Debit notes cannot be more than the bill amount.")
    note.status, note.adjusted_invoice = 'ADJUSTED', invoice
    note.save(update_fields=['status', 'adjusted_invoice'])
    invoice.debit_note_amount = invoice.debit_note_amount + note.total_amount
    invoice.save(update_fields=['debit_note_amount'])
    return note
