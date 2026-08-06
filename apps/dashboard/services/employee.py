
"""
Employee Sales & Marketing Dashboard Service.

This service builds the dashboard for the currently authenticated
sales/marketing employee.

IMPORTANT BUSINESS RULES
------------------------
1. Tenant isolation is mandatory.
2. Employee data is scoped through Enquiry.assigned_to.
3. Enquiry prospective value = PIPELINE, not confirmed sales.
4. Quotation value = QUOTED BUSINESS, not confirmed sales.
5. Confirmed sales = actual Order business.
6. Revenue / invoicing = ProformaInvoice financials.
7. Collections = actual ProformaPayment records.
8. Outstanding = ProformaInvoice.total_receivable.
9. Employee ownership follows the real backend relationship:

       Enquiry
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

10. Target/SalesTarget is intentionally NOT used.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Sum
from django.db.models.functions import Coalesce

from apps.enquiries.models import Enquiry
from apps.quotations.models import Quotation
from apps.orders.models import Order
from apps.proforma.models import (
    ProformaInvoice,
    ProformaPayment,
)

from .date_ranges import DashboardDateContext
from .metrics import (
    ZERO,
    ZERO_MONEY,
    conversion_payload,
    metric_with_comparison,
    percentage_change,
    serialize_money,
)


class EmployeeDashboardService:
    """
    Builds the Sales & Marketing dashboard for one employee.

    The employee is determined by the authenticated Django user.

    Tenant isolation is always applied before business calculations.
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
        Apply mandatory tenant isolation.
        """

        return queryset.filter(
            tenant=self.tenant
        )

    # ==================================================================
    # ENQUIRIES
    # ==================================================================

    def _enquiries_current(self):
        """
        Employee enquiries created during the selected period.
        """

        return (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                assigned_to=self.user,
                created_at__date__gte=self.current.start,
                created_at__date__lte=self.current.end,
            )
            .select_related("customer")
        )

    def _enquiries_previous(self):
        """
        Employee enquiries created during the comparison period.
        """

        return (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                assigned_to=self.user,
                created_at__date__gte=self.previous.start,
                created_at__date__lte=self.previous.end,
            )
            .select_related("customer")
        )

    def _active_pipeline_queryset(self):
        """
        Active sales opportunity pipeline.

        IMPORTANT:

        prospective_value is NOT confirmed revenue.

        Only open enquiry statuses are included:

            NEW
            NEGOTIATION

        PO_RECEIVED is already a won/closed enquiry and therefore
        should not remain inside the open pipeline.
        """

        return (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                assigned_to=self.user,
                status__in=[
                    "NEW",
                    "NEGOTIATION",
                ],
            )
            .select_related("customer")
        )

    def _pipeline_count(self):
        return self._active_pipeline_queryset().count()

    def _pipeline_value(self):
        result = (
            self._active_pipeline_queryset()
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

    def _quotations_current(self):
        """
        Quotations belonging to the employee's enquiries.

        Ownership is resolved through:

            quotation → enquiry → assigned_to
        """

        return (
            self._tenant_filter(
                Quotation.objects.all()
            )
            .filter(
                enquiry__assigned_to=self.user,
                created_at__date__gte=self.current.start,
                created_at__date__lte=self.current.end,
                is_active=True,
            )
            .select_related(
                "enquiry",
                "enquiry__customer",
            )
        )

    def _quotations_previous(self):
        return (
            self._tenant_filter(
                Quotation.objects.all()
            )
            .filter(
                enquiry__assigned_to=self.user,
                created_at__date__gte=self.previous.start,
                created_at__date__lte=self.previous.end,
                is_active=True,
            )
            .select_related(
                "enquiry",
                "enquiry__customer",
            )
        )

    def _quoted_value(self, date_range):
        """
        Total quotation value generated during the selected period.

        This is informational pipeline/quoted business.

        It is NOT used as confirmed sales.
        """

        result = (
            self._tenant_filter(
                Quotation.objects.all()
            )
            .filter(
                enquiry__assigned_to=self.user,
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
                is_active=True,
            )
            .aggregate(
                total=Coalesce(
                    Sum("grand_total"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    # ==================================================================
    # ORDERS / CONFIRMED BUSINESS
    # ==================================================================

    def _orders_current(self):
        """
        Confirmed orders belonging to the employee.

        Real ownership chain:

            Order
              ↓
            OA
              ↓
            Quotation
              ↓
            Enquiry
              ↓
            assigned_to
        """

        return (
            self._tenant_filter(
                Order.objects.all()
            )
            .filter(
                oa__quotation__enquiry__assigned_to=self.user,
                created_at__date__gte=self.current.start,
                created_at__date__lte=self.current.end,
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
        )

    def _orders_previous(self):
        return (
            self._tenant_filter(
                Order.objects.all()
            )
            .filter(
                oa__quotation__enquiry__assigned_to=self.user,
                created_at__date__gte=self.previous.start,
                created_at__date__lte=self.previous.end,
            )
            .exclude(
                oa__is_cancelled=True
            )
        )

    def _confirmed_sales(self, date_range):
        """
        Confirmed order value.

        This is the correct basis for the dashboard's
        "Confirmed Sales" KPI.

        We deliberately DO NOT use:

            enquiry.prospective_value
            quotation.grand_total

        because those are pipeline/quoted values.
        """

        result = (
            self._tenant_filter(
                Order.objects.all()
            )
            .filter(
                oa__quotation__enquiry__assigned_to=self.user,
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
            )
            .exclude(
                oa__is_cancelled=True
            )
            .aggregate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                )
            )
        )

        return result["total"] or ZERO

    def _confirmed_order_count(self, date_range):
        return (
            self._tenant_filter(
                Order.objects.all()
            )
            .filter(
                oa__quotation__enquiry__assigned_to=self.user,
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
            )
            .exclude(
                oa__is_cancelled=True
            )
            .count()
        )

    # ==================================================================
    # PROFORMA / BILLING
    # ==================================================================

    def _proformas_for_employee(self, date_range=None):
        """
        Employee's proforma invoices.

        Ownership chain:

            ProformaInvoice
                ↓
            Order
                ↓
            OA
                ↓
            Quotation
                ↓
            Enquiry
                ↓
            assigned_to
        """

        queryset = (
            self._tenant_filter(
                ProformaInvoice.objects.all()
            )
            .filter(
                order__oa__quotation__enquiry__assigned_to=self.user,
            )
            .exclude(
                status="CANCELLED"
            )
        )

        if date_range is not None:
            queryset = queryset.filter(
                created_at__date__gte=date_range.start,
                created_at__date__lte=date_range.end,
            )

        return queryset.select_related(
            "order",
            "order__oa",
            "order__oa__quotation",
            "order__oa__quotation__enquiry",
            "order__oa__quotation__enquiry__customer",
        )

    def _billed_value(self, date_range):
        """
        Total proforma invoice value.

        This represents invoiced business, not necessarily collected
        cash.
        """

        result = (
            self._proformas_for_employee(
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
        """
        Outstanding receivable on proforma invoices created during
        the selected period.

        total_receivable is already maintained by the Proforma model
        after deductions and payments.
        """

        result = (
            self._proformas_for_employee(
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
        Actual money collected during the selected period.

        Source of truth:

            ProformaPayment.amount

        We do NOT infer collections from:

            total_amount
            total_paid
            invoice status

        because the dashboard should measure actual payment activity
        during the selected date range.
        """

        result = (
            ProformaPayment.objects.filter(
                proforma__tenant=self.tenant,
                proforma__order__oa__quotation__enquiry__assigned_to=self.user,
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
    # CONVERSION
    # ==================================================================


    def _conversion_metrics(self):
        """
        Employee conversion metrics.

        The existing API contract exposes one conversion object.
        For compatibility, the primary conversion metric remains
        enquiry -> order.

        The more detailed enquiry -> quotation conversion can be
        exposed later as a separate dashboard field once the
        serializers are updated together.
        """

        enquiries = self._enquiries_current()

        enquiry_count = enquiries.count()

        # --------------------------------------------------------------
        # ENQUIRY -> ORDER
        # --------------------------------------------------------------
        #
        # Use the known forward relationship:
        #
        # Order -> OA -> Quotation -> Enquiry
        #
        # This avoids depending on an uncertain reverse accessor.
        # --------------------------------------------------------------

        order_enquiry_ids = set(
            self._orders_current()
            .filter(
                oa__quotation__enquiry__isnull=False
            )
            .values_list(
                "oa__quotation__enquiry_id",
                flat=True,
            )
        )

        order_count = (
            enquiries
            .filter(
                id__in=order_enquiry_ids
            )
            .count()
        )

        return conversion_payload(
            starting_count=enquiry_count,
            converted_count=order_count,
        )


    # ==================================================================
    # SALES FUNNEL
    # ==================================================================

    def _funnel(self):
        """
        Employee sales funnel for the selected period.

        Business progression:

            Enquiry
                ↓
            Quotation
                ↓
            Confirmed Order

        Important business rules:

        - Enquiry value = prospective pipeline value.
        - Quotation value = quoted business.
        - Order value = confirmed business.
        - Conversion counts use DISTINCT enquiries/quotations so that
          multiple quotations do not artificially inflate conversion.
        """

        # --------------------------------------------------------------
        # ENQUIRIES
        # --------------------------------------------------------------

        enquiries = self._enquiries_current()

        enquiry_count = enquiries.count()

        enquiry_value = (
            enquiries.aggregate(
                total=Coalesce(
                    Sum("prospective_value"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        # --------------------------------------------------------------
        # QUOTATIONS
        # --------------------------------------------------------------

        quotations = self._quotations_current()

        quotation_count = quotations.count()

        quotation_value = (
            quotations.aggregate(
                total=Coalesce(
                    Sum("grand_total"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        # Distinct enquiries that received at least one quotation.
        enquiry_to_quotation_count = (
            quotations
            .values(
                "enquiry_id"
            )
            .distinct()
            .count()
        )

        # --------------------------------------------------------------
        # CONFIRMED ORDERS
        # --------------------------------------------------------------

        orders = self._orders_current()

        order_count = orders.count()

        order_value = (
            orders.aggregate(
                total=Coalesce(
                    Sum("total_value"),
                    ZERO_MONEY,
                )
            )["total"]
            or ZERO
        )

        # Distinct quotations that actually reached an Order.
        quotation_to_order_count = (
            orders
            .values(
                "oa__quotation_id"
            )
            .distinct()
            .count()
        )

        # Distinct enquiries that reached an Order.
        enquiry_to_order_count = (
            orders
            .filter(
                oa__quotation__enquiry__isnull=False
            )
            .values(
                "oa__quotation__enquiry_id"
            )
            .distinct()
            .count()
        )

        # --------------------------------------------------------------
        # RETURN
        # --------------------------------------------------------------

        return {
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
    # KPI CARDS
    # ==================================================================


    def _kpis(self):
        """
        Employee KPI cards.

        Important distinction:

        - open_opportunities = ALL currently open opportunities
        - new_enquiries = enquiries created during selected period
        - confirmed_sales = confirmed Order value during selected period
        - collected = actual payment activity during selected period
        - outstanding = receivable on invoices created during period

        Open opportunities are intentionally NOT compared with the
        previous period because they represent a current snapshot,
        not a period flow.
        """

        # --------------------------------------------------------------
        # SALES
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
        # ENQUIRIES
        # --------------------------------------------------------------

        enquiries_current = self._enquiries_current()
        enquiries_previous = self._enquiries_previous()

        current_enquiry_count = (
            enquiries_current.count()
        )

        previous_enquiry_count = (
            enquiries_previous.count()
        )

        # --------------------------------------------------------------
        # ORDERS
        # --------------------------------------------------------------

        current_order_count = (
            self._confirmed_order_count(
                self.current
            )
        )

        previous_order_count = (
            self._confirmed_order_count(
                self.previous
            )
        )

        # --------------------------------------------------------------
        # NEW KPI
        # --------------------------------------------------------------

        quoted_current = self._quoted_value(
            self.current
        )

        quoted_previous = self._quoted_value(
            self.previous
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

            # Snapshot metric.
            # No previous-period comparison.
            "open_opportunities": {
                "value": self._pipeline_count(),

                "pipeline_value": serialize_money(
                    self._pipeline_value()
                ),
            },

            # Flow metric.
            "enquiries": {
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

            # Flow metric.
            "confirmed_orders": {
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

            # Quoted business is useful, but must never be confused
            # with confirmed sales.
            "quoted_business": metric_with_comparison(
                quoted_current,
                quoted_previous,
            ),

            "needs_attention": {
                "value": self._needs_attention_count(),
            },
        }



    # ==================================================================
    # NEEDS ATTENTION
    # ==================================================================

    def _needs_attention_count(self):
        """
        Count items that need employee attention.

        Current indicators:

            1. overdue enquiries
            2. quotations expiring within 7 days

        We intentionally keep this conservative.

        Later this can include:

            - overdue follow-ups
            - stalled negotiations
            - unpaid invoices
            - overdue receivables
        """

        from django.utils import timezone

        today = timezone.localdate()

        overdue_enquiries = (
            self._tenant_filter(
                Enquiry.objects.all()
            )
            .filter(
                assigned_to=self.user,
                due_date__lt=today,
                status__in=[
                    "NEW",
                    "NEGOTIATION",
                ],
            )
            .count()
        )

        expiring_quotations = (
            self._tenant_filter(
                Quotation.objects.all()
            )
            .filter(
                enquiry__assigned_to=self.user,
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

        return (
            overdue_enquiries
            + expiring_quotations
        )

    # ==================================================================
    # SALES TREND
    # ==================================================================


    def _average_order_value(self, date_range):
        """
        Average confirmed order value during the selected period.
        """

        orders = self._orders_current()

        # Current-period helper is used only for self.current.
        if date_range != self.current:
            orders = self._orders_previous()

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

        Source:

            Order.total_value

        This is suitable for a frontend line/bar chart.
        """

        rows = (
            self._orders_current()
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
    # DOMESTIC / EXPORT
    # ==================================================================

    def _domestic_export(self):
        """
        Confirmed sales split using the actual Order.order_category
        field.

        This is preferable to inferring geography from Customer.country
        because the Order model explicitly records:

            DOMESTIC
            INTERNATIONAL
        """

        rows = (
            self._orders_current()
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
    # RECENT CONFIRMED BUSINESS
    # ==================================================================

    def _recent_orders(self, limit: int = 10):
        """
        Recent confirmed orders belonging to the employee.

        This is intentionally orders, not enquiries.

        The employee dashboard should prioritize actual business
        generated rather than merely showing activity.
        """

        queryset = (
            self._tenant_filter(
                Order.objects.all()
            )
            .filter(
                oa__quotation__enquiry__assigned_to=self.user,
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
                    "id": str(
                        order.id
                    ),

                    "order_number": (
                        order.order_number
                    ),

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
    # PUBLIC API
    # ==================================================================

    def build(self) -> dict:
        """
        Build the complete employee dashboard payload.
        """

        return {
            "dashboard": "employee",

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

            "pipeline": {
                "count": self._pipeline_count(),

                "value": serialize_money(
                    self._pipeline_value()
                ),

                "definition": (
                    "Active enquiry prospective value. "
                    "This is pipeline/opportunity value, "
                    "not confirmed sales."
                ),
            },

            "conversion": (
                self._conversion_metrics()
            ),

            "funnel": (
                self._funnel()
            ),

            "sales_trend": (
                self._sales_trend()
            ),

            "domestic_export": (
                self._domestic_export()
            ),

            "recent_business": (
                self._recent_orders()
            ),

            "definitions": {
                "confirmed_sales": (
                    "Confirmed Order value from non-cancelled orders."
                ),

                "collected": (
                    "Actual ProformaPayment amounts recorded "
                    "during the selected period."
                ),

                "outstanding": (
                    "Current ProformaInvoice receivable amount "
                    "for invoices created during the selected period."
                ),

                "pipeline": (
                    "Prospective value of active NEW and "
                    "NEGOTIATION enquiries."
                ),

                "quoted_business": (
                    "Quotation grand total. This represents "
                    "quoted business and is not confirmed sales."
                ),

                "revenue": (
                    "Proforma invoice value. Revenue/invoicing "
                    "is intentionally kept separate from collections."
                ),

                "collection": (
                    "Actual payment transactions recorded "
                    "against proforma invoices."
                ),
            },
        }

