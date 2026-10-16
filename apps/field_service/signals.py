"""
apps/field_service/signals.py

Django signal handlers for the field_service app:
1. Auto-create ServiceContract records from qualifying Order / OA service line items
   when an Order enters 'IN_PROGRESS' status.
2. Track and decrement ServiceContract man-day entitlement when a ServiceVisit
   is approved, marking the contract as 'EXHAUSTED' once all days are used.
"""

import logging
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save, pre_save, post_delete
from django.dispatch import receiver

from apps.orders.models import Order
from apps.field_service.models import ServiceContract, ServiceVisit, ServiceTicket

logger = logging.getLogger(__name__)

# Direct service billing units
SERVICE_DIRECT_UNITS = {'MANDAY', 'VISIT', 'YEAR', 'LOT', 'PER_UNIT'}

# Keywords in part_no indicating a service line item when unit is 'NOS'
NOS_SERVICE_KEYWORDS = ('SERVICE', 'SVC', 'AMC', 'CALIB', 'INSTALL', 'TRAINING', 'REPAIR')

# Valid regions matching field_service.models.REGION_CHOICES
VALID_REGIONS = {'NORTH', 'SOUTH', 'EAST', 'WEST', 'CENTRAL'}


def is_service_line_item(line_item) -> bool:
    """
    Determine if an OALineItem qualifies as a service.

    A line item is a service if its unit field is one of:
      - MANDAY, VISIT, YEAR, LOT, PER_UNIT
      - NOS (if part_no contains 'SERVICE', 'SVC', 'AMC', 'CALIB', 'INSTALL', 'TRAINING', or 'REPAIR')
    """
    unit = (line_item.unit or '').strip().upper()
    if unit in SERVICE_DIRECT_UNITS:
        return True

    if unit == 'NOS':
        part_no = (line_item.part_no or '').upper()
        if any(keyword in part_no for keyword in NOS_SERVICE_KEYWORDS):
            return True

    return False


def detect_service_type(part_no: str, description: str) -> str:
    """
    Parse line item part_no and description to deduce the service type.
    Defaults to 'AMC'.

    Keyword mappings:
      - 'calibration' / 'calib' -> CALIBRATION
      - 'install'               -> INSTALLATION
      - 'training'              -> TRAINING
      - 'repair' / 'breakdown'  -> REPAIR
      - 'shutdown'              -> SHUTDOWN
      - 'audit'                 -> AUDIT
      - fallback                -> AMC
    """
    combined = f"{part_no or ''} {description or ''}".lower()

    if 'calibration' in combined or 'calib' in combined:
        return 'CALIBRATION'
    if 'install' in combined:
        return 'INSTALLATION'
    if 'training' in combined:
        return 'TRAINING'
    if 'repair' in combined or 'breakdown' in combined:
        return 'REPAIR'
    if 'shutdown' in combined:
        return 'SHUTDOWN'
    if 'audit' in combined:
        return 'AUDIT'

    return 'AMC'


def resolve_contract_region(customer) -> str:
    """
    Extract and normalize region code from customer.
    Normalizes to choices ('NORTH', 'SOUTH', 'EAST', 'WEST', 'CENTRAL')
    or truncates to max_length=20.
    """
    if not customer:
        return ''
    raw_region = (getattr(customer, 'region', '') or '').strip()
    upper_region = raw_region.upper()
    if upper_region in VALID_REGIONS:
        return upper_region
    return raw_region[:20]


# ─────────────────────────────────────────────────────────────────────────────
# 1. Order post_save: auto-create ServiceContract records
# ─────────────────────────────────────────────────────────────────────────────

@receiver(post_save, sender=Order)
def auto_create_service_contracts_on_order_in_progress(sender, instance, created, **kwargs):
    """
    Auto-creates ServiceContract records when an Order transitions to / is saved
    in IN_PROGRESS status.

    Scans the Order's OrderAcknowledgement (OA) line items for service items.
    For each qualifying line item, gets or creates a ServiceContract record
    keyed on oa_line_item to prevent duplicates.
    """
    if kwargs.get('raw', False):
        return

    if instance.status != 'IN_PROGRESS':
        return

    try:
        oa = instance.oa
    except Exception:
        oa = None

    if not oa:
        return

    try:
        customer = oa.customer
    except Exception:
        customer = None

    if not customer:
        logger.warning(
            "Cannot auto-create ServiceContract for Order %s: Linked customer not found on OA %s.",
            instance.order_number,
            getattr(oa, 'oa_number', 'unknown')
        )
        return

    region = resolve_contract_region(customer)
    line_items = oa.line_items.all()

    for line_item in line_items:
        if not is_service_line_item(line_item):
            continue

        service_type = detect_service_type(line_item.part_no, line_item.description)
        billing_unit = (line_item.unit or '').strip().upper() or 'MANDAY'
        total_man_days_sold = Decimal(str(line_item.quantity or 0))
        contract_value = Decimal(str(line_item.total or 0))

        contract, created_contract = ServiceContract.objects.get_or_create(
            oa_line_item=line_item,
            defaults={
                'tenant': instance.tenant,
                'order': instance,
                'customer': customer,
                'region': region,
                'contract_value': contract_value,
                'total_man_days_sold': total_man_days_sold,
                'service_type': service_type,
                'billing_unit': billing_unit,
                'sac_code': line_item.hsn_code or '',
            }
        )

        if created_contract:
            logger.info(
                "Created ServiceContract %s for Order %s, LineItem %s (%s)",
                contract.contract_number,
                instance.order_number,
                line_item.id,
                service_type
            )


# ─────────────────────────────────────────────────────────────────────────────
# 2. ServiceVisit pre_save / post_save: track approval & consume man-days
# ─────────────────────────────────────────────────────────────────────────────

@receiver(pre_save, sender=ServiceVisit)
def track_service_visit_status_before_save(sender, instance, **kwargs):
    """
    Cache the previous status of ServiceVisit before saving to detect
    status transitions specifically into 'APPROVED'.
    """
    if kwargs.get('raw', False):
        return

    if instance.pk:
        try:
            previous = ServiceVisit.objects.filter(pk=instance.pk).values('status').first()
            instance._previous_status = previous['status'] if previous else None
        except Exception:
            instance._previous_status = None
    else:
        instance._previous_status = None


def sync_contract_man_days(contract_id):
    """
    Recalculates and persists man_days_consumed on a ServiceContract from all
    active visits (excluding REJECTED / CANCELLED).
    Sets status to EXHAUSTED if man-days consumed >= total_man_days_sold.
    """
    if not contract_id:
        return
    with transaction.atomic():
        try:
            locked_contract = ServiceContract.objects.select_for_update().get(pk=contract_id)
        except ServiceContract.DoesNotExist:
            return

        total_consumed = Decimal('0.00')
        visits = ServiceVisit.objects.filter(
            Q(service_contract=locked_contract) | Q(ticket__service_contract=locked_contract)
        ).distinct()
        for v in visits:
            if v.status not in ('REJECTED', 'CANCELLED'):
                total_consumed += Decimal(str(v.man_days_consumed or 0))

        locked_contract.man_days_consumed = total_consumed
        total_sold = locked_contract.total_man_days_sold or Decimal('0.00')
        if total_sold > Decimal('0.00') and total_consumed >= total_sold:
            locked_contract.status = 'EXHAUSTED'
        elif locked_contract.status == 'EXHAUSTED' and total_sold > Decimal('0.00') and total_consumed < total_sold:
            locked_contract.status = 'ACTIVE'

        locked_contract.save(update_fields=['man_days_consumed', 'status', 'updated_at'])
        logger.info(
            "Synced ServiceContract %s from visits: consumed=%s/%s, status=%s",
            locked_contract.contract_number,
            total_consumed,
            total_sold,
            locked_contract.status
        )


@receiver(post_save, sender=ServiceVisit)
def update_contract_on_visit_save(sender, instance, **kwargs):
    """
    When a ServiceVisit is created or updated, synchronize the contract's
    man_days_consumed without requiring an individual per-visit approval step.
    """
    if kwargs.get('raw', False):
        return

    contract_id = instance.service_contract_id
    if not contract_id and instance.ticket_id:
        try:
            contract_id = instance.ticket.service_contract_id
        except Exception:
            pass

    if contract_id:
        sync_contract_man_days(contract_id)


@receiver(post_delete, sender=ServiceVisit)
def update_contract_on_visit_delete(sender, instance, **kwargs):
    """
    When a ServiceVisit is deleted, resync contract man-days.
    """
    if kwargs.get('raw', False):
        return

    contract_id = instance.service_contract_id
    if not contract_id and instance.ticket_id:
        try:
            contract_id = instance.ticket.service_contract_id
        except Exception:
            pass

    if contract_id:
        sync_contract_man_days(contract_id)


@receiver(post_save, sender=ServiceVisit)
def auto_advance_ticket_status_on_visit_save(sender, instance, **kwargs):
    """
    When a ServiceVisit is created or saved:
    If linked to a ticket whose status is UNASSIGNED or ASSIGNED,
    transition ticket status to IN_PROGRESS because field work has commenced.
    """
    if kwargs.get('raw', False):
        return

    if instance.ticket_id:
        try:
            ticket = ServiceTicket.objects.filter(pk=instance.ticket_id).first()
            if ticket and ticket.status in ('UNASSIGNED', 'ASSIGNED'):
                ticket.status = 'IN_PROGRESS'
                ticket.save(update_fields=['status', 'updated_at'])
                logger.info(
                    "ServiceTicket %s auto-advanced to IN_PROGRESS on visit %s log",
                    ticket.ticket_number,
                    instance.visit_number or instance.pk
                )
        except Exception as e:
            logger.error("Error updating ticket status on visit save: %s", e)


@receiver(post_delete, sender=ServiceVisit)
def auto_revert_ticket_status_on_visit_delete(sender, instance, **kwargs):
    """
    If a visit is deleted and the ticket has no remaining visits,
    revert ticket from IN_PROGRESS to ASSIGNED (if engineer assigned) or UNASSIGNED.
    """
    if kwargs.get('raw', False):
        return

    if instance.ticket_id:
        try:
            ticket = ServiceTicket.objects.filter(pk=instance.ticket_id).first()
            if ticket and ticket.status == 'IN_PROGRESS' and not ticket.visits.exists():
                ticket.status = 'ASSIGNED' if ticket.assigned_engineer_id else 'UNASSIGNED'
                ticket.save(update_fields=['status', 'updated_at'])
                logger.info(
                    "ServiceTicket %s reverted to %s as no visit logs remain",
                    ticket.ticket_number,
                    ticket.status
                )
        except Exception as e:
            logger.error("Error updating ticket status on visit delete: %s", e)
