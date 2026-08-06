"""
Product Analytics Service.

Builds product-level quoted-vs-confirmed business intelligence.

IMPORTANT — READ BEFORE MODIFYING
----------------------------------
OALineItem and QuotationLineItem are DELIBERATELY NOT linked to each
other. An Order Acknowledgement can contain items that were never on
the original quotation (e.g. consumables added verbally at OA stage).
Forcing a 1:1 trace-back between them would recreate exactly the kind
of inconsistency that led to this design.

Instead, each side is grouped independently using the same rule:

    key = "id:<product_id>"        if a product is tagged
          "name:<normalized text>" otherwise

Quoted-side keys come from QuotationLineItem.product / product_name_snapshot.
Confirmed-side keys come from OALineItem.product / description.

The two maps are merged by key AFTER independent aggregation. A row
that only exists on one side (e.g. an OA-only consumable with no
matching quoted item) is still a valid, honest row in the output —
it just has zero on the other side. Nothing is force-matched.

BUSINESS RULES
--------------
1. Quoted   = QuotationLineItem values, quotation.is_active=True only
              (excludes superseded revisions).
2. Confirmed = OALineItem values, but ONLY for OA lines whose OA has
               converted to an actual Order and is not cancelled.
               This matches confirmed_sales everywhere else in the
               dashboard — an approved-but-not-yet-ordered OA is not
               confirmed business.
3. Employee scope filters both sides through Enquiry.assigned_to.
   Manager scope is tenant-wide.
4. concentration and insights are MANAGER-ONLY — not meaningful for
   one rep's dozen products.
"""

from __future__ import annotations

import re
from decimal import Decimal

from django.db.models import Count, F, Sum
from django.db.models.functions import Coalesce

from apps.quotations.models import QuotationLineItem
from apps.orders.models import OALineItem
from apps.products.models import Product

from .date_ranges import DashboardDateContext
from .metrics import ZERO, ZERO_MONEY, serialize_money


TOP_PRODUCTS_LIMIT = 15
CONCENTRATION_TOP_N = 10

# Thresholds for rule-based insights. Deliberately simple, no ML.
LOW_CONVERSION_THRESHOLD = Decimal("25.00")
STRONG_CONVERSION_THRESHOLD = Decimal("75.00")
LOW_CONVERSION_MIN_QUOTED_VALUE = Decimal("50000.00")  # ignore noise on tiny lines


def _normalize_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def _key_for(product_id, fallback_name: str) -> str:
    if product_id:
        return f"id:{product_id}"
    return f"name:{_normalize_name(fallback_name)}"


class ProductAnalyticsService:
    """
    Builds the product analytics payload.

    scope: "employee" or "manager".
    """

    def __init__(self, user, tenant, date_context: DashboardDateContext, scope: str):
        self.user = user
        self.tenant = tenant
        self.date_context = date_context
        self.current = date_context.current
        self.scope = scope

        if scope not in ("employee", "manager"):
            raise ValueError("scope must be 'employee' or 'manager'")

    @property
    def is_manager(self) -> bool:
        return self.scope == "manager"

    # ==================================================================
    # QUOTED SIDE
    # ==================================================================

    def _quoted_rows(self):
        qs = (
            QuotationLineItem.objects
            .filter(
                quotation__tenant=self.tenant,
                quotation__is_active=True,
                quotation__created_at__date__gte=self.current.start,
                quotation__created_at__date__lte=self.current.end,
            )
        )

        if self.scope == "employee":
            qs = qs.filter(quotation__enquiry__assigned_to=self.user)

        rows = (
            qs.values("product_id", "product_name_snapshot")
            .annotate(
                quotation_count=Count("quotation_id", distinct=True),
                quoted_quantity=Coalesce(Sum("quantity"), Decimal("0")),
                # line_total EXCLUDES tax (qty * unit_price only) — tax_amount
                # is stored separately. OALineItem.total on the confirmed side
                # INCLUDES tax. Both sides must be grand-total inclusive or
                # conversion rates come out over 100%.
                quoted_value=Coalesce(
                    Sum(F("line_total") + F("tax_amount")), ZERO_MONEY
                ),
            )
        )

        merged = {}
        for row in rows:
            key = _key_for(row["product_id"], row["product_name_snapshot"])
            existing = merged.get(key)
            if existing is None:
                merged[key] = {
                    "product_id": row["product_id"],
                    "display_name": row["product_name_snapshot"] or "Unnamed item",
                    "quotation_count": row["quotation_count"],
                    "quoted_quantity": row["quoted_quantity"] or ZERO,
                    "quoted_value": row["quoted_value"] or ZERO,
                }
            else:
                # Same key, different snapshot text (e.g. two spec variants
                # of the same master product) — sum, keep first display name
                # unless this row actually has the product_id and the
                # existing one doesn't.
                existing["quotation_count"] += row["quotation_count"]
                existing["quoted_quantity"] += row["quoted_quantity"] or ZERO
                existing["quoted_value"] += row["quoted_value"] or ZERO
                if row["product_id"] and not existing["product_id"]:
                    existing["product_id"] = row["product_id"]

        return merged

    # ==================================================================
    # CONFIRMED SIDE
    # ==================================================================

    def _confirmed_rows(self):
        qs = (
            OALineItem.objects
            .filter(
                oa__tenant=self.tenant,
                oa__is_cancelled=False,
                oa__order__isnull=False,
                oa__order__created_at__date__gte=self.current.start,
                oa__order__created_at__date__lte=self.current.end,
            )
        )

        if self.scope == "employee":
            qs = qs.filter(oa__quotation__enquiry__assigned_to=self.user)

        rows = (
            qs.values("product_id", "description")
            .annotate(
                confirmed_quotation_count=Count("oa__quotation_id", distinct=True),
                confirmed_quantity=Coalesce(Sum("quantity"), Decimal("0")),
                confirmed_value=Coalesce(Sum("total"), ZERO_MONEY),
            )
        )

        merged = {}
        for row in rows:
            key = _key_for(row["product_id"], row["description"])
            existing = merged.get(key)
            if existing is None:
                merged[key] = {
                    "product_id": row["product_id"],
                    "display_name": row["description"] or "Unnamed item",
                    "confirmed_quotation_count": row["confirmed_quotation_count"],
                    "confirmed_quantity": row["confirmed_quantity"] or ZERO,
                    "confirmed_value": row["confirmed_value"] or ZERO,
                }
            else:
                existing["confirmed_quotation_count"] += row["confirmed_quotation_count"]
                existing["confirmed_quantity"] += row["confirmed_quantity"] or ZERO
                existing["confirmed_value"] += row["confirmed_value"] or ZERO
                if row["product_id"] and not existing["product_id"]:
                    existing["product_id"] = row["product_id"]

        return merged

    # ==================================================================
    # MERGE
    # ==================================================================

    def _merged_products(self):
        quoted = self._quoted_rows()
        confirmed = self._confirmed_rows()

        all_keys = set(quoted.keys()) | set(confirmed.keys())

        # Resolve master product names in one query for id-keyed rows.
        product_ids = {
            row["product_id"]
            for row in list(quoted.values()) + list(confirmed.values())
            if row["product_id"]
        }
        name_map = dict(
            Product.objects.filter(id__in=product_ids).values_list("id", "name")
        ) if product_ids else {}

        result = []
        for key in all_keys:
            q = quoted.get(key)
            c = confirmed.get(key)

            product_id = (q or c)["product_id"]
            display_name = (
                name_map.get(product_id)
                or (q or {}).get("display_name")
                or (c or {}).get("display_name")
                or "Unnamed item"
            )

            quotation_count = q["quotation_count"] if q else 0
            quoted_quantity = q["quoted_quantity"] if q else ZERO
            quoted_value = q["quoted_value"] if q else ZERO

            confirmed_quotation_count = c["confirmed_quotation_count"] if c else 0
            confirmed_quantity = c["confirmed_quantity"] if c else ZERO
            confirmed_value = c["confirmed_value"] if c else ZERO

            quotation_conversion_rate = (
                (Decimal(confirmed_quotation_count) / Decimal(quotation_count) * Decimal("100"))
                if quotation_count else None
            )
            value_conversion_rate = (
                (confirmed_value / quoted_value * Decimal("100"))
                if quoted_value else None
            )

            result.append({
                "product_id": str(product_id) if product_id else None,
                "product_name": display_name,
                "quotation_count": quotation_count,
                "quoted_quantity": str(quoted_quantity),
                "quoted_value": serialize_money(quoted_value),
                "confirmed_quotation_count": confirmed_quotation_count,
                "confirmed_quantity": str(confirmed_quantity),
                "confirmed_value": serialize_money(confirmed_value),
                "quotation_conversion_rate": (
                    str(quotation_conversion_rate.quantize(Decimal("0.01")))
                    if quotation_conversion_rate is not None else None
                ),
                "value_conversion_rate": (
                    str(value_conversion_rate.quantize(Decimal("0.01")))
                    if value_conversion_rate is not None else None
                ),
                # kept internally for sorting/concentration/insights;
                # stripped before the final response if not needed raw
                "_quoted_value_raw": quoted_value,
                "_confirmed_value_raw": confirmed_value,
            })

        result.sort(key=lambda r: r["_quoted_value_raw"], reverse=True)
        return result

    # ==================================================================
    # OVERVIEW / FUNNEL
    # ==================================================================

    def _overview_and_funnel(self, all_products):
        total_quoted_value = sum((p["_quoted_value_raw"] for p in all_products), ZERO)
        total_confirmed_value = sum((p["_confirmed_value_raw"] for p in all_products), ZERO)
        total_quotation_count = sum(p["quotation_count"] for p in all_products)
        total_confirmed_quotation_count = sum(p["confirmed_quotation_count"] for p in all_products)

        quotation_conversion_rate = (
            (Decimal(total_confirmed_quotation_count) / Decimal(total_quotation_count) * Decimal("100"))
            if total_quotation_count else None
        )
        value_conversion_rate = (
            (total_confirmed_value / total_quoted_value * Decimal("100"))
            if total_quoted_value else None
        )

        overview = {
            "quoted_value": serialize_money(total_quoted_value),
            "confirmed_value": serialize_money(total_confirmed_value),
            "quotation_conversion_rate": (
                str(quotation_conversion_rate.quantize(Decimal("0.01")))
                if quotation_conversion_rate is not None else None
            ),
            "value_conversion_rate": (
                str(value_conversion_rate.quantize(Decimal("0.01")))
                if value_conversion_rate is not None else None
            ),
        }

        funnel = {
            "quoted": {
                "quotation_count": total_quotation_count,
                "value": serialize_money(total_quoted_value),
            },
            "confirmed": {
                "quotation_count": total_confirmed_quotation_count,
                "value": serialize_money(total_confirmed_value),
            },
            "quotation_conversion_rate": overview["quotation_conversion_rate"],
            "value_conversion_rate": overview["value_conversion_rate"],
        }

        return overview, funnel

    # ==================================================================
    # CONCENTRATION (manager only)
    # ==================================================================

    def _concentration(self, all_products):
        by_quoted = sorted(all_products, key=lambda p: p["_quoted_value_raw"], reverse=True)
        by_confirmed = sorted(all_products, key=lambda p: p["_confirmed_value_raw"], reverse=True)

        total_quoted = sum((p["_quoted_value_raw"] for p in all_products), ZERO)
        total_confirmed = sum((p["_confirmed_value_raw"] for p in all_products), ZERO)

        top10_quoted = sum((p["_quoted_value_raw"] for p in by_quoted[:CONCENTRATION_TOP_N]), ZERO)
        top10_confirmed = sum((p["_confirmed_value_raw"] for p in by_confirmed[:CONCENTRATION_TOP_N]), ZERO)

        return {
            "quoted": {
                "top_10_value": serialize_money(top10_quoted),
                "total_value": serialize_money(total_quoted),
                "percentage": (
                    str((top10_quoted / total_quoted * Decimal("100")).quantize(Decimal("0.01")))
                    if total_quoted else None
                ),
            },
            "confirmed": {
                "top_10_value": serialize_money(top10_confirmed),
                "total_value": serialize_money(total_confirmed),
                "percentage": (
                    str((top10_confirmed / total_confirmed * Decimal("100")).quantize(Decimal("0.01")))
                    if total_confirmed else None
                ),
            },
        }

    # ==================================================================
    # INSIGHTS (manager only) — rule-based, no ML
    # ==================================================================

    def _insights(self, top_products):
        insights = []

        if not top_products:
            return insights

        low_conv = [
            p for p in top_products
            if p["value_conversion_rate"] is not None
            and Decimal(p["value_conversion_rate"]) < LOW_CONVERSION_THRESHOLD
            and p["_quoted_value_raw"] >= LOW_CONVERSION_MIN_QUOTED_VALUE
        ]
        for p in sorted(low_conv, key=lambda p: p["_quoted_value_raw"], reverse=True)[:3]:
            insights.append({
                "type": "low_conversion",
                "product_id": p["product_id"],
                "product_name": p["product_name"],
                "message": (
                    f"{p['product_name']} has {serialize_money(p['_quoted_value_raw'])} quoted "
                    f"but only {serialize_money(p['_confirmed_value_raw'])} confirmed "
                    f"({p['value_conversion_rate']}% value conversion)."
                ),
            })

        highest_demand = max(top_products, key=lambda p: p["quotation_count"])
        if highest_demand["quotation_count"] > 0:
            insights.append({
                "type": "high_demand",
                "product_id": highest_demand["product_id"],
                "product_name": highest_demand["product_name"],
                "message": (
                    f"{highest_demand['product_name']} appeared in "
                    f"{highest_demand['quotation_count']} quotations, the most this period."
                ),
            })

        highest_value = max(top_products, key=lambda p: p["_quoted_value_raw"])
        if highest_value["_quoted_value_raw"] > 0:
            insights.append({
                "type": "high_value",
                "product_id": highest_value["product_id"],
                "product_name": highest_value["product_name"],
                "message": (
                    f"{highest_value['product_name']} generated "
                    f"{serialize_money(highest_value['_quoted_value_raw'])} in quoted business."
                ),
            })

        strong_conv = [
            p for p in top_products
            if p["value_conversion_rate"] is not None
            and Decimal(p["value_conversion_rate"]) > STRONG_CONVERSION_THRESHOLD
            and p["_quoted_value_raw"] >= LOW_CONVERSION_MIN_QUOTED_VALUE
        ]
        for p in sorted(strong_conv, key=lambda p: Decimal(p["value_conversion_rate"]), reverse=True)[:2]:
            insights.append({
                "type": "strong_conversion",
                "product_id": p["product_id"],
                "product_name": p["product_name"],
                "message": (
                    f"{p['product_name']} converted {p['value_conversion_rate']}% "
                    f"of quoted value into confirmed business."
                ),
            })

        return insights

    # ==================================================================
    # PUBLIC API
    # ==================================================================

    @staticmethod
    def _strip_internal(rows):
        return [
            {k: v for k, v in row.items() if not k.startswith("_")}
            for row in rows
        ]

    def build(self) -> dict:
        all_products = self._merged_products()
        overview, funnel = self._overview_and_funnel(all_products)

        top_products_raw = all_products[:TOP_PRODUCTS_LIMIT]
        top_products = self._strip_internal(top_products_raw)

        payload = {
            "period": self.date_context.as_dict(),
            "overview": overview,
            "funnel": funnel,
            "top_products": top_products,
        }

        if self.is_manager:
            payload["concentration"] = self._concentration(all_products)
            payload["insights"] = self._insights(top_products_raw)

        return payload