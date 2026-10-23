
"""
Dashboard API serializers.

The dashboard services are responsible for business calculations.

These serializers provide the API contract between:

    Dashboard Service
            ↓
       DRF Serializer
            ↓
         Frontend

The serializer layer intentionally contains no business calculations.
"""


from rest_framework import serializers


# ======================================================================
# COMMON METRICS
# ======================================================================


class MetricComparisonSerializer(serializers.Serializer):
    """
    Financial / numeric metric with current-vs-previous comparison.
    """

    value = serializers.CharField()

    previous_value = serializers.CharField()

    change_percentage = serializers.CharField(
        allow_null=True,
        required=False,
    )

    direction = serializers.ChoiceField(
        choices=(
            "up",
            "down",
            "neutral",
        ),
        required=False,
    )


class CountComparisonSerializer(serializers.Serializer):
    """
    Count-based metric with current-vs-previous comparison.
    """

    value = serializers.IntegerField()

    previous_value = serializers.IntegerField()

    change_percentage = serializers.CharField(
        allow_null=True,
        required=False,
    )


# ======================================================================
# PIPELINE / OPPORTUNITIES
# ======================================================================


class OpenOpportunitySerializer(serializers.Serializer):
    """
    Current snapshot of open opportunities.

    IMPORTANT:
    This is intentionally NOT a current-vs-previous metric.

    value:
        Number of currently active opportunities.

    pipeline_value:
        Current prospective value of those opportunities.
    """

    value = serializers.IntegerField()

    pipeline_value = serializers.CharField()


class PipelineSerializer(serializers.Serializer):
    """
    Employee pipeline.

    Employee service returns:

        count
        value
        definition
    """

    count = serializers.IntegerField()

    value = serializers.CharField()

    definition = serializers.CharField()


class PipelineStageSerializer(serializers.Serializer):
    """
    Manager pipeline grouped by enquiry status.
    """

    stage = serializers.CharField()

    count = serializers.IntegerField()

    value = serializers.CharField()


class ManagerPipelineSerializer(serializers.Serializer):
    """
    Manager-wide pipeline.

    Example:

        {
            "by_stage": [
                {
                    "stage": "NEW",
                    "count": 3,
                    "value": "500000.00"
                }
            ],
            "total_count": 3,
            "total_value": "500000.00"
        }
    """

    by_stage = PipelineStageSerializer(
        many=True
    )

    total_count = serializers.IntegerField()

    total_value = serializers.CharField()


# ======================================================================
# KPI METRICS
# ======================================================================


class EnquiryMetricSerializer(serializers.Serializer):
    """
    Enquiries created during the selected period.
    """

    value = serializers.IntegerField()

    previous_value = serializers.IntegerField()

    change_percentage = serializers.CharField(
        allow_null=True,
        required=False,
    )


class AttentionSerializer(serializers.Serializer):
    value = serializers.IntegerField()


# ======================================================================
# EMPLOYEE KPI
# ======================================================================


class EmployeeKPIResponseSerializer(serializers.Serializer):
    """
    Employee KPI cards.

    The API intentionally separates:

        open_opportunities
            = current active snapshot

        enquiries
            = enquiries created during selected period

        orders
            = confirmed orders created during selected period

        quoted_business
            = quotation value created during selected period

        confirmed_sales
            = actual confirmed Order value
    """

    confirmed_sales = MetricComparisonSerializer()

    collected = MetricComparisonSerializer()

    outstanding = MetricComparisonSerializer()

    open_opportunities = OpenOpportunitySerializer()

    enquiries = EnquiryMetricSerializer()

    orders = CountComparisonSerializer(
        source="confirmed_orders"
    )

    quoted_business = MetricComparisonSerializer()

    needs_attention = AttentionSerializer()


# ======================================================================
# MANAGER KPI
# ======================================================================


class ManagerKPIResponseSerializer(serializers.Serializer):
    """
    Manager KPI cards.

    Manager sees the same financial fundamentals as an employee,
    plus tenant-wide activity.
    """

    confirmed_sales = MetricComparisonSerializer()

    collected = MetricComparisonSerializer()

    outstanding = MetricComparisonSerializer()

    open_opportunities = OpenOpportunitySerializer()

    new_enquiries = CountComparisonSerializer()

    orders = CountComparisonSerializer()

    quoted_business = MetricComparisonSerializer()

    attention = AttentionSerializer()


# ======================================================================
# CONVERSION
# ======================================================================


class ConversionSerializer(serializers.Serializer):
    """
    Single conversion metric.

    Used by employee dashboard for:

        Enquiry → Confirmed Order
    """

    starting_count = serializers.IntegerField()

    converted_count = serializers.IntegerField()

    rate = serializers.CharField(
        allow_null=True,
        required=False,
    )



class FunnelConversionSerializer(serializers.Serializer):
    """
    Manager funnel conversion metrics.

    The funnel measures three useful transitions:

        Enquiry → Quotation
        Quotation → Confirmed Order
        Enquiry → Confirmed Order
    """

    enquiry_to_quotation = ConversionSerializer()

    quotation_to_order = ConversionSerializer()

    enquiry_to_order = ConversionSerializer()



# ======================================================================
# SALES TREND
# ======================================================================


class SalesTrendItemSerializer(serializers.Serializer):
    date = serializers.DateField()

    value = serializers.CharField()

    count = serializers.IntegerField()


# ======================================================================
# DOMESTIC / EXPORT
# ======================================================================


class GeographyMetricSerializer(serializers.Serializer):
    value = serializers.CharField()

    percentage = serializers.CharField(
        allow_null=True,
        required=False,
    )


class DomesticExportSerializer(serializers.Serializer):
    domestic = GeographyMetricSerializer()

    export = GeographyMetricSerializer()


# ======================================================================
# RECENT BUSINESS
# ======================================================================


class RecentBusinessSerializer(serializers.Serializer):
    """
    Recent confirmed orders.

    Order IDs are UUIDs in the current backend, therefore this must
    be CharField rather than IntegerField.
    """

    id = serializers.CharField()

    order_number = serializers.CharField(
        allow_null=True,
        required=False,
    )

    customer = serializers.CharField(
        allow_null=True,
        required=False,
    )

    value = serializers.CharField()

    date = serializers.DateField(
        allow_null=True,
        required=False,
    )


# ======================================================================
# SALES METRICS
# ======================================================================


class EmployeeSalesMetricsSerializer(serializers.Serializer):
    """
    Employee-level supporting sales metrics.
    """

    average_order_value = serializers.CharField()


class ManagerSalesMetricsSerializer(serializers.Serializer):
    """
    Manager-level supporting sales metrics.

    More manager metrics can be added here later without touching
    the KPI contract.
    """

    average_order_value = serializers.CharField()


# ======================================================================
# EMPLOYEE SALES FUNNEL
# ======================================================================


class EmployeeFunnelStageSerializer(serializers.Serializer):
    count = serializers.IntegerField()

    value = serializers.CharField()


class EmployeeFunnelConversionSerializer(serializers.Serializer):
    enquiry_to_quotation = ConversionSerializer()

    quotation_to_order = ConversionSerializer()

    enquiry_to_order = ConversionSerializer()


class EmployeeFunnelSerializer(serializers.Serializer):
    enquiries = EmployeeFunnelStageSerializer()

    quotations = EmployeeFunnelStageSerializer()

    orders = EmployeeFunnelStageSerializer()

    conversion = EmployeeFunnelConversionSerializer()



# ======================================================================
# EMPLOYEE DASHBOARD
# ======================================================================


class EmployeeDashboardSerializer(serializers.Serializer):
    dashboard = serializers.CharField()

    period = serializers.DictField()

    kpis = EmployeeKPIResponseSerializer()

    sales_metrics = EmployeeSalesMetricsSerializer()

    pipeline = PipelineSerializer()

    conversion = ConversionSerializer()

    funnel = EmployeeFunnelSerializer()

    sales_trend = SalesTrendItemSerializer(
        many=True
    )

    domestic_export = DomesticExportSerializer()

    recent_business = RecentBusinessSerializer(
        many=True
    )

    definitions = serializers.DictField()


# ======================================================================
# MANAGER FUNNEL
# ======================================================================


class FunnelStageSerializer(serializers.Serializer):
    count = serializers.IntegerField()

    value = serializers.CharField()


class FunnelSerializer(serializers.Serializer):
    enquiries = FunnelStageSerializer()

    quotations = FunnelStageSerializer()

    orders = FunnelStageSerializer()

    # Logistics stages: distinct orders of the period dispatched / invoiced
    dispatched = FunnelStageSerializer(required=False)

    invoiced = FunnelStageSerializer(required=False)

    conversion = FunnelConversionSerializer()


# ======================================================================
# EMPLOYEE PERFORMANCE
# ======================================================================


class EmployeePerformanceIdentitySerializer(serializers.Serializer):
    id = serializers.IntegerField()

    name = serializers.CharField()



class EmployeePerformanceSerializer(serializers.Serializer):
    """
    Manager's employee-level performance table.

    This intentionally measures the complete sales journey:

        Enquiry
            ↓
        Quotation
            ↓
        Confirmed Order
            ↓
        Confirmed Sales

    Conversion percentages are calculated from distinct business
    entities so multiple quotations/orders do not inflate rates.
    """

    employee = EmployeePerformanceIdentitySerializer()

    enquiries = serializers.IntegerField()

    quotations = serializers.IntegerField()

    orders = serializers.IntegerField()

    enquiry_to_quotation_rate = serializers.CharField(
        allow_null=True,
        required=False,
    )

    quotation_to_order_rate = serializers.CharField(
        allow_null=True,
        required=False,
    )

    enquiry_to_order_rate = serializers.CharField(
        allow_null=True,
        required=False,
    )

    confirmed_sales = serializers.CharField()

    average_order_value = serializers.CharField()



# ======================================================================
# TOP CUSTOMERS
# ======================================================================


class TopCustomerSerializer(serializers.Serializer):
    customer_id = serializers.IntegerField()

    customer_name = serializers.CharField(
        allow_null=True,
        required=False,
    )

    confirmed_sales = serializers.CharField()

    orders = serializers.IntegerField()


# ======================================================================
# BOTTLENECKS
# ======================================================================


class BottleneckSerializer(serializers.Serializer):
    overdue_enquiries = serializers.IntegerField()

    quotations_expiring_within_7_days = serializers.IntegerField()


# ======================================================================
# MANAGER DASHBOARD
# ======================================================================


class ManagerDashboardSerializer(serializers.Serializer):
    dashboard = serializers.CharField()

    # Month-on-month confirmed sales per rep (last 12 months):
    # {months: ["2025-11", …], labels: ["Nov", …], reps: [{id, name, values, total, average}]}
    rep_trend = serializers.DictField(required=False)

    # Whole-company confirmed sales, month on month, with the same months last year
    company_trend = serializers.DictField(required=False)

    period = serializers.DictField()

    kpis = ManagerKPIResponseSerializer()

    sales_metrics = ManagerSalesMetricsSerializer()

    funnel = FunnelSerializer()

    pipeline = ManagerPipelineSerializer()

    sales_trend = SalesTrendItemSerializer(
        many=True
    )

    employee_performance = EmployeePerformanceSerializer(
        many=True
    )

    top_customers = TopCustomerSerializer(
        many=True
    )

    recent_business = RecentBusinessSerializer(
    many=True
    )

    domestic_export = DomesticExportSerializer()

    bottlenecks = BottleneckSerializer()

    definitions = serializers.DictField()

# ── Append these to the existing apps/dashboard/serializers.py ──
# (kept as a standalone snippet here since the full file is large;
# these follow the exact same conventions as the rest of that file)

from rest_framework import serializers


class ProductOverviewSerializer(serializers.Serializer):
    quoted_value = serializers.CharField()
    confirmed_value = serializers.CharField()
    quotation_conversion_rate = serializers.CharField(allow_null=True, required=False)
    value_conversion_rate = serializers.CharField(allow_null=True, required=False)


class ProductFunnelStageSerializer(serializers.Serializer):
    quotation_count = serializers.IntegerField()
    value = serializers.CharField()


class ProductFunnelSerializer(serializers.Serializer):
    quoted = ProductFunnelStageSerializer()
    confirmed = ProductFunnelStageSerializer()
    quotation_conversion_rate = serializers.CharField(allow_null=True, required=False)
    value_conversion_rate = serializers.CharField(allow_null=True, required=False)


class TopProductSerializer(serializers.Serializer):
    product_id = serializers.CharField(allow_null=True, required=False)
    product_name = serializers.CharField()

    quotation_count = serializers.IntegerField()
    quoted_quantity = serializers.CharField()
    quoted_value = serializers.CharField()

    confirmed_quotation_count = serializers.IntegerField()
    confirmed_quantity = serializers.CharField()
    confirmed_value = serializers.CharField()

    quotation_conversion_rate = serializers.CharField(allow_null=True, required=False)
    value_conversion_rate = serializers.CharField(allow_null=True, required=False)


class ProductConcentrationBucketSerializer(serializers.Serializer):
    top_10_value = serializers.CharField()
    total_value = serializers.CharField()
    percentage = serializers.CharField(allow_null=True, required=False)


class ProductConcentrationSerializer(serializers.Serializer):
    quoted = ProductConcentrationBucketSerializer()
    confirmed = ProductConcentrationBucketSerializer()


class ProductInsightSerializer(serializers.Serializer):
    type = serializers.CharField()
    product_id = serializers.CharField(allow_null=True, required=False)
    product_name = serializers.CharField()
    message = serializers.CharField()


class EmployeeProductAnalyticsSerializer(serializers.Serializer):
    period = serializers.DictField()
    overview = ProductOverviewSerializer()
    funnel = ProductFunnelSerializer()
    top_products = TopProductSerializer(many=True)


class ManagerProductAnalyticsSerializer(EmployeeProductAnalyticsSerializer):
    concentration = ProductConcentrationSerializer()
    insights = ProductInsightSerializer(many=True)
