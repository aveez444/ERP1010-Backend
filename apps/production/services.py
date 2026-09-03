# apps/production/services.py
"""
Business logic layer for production. Views should stay thin and call into
these functions — same pattern as apps/mrp/services.py. Nothing here should
be called directly from a template or another app's model; other apps should
only ever go through this module or the soft-link fields on the models
(reference_type/reference_id, ncr_id) to stay decoupled.
"""

from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import (
    ProductionOrder,
    ProductionOperation,
    OperationLogEntry,
    ProductionHold,
    RoutingTemplate,
    OperationStatus,
    ProductionOrderStatus,
)


# ─────────────────────────────────────────────────────────────────────────────
# Order creation — clones a routing template into real operations
# ─────────────────────────────────────────────────────────────────────────────

def resolve_routing_template(item, item_category=None):
    """
    Item-specific template wins over category template — mirrors
    apps.qc.services' InspectionPlan resolution.
    """
    template = (RoutingTemplate.objects
                .filter(tenant=item.tenant, item=item, is_active=True)
                .first())
    if template:
        return template
    if item_category:
        return (RoutingTemplate.objects
                .filter(tenant=item.tenant, item_category=item_category, is_active=True)
                .first())
    return None


@transaction.atomic
def create_production_order(
    *, tenant, project, item, created_by,
    routing_template=None, batch=None, parent_order=None,
    engineering_package=None, unit_serial='', quantity=1,
    planned_start=None, planned_end=None,
):
    """
    Creates a ProductionOrder and clones the routing template's steps into
    real ProductionOperation rows. If no routing_template is passed, it's
    resolved from item -> item_category. If none is found, the order is
    still created with zero operations — the production engineer can add
    them manually (ad hoc routing).
    """
    if routing_template is None:
        routing_template = resolve_routing_template(item, getattr(item, 'category', None))

    order = ProductionOrder.objects.create(
        tenant=tenant,
        project=project,
        batch=batch,
        parent_order=parent_order,
        item=item,
        engineering_package=engineering_package,
        unit_serial=unit_serial,
        quantity=quantity,
        status=ProductionOrderStatus.PLANNING,
        planned_start=planned_start,
        planned_end=planned_end,
        created_by=created_by,
    )

    if routing_template:
        step_to_operation = {}
        for step in routing_template.steps.all().order_by('sequence'):
            op = ProductionOperation.objects.create(
                production_order=order,
                routing_step=step,
                sequence=step.sequence,
                name=step.name,
                work_center=step.work_center,
                planned_hours=step.standard_hours,
                planned_qty=quantity,
            )
            step_to_operation[step.id] = op

        # Second pass to wire up depends_on now that all operations exist
        for step in routing_template.steps.all():
            if step.depends_on_step_id:
                op = step_to_operation[step.id]
                op.depends_on = step_to_operation.get(step.depends_on_step_id)
                op.save(update_fields=['depends_on'])

    return order


# ─────────────────────────────────────────────────────────────────────────────
# Operation lifecycle
# ─────────────────────────────────────────────────────────────────────────────

def start_operation(operation, user):
    if operation.depends_on_id:
        operation.depends_on.refresh_from_db()
        if operation.depends_on.status != OperationStatus.COMPLETED:
            raise ValidationError(
                f"Cannot start '{operation.name}' - predecessor "
                f"'{operation.depends_on.name}' is not yet completed."
            )
    if operation.status == OperationStatus.ON_HOLD:
        raise ValidationError("Operation is on hold — resolve the hold before starting.")

    operation.status = OperationStatus.IN_PROGRESS
    if not operation.actual_start:
        operation.actual_start = timezone.now()
    operation.save(update_fields=['status', 'actual_start'])

    order = operation.production_order
    if order.status == ProductionOrderStatus.RELEASED:
        order.status = ProductionOrderStatus.IN_PROGRESS
        if not order.actual_start:
            order.actual_start = timezone.now()
        order.save(update_fields=['status', 'actual_start'])

    return operation


@transaction.atomic
def log_operation_progress(operation, user, *, date, hours_logged,
                            qty_completed_today=Decimal('0'),
                            qty_rejected_today=Decimal('0'), notes=''):
    """
    The daily confirmation. Writes the audit-trail row, then syncs the
    denormalized rollups on the operation. Auto-completes the operation
    when completed_qty reaches planned_qty — the plant supervisor doesn't
    need a separate "mark complete" click for the normal case.
    """
    if operation.status not in (OperationStatus.IN_PROGRESS, OperationStatus.NOT_STARTED):
        raise ValidationError(f"Cannot log progress on an operation that is {operation.status}.")

    if operation.status == OperationStatus.NOT_STARTED:
        start_operation(operation, user)
        operation.refresh_from_db()

    entry = OperationLogEntry.objects.create(
        operation=operation,
        date=date,
        logged_by=user,
        hours_logged=hours_logged,
        qty_completed_today=qty_completed_today,
        qty_rejected_today=qty_rejected_today,
        notes=notes,
    )

    operation.actual_hours = (operation.actual_hours or Decimal('0')) + hours_logged
    operation.completed_qty = (operation.completed_qty or Decimal('0')) + qty_completed_today
    operation.rejected_qty = (operation.rejected_qty or Decimal('0')) + qty_rejected_today

    update_fields = ['actual_hours', 'completed_qty', 'rejected_qty']

    if operation.completed_qty >= operation.planned_qty and operation.status != OperationStatus.COMPLETED:
        operation.status = OperationStatus.COMPLETED
        operation.actual_end = timezone.now()
        update_fields += ['status', 'actual_end']

    operation.save(update_fields=update_fields)

    if operation.status == OperationStatus.COMPLETED:
        _maybe_close_order(operation.production_order)

    return entry


def _maybe_close_order(order):
    """If every operation on an order is COMPLETED, close the order too."""
    ops = list(order.operations.all())
    if ops and all(op.status == OperationStatus.COMPLETED for op in ops):
        order.status = ProductionOrderStatus.COMPLETED
        order.actual_end = timezone.now()
        order.save(update_fields=['status', 'actual_end'])

        # If this was a sub-order, check whether the parent can now start
        if order.parent_order_id:
            siblings = order.parent_order.sub_orders.all()
            if all(s.status == ProductionOrderStatus.COMPLETED for s in siblings):
                parent = order.parent_order
                if parent.status == ProductionOrderStatus.PLANNING:
                    parent.status = ProductionOrderStatus.RELEASED
                    parent.save(update_fields=['status'])


# ─────────────────────────────────────────────────────────────────────────────
# Holds
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def raise_hold(operation, user, *, reason, notes='', ncr_id=None):
    hold = ProductionHold.objects.create(
        operation=operation,
        reason=reason,
        notes=notes,
        ncr_id=ncr_id,
        raised_by=user,
    )
    operation.status = OperationStatus.ON_HOLD
    operation.save(update_fields=['status'])
    return hold


@transaction.atomic
def resolve_hold(hold, user):
    if hold.resolved_at:
        raise ValidationError("Hold is already resolved.")

    hold.resolved_by = user
    hold.resolved_at = timezone.now()
    hold.save(update_fields=['resolved_by', 'resolved_at'])

    operation = hold.operation
    still_open = operation.holds.filter(resolved_at__isnull=True).exists()
    if not still_open and operation.status == OperationStatus.ON_HOLD:
        operation.status = (
            OperationStatus.IN_PROGRESS if operation.actual_start else OperationStatus.NOT_STARTED
        )
        operation.save(update_fields=['status'])

    return hold


def reopen_operation_from_ncr(operation, ncr, user=None):
    """
    Called from apps.qc when an NCR against a production reference is
    dispositioned as REWORK. Kept as a plain function (not a signal) so
    apps.qc stays decoupled — it calls this explicitly rather than
    apps.production subscribing to apps.qc's signals.
    """
    return raise_hold(
        operation, user,
        reason='QC_REJECT',
        notes=f'Reopened from NCR {getattr(ncr, "ncr_number", ncr)}',
        ncr_id=getattr(ncr, 'id', ncr),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Dashboard aggregation
# ─────────────────────────────────────────────────────────────────────────────

def get_open_holds(tenant, project=None):
    qs = ProductionHold.objects.filter(
        operation__production_order__tenant=tenant, resolved_at__isnull=True
    ).select_related('operation', 'operation__production_order', 'raised_by')
    if project:
        qs = qs.filter(operation__production_order__project=project)
    return qs.order_by('raised_at')


def get_project_rollup(project):
    orders = project.production_orders.filter(parent_order__isnull=True)
    rows = []
    for order in orders:
        rows.append({
            'production_order_number': order.production_order_number,
            'item_name': order.item.name,
            'status': order.status,
            'progress_pct': round(float(order.progress_pct), 1),
            'planned_end': order.planned_end,
            'open_holds': ProductionHold.objects.filter(
                operation__production_order=order, resolved_at__isnull=True
            ).count(),
        })
    return rows


def get_work_center_load(tenant):
    from django.db.models import Count
    return (ProductionOperation.objects
            .filter(production_order__tenant=tenant, status=OperationStatus.IN_PROGRESS)
            .values('work_center__code', 'work_center__name')
            .annotate(operations_in_progress=Count('id'))
            .order_by('-operations_in_progress'))
