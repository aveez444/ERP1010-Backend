"""
Production planning (in SAP terms: MRP run / stock-requirements list, and capacity load). Nothing is stored:
the plan is worked out fresh each time from live data, and the planner turns the lines they want into documents.

    run_mrp(tenant)        net requirements per item, top level first (low-level code), with suggestions:
                             make → draft work order, buy → purchase indent
    convert(tenant, lines) create those draft work orders / one purchase indent
    capacity_load(tenant)  remaining standard hours on open work orders per work centre, by week, against capacity

Demand  open customer orders (OA lines not yet invoiced), material still to issue on open work orders,
        components of the make suggestions themselves (exploded through the active BOM), and the reorder level
        (Product.min_stock_level, kept as safety stock).
Supply  stock in stores / finished goods / quarantine, pieces still to come from open work orders,
        open purchase orders, and purchase indents not yet turned into a PO.
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.engineering.models import BOM, BOMStatus
from apps.products.models import Product
from apps.stock.models import StockBalance, WarehouseKind

from .models import OpMode, WOOperation, WOStatus, WorkOrder

ZERO = Decimal(0)
Q3 = Decimal('0.001')
WORKING_DAYS_PER_WEEK = 6

OPEN_WO = [WOStatus.DRAFT, WOStatus.RELEASED, WOStatus.IN_PROGRESS]
OPEN_PO = ['DRAFT', 'PENDING_APPROVAL', 'APPROVED', 'SENT', 'PARTIALLY_RECEIVED']
OPEN_INDENT = ['DRAFT', 'SUBMITTED', 'APPROVED']
SUPPLY_KINDS = [WarehouseKind.STORES, WarehouseKind.FINISHED, WarehouseKind.QUARANTINE]


def _d(v):
    if v in (None, ''):
        return ZERO
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _q(v):
    return _d(v).quantize(Q3, ROUND_HALF_UP)


# ───────────────────────────── BOM structure
def _active_boms(tenant):
    """{item_id: [(component, qty per piece incl. scrap)]} from every ACTIVE BOM."""
    out = {}
    for bom in BOM.objects.filter(tenant=tenant, status=BOMStatus.ACTIVE).prefetch_related('lines__component__unit'):
        bq = _d(bom.quantity) or Decimal(1)
        out[bom.item_id] = [(l.component, _d(l.quantity) / bq * (1 + _d(l.scrap_percent) / 100)) for l in bom.lines.all()]
    return out


def _low_level_codes(boms):
    """Deepest level each item appears at (0 = top). Items are planned in this order so all demand is known first."""
    level = defaultdict(int)

    def walk(item_id, depth, path):
        if item_id in path:          # cyclic BOM: stop rather than loop forever
            return
        for comp, _ in boms.get(item_id, []):
            if depth + 1 > level[comp.pk]:
                level[comp.pk] = depth + 1
            walk(comp.pk, depth + 1, path | {item_id})

    for item_id in list(boms):
        walk(item_id, 0, frozenset())
    return level


# ───────────────────────────── demand and supply
def _sales_demand(tenant, today):
    from apps.orders.models import OALineItem
    from apps.logistics.models import SalesInvoiceLineItem
    lines = (OALineItem.objects.filter(oa__tenant=tenant, oa__order__isnull=False, product__isnull=False,
                                       product__is_stockable=True, oa__is_cancelled=False)
             .exclude(oa__order__status='COMPLETED')
             .select_related('oa__order', 'oa__commercial_terms', 'product'))
    invoiced = dict(SalesInvoiceLineItem.objects.filter(oa_line_item__in=lines).exclude(invoice__status='CANCELLED')
                    .values_list('oa_line_item').annotate(q=Sum('quantity')).values_list('oa_line_item', 'q'))
    out = []
    for l in lines:
        open_qty = _d(l.quantity) - _d(invoiced.get(l.pk))
        if open_qty <= 0:
            continue
        order = l.oa.order
        terms = getattr(l.oa, 'commercial_terms', None)
        due = terms.schedule_dispatch_date if terms and terms.schedule_dispatch_date else None
        if not due and terms and terms.delivery_period_weeks:
            due = order.created_at.date() + timedelta(weeks=terms.delivery_period_weeks)
        out.append((l.product, {'type': 'SALES', 'ref': order.order_number, 'qty': open_qty, 'date': due or today}))
    return out


def _wo_material_demand(tenant, today):
    out = []
    wos = (WorkOrder.objects.filter(tenant=tenant, status__in=OPEN_WO + [WOStatus.COMPLETED])
           .prefetch_related('materials__item'))
    for wo in wos:
        for m in wo.materials.all():
            if m.item.is_stockable and m.to_issue > 0:
                out.append((m.item, {'type': 'WORK_ORDER', 'ref': wo.wo_number, 'qty': m.to_issue,
                                     'date': wo.planned_start or today}))
    return out


def _supply(tenant, today):
    """{item_id: [rows]} plus {item_id: on hand}."""
    from apps.purchase.models import PurchaseIndentItem, PurchaseOrderItem
    rows = defaultdict(list)
    on_hand = defaultdict(lambda: ZERO)
    for item_id, q in (StockBalance.objects.filter(tenant=tenant, warehouse__kind__in=SUPPLY_KINDS, quantity__gt=0)
                       .values_list('item_id').annotate(q=Sum('quantity')).values_list('item_id', 'q')):
        on_hand[item_id] = _d(q)
    for wo in WorkOrder.objects.filter(tenant=tenant, status__in=OPEN_WO):
        left = _d(wo.quantity) - _d(wo.completed_qty) - _d(wo.scrapped_qty)
        if left > 0:
            rows[wo.item_id].append({'type': 'WORK_ORDER', 'ref': wo.wo_number, 'qty': left,
                                     'date': wo.planned_end or today, 'firm': wo.status != WOStatus.DRAFT})
    for pi in (PurchaseOrderItem.objects.filter(po__tenant=tenant, po__status__in=OPEN_PO)
               .select_related('po', 'item')):
        pend = _d(pi.quantity) - _d(pi.received_qty)
        if pend <= 0:
            continue
        conv = _d(pi.item.purchase_conversion or 1) if pi.item.purchase_unit_id else Decimal(1)
        rows[pi.item_id].append({'type': 'PURCHASE_ORDER', 'ref': pi.po.po_number, 'qty': pend * conv,
                                 'date': pi.po.delivery_date or today, 'firm': pi.po.status != 'DRAFT'})
    # Indents still waiting for a PO (once a PO exists for the indent, the PO line above counts instead).
    for ii in (PurchaseIndentItem.objects.filter(indent__tenant=tenant, indent__status__in=OPEN_INDENT)
               .exclude(indent__rfqs__purchase_orders__isnull=False).select_related('indent').distinct()):
        pend = _d(ii.required_qty) - _d(ii.fulfilled_qty)
        if pend > 0:
            rows[ii.item_id].append({'type': 'INDENT', 'ref': ii.indent.indent_number, 'qty': pend,
                                     'date': ii.indent.required_by_date or today, 'firm': False})
    return rows, on_hand


# ───────────────────────────── MRP
def run_mrp(tenant):
    today = timezone.localdate()
    boms = _active_boms(tenant)
    llc = _low_level_codes(boms)
    demand = defaultdict(list)
    items = {}
    for item, row in _sales_demand(tenant, today) + _wo_material_demand(tenant, today):
        items[item.pk] = item
        demand[item.pk].append(row)
    supply, on_hand = _supply(tenant, today)
    safety_items = Product.objects.filter(tenant=tenant, is_active=True, is_stockable=True, min_stock_level__gt=0)
    for it in safety_items:
        items[it.pk] = it
    # Components of everything that may be made, so planned make orders can explode into them.
    pending = list(items)
    while pending:
        iid = pending.pop()
        for comp, _ in boms.get(iid, []):
            if comp.pk not in items:
                items[comp.pk] = comp
                pending.append(comp.pk)
    prods = {p.pk: p for p in Product.objects.filter(pk__in=list(items)).select_related('unit')}

    result = []
    for iid in sorted(prods, key=lambda i: (llc.get(i, 0), prods[i].part_no or '')):
        item = prods[iid]
        dem = sorted(demand.get(iid, []), key=lambda r: r['date'])
        sup = sorted(supply.get(iid, []), key=lambda r: r['date'])
        safety = _d(item.min_stock_level)
        stock = on_hand[iid]
        total_dem = sum((r['qty'] for r in dem), ZERO)
        total_sup = sum((r['qty'] for r in sup), ZERO)
        if not dem and not sup and stock >= safety:
            continue
        net = total_dem + safety - stock - total_sup
        make = item.is_manufactured and iid in boms
        mode = 'make' if make else 'buy' if item.is_purchasable else 'none'
        suggested = ZERO
        if net > 0:
            suggested = max(net, _d(item.reorder_qty))
            if item.unit and (item.unit.symbol or '').upper() in ('NOS', 'NO', 'PCS', 'EA', 'SET', 'SETS'):
                suggested = suggested.to_integral_value(ROUND_CEILING)
        need = dem[0]['date'] if dem else today
        # First date the projected stock goes below safety stock = when the new supply is needed.
        running = stock
        events = sorted([(r['date'], -r['qty']) for r in dem] + [(r['date'], r['qty']) for r in sup], key=lambda e: (e[0], e[1] < 0))
        for d, q in events:
            running += q
            if running < safety:
                need = d
                break
        lead = int(item.lead_time_days or 0)
        order_by = need - timedelta(days=lead)
        message = ''
        if suggested > 0 and mode == 'none':
            message = ('No active BOM: activate one to plan a work order.' if item.is_manufactured
                       else 'Neither made nor purchasable: check the item master.')
        result.append({
            'item_id': str(iid), 'part_no': item.part_no, 'name': item.name, 'item_type': item.item_type,
            'unit': item.unit.symbol if item.unit_id else '', 'level': llc.get(iid, 0), 'mode': mode,
            'lead_time_days': lead, 'on_hand': _q(stock), 'safety_stock': _q(safety),
            'demand': [{**r, 'qty': _q(r['qty'])} for r in dem], 'supply': [{**r, 'qty': _q(r['qty'])} for r in sup],
            'total_demand': _q(total_dem), 'total_supply': _q(total_sup), 'net': _q(net), 'suggested_qty': _q(suggested),
            'need_date': need, 'order_by': order_by, 'late': suggested > 0 and order_by < today, 'message': message,
            'sales_refs': sorted({r['ref'] for r in dem if r['type'] == 'SALES'}),
        })
        if suggested > 0 and make:
            for comp, per in boms[iid]:
                if comp.is_stockable:
                    demand[comp.pk].append({'type': 'PLANNED', 'ref': f"Planned {item.part_no}", 'qty': suggested * per,
                                            'date': order_by})
    return {'run_at': timezone.now(), 'today': today, 'items': result,
            'summary': {'items': len(result), 'to_make': sum(1 for r in result if r['suggested_qty'] > 0 and r['mode'] == 'make'),
                        'to_buy': sum(1 for r in result if r['suggested_qty'] > 0 and r['mode'] == 'buy'),
                        'late': sum(1 for r in result if r['late']),
                        'problems': sum(1 for r in result if r['message'])}}


class PlanningError(Exception):
    pass


@transaction.atomic
def convert(tenant, lines, user=None):
    """
    lines: [{item (Product), quantity, need_date, order_by, sales_ref}]. Manufactured items with an active BOM become
    draft work orders; the rest go on one draft purchase indent (type PRODUCTION).
    """
    from apps.purchase.models import IndentType, PurchaseIndent, PurchaseIndentItem
    from apps.stock.services import item_on_hand
    from . import services
    made, indent = [], None
    for l in lines:
        item, qty = l['item'], _d(l['quantity'])
        if qty <= 0:
            continue
        if item.is_manufactured and services.active_bom(tenant, item):
            try:
                wo = services.create_work_order(tenant, item, qty, user, planned_start=l.get('order_by'),
                                                planned_end=l.get('need_date'), sales_order_ref=l.get('sales_ref') or '',
                                                remarks='Planned by MRP')
            except services.ProductionError as e:
                raise PlanningError(f"{item.part_no}: {e}")
            made.append({'id': str(wo.pk), 'wo_number': wo.wo_number, 'part_no': item.part_no, 'quantity': wo.quantity})
        elif item.is_purchasable:
            if indent is None:
                indent = PurchaseIndent.objects.create(
                    tenant=tenant, indent_type=IndentType.PRODUCTION, raised_by=user, department='Production planning',
                    job_order_ref='MRP', remarks=f"Raised from the MRP run of {timezone.localdate():%d-%m-%Y}.")
            PurchaseIndentItem.objects.create(indent=indent, item=item, required_qty=qty,
                                              uom=item.unit.symbol if item.unit_id else 'NOS',
                                              available_qty_at_time=item_on_hand(tenant, item),
                                              specifications=f"Needed by {l['need_date']:%d-%m-%Y}" if l.get('need_date') else '')
            if l.get('need_date') and (indent.required_by_date is None or l['need_date'] < indent.required_by_date):
                indent.required_by_date = l['need_date']
                indent.save(update_fields=['required_by_date'])
        else:
            raise PlanningError(f"{item.part_no} can be neither made (no active BOM) nor bought.")
    return {'work_orders': made,
            'indent': {'id': str(indent.pk), 'indent_number': indent.indent_number, 'lines': indent.items.count()} if indent else None}


# ───────────────────────────── capacity
def capacity_load(tenant, weeks=6):
    """
    Remaining standard hours of in-house steps on open work orders, per work centre and week.
    A step's load falls in the week of its work order's planned start (else planned end, else this week);
    anything planned before this week counts as overdue, in this week's bucket. Draft orders are shown apart.
    """
    from apps.engineering.models import WorkCentre
    today = timezone.localdate()
    start = today - timedelta(days=today.weekday())
    buckets = [start + timedelta(weeks=i) for i in range(weeks)]
    centres = {wc.pk: wc for wc in WorkCentre.objects.filter(tenant=tenant, is_active=True)}
    rows = {}

    def row_for(wc):
        key = wc.pk if wc else None
        if key not in rows:
            per_week = (wc.hours_per_day * WORKING_DAYS_PER_WEEK) if wc else ZERO
            rows[key] = {'work_centre': str(wc.pk) if wc else None, 'code': wc.code if wc else '—',
                         'name': wc.name if wc else 'No work centre on the step', 'hours_per_day': wc.hours_per_day if wc else ZERO,
                         'weeks': [{'week_start': b, 'firm_hours': ZERO, 'draft_hours': ZERO, 'available_hours': per_week}
                                   for b in buckets],
                         'later_hours': ZERO, 'overdue_hours': ZERO, 'total_hours': ZERO, 'operations': []}
        return rows[key]

    for wc in centres.values():
        row_for(wc)
    ops = (WOOperation.objects.filter(work_order__tenant=tenant, work_order__status__in=OPEN_WO, mode=OpMode.IN_HOUSE)
           .select_related('work_order__item', 'work_centre', 'bom_operation'))
    for op in ops:
        wo = op.work_order
        done = _d(op.good_qty) + _d(op.reject_qty)
        left = max(_d(wo.quantity) - done, ZERO)
        if left <= 0:
            continue
        minutes = left * _d(op.std_minutes_per_piece)
        if done == 0 and op.bom_operation_id:
            minutes += _d(op.bom_operation.setup_minutes)
        hours = (minutes / 60).quantize(Decimal('0.01'))
        if hours <= 0:
            continue
        wc = op.work_centre if op.work_centre_id else None
        r = row_for(wc)
        when = wo.planned_start or wo.planned_end or today
        firm = wo.status != WOStatus.DRAFT
        overdue = when < start
        idx = 0 if overdue else (when - start).days // 7
        if idx < weeks:
            r['weeks'][idx]['firm_hours' if firm else 'draft_hours'] += hours
        else:
            r['later_hours'] += hours
        if overdue:
            r['overdue_hours'] += hours
        r['total_hours'] += hours
        r['operations'].append({'work_order': str(wo.pk), 'wo_number': wo.wo_number, 'part_no': wo.item.part_no,
                                'status': wo.status, 'priority': wo.priority, 'sequence': op.sequence, 'name': op.name,
                                'pieces_left': left, 'hours': hours, 'week_start': buckets[idx] if idx < weeks else None,
                                'planned_start': wo.planned_start, 'planned_end': wo.planned_end, 'overdue': overdue})
    out = []
    for r in rows.values():
        for w in r['weeks']:
            load = w['firm_hours'] + w['draft_hours']
            w['load_pct'] = (load * 100 / w['available_hours']).quantize(Decimal('0.1')) if w['available_hours'] else None
        hpd = _d(r['hours_per_day'])
        r['days_of_work'] = (r['total_hours'] / hpd).quantize(Decimal('0.1')) if hpd else None
        r['operations'].sort(key=lambda o: (o['planned_start'] or o['planned_end'] or today, o['wo_number'], o['sequence']))
        out.append(r)
    out.sort(key=lambda r: (r['work_centre'] is None, -(r['days_of_work'] or 0), r['code']))
    return {'weeks': buckets, 'working_days_per_week': WORKING_DAYS_PER_WEEK, 'work_centres': out}
