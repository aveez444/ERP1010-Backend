
"""
Core dashboard metric utilities.

This module contains reusable calculations that are shared by:

    - employee dashboard
    - manager dashboard

It deliberately does NOT contain presentation logic.

Business definitions used here:

    Opportunity / Pipeline
        Active enquiry prospective value.

    Quoted Value
        Quotation grand_total.

    Approved Business
        Approved quotation value.

    Confirmed Sales
        Order value / OA-confirmed business.

    Billing
        Proforma total amount.

    Collected
        Actual recorded ProformaPayment amount.

    Outstanding
        Proforma total_receivable.

IMPORTANT:
    These definitions are intentionally kept separate so that a
    quotation is never accidentally presented as confirmed revenue.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Optional

from django.db.models import (
    Count,
    DecimalField,
    F,
    Q,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce


ZERO = Decimal("0.00")

MONEY_FIELD = DecimalField(
    max_digits=20,
    decimal_places=2,
)

ZERO_MONEY = Value(
    ZERO,
    output_field=MONEY_FIELD,
)


def money_sum(queryset, field_name: str) -> Decimal:
    """
    Safely aggregate a Decimal field.

    Returns Decimal('0.00') rather than None.
    """

    result = queryset.aggregate(
        total=Coalesce(
            Sum(field_name),
            ZERO_MONEY,
        )
    )

    value = result.get("total") or ZERO

    return Decimal(value).quantize(Decimal("0.01"))


def percentage_change(
    current: Decimal,
    previous: Decimal,
) -> Optional[Decimal]:
    """
    Calculate percentage change from previous to current.

    If previous == 0:

        current == 0 -> 0%

        current > 0  -> None

    Returning None for an undefined percentage is preferable to
    displaying an artificial 100% / 0% value.
    """

    current = Decimal(current or ZERO)
    previous = Decimal(previous or ZERO)

    if previous == 0:
        if current == 0:
            return Decimal("0.00")

        return None

    change = ((current - previous) / previous) * Decimal("100")

    return change.quantize(Decimal("0.01"))


def metric_with_comparison(
    current: Decimal,
    previous: Decimal,
) -> dict:
    """
    Standard structure used by KPI cards.

    Example:

        {
            "value": "4250000.00",
            "previous_value": "3600000.00",
            "change_percentage": "18.06",
            "direction": "up"
        }
    """

    current = Decimal(current or ZERO)
    previous = Decimal(previous or ZERO)

    change = percentage_change(
        current=current,
        previous=previous,
    )

    if change is None:
        direction = "up" if current > previous else "neutral"
    elif change > 0:
        direction = "up"
    elif change < 0:
        direction = "down"
    else:
        direction = "neutral"

    return {
        "value": str(current.quantize(Decimal("0.01"))),
        "previous_value": str(previous.quantize(Decimal("0.01"))),
        "change_percentage": (
            str(change) if change is not None else None
        ),
        "direction": direction,
    }


def count_with_comparison(
    current_queryset,
    previous_queryset,
) -> dict:
    """
    Same comparison structure for count-based KPIs.
    """

    current = current_queryset.count()
    previous = previous_queryset.count()

    change = percentage_change(
        Decimal(current),
        Decimal(previous),
    )

    if change is None:
        direction = "up" if current > previous else "neutral"
    elif change > 0:
        direction = "up"
    elif change < 0:
        direction = "down"
    else:
        direction = "neutral"

    return {
        "value": current,
        "previous_value": previous,
        "change_percentage": (
            str(change) if change is not None else None
        ),
        "direction": direction,
    }


def coalesce_sum_annotation(
    field_name: str,
    output_field=None,
):
    """
    Reusable ORM annotation helper.

    Useful for grouped queries such as:

        Employee -> total confirmed sales

    Example:

        queryset.values("assigned_to").annotate(
            total=coalesce_sum_annotation("total_value")
        )
    """

    return Coalesce(
        Sum(field_name),
        ZERO_MONEY,
        output_field=output_field or MONEY_FIELD,
    )


def decimal_or_zero(value) -> Decimal:
    """
    Convert ORM aggregation results to Decimal safely.
    """

    if value is None:
        return ZERO

    return Decimal(str(value))


def calculate_conversion_rate(
    starting_count: int,
    converted_count: int,
) -> Optional[Decimal]:
    """
    Generic conversion-rate calculation.

    Returns None when there are zero starting opportunities because
    a conversion rate cannot meaningfully be calculated.
    """

    if starting_count <= 0:
        return None

    result = (
        Decimal(converted_count)
        / Decimal(starting_count)
    ) * Decimal("100")

    return result.quantize(Decimal("0.01"))


def conversion_payload(
    starting_count: int,
    converted_count: int,
) -> dict:
    """
    Standard API representation for conversion metrics.
    """

    rate = calculate_conversion_rate(
        starting_count,
        converted_count,
    )

    return {
        "starting_count": starting_count,
        "converted_count": converted_count,
        "rate": str(rate) if rate is not None else None,
    }


def build_period_filter(
    field_name: str,
    start_date,
    end_date,
) -> Q:
    """
    Build an inclusive date filter.

    Supports both DateField and DateTimeField because Django's
    __date lookup can safely compare DateTimeField values with
    dashboard calendar dates.
    """

    return Q(
        **{
            f"{field_name}__date__gte": start_date,
            f"{field_name}__date__lte": end_date,
        }
    )


def build_date_filter(
    field_name: str,
    start_date,
    end_date,
) -> Q:
    """
    DateField-safe filter.

    Use this for fields known to be DateField.

    Example:
        invoice_date
        po_date
        due_date
    """

    return Q(
        **{
            f"{field_name}__gte": start_date,
            f"{field_name}__lte": end_date,
        }
    )


def build_datetime_filter(
    field_name: str,
    start_date,
    end_date,
) -> Q:
    """
    DateTimeField-safe filter.

    The upper bound is exclusive of the next day, avoiding issues
    caused by using midnight on the end date.

    This helper is primarily documented here for service-layer use.
    """

    from datetime import datetime, time, timedelta

    start_datetime = datetime.combine(
        start_date,
        time.min,
    )

    end_datetime = datetime.combine(
        end_date + timedelta(days=1),
        time.min,
    )

    return Q(
        **{
            f"{field_name}__gte": start_datetime,
            f"{field_name}__lt": end_datetime,
        }
    )


def serialize_money(value: Optional[Decimal]) -> str:
    """
    Convert money values to a stable API-friendly string.

    We use strings instead of floats to prevent frontend/backend
    precision surprises for financial values.
    """

    value = Decimal(value or ZERO)

    return str(
        value.quantize(
            Decimal("0.01")
        )
    )


def serialize_optional_money(
    value: Optional[Decimal],
) -> Optional[str]:
    if value is None:
        return None

    return serialize_money(value)


def sum_values(values: Iterable[Optional[Decimal]]) -> Decimal:
    """
    Safely sum Decimal-like values without converting through float.
    """

    total = ZERO

    for value in values:
        if value is None:
            continue

        total += Decimal(str(value))

    return total.quantize(
        Decimal("0.01")
    )


def empty_money_comparison() -> dict:
    """
    Useful default for a KPI that has no activity.
    """

    return metric_with_comparison(
        current=ZERO,
        previous=ZERO,
    )

