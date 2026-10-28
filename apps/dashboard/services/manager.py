
"""
Manager Sales & Marketing Dashboard Service.

This service builds the tenant-wide Sales & Marketing dashboard
for managers.

BUSINESS RULES
--------------
1. Every queryset is tenant-scoped.
2. Managers see the complete tenant's sales activity.
3. Employee performance is attributed through:

       Enquiry.assigned_to
            ↓
       Quotation
            ↓
       OrderAcknowledgement
            ↓
       Order
            ↓
       ProformaInvoice
            ↓
       ProformaPayment

4. Enquiry prospective value = pipeline.
5. Quotation grand_total = quoted business.
6. Order total_value = confirmed sales.
7. ProformaInvoice totals = invoiced / receivable business.
8. ProformaPayment.amount = actual collections.
9. Cancelled OAs / Orders / Proformas are excluded where appropriate.
10. Sales targets are intentionally NOT used.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db.models import (
    Count,
    Sum,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.enquiries.models import Enquiry
from apps.quotations.models import Quotation
from apps.orders.models import Order
from apps.proforma.models import (
    ProformaInvoice,
    ProformaPayment,
)
from django.contrib.auth import get_user_model

from .date_ranges import DashboardDateContext
from .metrics import (
    ZERO,
    ZERO_MONEY,
    conversion_payload,
    metric_with_comparison,
    percentage_change,
    serialize_money,
)


User = get_user_model()


class ManagerDashboardService:
    """
    Builds the tenant-wide manager dashboard.

    The manager is not restricted to their own assigned enquiries.
    Instead, all calculations are scoped to the manager's tenant.
    """

    def __init__(
        self,
        user,
        tenant,
        date_context: DashboardDateContext,
    ):
        self.user = user
        self.tenant = tenant
        self.date_context = date_context

        self.current = date_context.current
        self.previous = date_context.previous

    # ==================================================================
    # COMMON
    # ==================================================================

    def _tenant_filter(self, queryset):
        """
        Mandatory tenant isolation.
        """

        return queryset.filter(
            tenant=self.tenant
        )

    def _recent_orders(self, limit: int = 10):
        """
        Recent confirmed orders across the tenant.

        Tenant-wide equivalent of the employee dashboard's
        recent_business — same shape, no employee filter.
        """

        queryset = (
            self._tenant_filter(
                Order.objects.all()
            )
            .exclude(
                oa__is_cancelled=True
            )
            .select_related(
                "oa",
                "oa__quotation",
                "oa__quotation__enquiry",
                "oa__quotation__enquiry__customer",
            )
            .order_by(
                "-created_at"
            )[:limit]
        )

        result = []

        for order in queryset:
            enquiry = (
                order.oa.quotation.enquiry
                if order.oa
                and order.oa.quotation
                else None
            )

            customer = (
                enquiry.customer
                if enquiry
                else None
            )

            result.append(
                {
                    "id": str(order.id),
                    "order_number": order.order_number,
                    "customer": (
                        customer.company_name
                        if customer
                        else None
                    ),
                    "value": serialize_money(
                        order.total_value
                    ),
                    "date": (
                        order.created_at
                        .date()
                        .isoformat()
                        if order.created_at
                        else None
                    ),
                }
            )

        return result

    # ==================================================================
    # ENQUIRIES
    # ==================================================================

    def _enquiries(self, date_range):
        """
        Tenant-wide enquiries for the selected period.
        """

        return (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
            )
            .select_related(
                "customer",
                "assigned_to",
            )
        )

    def _active_pipeline(self):
        """
        Active tenant-wide opportunity pipeline.

        Only open enquiry statuses are counted:

            NEW
            NEGOTIATION

        PO_RECEIVED is already a won/closed enquiry.
        """

        return (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                status__in=[
                    "NEW",
                    "NEGOTIATION",
                ],
            )
        )

    def _pipeline_count(self):
        return self._active_pipeline().count()

    def _pipeline_value(self):
        result = (
            self._active_pipeline()
            .aggregate(
                total=Coalesce(
                    Sum("prospective_value"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    # ==================================================================
    # QUOTATIONS
    # ==================================================================

    def _quotations(self, date_range):
        """
        Tenant-wide quotations.

        is_active=True ensures inactive/replaced quotations do not
        inflate the manager's quoted-business metrics.
        """

        return (
            self._tenant_filter(
                Quotation.objects.all()
            )
            .filter(
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
                is_active=True,
            )
            .select_related(
                "enquiry",
                "enquiry__customer",
                "enquiry__assigned_to",
            )
        )

    # ==================================================================
    # ORDERS / CONFIRMED SALES
    # ==================================================================

    def _orders(self, date_range):
        """
        Tenant-wide confirmed orders for the selected period.
        """

        return (
            self._tenant_filter(
                Order.objects.all()
            )
            .filter(
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
            )
            .exclude(
                oa__is_cancelled=True
            )
            .select_related(
                "oa",
                "oa__quotation",
                "oa__quotation__enquiry",
                "oa__quotation__enquiry__customer",
                "oa__quotation__enquiry__assigned_to",
            )
        )

    def _confirmed_sales(self, date_range):
        """
        Confirmed sales = non-cancelled Order.total_value.
        """

        result = (
            self._orders(
                date_range
            )
            .aggregate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    def _order_count(self, date_range):
        return self._orders(
            date_range
        ).count()

    # ==================================================================
    # PROFORMA / BILLING
    # ==================================================================

    def _proformas(self, date_range=None):
        """
        Tenant-wide proforma invoices.

        Cancelled proformas are excluded.
        """

        queryset = (
            self._tenant_filter(
                ProformaInvoice.objects.all()
            )
            .exclude(
                status="CANCELLED"
            )
            .select_related(
                "order",
                "order__oa",
                "order__oa__quotation",
                "order__oa__quotation__enquiry",
                "order__oa__quotation__enquiry__customer",
                "order__oa__quotation__enquiry__assigned_to",
            )
        )

        if date_range is not None:
            queryset = queryset.filter(
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
            )

        return queryset

    def _billed_value(self, date_range):
        result = (
            self._proformas(
                date_range
            )
            .aggregate(
                total=Coalesce(
                    Sum("total_amount"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    def _outstanding_value(self, date_range):
        result = (
            self._proformas(
                date_range
            )
            .aggregate(
                total=Coalesce(
                    Sum("total_receivable"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    # ==================================================================
    # COLLECTIONS
    # ==================================================================

    def _collected_value(self, date_range):
        """
        Actual payment transactions recorded during the period.
        """

        result = (
            ProformaPayment.objects.filter(
                proforma__tenant=self.tenant,
                payment_date__gte=date_range.start,
                payment_date__lte=date_range.end,
            )
            .exclude(
                proforma__status="CANCELLED"
            )
            .aggregate(
                total=Coalesce(
                    Sum("amount"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    # ==================================================================
    # KPI CARDS
    # ==================================================================


    def _kpis(self):
        """
        Manager KPI cards.

        Snapshot metrics:
            - open_opportunities
            - pipeline_value

        Period-flow metrics:
            - new_enquiries
            - confirmed_orders
            - confirmed_sales
            - quoted_business
            - collected

        This distinction prevents a current snapshot from being
        incorrectly compared against a previous period's activity.
        """

        # --------------------------------------------------------------
        # CONFIRMED SALES
        # --------------------------------------------------------------

        confirmed_current = self._confirmed_sales(
            self.current
        )

        confirmed_previous = self._confirmed_sales(
            self.previous
        )

        # --------------------------------------------------------------
        # COLLECTIONS
        # --------------------------------------------------------------

        collected_current = self._collected_value(
            self.current
        )

        collected_previous = self._collected_value(
            self.previous
        )

        # --------------------------------------------------------------
        # OUTSTANDING
        # --------------------------------------------------------------

        outstanding_current = self._outstanding_value(
            self.current
        )

        outstanding_previous = self._outstanding_value(
            self.previous
        )

        # --------------------------------------------------------------
        # NEW ENQUIRIES
        # --------------------------------------------------------------

        current_enquiries = self._enquiries(
            self.current
        )

        previous_enquiries = self._enquiries(
            self.previous
        )

        current_enquiry_count = (
            current_enquiries.count()
        )

        previous_enquiry_count = (
            previous_enquiries.count()
        )

        # --------------------------------------------------------------
        # CONFIRMED ORDERS
        # --------------------------------------------------------------

        current_order_count = (
            self._order_count(
                self.current
            )
        )

        previous_order_count = (
            self._order_count(
                self.previous
            )
        )

        # --------------------------------------------------------------
        # QUOTED BUSINESS
        # --------------------------------------------------------------

        current_quoted = (
            self._quotations(
                self.current
            )
            .aggregate(
                total=Coalesce(
                    Sum("grand_total"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        previous_quoted = (
            self._quotations(
                self.previous
            )
            .aggregate(
                total=Coalesce(
                    Sum("grand_total"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        # --------------------------------------------------------------
        # RETURN
        # --------------------------------------------------------------

        return {
            "confirmed_sales": metric_with_comparison(
                confirmed_current,
                confirmed_previous,
            ),

            "collected": metric_with_comparison(
                collected_current,
                collected_previous,
            ),

            "outstanding": metric_with_comparison(
                outstanding_current,
                outstanding_previous,
            ),

            # ----------------------------------------------------------
            # SNAPSHOT
            # ----------------------------------------------------------

            "open_opportunities": {
                "value": self._pipeline_count(),

                "pipeline_value": serialize_money(
                    self._pipeline_value()
                ),
            },

            # ----------------------------------------------------------
            # PERIOD FLOW
            # ----------------------------------------------------------

            "new_enquiries": {
                "value": current_enquiry_count,

                "previous_value": previous_enquiry_count,

                "change_percentage": (
                    str(
                        percentage_change(
                            Decimal(
                                current_enquiry_count
                            ),
                            Decimal(
                                previous_enquiry_count
                            ),
                        )
                    )
                    if percentage_change(
                        Decimal(
                            current_enquiry_count
                        ),
                        Decimal(
                            previous_enquiry_count
                        ),
                    ) is not None
                    else None
                ),
            },

            "orders": {
                "value": current_order_count,

                "previous_value": previous_order_count,

                "change_percentage": (
                    str(
                        percentage_change(
                            Decimal(
                                current_order_count
                            ),
                            Decimal(
                                previous_order_count
                            ),
                        )
                    )
                    if percentage_change(
                        Decimal(
                            current_order_count
                        ),
                        Decimal(
                            previous_order_count
                        ),
                    ) is not None
                    else None
                ),
            },

            "quoted_business": metric_with_comparison(
                current_quoted,
                previous_quoted,
            ),

            "attention": {
                "value": self._bottleneck_count(),
            },
        }


    # ==================================================================
    # FUNNEL
    # ==================================================================

    def _funnel(self):
        """
        Manager-wide sales funnel.

        Stages:

            Enquiries
                ↓
            Quotations
                ↓
            Confirmed Orders
                ↓
            Confirmed Sales

        Business rules:

        - Enquiry value = prospective pipeline value.
        - Quotation value = quoted business.
        - Order value = confirmed business.
        - Conversion rates use DISTINCT business entities.
        - Multiple quotations from one enquiry must not inflate
          enquiry-to-quotation conversion.
        - Multiple orders/relationships must not inflate conversion.
        - Orders are obtained from the real:
              Order -> OA -> Quotation -> Enquiry
          relationship.
        """

        enquiries = self._enquiries(
            self.current
        )

        quotations = self._quotations(
            self.current
        )

        orders = self._orders(
            self.current
        )

        # --------------------------------------------------------------
        # COUNTS
        # --------------------------------------------------------------

        enquiry_count = enquiries.count()

        quotation_count = quotations.count()

        order_count = orders.count()

        # --------------------------------------------------------------
        # VALUES
        # --------------------------------------------------------------

        enquiry_value = (
            enquiries.aggregate(
                total=Coalesce(
                    Sum("prospective_value"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        quotation_value = (
            quotations.aggregate(
                total=Coalesce(
                    Sum("grand_total"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        order_value = (
            orders.aggregate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        # --------------------------------------------------------------
        # ENQUIRY -> QUOTATION
        # --------------------------------------------------------------
        #
        # One enquiry can have multiple quotations.
        #
        # Therefore:
        #
        #     quotation_count / enquiry_count
        #
        # would be WRONG.
        #
        # Instead we count distinct enquiries that received at least
        # one quotation during the selected period.
        # --------------------------------------------------------------

        quotation_enquiry_ids = set(
            quotations
            .filter(
                enquiry__isnull=False
            )
            .values_list(
                "enquiry_id",
                flat=True,
            )
        )

        enquiry_to_quotation_count = (
            enquiries
            .filter(
                id__in=quotation_enquiry_ids
            )
            .count()
        )

        # --------------------------------------------------------------
        # QUOTATION -> ORDER
        # --------------------------------------------------------------
        #
        # Order relationship:
        #
        #     Order
        #       ↓
        #     OA
        #       ↓
        #     Quotation
        #
        # Count distinct quotations that resulted in a confirmed order.
        #
        # This avoids depending on a fragile reverse relation such as:
        #
        #     quotation__order_acknowledgement__order
        #
        # --------------------------------------------------------------

        order_quotation_ids = set(
            orders
            .filter(
                oa__quotation__isnull=False
            )
            .values_list(
                "oa__quotation_id",
                flat=True,
            )
        )

        quotation_to_order_count = (
            quotations
            .filter(
                id__in=order_quotation_ids
            )
            .count()
        )

        # --------------------------------------------------------------
        # ENQUIRY -> ORDER
        # --------------------------------------------------------------
        #
        # Take the enquiry IDs directly from actual confirmed orders.
        #
        # Order
        #   -> OA
        #   -> Quotation
        #   -> Enquiry
        #
        # Then match those IDs against the selected-period enquiries.
        # --------------------------------------------------------------

        order_enquiry_ids = set(
            orders
            .filter(
                oa__quotation__enquiry__isnull=False
            )
            .values_list(
                "oa__quotation__enquiry_id",
                flat=True,
            )
        )

        enquiry_to_order_count = (
            enquiries
            .filter(
                id__in=order_enquiry_ids
            )
            .count()
        )

        # --------------------------------------------------------------
        # DISPATCH / INVOICING (Logistics)
        # --------------------------------------------------------------
        #
        # Distinct orders of this period that have been dispatched
        # (a back order in transit / delivered) and that have a
        # confirmed sales invoice.
        # --------------------------------------------------------------

        from apps.logistics.models import BackOrder, SalesInvoice

        order_ids = list(orders.values_list("id", flat=True))

        dispatched_ids = set(
            BackOrder.objects.filter(
                tenant=self.tenant,
                order_id__in=order_ids,
                status__in=["IN_TRANSIT", "OUT_FOR_DELIVERY", "DELIVERED", "COMPLETED"],
            ).values_list("order_id", flat=True)
        )

        invoices = SalesInvoice.objects.filter(
            tenant=self.tenant,
            order_id__in=order_ids,
            status="CONFIRMED",
        )

        invoiced_ids = set(invoices.values_list("order_id", flat=True))

        invoiced_value = (
            invoices.aggregate(
                total=Coalesce(
                    Sum("grand_total"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        dispatched_value = (
            orders.filter(id__in=dispatched_ids).aggregate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        # --------------------------------------------------------------
        # RETURN
        # --------------------------------------------------------------

        return {
            "dispatched": {
                "count": len(dispatched_ids),
                "value": serialize_money(
                    dispatched_value
                ),
            },
            "invoiced": {
                "count": len(invoiced_ids),
                "value": serialize_money(
                    invoiced_value
                ),
            },
            "enquiries": {
                "count": enquiry_count,

                "value": serialize_money(
                    enquiry_value
                ),
            },

            "quotations": {
                "count": quotation_count,

                "value": serialize_money(
                    quotation_value
                ),
            },

            "orders": {
                "count": order_count,

                "value": serialize_money(
                    order_value
                ),
            },

            "conversion": {
                "enquiry_to_quotation": conversion_payload(
                    starting_count=enquiry_count,

                    converted_count=(
                        enquiry_to_quotation_count
                    ),
                ),

                "quotation_to_order": conversion_payload(
                    starting_count=quotation_count,

                    converted_count=(
                        quotation_to_order_count
                    ),
                ),

                "enquiry_to_order": conversion_payload(
                    starting_count=enquiry_count,

                    converted_count=(
                        enquiry_to_order_count
                    ),
                ),
            },
        }



    # ==================================================================
    # SALES TREND
    # ==================================================================


    def _average_order_value(self, date_range):
        """
        Average confirmed order value during the selected period.
        """

        orders = self._orders(
            date_range
        )

        result = orders.aggregate(
            total=Coalesce(
                Sum("total_value"),
                ZERO_MONEY,
            ),
            count=Count("id"),
        )

        total = result["total"] or ZERO
        count = result["count"] or 0

        if not count:
            return ZERO

        return (
            total / Decimal(count)
        )



    def _sales_trend(self):
        """
        Daily confirmed sales trend.

        Uses Order.total_value, not enquiry or quotation values.
        """

        rows = (
            self._orders(
                self.current
            )
            .values(
                "created_at__date"
            )
            .annotate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                ),
                count=Count("id"),
            )
            .order_by(
                "created_at__date"
            )
        )

        return [
            {
                "date": row[
                    "created_at__date"
                ].isoformat(),

                "value": serialize_money(
                    row["total"]
                ),

                "count": row["count"],
            }
            for row in rows
        ]

    # ==================================================================
    # EMPLOYEE PERFORMANCE
    # ==================================================================

    def _employees(self):
        """
        Return tenant users who actually have Sales & Marketing
        activity.

        We derive the employee list from assigned enquiries rather
        than blindly showing every user in the tenant.
        """

        ids = (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                assigned_to__isnull=False
            )
            .values_list(
                "assigned_to_id",
                flat=True,
            )
            .distinct()
        )

        return (
            User.objects.filter(
                id__in=ids
            )
            .order_by(
                "first_name",
                "last_name",
                "username",
            )
        )

    # ==================================================================
    # MONTH-ON-MONTH SALES BY REP
    # ==================================================================

    def _rep_trend(self, months=12, top=5):
        """
        Confirmed sales per sales rep per month for the last `months`
        months (ending this month), for the top `top` reps by total.

        Independent of the selected period: a month-on-month view
        always needs the full year. Attribution follows Enquiry.assigned_to.
        """

        from django.db.models.functions import TruncMonth

        today = timezone.localdate()
        year, month = today.year, today.month - (months - 1)
        while month <= 0:
            month += 12
            year -= 1
        start = today.replace(year=year, month=month, day=1)

        keys = []
        y, m = start.year, start.month
        for _ in range(months):
            keys.append(f"{y:04d}-{m:02d}")
            m += 1
            if m > 12:
                m, y = 1, y + 1

        rows = (
            self._tenant_filter(Order.objects.all())
            .filter(created_at__date__gte=start)
            .exclude(oa__is_cancelled=True)
            .filter(oa__quotation__enquiry__assigned_to__isnull=False)
            .annotate(month=TruncMonth("created_at"))
            .values("month", "oa__quotation__enquiry__assigned_to")
            .annotate(total=Coalesce(Sum("total_value"), ZERO_MONEY))
        )

        by_rep = {}
        for row in rows:
            rep_id = row["oa__quotation__enquiry__assigned_to"]
            key = row["month"].strftime("%Y-%m")
            if key in keys:
                by_rep.setdefault(rep_id, {})[key] = row["total"] or ZERO

        users = {u.id: u for u in User.objects.filter(id__in=by_rep.keys())}
        reps = []
        for rep_id, values in by_rep.items():
            u = users.get(rep_id)
            series = [values.get(k, ZERO) for k in keys]
            total = sum(series, ZERO)
            reps.append({
                "id": rep_id,
                "name": (u.get_full_name() or u.username) if u else "—",
                "values": [serialize_money(v) for v in series],
                "total": serialize_money(total),
                "average": serialize_money(total / months),
                "_total": total,
            })

        reps.sort(key=lambda r: r["_total"], reverse=True)
        for r in reps:
            r.pop("_total")

        from datetime import date as _date
        return {
            "months": keys,
            "labels": [_date(int(k[:4]), int(k[5:]), 1).strftime("%b") for k in keys],
            "reps": reps[:top],
        }

    def _company_trend(self, months=12):
        """
        Whole-company confirmed sales per month for the last `months` months,
        next to the same months one year earlier, with order counts.
        """

        from django.db.models.functions import TruncMonth
        from datetime import date as _date

        today = timezone.localdate()
        year, month = today.year, today.month - (months - 1)
        while month <= 0:
            month += 12
            year -= 1
        start = today.replace(year=year, month=month, day=1)
        prev_start = start.replace(year=start.year - 1)

        keys = []
        y, m = start.year, start.month
        for _ in range(months):
            keys.append(f"{y:04d}-{m:02d}")
            m += 1
            if m > 12:
                m, y = 1, y + 1

        rows = (
            self._tenant_filter(Order.objects.all())
            .filter(created_at__date__gte=prev_start)
            .exclude(oa__is_cancelled=True)
            .annotate(month=TruncMonth("created_at"))
            .values("month")
            .annotate(total=Coalesce(Sum("total_value"), ZERO_MONEY), count=Count("id"))
        )
        by_month = {r["month"].strftime("%Y-%m"): r for r in rows if r["month"]}

        def last_year(key):
            return f"{int(key[:4]) - 1:04d}{key[4:]}"

        this_year = [by_month.get(k, {}).get("total") or ZERO for k in keys]
        prior = [by_month.get(last_year(k), {}).get("total") or ZERO for k in keys]
        return {
            "months": keys,
            "labels": [_date(int(k[:4]), int(k[5:]), 1).strftime("%b") for k in keys],
            "this_year": [serialize_money(v) for v in this_year],
            "last_year": [serialize_money(v) for v in prior],
            "orders": [by_month.get(k, {}).get("count") or 0 for k in keys],
            "total": serialize_money(sum(this_year, ZERO)),
            "total_last_year": serialize_money(sum(prior, ZERO)),
            "average": serialize_money(sum(this_year, ZERO) / months),
        }

    # ==================================================================
    # EMPLOYEE PERFORMANCE
    # ==================================================================

    def _employee_performance(self):
        """
        Employee-wise Sales & Marketing performance.

        The manager needs to understand not only who generated sales,
        but also where each employee's sales funnel is succeeding
        or getting stuck.

        Per employee:

            enquiries
            quotations
            orders
            enquiry -> quotation %
            quotation -> order %
            enquiry -> order %
            confirmed sales
            average order value

        Conversion calculations use DISTINCT IDs.

        This is important because:

            one enquiry may have multiple quotations
            one quotation may theoretically be represented through
            multiple downstream records

        Raw quotation/order counts must therefore never be used
        directly as conversion numerators.
        """

        employees = self._employees()

        performance = []

        for employee in employees:

            # ----------------------------------------------------------
            # ENQUIRIES
            # ----------------------------------------------------------

            enquiries = (
                self._enquiries(
                    self.current
                )
                .filter(
                    assigned_to=employee
                )
            )

            enquiry_count = enquiries.count()

            # ----------------------------------------------------------
            # QUOTATIONS
            # ----------------------------------------------------------

            quotations = (
                self._quotations(
                    self.current
                )
                .filter(
                    enquiry__assigned_to=employee
                )
            )

            quotation_count = quotations.count()

            # Distinct enquiries that received a quotation.
            quoted_enquiry_ids = set(
                quotations
                .filter(
                    enquiry__isnull=False
                )
                .values_list(
                    "enquiry_id",
                    flat=True,
                )
            )

            enquiry_to_quotation_count = (
                enquiries
                .filter(
                    id__in=quoted_enquiry_ids
                )
                .count()
            )

            # ----------------------------------------------------------
            # ORDERS
            # ----------------------------------------------------------

            orders = (
                self._orders(
                    self.current
                )
                .filter(
                    oa__quotation__enquiry__assigned_to=employee
                )
            )

            order_count = orders.count()

            # ----------------------------------------------------------
            # ORDER -> QUOTATION
            # ----------------------------------------------------------

            ordered_quotation_ids = set(
                orders
                .filter(
                    oa__quotation__isnull=False
                )
                .values_list(
                    "oa__quotation_id",
                    flat=True,
                )
            )

            quotation_to_order_count = (
                quotations
                .filter(
                    id__in=ordered_quotation_ids
                )
                .count()
            )

            # ----------------------------------------------------------
            # ORDER -> ENQUIRY
            # ----------------------------------------------------------

            ordered_enquiry_ids = set(
                orders
                .filter(
                    oa__quotation__enquiry__isnull=False
                )
                .values_list(
                    "oa__quotation__enquiry_id",
                    flat=True,
                )
            )

            enquiry_to_order_count = (
                enquiries
                .filter(
                    id__in=ordered_enquiry_ids
                )
                .count()
            )

            # ----------------------------------------------------------
            # CONFIRMED SALES
            # ----------------------------------------------------------

            confirmed_sales = (
                orders.aggregate(
                    total=Coalesce(
                        Sum("total_value"),
                        ZERO_MONEY,
                    )
                )["total"]
                or ZERO
            )

            # ----------------------------------------------------------
            # AVERAGE ORDER VALUE
            # ----------------------------------------------------------

            if order_count:
                average_order_value = (
                    confirmed_sales
                    / Decimal(order_count)
                )
            else:
                average_order_value = ZERO

            # ----------------------------------------------------------
            # CONVERSION RATES
            # ----------------------------------------------------------

            enquiry_to_quotation_rate = (
                (
                    Decimal(
                        enquiry_to_quotation_count
                    )
                    / Decimal(
                        enquiry_count
                    )
                    * Decimal("100")
                )
                if enquiry_count
                else None
            )

            quotation_to_order_rate = (
                (
                    Decimal(
                        quotation_to_order_count
                    )
                    / Decimal(
                        quotation_count
                    )
                    * Decimal("100")
                )
                if quotation_count
                else None
            )

            enquiry_to_order_rate = (
                (
                    Decimal(
                        enquiry_to_order_count
                    )
                    / Decimal(
                        enquiry_count
                    )
                    * Decimal("100")
                )
                if enquiry_count
                else None
            )

            # ----------------------------------------------------------
            # RESPONSE
            # ----------------------------------------------------------

            performance.append(
                {
                    "employee": {
                        "id": employee.id,

                        "name": (
                            employee.get_full_name()
                            or employee.username
                        ),
                    },

                    "enquiries": enquiry_count,

                    "quotations": quotation_count,

                    "orders": order_count,

                    "enquiry_to_quotation_rate": (
                        str(
                            enquiry_to_quotation_rate.quantize(
                                Decimal("0.01")
                            )
                        )
                        if enquiry_to_quotation_rate is not None
                        else None
                    ),

                    "quotation_to_order_rate": (
                        str(
                            quotation_to_order_rate.quantize(
                                Decimal("0.01")
                            )
                        )
                        if quotation_to_order_rate is not None
                        else None
                    ),

                    "enquiry_to_order_rate": (
                        str(
                            enquiry_to_order_rate.quantize(
                                Decimal("0.01")
                            )
                        )
                        if enquiry_to_order_rate is not None
                        else None
                    ),

                    "confirmed_sales": serialize_money(
                        confirmed_sales
                    ),

                    "average_order_value": serialize_money(
                        average_order_value
                    ),
                }
            )

        # Highest confirmed sales first.
        performance.sort(
            key=lambda item: Decimal(
                item["confirmed_sales"]
            ),
            reverse=True,
        )

        return performance


    # ==================================================================
    # TOP CUSTOMERS
    # ==================================================================

    def _top_customers(self, limit=10):
        """
        Top customers by confirmed order value.

        This deliberately uses actual orders rather than enquiry or
        quotation values.
        """

        rows = (
            self._orders(
                self.current
            )
            .filter(
                oa__quotation__enquiry__customer__isnull=False
            )
            .values(
                "oa__quotation__enquiry__customer_id",
                "oa__quotation__enquiry__customer__company_name",
            )
            .annotate(
                confirmed_sales=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                ),
                orders=Count("id"),
            )
            .order_by(
                "-confirmed_sales"
            )[:limit]
        )

        return [
            {
                "customer_id": row[
                    "oa__quotation__enquiry__customer_id"
                ],

                "customer_name": row[
                    "oa__quotation__enquiry__customer__company_name"
                ],

                "confirmed_sales": serialize_money(
                    row["confirmed_sales"]
                ),

                "orders": row["orders"],
            }
            for row in rows
        ]

    # ==================================================================
    # DOMESTIC / EXPORT
    # ==================================================================

    def _domestic_export(self):
        """
        Confirmed sales split using Order.order_category.

        DOMESTIC and INTERNATIONAL are explicitly stored on Order.
        """

        rows = (
            self._orders(
                self.current
            )
            .values(
                "order_category"
            )
            .annotate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                )
            )
        )

        domestic = ZERO
        export = ZERO

        for row in rows:
            value = (
                row["total"]
                or ZERO
            )

            if row["order_category"] == "DOMESTIC":
                domestic += value

            elif row["order_category"] == "INTERNATIONAL":
                export += value

        total = domestic + export

        domestic_percentage = (
            (
                domestic
                / total
                * Decimal("100")
            )
            if total
            else None
        )

        export_percentage = (
            (
                export
                / total
                * Decimal("100")
            )
            if total
            else None
        )

        return {
            "domestic": {
                "value": serialize_money(
                    domestic
                ),

                "percentage": (
                    str(
                        domestic_percentage.quantize(
                            Decimal("0.01")
                        )
                    )
                    if domestic_percentage is not None
                    else None
                ),
            },

            "export": {
                "value": serialize_money(
                    export
                ),

                "percentage": (
                    str(
                        export_percentage.quantize(
                            Decimal("0.01")
                        )
                    )
                    if export_percentage is not None
                    else None
                ),
            },
        }

    # ==================================================================
    # BOTTLENECKS / NEEDS ATTENTION
    # ==================================================================

    def _bottlenecks(self):
        """
        Manager-level operational bottlenecks.

        Current indicators:

            1. overdue open enquiries
            2. quotations expiring within 7 days

        These are actionable rather than vanity metrics.
        """

        today = timezone.localdate()

        overdue_enquiries = (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                due_date__lt=today,
                status__in=[
                    "NEW",
                    "NEGOTIATION",
                ],
            )
            .count()
        )

        quotations_expiring = (
            self._tenant_filter(
                Quotation.objects.all()
            )
            .filter(
                is_active=True,
                valid_till_date__gte=today,
                valid_till_date__lte=(
                    today + timedelta(days=7)
                ),
            )
            .exclude(
                client_status__in=[
                    "ACCEPTED",
                    "REJECTED_BY_CLIENT",
                ]
            )
            .count()
        )

        return {
            "overdue_enquiries": (
                overdue_enquiries
            ),

            "quotations_expiring_within_7_days": (
                quotations_expiring
            ),
        }

    def _bottleneck_count(self):
        bottlenecks = self._bottlenecks()

        return (
            bottlenecks[
                "overdue_enquiries"
            ]
            +
            bottlenecks[
                "quotations_expiring_within_7_days"
            ]
        )


    def _pipeline_by_stage(self):
        """
        Current open pipeline split by enquiry stage.

        This is a much more meaningful chart than simply showing
        total prospective value.

        NEW:
            Fresh opportunities.

        NEGOTIATION:
            Opportunities actively being worked.
        """

        rows = (
            self._active_pipeline()
            .values(
                "status"
            )
            .annotate(
                count=Count("id"),

                value=Coalesce(
                    Sum("prospective_value"),
                    ZERO_MONEY,
                ),
            )
            .order_by(
                "status"
            )
        )

        result = []

        for row in rows:
            result.append(
                {
                    "stage": row["status"],

                    "count": row["count"],

                    "value": serialize_money(
                        row["value"]
                    ),
                }
            )

        return result


    # ==================================================================
    # PUBLIC API
    # ==================================================================

    def build(self) -> dict:
        """
        Build the complete manager dashboard response.
        """

        return {
            "dashboard": "manager",

            "period": (
                self.date_context.as_dict()
            ),

            "kpis": self._kpis(),

            "sales_metrics": {
                "average_order_value": serialize_money(
                    self._average_order_value(
                        self.current
                    )
                ),
            },

            "funnel": self._funnel(),

            "sales_trend": (
                self._sales_trend()
            ),

            "rep_trend": (
                self._rep_trend()
            ),

            "company_trend": (
                self._company_trend()
            ),

            "employee_performance": (
                self._employee_performance()
            ),

            "top_customers": (
                self._top_customers()
            ),

            "recent_business": (
                self._recent_orders()
            ),
            
            "domestic_export": (
                self._domestic_export()
            ),

            "bottlenecks": (
                self._bottlenecks()
            ),

            "pipeline": {
                "by_stage": self._pipeline_by_stage(),

                "total_count": self._pipeline_count(),

                "total_value": serialize_money(
                    self._pipeline_value()
                ),
            },

            "definitions": {
                "confirmed_sales": (
                    "Confirmed value from non-cancelled orders "
                    "created during the selected period."
                ),

                "collected": (
                    "Actual ProformaPayment amounts recorded "
                    "during the selected period."
                ),

                "outstanding": (
                    "ProformaInvoice total_receivable for "
                    "invoices created during the selected period."
                ),

                "open_opportunities": (
                    "All currently active NEW and NEGOTIATION "
                    "enquiries across the tenant."
                ),

                "pipeline": (
                    "Current prospective value of active "
                    "NEW and NEGOTIATION enquiries."
                ),

                "new_enquiries": (
                    "Enquiries created during the selected period."
                ),

                "quoted_business": (
                    "Grand total of active quotations created "
                    "during the selected period."
                ),

                "confirmed_orders": (
                    "Non-cancelled orders created during the "
                    "selected period."
                ),

                "enquiry_to_quotation": (
                    "Percentage of selected-period enquiries "
                    "that received a quotation."
                ),

                "enquiry_to_order": (
                    "Percentage of selected-period enquiries "
                    "that resulted in a confirmed order."
                ),

                "employee_conversion": (
                    "Employee orders divided by employee enquiries "
                    "during the selected period."
                ),

            
                "quotation_to_order": (
                    "Percentage of selected-period quotations "
                    "that resulted in a confirmed order."
                ),

                "employee_enquiry_to_quotation": (
                    "Employee quotations divided by distinct "
                    "employee enquiries that received a quotation."
                ),

                "employee_quotation_to_order": (
                    "Employee confirmed orders divided by distinct "
                    "employee quotations that resulted in an order."
                ),

                "employee_enquiry_to_order": (
                    "Employee confirmed orders divided by employee "
                    "enquiries during the selected period."
                ),

                "employee_average_order_value": (
                    "Average confirmed Order value for the employee "
                    "during the selected period."
                ),

                "average_order_value": (
                    "Average confirmed Order value during the "
                    "selected period."
                ),

                "top_customers": (
                    "Customers ranked by confirmed Order value "
                    "during the selected period."
                ),

                "bottlenecks": (
                    "Open enquiries past their due date plus "
                    "active quotations expiring within seven days."
                ),
            },

        }

