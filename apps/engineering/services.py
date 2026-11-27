"""
BOM logic: cycle check, cloning, and the standard cost roll-up.

Standard cost of a manufactured item (per piece), from its ACTIVE BOM:
    material   = Σ component standard cost × quantity × (1 + scrap %)
    in-house   = Σ minutes per piece ÷ 60 × work-centre hourly rate      (IN_HOUSE and EITHER steps)
    job work   = Σ per-piece job-work rate                               (JOB_WORK steps)
    overhead   = overhead % × (bought-in material + in-house + job work at this level)
    total      = (material + in-house + job work + overhead) ÷ BOM quantity

Overhead is charged once on every rupee: a manufactured component already carries its own overhead,
so the parent does not add overhead on it again.

A component without an active BOM is valued at its average cost, else its purchase price per stock unit, else 0.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .models import BOM, BOMLine, BOMOperation, BOMStatus, ManufacturingSettings, OperationMode

FOUR = Decimal('0.0001')
TWO = Decimal('0.01')


class BOMError(Exception):
    """A business-rule problem with a BOM; the message is shown to the user."""


def _q(value, places=FOUR):
    return Decimal(value).quantize(places, rounding=ROUND_HALF_UP)


def active_bom(item):
    return BOM.objects.filter(tenant=item.tenant, item=item, status=BOMStatus.ACTIVE).first()


# ─────────────────────────────── cycle check
def find_cycle(bom):
    """
    Return the chain of part numbers that loops back to the BOM's own item, or None.
    Follows ACTIVE BOMs of components (and this draft's own lines).
    """
    target = bom.item_id

    def walk(item_id, path, seen):
        if item_id in seen:
            return None
        seen.add(item_id)
        child_bom = BOM.objects.filter(tenant=bom.tenant, item_id=item_id, status=BOMStatus.ACTIVE).first()
        if not child_bom:
            return None
        for line in child_bom.lines.select_related('component'):
            if line.component_id == target:
                return path + [line.component.part_no]
            found = walk(line.component_id, path + [line.component.part_no], seen)
            if found:
                return found
        return None

    seen = set()
    for line in bom.lines.select_related('component'):
        if line.component_id == target:
            return [bom.item.part_no, line.component.part_no]
        found = walk(line.component_id, [bom.item.part_no, line.component.part_no], seen)
        if found:
            return found
    return None


# ─────────────────────────────── cloning / revisions
def next_revision(tenant, item):
    current = BOM.objects.filter(tenant=tenant, item=item).aggregate(m=Max('revision'))['m']
    return (current or 0) + 1


@transaction.atomic
def clone_bom(source, target_item=None, user=None, change_note=''):
    """Copy a BOM (lines + operations) as a new DRAFT revision of target_item (default: the same item)."""
    item = target_item or source.item
    if source.lines.filter(component=item).exists():
        raise BOMError(f"{item.part_no} is a component of this BOM, so the BOM cannot be copied to it.")
    new = BOM.objects.create(
        tenant=source.tenant, item=item, revision=next_revision(source.tenant, item),
        status=BOMStatus.DRAFT, quantity=source.quantity, remarks=source.remarks,
        change_note=change_note or (f"Copied from {source.item.part_no} rev {source.revision}"),
        created_by=user,
    )
    BOMLine.objects.bulk_create([
        BOMLine(bom=new, sequence=l.sequence, component_id=l.component_id, quantity=l.quantity,
                scrap_percent=l.scrap_percent, remarks=l.remarks)
        for l in source.lines.all()
    ])
    BOMOperation.objects.bulk_create([
        BOMOperation(bom=new, sequence=o.sequence, name=o.name, process_type_id=o.process_type_id, mode=o.mode,
                     work_centre_id=o.work_centre_id, std_minutes_per_piece=o.std_minutes_per_piece,
                     setup_minutes=o.setup_minutes, default_vendor_id=o.default_vendor_id,
                     job_work_rate=o.job_work_rate, instructions=o.instructions)
        for o in source.operations.all()
    ])
    return new


# ─────────────────────────────── validation before activation
def validate_for_activation(bom):
    problems = []
    if not bom.item.is_manufactured:
        problems.append(f"{bom.item.part_no} is not marked as manufactured.")
    if not bom.lines.exists():
        problems.append("The BOM has no component lines.")
    if bom.quantity <= 0:
        problems.append("BOM quantity must be more than zero.")
    for line in bom.lines.select_related('component'):
        if line.quantity <= 0:
            problems.append(f"Line {line.sequence} ({line.component.part_no}): quantity must be more than zero.")
    for op in bom.operations.select_related('work_centre'):
        if op.mode in (OperationMode.IN_HOUSE, OperationMode.EITHER) and not op.work_centre_id:
            problems.append(f"Op {op.sequence} ({op.name}): an in-house step needs a work centre.")
    cycle = find_cycle(bom)
    if cycle:
        problems.append("Circular BOM: " + " → ".join(cycle))
    return problems


# ─────────────────────────────── costing
def purchased_unit_cost(item):
    """Cost per stock unit of an item that is bought, not made."""
    if item.average_cost and item.average_cost > 0:
        return Decimal(item.average_cost)
    if item.default_purchase_price:
        conv = item.purchase_conversion or Decimal(1)
        return Decimal(item.default_purchase_price) / Decimal(conv)
    return Decimal(0)


def operation_cost(op):
    """(in_house, job_work) cost per piece for one routing step, using its default route."""
    if op.mode == OperationMode.JOB_WORK:
        return Decimal(0), Decimal(op.job_work_rate or 0)
    rate = op.work_centre.hourly_rate if op.work_centre_id else Decimal(0)
    return Decimal(op.std_minutes_per_piece or 0) / Decimal(60) * Decimal(rate), Decimal(0)


def cost_breakdown(bom, overhead_percent=None, _memo=None, _stack=None):
    """
    Full standard-cost breakdown of one BOM, per piece of its item.
    Components with their own active BOM are costed recursively (memoised); a loop raises BOMError.
    """
    memo = {} if _memo is None else _memo
    stack = set() if _stack is None else _stack
    if overhead_percent is None:
        overhead_percent = ManufacturingSettings.for_tenant(bom.tenant).overhead_percent
    oh_rate = Decimal(overhead_percent) / Decimal(100)

    if bom.item_id in stack:
        raise BOMError(f"Circular BOM at {bom.item.part_no}.")
    stack = stack | {bom.item_id}

    lines_out, material, bought_material = [], Decimal(0), Decimal(0)
    for line in bom.lines.select_related('component'):
        comp = line.component
        unit_cost, made = item_unit_cost(comp, overhead_percent, memo, stack)
        ext = unit_cost * line.gross_quantity
        material += ext
        if not made:
            bought_material += ext
        lines_out.append({
            'sequence': line.sequence, 'component_id': str(comp.id), 'part_no': comp.part_no, 'name': comp.name,
            'quantity': str(line.quantity), 'scrap_percent': str(line.scrap_percent),
            'unit_cost': str(_q(unit_cost)), 'extended_cost': str(_q(ext)),
            'source': 'BOM' if made else 'PURCHASE',
        })

    ops_out, in_house, job_work = [], Decimal(0), Decimal(0)
    for op in bom.operations.select_related('work_centre', 'process_type', 'default_vendor'):
        ih, jw = operation_cost(op)
        in_house += ih
        job_work += jw
        ops_out.append({
            'sequence': op.sequence, 'name': op.name, 'mode': op.mode,
            'work_centre': op.work_centre.code if op.work_centre_id else None,
            'minutes_per_piece': str(op.std_minutes_per_piece),
            'hourly_rate': str(op.work_centre.hourly_rate) if op.work_centre_id else None,
            'job_work_rate': str(op.job_work_rate),
            'cost_per_piece': str(_q(ih + jw)),
        })

    qty = Decimal(bom.quantity) if bom.quantity else Decimal(1)
    # Line quantities are for the whole BOM quantity; routing times/rates are per piece.
    material_pp = material / qty
    bought_pp = bought_material / qty
    overhead_pp = (bought_pp + in_house + job_work) * oh_rate
    total_pp = material_pp + in_house + job_work + overhead_pp
    return {
        'bom_id': str(bom.id), 'item_id': str(bom.item_id), 'part_no': bom.item.part_no, 'revision': bom.revision,
        'bom_quantity': str(bom.quantity), 'overhead_percent': str(overhead_percent),
        'material': str(_q(material_pp)), 'in_house': str(_q(in_house)), 'job_work': str(_q(job_work)),
        'overhead': str(_q(overhead_pp)), 'total': str(_q(total_pp)),
        'lines': lines_out, 'operations': ops_out,
    }


def item_unit_cost(item, overhead_percent, memo, stack):
    """(cost per piece, is_made) for any item. Made = has an active BOM."""
    if item.id in memo:
        return memo[item.id]
    bom = active_bom(item) if item.is_manufactured else None
    if bom:
        result = (Decimal(cost_breakdown(bom, overhead_percent, memo, stack)['total']), True)
    else:
        result = (purchased_unit_cost(item), False)
    memo[item.id] = result
    return result


def where_used_ids(item, tenant):
    """Every item whose ACTIVE BOM uses this item, directly or further up."""
    found, frontier = set(), {item.id}
    while frontier:
        parents = set(BOMLine.objects.filter(
            bom__tenant=tenant, bom__status=BOMStatus.ACTIVE, component_id__in=frontier,
        ).values_list('bom__item_id', flat=True)) - found
        found |= parents
        frontier = parents
    return found


@transaction.atomic
def roll_up(tenant, item_ids=None):
    """
    Recalculate and save standard_cost for manufactured items with an active BOM.
    item_ids=None → every such item of the company. Returns {part_no: new cost}.
    """
    from apps.products.models import Product

    oh = ManufacturingSettings.for_tenant(tenant).overhead_percent
    boms = BOM.objects.filter(tenant=tenant, status=BOMStatus.ACTIVE, item__is_manufactured=True).select_related('item')
    if item_ids is not None:
        boms = boms.filter(item_id__in=item_ids)
    memo, changed = {}, {}
    for bom in boms:
        cost, _ = item_unit_cost(bom.item, oh, memo, set())
        cost = _q(cost)
        if bom.item.standard_cost != cost:
            Product.objects.filter(pk=bom.item_id).update(standard_cost=cost, updated_at=timezone.now())
        changed[bom.item.part_no] = str(cost)
    return changed


def roll_up_item_and_parents(item):
    return roll_up(item.tenant, {item.id} | where_used_ids(item, item.tenant))


@transaction.atomic
def activate(bom, user):
    """Make this DRAFT the item's ACTIVE BOM; the previous ACTIVE one becomes OBSOLETE. Re-costs the item and its parents."""
    if bom.status != BOMStatus.DRAFT:
        raise BOMError("Only a draft BOM can be activated.")
    problems = validate_for_activation(bom)
    if problems:
        raise BOMError(problems)
    BOM.objects.filter(tenant=bom.tenant, item=bom.item, status=BOMStatus.ACTIVE).update(status=BOMStatus.OBSOLETE)
    bom.status = BOMStatus.ACTIVE
    bom.activated_by = user
    bom.activated_at = timezone.now()
    bom.save(update_fields=['status', 'activated_by', 'activated_at', 'updated_at'])
    return roll_up_item_and_parents(bom.item)
