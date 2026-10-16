# apps/finance/assets.py
"""
Fixed-asset register and depreciation.

  Companies Act (books):  SLM or WDV, charged monthly by run_depreciation(); one Journal per
                          month: Dr Depreciation, Cr Accumulated Depreciation (per category).
  Income-tax:             block-of-assets WDV with the half-rate rule for assets used for
                          less than 180 days in the year — a report only (tax computation).
  Disposal:               removes cost and accumulated depreciation and books profit or loss.

Assets bought before the books began carry their earlier depreciation in opening_accum_dep;
depreciation in these books starts from the later of put-to-use date and books-beginning date.
"""

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q, Sum

from .models import AccountGroup, Ledger, LedgerKind, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_ext import AssetCategory, DepMethod, DepreciationLine, DepreciationRun, FixedAsset

ZERO = Decimal('0.00')
P = Decimal('0.01')

# (name, SLM life in years — Companies Act Schedule II, income-tax block rate %)
DEFAULT_CATEGORIES = [
    ('Factory Buildings', 30, 10),
    ('Plant & Machinery', 15, 15),
    ('Furniture & Fixtures', 10, 10),
    ('Motor Vehicles', 8, 15),
    ('Computers', 3, 40),
    ('Office Equipment', 5, 15),
]


def q(v):
    return Decimal(v).quantize(P, rounding=ROUND_HALF_UP)


def month_end(d):
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def next_month(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


# ─────────────────────────────────────────────────────────────────────────────
# Setup
# ─────────────────────────────────────────────────────────────────────────────

def _ledger(tenant, name, system_code):
    ledger = Ledger.objects.filter(tenant=tenant, name=name).first()
    if not ledger:
        ledger = Ledger.objects.create(tenant=tenant, name=name, group=AccountGroup.objects.get(tenant=tenant, system_code=system_code))
    return ledger


@transaction.atomic
def setup_default_categories(tenant):
    dep = _ledger(tenant, 'Depreciation', 'INDIRECT_EXPENSES')
    made = []
    for name, life, it_rate in DEFAULT_CATEGORIES:
        if AssetCategory.objects.filter(tenant=tenant, name=name).exists():
            continue
        made.append(AssetCategory.objects.create(
            tenant=tenant, name=name, method=DepMethod.SLM, useful_life_years=life, residual_pct=5, it_block_rate=it_rate,
            asset_ledger=_ledger(tenant, name, 'FIXED_ASSETS'),
            accum_dep_ledger=_ledger(tenant, f'Accumulated Depreciation - {name}', 'FIXED_ASSETS'),
            dep_expense_ledger=dep,
        ))
    return made


# ─────────────────────────────────────────────────────────────────────────────
# Depreciation maths
# ─────────────────────────────────────────────────────────────────────────────

def _depreciation_start(asset):
    from .services import get_settings
    books = get_settings(asset.tenant).books_beginning
    return max(asset.put_to_use_date, books) if books else asset.put_to_use_date


def charged(asset, upto=None):
    """Depreciation already charged in these books (posted or awaiting approval), plus the opening figure."""
    qs = DepreciationLine.objects.filter(asset=asset).exclude(run__voucher__status__in=[VoucherStatus.CANCELLED, VoucherStatus.REJECTED])
    if upto:
        qs = qs.filter(run__period_end__lte=upto)
    return asset.opening_accum_dep + (qs.aggregate(s=Sum('amount'))['s'] or ZERO)


def last_charged_month_end(asset):
    """Month-end up to which depreciation has been charged, or None if never."""
    return (DepreciationLine.objects.filter(asset=asset).exclude(run__voucher__status__in=[VoucherStatus.CANCELLED, VoucherStatus.REJECTED])
            .order_by('-run__period_end').values_list('run__period_end', flat=True).first())


def first_uncharged_month(asset):
    last = last_charged_month_end(asset)
    return next_month(last) if last else _depreciation_start(asset).replace(day=1)


def monthly_charge(asset, month_start, wdv, category=None):
    """Depreciation for one calendar month given the WDV at its start. Pro-rated for the first month of use."""
    cat = category or asset.category
    start = _depreciation_start(asset)
    end = month_end(month_start)
    if end < start:
        return ZERO
    days_in = calendar.monthrange(month_start.year, month_start.month)[1]
    used_days = (end - max(start, month_start)).days + 1
    fraction = Decimal(used_days) / Decimal(days_in)
    if cat.method == DepMethod.WDV and cat.wdv_rate:
        amount = wdv * Decimal(cat.wdv_rate) / 100 / 12 * fraction
    else:
        life_months = Decimal(cat.useful_life_years) * 12
        amount = (asset.cost - asset.residual_value) / life_months * fraction if life_months else ZERO
    return q(max(ZERO, amount))


def plan(asset, upto):
    """Months not yet charged up to `upto` (a month-end), with amounts. Stops at the residual value."""
    if asset.status == 'DISPOSED' and asset.disposal_date and asset.disposal_date < upto:
        upto = month_end(asset.disposal_date)
    done = charged(asset)
    wdv = asset.cost - done
    limit = asset.cost - asset.residual_value - done
    m = first_uncharged_month(asset)
    rows = []
    while month_end(m) <= upto and limit > 0:
        amt = min(monthly_charge(asset, m, wdv), limit)
        if amt > 0:
            rows.append({'month': m, 'amount': amt, 'opening_wdv': wdv, 'closing_wdv': wdv - amt})
            wdv -= amt
            limit -= amt
        m = next_month(m)
    return rows


def preview(tenant, period_end):
    period_end = month_end(period_end)
    assets = FixedAsset.objects.filter(tenant=tenant, put_to_use_date__lte=period_end).filter(
        Q(status='ACTIVE') | Q(disposal_date__gte=period_end.replace(day=1))).select_related('category')
    rows = []
    for a in assets:
        p = plan(a, period_end)
        if not p:
            continue
        rows.append({'asset_id': str(a.id), 'code': a.code, 'name': a.name, 'category': a.category.name,
                     'months': len(p), 'from': p[0]['month'], 'amount': sum((x['amount'] for x in p), ZERO),
                     'opening_wdv': p[0]['opening_wdv'], 'closing_wdv': p[-1]['closing_wdv']})
    return {'period_end': period_end, 'rows': rows, 'total': sum((r['amount'] for r in rows), ZERO)}


@transaction.atomic
def run_depreciation(tenant, period_end, user):
    """Charges every uncharged month up to period_end in one Journal voucher."""
    from .services import audit, fail, refresh_totals, submit_voucher
    period_end = month_end(period_end)
    if DepreciationRun.objects.filter(tenant=tenant, period_end=period_end).exists():
        fail(f'Depreciation for {period_end:%b %Y} has already been run.')
    later = DepreciationRun.objects.filter(tenant=tenant, period_end__gt=period_end).first()
    if later:
        fail(f'Depreciation is already run up to {later.period_end:%b %Y}.')
    pv = preview(tenant, period_end)
    if not pv['rows']:
        fail(f'Nothing to depreciate up to {period_end:%d %b %Y}.')
    run = DepreciationRun.objects.create(tenant=tenant, period_start=period_end.replace(day=1), period_end=period_end,
                                         total=pv['total'], created_by=user)
    expense = defaultdict(lambda: ZERO)
    accum = defaultdict(lambda: ZERO)
    for r in pv['rows']:
        asset = FixedAsset.objects.select_related('category').get(pk=r['asset_id'])
        DepreciationLine.objects.create(run=run, asset=asset, amount=r['amount'], opening_wdv=r['opening_wdv'], closing_wdv=r['closing_wdv'])
        expense[(asset.category.dep_expense_ledger_id, asset.cost_centre_id)] += r['amount']
        accum[asset.category.accum_dep_ledger_id] += r['amount']
    v = Voucher.objects.create(tenant=tenant, voucher_type=VoucherType.JOURNAL, voucher_date=period_end, created_by=user,
                               narration=f'Depreciation for {period_end:%B %Y} on {len(pv["rows"])} asset(s)',
                               reference_number=f'DEP-{period_end:%Y%m}', entry_mode='journal')
    n = 1
    for (ledger_id, cc), amt in expense.items():
        VoucherLine.objects.create(voucher=v, line_no=n, ledger_id=ledger_id, side=Side.DR, amount=q(amt), cost_centre_id=cc)
        n += 1
    for ledger_id, amt in accum.items():
        VoucherLine.objects.create(voucher=v, line_no=n, ledger_id=ledger_id, side=Side.CR, amount=q(amt))
        n += 1
    refresh_totals(v)
    v = submit_voucher(v, user)
    run.voucher = v
    run.save(update_fields=['voucher'])
    audit(tenant, user, 'DEPRECIATION', 'DepreciationRun', run.id, f'{period_end:%b %Y}', amount=str(run.total))
    return run


@transaction.atomic
def undo_run(run, user):
    """Only the latest run. A posted voucher is cancelled (reversed); a draft or rejected one is deleted."""
    from .services import cancel_voucher, fail
    if DepreciationRun.objects.filter(tenant=run.tenant, period_end__gt=run.period_end).exists():
        fail('Undo the later months first.')
    v = run.voucher
    run.lines.all().delete()
    run.delete()
    if v:
        if v.status == VoucherStatus.POSTED:
            cancel_voucher(v, user, 'Depreciation run undone')
        elif v.status in (VoucherStatus.DRAFT, VoucherStatus.REJECTED, VoucherStatus.PENDING_APPROVAL):
            v.delete()


# ─────────────────────────────────────────────────────────────────────────────
# Disposal
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def dispose(asset, disposal_date, sale_amount, proceeds_ledger, user):
    from .services import audit, fail, refresh_totals, submit_voucher
    if asset.status == 'DISPOSED':
        fail('This asset is already disposed.')
    sale_amount = q(sale_amount or 0)
    if sale_amount and not proceeds_ledger:
        fail('Choose where the sale money went (bank, cash or the buyer).')
    missing = plan(asset, month_end(disposal_date) - timedelta(days=0))
    if missing and missing[0]['month'] < disposal_date.replace(day=1):
        fail(f'Run depreciation up to {(disposal_date.replace(day=1) - timedelta(days=1)):%b %Y} before disposing this asset.')
    acc = charged(asset)
    wdv = asset.cost - acc
    result = sale_amount - wdv
    cat = asset.category
    cash = proceeds_ledger and proceeds_ledger.kind in (LedgerKind.CASH, LedgerKind.BANK)
    v = Voucher.objects.create(tenant=asset.tenant, voucher_type=VoucherType.RECEIPT if cash and sale_amount else VoucherType.JOURNAL,
                               voucher_date=disposal_date, created_by=user, entry_mode='journal',
                               narration=f'Disposal of {asset.code} {asset.name}' + (f' for ₹{sale_amount:,.2f}' if sale_amount else ' (scrapped)'),
                               reference_number=asset.code)
    lines = []
    if acc:
        lines.append((cat.accum_dep_ledger, Side.DR, acc))
    if sale_amount:
        lines.append((proceeds_ledger, Side.DR, sale_amount))
    lines.append((cat.asset_ledger, Side.CR, asset.cost))
    if result > 0:
        lines.append((_ledger(asset.tenant, 'Profit on Sale of Fixed Assets', 'INDIRECT_INCOMES'), Side.CR, result))
    elif result < 0:
        lines.append((_ledger(asset.tenant, 'Loss on Sale of Fixed Assets', 'INDIRECT_EXPENSES'), Side.DR, -result))
    for n, (ledger, side, amt) in enumerate(lines, start=1):
        bill = {'bill_type': 'ON_ACCOUNT'} if ledger.is_bill_wise else {}
        VoucherLine.objects.create(voucher=v, line_no=n, ledger=ledger, side=side, amount=q(amt), **bill)
    refresh_totals(v)
    v = submit_voucher(v, user)
    asset.status, asset.disposal_date, asset.disposal_amount, asset.disposal_voucher = 'DISPOSED', disposal_date, sale_amount, v
    asset.save(update_fields=['status', 'disposal_date', 'disposal_amount', 'disposal_voucher'])
    audit(asset.tenant, user, 'DISPOSE', 'FixedAsset', asset.id, f'{asset.code} {asset.name}',
          sale=str(sale_amount), result=str(result))
    return asset, v, result


# ─────────────────────────────────────────────────────────────────────────────
# Reports
# ─────────────────────────────────────────────────────────────────────────────

def register(tenant, as_of):
    rows = []
    for a in FixedAsset.objects.filter(tenant=tenant).select_related('category', 'cost_centre').order_by('code'):
        acc = charged(a, as_of)
        rows.append({'id': str(a.id), 'code': a.code, 'name': a.name, 'category': a.category.name, 'category_id': str(a.category_id),
                     'location': a.location, 'cost_centre': a.cost_centre.name if a.cost_centre else '',
                     'put_to_use_date': a.put_to_use_date, 'cost': a.cost, 'accumulated': acc,
                     'wdv': a.cost - acc if a.status == 'ACTIVE' else ZERO, 'status': a.status,
                     'disposal_date': a.disposal_date, 'method': a.category.method,
                     'monthly': monthly_charge(a, next_month(as_of).replace(day=1), a.cost - acc) if a.status == 'ACTIVE' else ZERO})
    return {'as_of': as_of, 'rows': rows,
            'totals': {k: sum((r[k] for r in rows), ZERO) for k in ('cost', 'accumulated', 'wdv')}}


def schedule(tenant, fy):
    """Companies Act fixed-asset schedule (gross block, depreciation, net block) per category for a year."""
    out = []
    for cat in AssetCategory.objects.filter(tenant=tenant):
        assets = list(cat.assets.all())
        g_open = sum((a.cost for a in assets if a.put_to_use_date < fy.start_date and not (a.disposal_date and a.disposal_date < fy.start_date)), ZERO)
        adds = sum((a.cost for a in assets if fy.start_date <= a.put_to_use_date <= fy.end_date), ZERO)
        disp = [a for a in assets if a.disposal_date and fy.start_date <= a.disposal_date <= fy.end_date]
        g_disp = sum((a.cost for a in disp), ZERO)
        d_open = sum((charged(a, fy.start_date - timedelta(days=1)) for a in assets
                      if a.put_to_use_date < fy.start_date and not (a.disposal_date and a.disposal_date < fy.start_date)), ZERO)
        d_year = (DepreciationLine.objects.filter(asset__category=cat, run__period_end__gte=fy.start_date, run__period_end__lte=fy.end_date)
                  .exclude(run__voucher__status__in=[VoucherStatus.CANCELLED, VoucherStatus.REJECTED]).aggregate(s=Sum('amount'))['s'] or ZERO)
        d_disp = sum((charged(a, a.disposal_date) for a in disp), ZERO)
        g_close = g_open + adds - g_disp
        d_close = d_open + d_year - d_disp
        if not any([g_open, adds, g_disp, d_open, d_year]):
            continue
        out.append({'category': cat.name, 'gross_opening': g_open, 'additions': adds, 'disposals': g_disp, 'gross_closing': g_close,
                    'dep_opening': d_open, 'dep_for_year': d_year, 'dep_on_disposals': d_disp, 'dep_closing': d_close,
                    'net_opening': g_open - d_open, 'net_closing': g_close - d_close})
    keys = [k for k in (out[0] if out else {}) if k != 'category']
    return {'financial_year': fy.name, 'rows': out, 'totals': {k: sum((r[k] for r in out), ZERO) for k in keys}}


def income_tax_blocks(tenant, fy):
    """Block-wise WDV under the Income-tax Act, rebuilt year by year from the first asset's year."""
    out = []
    for cat in AssetCategory.objects.filter(tenant=tenant):
        assets = list(cat.assets.all())
        if not assets:
            continue
        rate = Decimal(cat.it_block_rate) / 100
        first = min(a.put_to_use_date for a in assets)
        y = first.year if first.month >= 4 else first.year - 1
        wdv = ZERO
        row = None
        while y <= fy.start_date.year:
            ys, ye = date(y, 4, 1), date(y + 1, 3, 31)
            adds = [a for a in assets if ys <= a.put_to_use_date <= ye]
            add_full = sum((a.cost for a in adds if (ye - a.put_to_use_date).days + 1 >= 180), ZERO)
            add_half = sum((a.cost for a in adds if (ye - a.put_to_use_date).days + 1 < 180), ZERO)
            sales = sum((a.disposal_amount or ZERO for a in assets if a.disposal_date and ys <= a.disposal_date <= ye), ZERO)
            base = wdv + add_full + add_half - sales
            if base <= 0:
                dep, closing = ZERO, max(base, ZERO)
            else:
                full_base = max(ZERO, base - add_half)
                half_base = min(add_half, base)
                dep = q(full_base * rate + half_base * rate / 2)
                closing = base - dep
            row = {'block': cat.name, 'rate': cat.it_block_rate, 'opening_wdv': wdv, 'additions_180_plus': add_full,
                   'additions_under_180': add_half, 'sales': sales, 'depreciation': dep, 'closing_wdv': closing,
                   'short_term_gain': max(ZERO, -base)}
            wdv = closing
            y += 1
        if row:
            out.append(row)
    keys = ['opening_wdv', 'additions_180_plus', 'additions_under_180', 'sales', 'depreciation', 'closing_wdv']
    return {'financial_year': fy.name, 'rows': out, 'totals': {k: sum((r[k] for r in out), ZERO) for k in keys}}
