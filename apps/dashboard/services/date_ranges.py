
"""
Dashboard date-range utilities.

This module is intentionally independent from the dashboard business logic.

It converts frontend-friendly date filters into:
    - current period
    - previous comparable period

Supported presets:
    today
    this_week
    this_month
    this_quarter
    this_year
    custom

All dates are inclusive.

Examples:

    ?period=this_month

or:

    ?period=custom&start_date=2026-08-01&end_date=2026-08-04
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from django.utils import timezone


ALLOWED_PRESETS = {
    "today",
    "this_week",
    "this_month",
    "this_quarter",
    "this_year",
    "custom",
}


@dataclass(frozen=True)
class DateRange:
    """
    Represents an inclusive date range.

    Example:
        start = 2026-08-01
        end   = 2026-08-04

    The range therefore contains Aug 1, 2, 3 and 4.
    """

    start: date
    end: date

    @property
    def days(self) -> int:
        """Number of calendar days contained in the range."""
        return (self.end - self.start).days + 1

    def contains(self, value: date) -> bool:
        return self.start <= value <= self.end

    def as_dict(self) -> dict:
        return {
            "start_date": self.start.isoformat(),
            "end_date": self.end.isoformat(),
            "days": self.days,
        }


@dataclass(frozen=True)
class DashboardDateContext:
    """
    Complete date context used by the dashboard.

    current:
        The period selected by the user.

    previous:
        The immediately preceding period of the same length.

    Example:

        Current:
            Aug 1 - Aug 4

        Previous:
            Jul 28 - Jul 31

    This makes percentage comparisons meaningful even when the
    selected period is a custom range.
    """

    current: DateRange
    previous: DateRange
    preset: str
    is_custom: bool

    def as_dict(self) -> dict:
        return {
            "preset": self.preset,
            "is_custom": self.is_custom,
            "current": self.current.as_dict(),
            "previous": self.previous.as_dict(),
        }


def _today() -> date:
    """
    Return today's date according to Django's configured timezone.
    """
    return timezone.localdate()


def _start_of_week(value: date) -> date:
    """
    Monday is considered the first day of the week.
    """
    return value - timedelta(days=value.weekday())


def _end_of_week(value: date) -> date:
    return _start_of_week(value) + timedelta(days=6)


def _start_of_month(value: date) -> date:
    return value.replace(day=1)


def _end_of_month(value: date) -> date:
    """
    Get the last day of the month without relying on calendar.monthrange.
    """
    if value.month == 12:
        next_month = date(value.year + 1, 1, 1)
    else:
        next_month = date(value.year, value.month + 1, 1)

    return next_month - timedelta(days=1)


def _start_of_quarter(value: date) -> date:
    """
    Calendar quarters:

        Q1 = Jan-Mar
        Q2 = Apr-Jun
        Q3 = Jul-Sep
        Q4 = Oct-Dec
    """
    quarter_start_month = ((value.month - 1) // 3) * 3 + 1
    return date(value.year, quarter_start_month, 1)


def _end_of_quarter(value: date) -> date:
    start = _start_of_quarter(value)

    if start.month == 10:
        next_quarter = date(start.year + 1, 1, 1)
    else:
        next_quarter = date(start.year, start.month + 3, 1)

    return next_quarter - timedelta(days=1)


def _start_of_year(value: date) -> date:
    return date(value.year, 1, 1)


def _end_of_year(value: date) -> date:
    return date(value.year, 12, 31)


def _previous_period(current: DateRange) -> DateRange:
    """
    Return a previous period with exactly the same number of days.

    Example:

        Current = Aug 1-Aug 4
        Previous = Jul 28-Jul 31

    This is deliberately used instead of blindly comparing calendar
    months because custom ranges need sensible comparisons too.
    """
    days = current.days

    previous_end = current.start - timedelta(days=1)
    previous_start = previous_end - timedelta(days=days - 1)

    return DateRange(
        start=previous_start,
        end=previous_end,
    )


def resolve_date_context(
    preset: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> DashboardDateContext:
    """
    Resolve dashboard query parameters into a validated date context.

    Parameters
    ----------
    preset:
        One of:
            today
            this_week
            this_month
            this_quarter
            this_year
            custom

        If omitted, this_month is used.

    start_date / end_date:
        Required for custom ranges.

        Expected format:
            YYYY-MM-DD

    Returns
    -------
    DashboardDateContext

    Raises
    ------
    ValueError
        If the preset/date values are invalid.
    """

    preset = (preset or "this_month").strip().lower()

    if preset not in ALLOWED_PRESETS:
        raise ValueError(
            f"Invalid period '{preset}'. "
            f"Allowed values: {', '.join(sorted(ALLOWED_PRESETS))}."
        )

    today = _today()

    if preset == "today":
        current = DateRange(
            start=today,
            end=today,
        )

    elif preset == "this_week":
        current = DateRange(
            start=_start_of_week(today),
            end=_end_of_week(today),
        )

    elif preset == "this_month":
        current = DateRange(
            start=_start_of_month(today),
            end=_end_of_month(today),
        )

    elif preset == "this_quarter":
        current = DateRange(
            start=_start_of_quarter(today),
            end=_end_of_quarter(today),
        )

    elif preset == "this_year":
        current = DateRange(
            start=_start_of_year(today),
            end=_end_of_year(today),
        )

    elif preset == "custom":
        if not start_date or not end_date:
            raise ValueError(
                "start_date and end_date are required when period=custom."
            )

        try:
            parsed_start = date.fromisoformat(start_date)
            parsed_end = date.fromisoformat(end_date)
        except (TypeError, ValueError):
            raise ValueError(
                "Invalid date format. Use YYYY-MM-DD."
            )

        if parsed_start > parsed_end:
            raise ValueError(
                "start_date cannot be later than end_date."
            )

        current = DateRange(
            start=parsed_start,
            end=parsed_end,
        )

    else:
        # Defensive fallback. All valid presets are handled above.
        raise ValueError(f"Unsupported dashboard period: {preset}")

    previous = _previous_period(current)

    return DashboardDateContext(
        current=current,
        previous=previous,
        preset=preset,
        is_custom=(preset == "custom"),
    )


def parse_query_date_context(request) -> DashboardDateContext:
    """
    Convenience helper for DRF views.

    Reads:

        ?period=this_month
        ?start_date=YYYY-MM-DD
        ?end_date=YYYY-MM-DD

    and returns DashboardDateContext.

    Validation errors are intentionally raised as ValueError here.
    The API layer will convert them into a DRF ValidationError.
    """

    return resolve_date_context(
        preset=request.query_params.get("period"),
        start_date=request.query_params.get("start_date"),
        end_date=request.query_params.get("end_date"),
    )

