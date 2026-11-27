"""
The only way stock changes. Every function here runs inside a transaction, locks the balances it touches,
writes ledger lines and keeps Product.average_cost (weighted average, all locations) up to date.

    receive(...)   stock in at a rate (GRN, opening, + adjustment, production output, job-work return)
    issue(...)     stock out at the current average cost; returns the value taken out
    transfer(...)  move between locations; value unchanged (goods at a job worker stay ours)

Errors that the user must fix raise StockError with a readable message.
"""
import uuid
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from .models import Batch, BatchSource, MovementType, StockBalance, StockMovement, Warehouse, WarehouseKind

Q3 = Decimal('0.001')
Q4 = Decimal('0.0001')
Q2 = Decimal('0.01')


class StockError(Exception):
    pass


def _d(v):
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _lock_item(item):
    """Lock the item row so concurrent postings for it are serialised (keeps the average cost right)."""
    from apps.products.models import Product
    return Product.objects.select_for_update().get(pk=item.pk)


def item_on_hand(tenant, item):
    return StockBalance.objects.filter(tenant=tenant, item=item).aggregate(q=Sum('quantity'))['q'] or Decimal(0)


def _balance(tenant, item, warehouse, batch):
    bal, _ = StockBalance.objects.select_for_update().get_or_create(
        tenant=tenant, item=item, warehouse=warehouse, batch=batch, defaults={'quantity': 0})
    return bal


def _check(item, warehouse, batch, qty):
    if qty <= 0:
        raise StockError("Quantity must be more than zero.")
    if not item.is_stockable:
        raise StockError(f"{item.part_no} is not a stocked item.")
    if not warehouse.is_active:
        raise StockError(f"Location {warehouse.code} is inactive.")
    if item.tracking == 'BATCH' and batch is None:
        raise StockError(f"{item.part_no} is batch-tracked: choose a batch.")
    if batch is not None and batch.item_id != item.id:
        raise StockError(f"Batch {batch.batch_no} belongs to a different item.")


def _write(tenant, item, warehouse, batch, qty, rate, mtype, ref, user, posted_at, remarks='', group=None):
    on_hand = item_on_hand(tenant, item)
    return StockMovement.objects.create(
        tenant=tenant, posted_at=posted_at or timezone.now(), movement_type=mtype, item=item, warehouse=warehouse,
        batch=batch, quantity=qty, rate=rate.quantize(Q4, ROUND_HALF_UP),
        value=(qty * rate).quantize(Q2, ROUND_HALF_UP),
        balance_after=on_hand, average_cost_after=item.average_cost,
        reference_type=(ref or {}).get('type', ''), reference_id=str((ref or {}).get('id', '') or ''),
        reference_no=(ref or {}).get('no', ''), transfer_group=group, remarks=remarks[:255], created_by=user,
    )


@transaction.atomic
def receive(tenant, item, warehouse, qty, rate, *, batch=None, mtype=MovementType.RECEIPT, ref=None, user=None,
            posted_at=None, remarks=''):
    """Add stock at `rate` per stock unit and re-average the item's cost."""
    qty, rate = _d(qty), _d(rate)
    item = _lock_item(item)
    _check(item, warehouse, batch, qty)
    if rate < 0:
        raise StockError("Rate cannot be negative.")
    on_hand = item_on_hand(tenant, item)
    old_avg = _d(item.average_cost or 0)
    base = on_hand if on_hand > 0 else Decimal(0)
    new_avg = ((base * old_avg) + (qty * rate)) / (base + qty)
    bal = _balance(tenant, item, warehouse, batch)
    bal.quantity = F('quantity') + qty
    bal.save(update_fields=['quantity', 'updated_at'])
    item.average_cost = new_avg.quantize(Q4, ROUND_HALF_UP)
    item.save(update_fields=['average_cost', 'updated_at'])
    return _write(tenant, item, warehouse, batch, qty, rate, mtype, ref, user, posted_at, remarks)


@transaction.atomic
def issue(tenant, item, warehouse, qty, *, batch=None, mtype=MovementType.ISSUE, ref=None, user=None,
          posted_at=None, remarks=''):
    """Take stock out at the current average cost. Returns the movement (its value is negative)."""
    qty = _d(qty)
    item = _lock_item(item)
    _check(item, warehouse, batch, qty)
    bal = _balance(tenant, item, warehouse, batch)
    if bal.quantity < qty:
        where = f"{warehouse.code}" + (f", batch {batch.batch_no}" if batch else '')
        raise StockError(f"Not enough {item.part_no} at {where}: {bal.quantity.normalize():f} available, {qty.normalize():f} needed.")
    bal.quantity = F('quantity') - qty
    bal.save(update_fields=['quantity', 'updated_at'])
    return _write(tenant, item, warehouse, batch, -qty, _d(item.average_cost or 0), mtype, ref, user, posted_at, remarks)


@transaction.atomic
def transfer(tenant, item, from_wh, to_wh, qty, *, batch=None, mtype=MovementType.TRANSFER, ref=None, user=None,
             posted_at=None, remarks=''):
    """Move stock between two locations. Returns (out_line, in_line)."""
    if from_wh.pk == to_wh.pk:
        raise StockError("Choose two different locations.")
    qty = _d(qty)
    item = _lock_item(item)
    _check(item, from_wh, batch, qty)
    _check(item, to_wh, batch, qty)
    src = _balance(tenant, item, from_wh, batch)
    if src.quantity < qty:
        raise StockError(f"Not enough {item.part_no} at {from_wh.code}: {src.quantity.normalize():f} available.")
    src.quantity = F('quantity') - qty
    src.save(update_fields=['quantity', 'updated_at'])
    dst = _balance(tenant, item, to_wh, batch)
    dst.quantity = F('quantity') + qty
    dst.save(update_fields=['quantity', 'updated_at'])
    rate, group = _d(item.average_cost or 0), uuid.uuid4()
    out_line = _write(tenant, item, from_wh, batch, -qty, rate, mtype, ref, user, posted_at, remarks, group)
    in_line = _write(tenant, item, to_wh, batch, qty, rate, mtype, ref, user, posted_at, remarks, group)
    return out_line, in_line


# ───────────────────────────── helpers used by other apps
def default_warehouse(tenant, kind=WarehouseKind.STORES):
    """The default location of a kind; created on first use so a new company works out of the box."""
    wh = (Warehouse.objects.filter(tenant=tenant, kind=kind, is_active=True, is_default=True).first()
          or Warehouse.objects.filter(tenant=tenant, kind=kind, is_active=True).first())
    if wh:
        return wh
    names = {
        WarehouseKind.STORES: ('MAIN', 'Main stores'), WarehouseKind.WIP: ('WIP', 'Work in progress'),
        WarehouseKind.FINISHED: ('FG', 'Finished goods'), WarehouseKind.QUARANTINE: ('QC-HOLD', 'Quarantine (QC pending)'),
        WarehouseKind.REJECTED: ('REJ', 'Rejected'), WarehouseKind.SCRAP: ('SCRAP', 'Scrap yard'),
    }
    code, name = names.get(kind, (kind[:10], kind.title()))
    return Warehouse.objects.create(tenant=tenant, code=code, name=name, kind=kind, is_default=True)


def job_worker_location(tenant, vendor):
    """Each job worker gets its own location, created the first time goods are sent there."""
    wh = Warehouse.objects.filter(tenant=tenant, kind=WarehouseKind.JOB_WORKER, vendor=vendor).first()
    if wh:
        return wh
    code = f"JW-{str(vendor.pk)[:8].upper()}"
    return Warehouse.objects.create(tenant=tenant, code=code, name=f"At {vendor.name}", kind=WarehouseKind.JOB_WORKER,
                                    vendor=vendor, address=getattr(vendor, 'address', '') or '')


def get_or_create_batch(tenant, item, batch_no, *, heat_no='', mtc_ref='', supplier=None, source=BatchSource.PURCHASE,
                        received_on=None):
    batch_no = (batch_no or '').strip()
    if not batch_no:
        raise StockError(f"{item.part_no}: a batch number is needed.")
    batch, created = Batch.objects.get_or_create(
        tenant=tenant, item=item, batch_no=batch_no,
        defaults={'heat_no': heat_no, 'mtc_ref': mtc_ref, 'supplier': supplier, 'source': source,
                  'received_on': received_on or timezone.localdate()})
    if not created and heat_no and batch.heat_no and batch.heat_no != heat_no:
        raise StockError(f"Batch {batch_no} of {item.part_no} already exists with heat no. {batch.heat_no}.")
    if not created and heat_no and not batch.heat_no:
        batch.heat_no = heat_no
        batch.save(update_fields=['heat_no'])
    return batch


def next_doc_no(tenant, prefix, model, field='doc_no'):
    """PREFIX-YYYY-0001 style numbers, per company per year."""
    year = timezone.localdate().year
    stem = f"{prefix}-{year}-"
    last = (model.objects.filter(tenant=tenant, **{f"{field}__startswith": stem})
            .order_by(f"-{field}").values_list(field, flat=True).first())
    n = int(last.rsplit('-', 1)[-1]) + 1 if last else 1
    return f"{stem}{n:04d}"
