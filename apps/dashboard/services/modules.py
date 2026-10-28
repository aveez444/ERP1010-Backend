"""
Module dashboards: Purchase, Inventory, Vendors, Engineering, Projects and MRP.

Each builder returns plain JSON for one tenant. Rules shared with the sales dashboards:
  - every query is tenant-scoped (directly, or through the parent record for child tables);
  - money is returned as strings with 2 decimals (serialize_money), counts as integers;
  - "trend" blocks always cover the last 12 months, ending with the current month:
        {"months": ["2025-11", …], "labels": ["Nov", …], "series": {name: [values…]}}
Business calculations only — access checks live in permissions.py / the views.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone

from .metrics import ZERO, ZERO_MONEY, serialize_money

MONEY = DecimalField(max_digits=24, decimal_places=4)


def _m(v):
    return serialize_money(v or ZERO)


def _months(n=12):
    today = timezone.localdate()
    y, m = today.year, today.month - (n - 1)
    while m <= 0:
        m += 12
        y -= 1
    keys = []
    for _ in range(n):
        keys.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    start = date(int(keys[0][:4]), int(keys[0][5:]), 1)
    return start, keys, [date(int(k[:4]), int(k[5:]), 1).strftime("%b") for k in keys]


def _trend(rows_by_series, keys, labels, money=True):
    """rows_by_series: {name: {"YYYY-MM": value}} → trend block with zero-filled months."""
    out = {}
    for name, by_month in rows_by_series.items():
        out[name] = [(_m(by_month.get(k)) if money else int(by_month.get(k) or 0)) for k in keys]
    return {"months": keys, "labels": labels, "series": out}


def _monthly(qs, date_field, value_expr=None):
    """{"YYYY-MM": sum or count} for a queryset grouped by month of `date_field`."""
    agg = Coalesce(Sum(value_expr), ZERO_MONEY, output_field=MONEY) if value_expr is not None else Count("pk")
    rows = qs.annotate(_month=TruncMonth(date_field)).values("_month").annotate(v=agg)
    return {r["_month"].strftime("%Y-%m"): r["v"] for r in rows if r["_month"]}


def _counts(qs, field, labels=None):
    rows = qs.values(field).annotate(n=Count("pk")).order_by("-n")
    return [{"key": r[field] or "—", "label": (labels or {}).get(r[field], str(r[field] or "—").replace("_", " ").title()), "count": r["n"]}
            for r in rows]


def _age_bucket(days):
    if days < 0:
        return "not_due"
    if days <= 30:
        return "d0_30"
    if days <= 60:
        return "d31_60"
    if days <= 90:
        return "d61_90"
    return "d90_plus"


# ─────────────────────────────────────────────────────────────────────────────
# PURCHASE
# ─────────────────────────────────────────────────────────────────────────────

def purchase(tenant):
    from apps.purchase.models import GRN, GRNItem, POStatus, PurchaseIndent, PurchaseOrder, RFQ, VendorInvoice

    start, keys, labels = _months()
    today = timezone.localdate()
    pos = PurchaseOrder.objects.filter(tenant=tenant).exclude(status=POStatus.CANCELLED)
    pos_12 = pos.filter(po_date__gte=start)
    open_pos = pos.filter(status__in=["APPROVED", "SENT", "PARTIALLY_RECEIVED"])
    bills = VendorInvoice.objects.filter(tenant=tenant)
    unpaid = bills.filter(match_status="APPROVED").exclude(payment_status="PAID")
    grn_items = GRNItem.objects.filter(grn__tenant=tenant).exclude(grn__status="CANCELLED")

    ageing = defaultdict(lambda: ZERO)
    for b in unpaid.only("due_date", "invoice_date", "total_amount"):
        due = b.due_date or b.invoice_date
        ageing[_age_bucket((today - due).days if due else 0)] += b.total_amount or ZERO

    top_vendors = (pos_12.values("vendor__id", "vendor__name")
                   .annotate(value=Coalesce(Sum("total_value"), ZERO_MONEY), count=Count("pk")).order_by("-value")[:8])

    received_value = ExpressionWrapper(F("accepted_qty") * F("unit_cost"), output_field=MONEY)
    return {
        "kpis": {
            "po_value_12m": _m(pos_12.aggregate(v=Coalesce(Sum("total_value"), ZERO_MONEY))["v"]),
            "po_count_12m": pos_12.count(),
            "open_po_count": open_pos.count(),
            "open_po_value": _m(open_pos.aggregate(v=Coalesce(Sum("total_value"), ZERO_MONEY))["v"]),
            "pending_approval": pos.filter(status="PENDING_APPROVAL").count(),
            "open_indents": PurchaseIndent.objects.filter(tenant=tenant, status__in=["SUBMITTED", "APPROVED"]).count(),
            "rfqs_awaiting": RFQ.objects.filter(tenant=tenant, status="SENT").count(),
            "bills_to_match": bills.filter(match_status__in=["PENDING", "MISMATCH"]).count(),
            "bills_to_approve": bills.filter(match_status="MATCHED").count(),
            "payable": _m(unpaid.aggregate(v=Coalesce(Sum("total_amount"), ZERO_MONEY))["v"]),
            "overdue_payable": _m(sum((v for k, v in ageing.items() if k != "not_due"), ZERO)),
        },
        "trend": _trend({
            "po_value": _monthly(pos_12, "created_at", F("total_value")),
            "received_value": _monthly(grn_items.filter(grn__received_date__gte=start), "grn__received_date", received_value),
            "billed_value": _monthly(bills.filter(invoice_date__gte=start), "invoice_date", F("total_amount")),
        }, keys, labels),
        "po_status": _counts(pos, "status", dict(POStatus.choices)),
        "top_vendors": [{"id": str(v["vendor__id"]), "name": v["vendor__name"], "value": _m(v["value"]), "count": v["count"]} for v in top_vendors],
        "funnel": {
            "indents": PurchaseIndent.objects.filter(tenant=tenant, created_at__date__gte=start).exclude(status="CANCELLED").count(),
            "rfqs": RFQ.objects.filter(tenant=tenant, created_at__date__gte=start).count(),
            "pos": pos_12.count(),
            "grns": GRN.objects.filter(tenant=tenant, received_date__gte=start).exclude(status="CANCELLED").count(),
            "bills": bills.filter(invoice_date__gte=start).count(),
        },
        "payable_ageing": {k: _m(ageing.get(k)) for k in ("not_due", "d0_30", "d31_60", "d61_90", "d90_plus")},
    }


# ─────────────────────────────────────────────────────────────────────────────
# INVENTORY
# ─────────────────────────────────────────────────────────────────────────────

def inventory(tenant):
    from apps.inventory.models import ItemMaster, ItemType, MaterialIssueSlip, StockBatch, StockLedger, StockReservation

    start, keys, labels = _months()
    value_expr = ExpressionWrapper(F("quantity_on_hand") * F("unit_cost"), output_field=MONEY)
    batches = StockBatch.objects.filter(tenant=tenant, quantity_on_hand__gt=0)
    on_hand = {r["item_id"]: r for r in batches.values("item_id").annotate(qty=Sum("quantity_on_hand"), value=Sum(value_expr))}
    items = ItemMaster.objects.filter(tenant=tenant, is_active=True)

    low = []
    for it in items.filter(reorder_level__gt=0).only("id", "item_code", "name", "uom", "reorder_level"):
        qty = (on_hand.get(it.id) or {}).get("qty") or ZERO
        if qty <= it.reorder_level:
            low.append({"id": str(it.id), "code": it.item_code, "name": it.name, "uom": it.uom,
                        "on_hand": str(qty), "reorder_level": str(it.reorder_level)})
    low.sort(key=lambda r: (Decimal(r["on_hand"]) / Decimal(r["reorder_level"])) if Decimal(r["reorder_level"]) else 0)

    by_type = batches.values("item__item_type").annotate(value=Coalesce(Sum(value_expr), ZERO_MONEY, output_field=MONEY)).order_by("-value")
    by_wh = batches.values("warehouse__name").annotate(value=Coalesce(Sum(value_expr), ZERO_MONEY, output_field=MONEY)).order_by("-value")
    top_items = batches.values("item__item_code", "item__name").annotate(value=Coalesce(Sum(value_expr), ZERO_MONEY, output_field=MONEY)).order_by("-value")[:8]

    ledger = StockLedger.objects.filter(item__tenant=tenant, created_at__date__gte=start)
    in_value = ExpressionWrapper(Coalesce(F("qty_in"), Decimal("0")) * F("unit_cost"), output_field=MONEY)
    out_value = ExpressionWrapper(Coalesce(F("qty_out"), Decimal("0")) * F("unit_cost"), output_field=MONEY)
    month_start = timezone.localdate().replace(day=1)
    type_labels = dict(ItemType.choices)
    return {
        "kpis": {
            "stock_value": _m(batches.aggregate(v=Coalesce(Sum(value_expr), ZERO_MONEY, output_field=MONEY))["v"]),
            "items_active": items.count(),
            "items_in_stock": len(on_hand),
            "below_reorder": len(low),
            "pending_qc_value": _m(batches.filter(qc_status="PENDING").aggregate(v=Coalesce(Sum(value_expr), ZERO_MONEY, output_field=MONEY))["v"]),
            "open_reservations": StockReservation.objects.filter(tenant=tenant, status__in=["PENDING", "APPROVED", "PARTIALLY_ISSUED"]).count(),
            "issues_this_month": MaterialIssueSlip.objects.filter(tenant=tenant, status="ISSUED", issued_at__date__gte=month_start).count(),
        },
        "trend": _trend({
            "in_value": _monthly(ledger.filter(qty_in__gt=0), "created_at", in_value),
            "out_value": _monthly(ledger.filter(qty_out__gt=0), "created_at", out_value),
        }, keys, labels),
        "by_type": [{"label": type_labels.get(r["item__item_type"], r["item__item_type"]), "value": _m(r["value"])} for r in by_type],
        "by_warehouse": [{"label": r["warehouse__name"], "value": _m(r["value"])} for r in by_wh],
        "top_items": [{"code": r["item__item_code"], "name": r["item__name"], "value": _m(r["value"])} for r in top_items],
        "below_reorder": low[:10],
    }


# ─────────────────────────────────────────────────────────────────────────────
# VENDORS
# ─────────────────────────────────────────────────────────────────────────────

def vendors(tenant):
    from apps.purchase.models import POStatus, PurchaseOrder
    from apps.vendors.models import ApprovedVendorList, Vendor, VendorCategory, VendorStatus

    start, keys, labels = _months()
    vs = Vendor.objects.filter(tenant=tenant)
    active = vs.filter(status=VendorStatus.ACTIVE)
    spend = (PurchaseOrder.objects.filter(tenant=tenant, po_date__gte=start).exclude(status=POStatus.CANCELLED)
             .values("vendor__id", "vendor__name", "vendor__category")
             .annotate(value=Coalesce(Sum("total_value"), ZERO_MONEY), count=Count("pk")).order_by("-value"))
    by_cat_spend = defaultdict(lambda: ZERO)
    for r in spend:
        by_cat_spend[r["vendor__category"]] += r["value"] or ZERO
    cat_labels = dict(VendorCategory.choices)
    rated = active.filter(rating__gt=0)
    return {
        "kpis": {
            "total": vs.count(),
            "active": active.count(),
            "approved": vs.filter(is_approved=True).count(),
            "msme": vs.filter(msme_registered=True).count(),
            "blacklisted": vs.filter(status=VendorStatus.BLACKLISTED).count(),
            "avl_entries": ApprovedVendorList.objects.filter(tenant=tenant).count(),
            "avg_rating": str(round(sum((v.rating for v in rated), ZERO) / rated.count(), 2)) if rated.exists() else None,
            "spend_12m": _m(sum((r["value"] or ZERO for r in spend), ZERO)),
            "vendors_used_12m": len(spend),
        },
        "trend": _trend({"new_vendors": _monthly(vs.filter(created_at__date__gte=start), "created_at")}, keys, labels, money=False),
        "by_category": _counts(vs, "category", cat_labels),
        "by_status": _counts(vs, "status", dict(VendorStatus.choices)),
        "spend_by_category": [{"label": cat_labels.get(k, k), "value": _m(v)} for k, v in sorted(by_cat_spend.items(), key=lambda x: -x[1])],
        "top_spend": [{"id": str(r["vendor__id"]), "name": r["vendor__name"], "value": _m(r["value"]), "count": r["count"]} for r in spend[:8]],
        "top_rated": [{"id": str(v.id), "name": v.name, "rating": str(v.rating)} for v in rated.order_by("-rating", "name")[:8]],
    }


# ─────────────────────────────────────────────────────────────────────────────
# ENGINEERING
# ─────────────────────────────────────────────────────────────────────────────

def engineering(tenant):
    from apps.engineering.models import (
        EngineeringBOM, EngineeringDocument, EngineeringItemMaster, EngineeringPackage, EngineeringPackageChangeNotice,
    )

    start, keys, labels = _months()
    items = EngineeringItemMaster.objects.filter(tenant=tenant)
    boms = EngineeringBOM.objects.filter(tenant=tenant)
    packages = EngineeringPackage.objects.filter(tenant=tenant)
    ecns = EngineeringPackageChangeNotice.objects.filter(package__tenant=tenant)
    docs = EngineeringDocument.objects.filter(item__tenant=tenant)
    return {
        "kpis": {
            "items_active": items.filter(is_active=True).count(),
            "boms_approved": boms.filter(status="APPROVED").count(),
            "boms_pending": boms.filter(status="PENDING_APPROVAL").count(),
            "packages_released_12m": packages.filter(released_at__date__gte=start).count(),
            "packages_in_review": packages.filter(status="UNDER_REVIEW").count(),
            "ecns_open": ecns.filter(status__in=["PENDING", "UNDER_REVIEW"]).count(),
            "docs_30d": docs.filter(uploaded_at__gte=timezone.now() - timedelta(days=30)).count(),
        },
        "trend": _trend({
            "boms": _monthly(boms.filter(created_at__date__gte=start), "created_at"),
            "packages": _monthly(packages.filter(created_at__date__gte=start), "created_at"),
            "ecns": _monthly(ecns.filter(created_at__date__gte=start), "created_at"),
        }, keys, labels, money=False),
        "items_by_class": _counts(items.filter(is_active=True), "item_class", {"A": "Class A", "B": "Class B", "C": "Class C"}),
        "bom_status": _counts(boms, "status", dict(EngineeringBOM.STATUS_CHOICES)),
        "package_status": _counts(packages, "status", dict(EngineeringPackage.STATUS_CHOICES)),
        "ecn_priority": _counts(ecns.filter(status__in=["PENDING", "UNDER_REVIEW"]), "priority"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# PROJECTS
# ─────────────────────────────────────────────────────────────────────────────

def projects(tenant):
    from apps.projects.models import Project, ProjectCostEntry, ProjectMaterialRequirement, ProjectMilestone

    start, keys, labels = _months()
    today = timezone.localdate()
    ps = Project.objects.filter(tenant=tenant).exclude(status="CANCELLED")
    live = ps.filter(status__in=["PLANNING", "ACTIVE", "ON_HOLD"])
    cost_fields = ["procurement_cost", "inventory_cost", "labour_cost", "vendor_cost", "other_cost"]

    def cost_of(p):
        return sum((getattr(p, f) or ZERO for f in cost_fields), ZERO)

    rows = []
    for p in live.select_related("customer").order_by("-contract_value")[:10]:
        ms = ProjectMilestone.objects.filter(project=p)
        total, done = ms.count(), ms.filter(is_completed=True).count()
        rows.append({"id": str(p.id), "number": p.project_number, "name": p.name, "customer": getattr(p.customer, "company_name", "") if p.customer_id else "",
                     "contract_value": _m(p.contract_value), "cost": _m(cost_of(p)), "milestones": total, "milestones_done": done,
                     "end_date": p.end_date.isoformat() if p.end_date else None, "status": p.status})
    cost_mix = live.aggregate(**{f: Coalesce(Sum(f), ZERO_MONEY) for f in cost_fields})
    contract = live.aggregate(v=Coalesce(Sum("contract_value"), ZERO_MONEY))["v"]
    cost_total = sum(cost_mix.values(), ZERO)
    over = [p for p in live.only(*cost_fields, "contract_value") if p.contract_value and cost_of(p) > p.contract_value]
    entries = ProjectCostEntry.objects.filter(project__tenant=tenant, recorded_at__date__gte=start)
    trend = defaultdict(dict)
    for ctype in ("PROCUREMENT", "INVENTORY", "LABOUR", "VENDOR", "OTHER"):
        trend[ctype.lower()] = _monthly(entries.filter(cost_type=ctype), "recorded_at", F("amount"))
    return {
        "kpis": {
            "active": ps.filter(status="ACTIVE").count(),
            "live": live.count(),
            "contract_value": _m(contract),
            "cost_to_date": _m(cost_total),
            "margin_pct": str(round((contract - cost_total) / contract * 100, 1)) if contract else None,
            "over_budget": len(over),
            "overdue_milestones": ProjectMilestone.objects.filter(project__in=live, is_completed=False, due_date__lt=today).count(),
            "late_projects": live.filter(end_date__lt=today).count(),
        },
        "trend": _trend(trend, keys, labels),
        "by_status": _counts(Project.objects.filter(tenant=tenant), "status", dict(Project.STATUS_CHOICES)),
        "cost_mix": [{"label": f.replace("_cost", "").title(), "value": _m(cost_mix[f])} for f in cost_fields],
        "projects": rows,
        "materials": _counts(ProjectMaterialRequirement.objects.filter(project__in=live), "status",
                             dict(ProjectMaterialRequirement.STATUS_CHOICES)),
    }


# ─────────────────────────────────────────────────────────────────────────────
# MRP
# ─────────────────────────────────────────────────────────────────────────────

def mrp(tenant):
    from apps.mrp.models import MRPLine, MRPRun

    start, keys, labels = _months()
    runs = MRPRun.objects.filter(tenant=tenant)
    runs_12 = runs.filter(created_at__date__gte=start)
    lines = MRPLine.objects.filter(mrp_run__tenant=tenant)
    open_short = lines.filter(has_shortage=True, status="PENDING", indent_raised=False)
    last = runs.filter(status="COMPLETED").order_by("-completed_at", "-created_at").first()
    top = (open_short.select_related("engineering_item", "inventory_item").order_by("-shortage_qty")[:8])

    def item_name(l):
        it = l.inventory_item or l.engineering_item
        return f"{getattr(it, 'item_code', '')} {getattr(it, 'name', '')}".strip() or "Item"

    return {
        "kpis": {
            "runs_12m": runs_12.count(),
            "last_run": last.completed_at.isoformat() if last and last.completed_at else None,
            "last_run_number": last.run_number if last else None,
            "open_shortages": open_short.count(),
            "shortage_value_last_run": _m(last.total_shortage_value if last else ZERO),
            "indents_raised": lines.filter(indent_raised=True).count(),
            "failed_runs_12m": runs_12.filter(status="FAILED").count(),
        },
        "trend": _trend({
            "completed": _monthly(runs_12.filter(status="COMPLETED"), "created_at"),
            "failed": _monthly(runs_12.filter(status="FAILED"), "created_at"),
        }, keys, labels, money=False),
        "shortage_value": _trend({"shortage_value": _monthly(runs_12.filter(status="COMPLETED"), "created_at", F("total_shortage_value"))}, keys, labels),
        "line_status": _counts(lines, "status"),
        "shortage_by_class": _counts(open_short, "item_class", {"A": "Class A", "B": "Class B", "C": "Class C"}),
        "top_shortages": [{"name": item_name(l), "required": str(l.required_qty), "available": str(l.available_qty), "shortage": str(l.shortage_qty),
                           "uom": l.uom, "run": l.mrp_run.run_number} for l in top],
    }


BUILDERS = {
    "purchase": purchase,
    "inventory": inventory,
    "vendors": vendors,
    "engineering": engineering,
    "projects": projects,
    "mrp": mrp,
}
