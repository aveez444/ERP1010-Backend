# apps/finance/inventory.py
"""
Inventory linked to the books.

How it works (the same idea as Tally's "integrate accounts and inventory"):
  • Item rows on Purchase / Sales / Credit Note / Debit Note vouchers can name a stock item and
    a godown. When the voucher is posted, record_from_voucher() writes StockMovement rows.
  • Stock is valued at weighted-average cost, worked out from the movements whenever a report
    runs — a back-dated purchase re-prices later issues automatically.
  • At month end, post_valuation() compares that stock value with the Stock-in-Hand ledger and
    posts one journal for the difference (Dr Stock-in-Hand / Cr Changes in Inventories, or the
    reverse). Purchases + that journal = cost of goods sold in the P&L, and the Balance Sheet
    shows closing stock. Nothing else in the posting rules changes.
"""

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction

from .models import AccountGroup, Ledger, Side, Voucher, VoucherLine, VoucherStatus, VoucherType
from .models_p3 import Godown, StockItem, StockJournal, StockMovement, StockValuation

ZERO = Decimal('0')
Q3 = Decimal('0.001')
P = Decimal('0.01')

# voucher type → (movement kind, direction)
VOUCHER_KINDS = {
    VoucherType.PURCHASE: ('PURCHASE', 'in'),
    VoucherType.SALES: ('SALES', 'out'),
    VoucherType.CREDIT_NOTE: ('SALES_RETURN', 'in'),
    VoucherType.DEBIT_NOTE: ('PURCHASE_RETURN', 'out'),
}


def d(v):
    try:
        return Decimal(str(v if v not in (None, '') else 0))
    except Exception:
        return ZERO


def qty3(v):
    return d(v).quantize(Q3, rounding=ROUND_HALF_UP)


def money(v):
    return d(v).quantize(P, rounding=ROUND_HALF_UP)


def _settings(tenant):
    from .services import get_settings
    return get_settings(tenant)


# ─────────────────────────────────────────────────────────────────────────────
# Movements from vouchers
# ─────────────────────────────────────────────────────────────────────────────

def item_rows(voucher):
    """[(StockItem, Godown|None, qty, taxable_amount)] for the stock lines of an invoice-style voucher."""
    meta = voucher.entry_meta or {}
    rows = [it for it in (meta.get('items') or []) if it.get('stock_item') and qty3(it.get('qty')) > 0]
    if not rows:
        return []
    items = {str(i.id): i for i in StockItem.objects.filter(tenant=voucher.tenant, id__in=[r['stock_item'] for r in rows])}
    godowns = {str(g.id): g for g in Godown.objects.filter(tenant=voucher.tenant, id__in=[r.get('godown') for r in rows if r.get('godown')])}
    out = []
    for r in rows:
        item = items.get(str(r['stock_item']))
        if not item or item.is_service:
            continue
        rate = d(voucher.exchange_rate) if voucher.currency_id and voucher.exchange_rate else Decimal('1')
        out.append((item, godowns.get(str(r.get('godown') or '')), qty3(r.get('qty')), money(d(r.get('amount')) * rate)))
    return out


def record_from_voucher(voucher):
    """Called by services._post() inside the posting transaction."""
    if voucher.reversal_of_id or voucher.voucher_type not in VOUCHER_KINDS:
        return 0
    if not _settings(voucher.tenant).inventory_enabled:
        return 0
    kind, direction = VOUCHER_KINDS[voucher.voucher_type]
    rows = item_rows(voucher)
    StockMovement.objects.bulk_create([
        StockMovement(
            tenant=voucher.tenant, item=item, godown=godown, date=voucher.voucher_date, kind=kind, voucher=voucher,
            qty_in=qty if direction == 'in' else ZERO, qty_out=qty if direction == 'out' else ZERO,
            value_in=amount if kind == 'PURCHASE' else ZERO,
            sale_value=amount if kind == 'SALES' else ZERO,
        ) for item, godown, qty, amount in rows
    ])
    return len(rows)


# ─────────────────────────────────────────────────────────────────────────────
# Valuation (weighted average, recomputed from movements)
# ─────────────────────────────────────────────────────────────────────────────

def _movements(tenant, items, upto=None):
    qs = StockMovement.objects.filter(tenant=tenant, item__in=items, is_cancelled=False)
    if upto:
        qs = qs.filter(date__lte=upto)
    by_item = defaultdict(list)
    for m in qs.order_by('date', 'created_at', 'id'):
        by_item[m.item_id].append(m)
    return by_item


def run_item(item, moves, start=None, end=None):
    """
    Walks one item's movements at weighted-average cost.
    Returns opening (as at `start`), period totals and closing figures, plus each movement's cost.
    """
    q, v = d(item.opening_qty), d(item.opening_value)
    by_godown = defaultdict(lambda: ZERO)
    if item.opening_qty:
        by_godown[item.opening_godown_id] += d(item.opening_qty)
    opening = None
    t = {'in_qty': ZERO, 'in_value': ZERO, 'out_qty': ZERO, 'out_cost': ZERO, 'sale_value': ZERO, 'sold_qty': ZERO, 'sold_cost': ZERO}
    costs = {}
    for m in moves:
        if start and opening is None and m.date >= start:
            opening = (q, v)
        avg = (v / q) if q > 0 else (d(item.purchase_rate) or ZERO)
        in_period = (not start or m.date >= start) and (not end or m.date <= end)
        if m.qty_in:
            value = d(m.value_in) if m.kind in ('PURCHASE', 'OPENING') or m.value_in else money(d(m.qty_in) * avg)
            q += d(m.qty_in)
            v += value
            by_godown[m.godown_id] += d(m.qty_in)
            costs[m.id] = value
            if in_period and m.kind != 'TRANSFER':
                t['in_qty'] += d(m.qty_in)
                t['in_value'] += value
        if m.qty_out:
            cost = money(d(m.qty_out) * avg)
            q -= d(m.qty_out)
            v -= cost
            by_godown[m.godown_id] -= d(m.qty_out)
            costs[m.id] = cost
            if in_period and m.kind != 'TRANSFER':
                t['out_qty'] += d(m.qty_out)
                t['out_cost'] += cost
                if m.kind == 'SALES':
                    t['sale_value'] += d(m.sale_value)
                    t['sold_qty'] += d(m.qty_out)
                    t['sold_cost'] += cost
        if q <= 0:
            v = ZERO if q == 0 else v      # a negative balance keeps its value so it re-prices on the next purchase
    if opening is None:
        opening = (q, v) if start else (d(item.opening_qty), d(item.opening_value))
    return {'opening_qty': opening[0], 'opening_value': money(opening[1]), **{k: money(x) if 'qty' not in k else qty3(x) for k, x in t.items()},
            'closing_qty': qty3(q), 'closing_value': money(v), 'by_godown': dict(by_godown), 'costs': costs}


def stock_value(tenant, as_of):
    from .erp_link import erp_stock_value, uses_erp_stock
    if uses_erp_stock(tenant):            # ERP: stores keep stock in the Inventory module
        return erp_stock_value(tenant)
    items = list(StockItem.objects.filter(tenant=tenant, is_service=False))
    moves = _movements(tenant, items, as_of)
    return money(sum((run_item(i, moves.get(i.id, []))['closing_value'] for i in items), ZERO))


def on_hand(tenant, item, as_of, godown=None):
    r = run_item(item, _movements(tenant, [item], as_of).get(item.id, []))
    return r['by_godown'].get(godown.id if godown else None, ZERO) if godown else r['closing_qty']


def stock_shortfalls(voucher):
    """Messages for outward item rows that need more than is in stock on the voucher date."""
    if voucher.voucher_type not in (VoucherType.SALES, VoucherType.DEBIT_NOTE):
        return []
    need = defaultdict(lambda: ZERO)
    for item, godown, qty, _ in item_rows(voucher):
        need[(item, godown)] += qty
    msgs = []
    for (item, godown), qty in need.items():
        have = on_hand(voucher.tenant, item, voucher.voucher_date, godown)
        if qty > have:
            where = f' in {godown.name}' if godown else ''
            msgs.append(f'Only {fmt_qty(have)} {item.unit} of "{item.name}"{where} on {voucher.voucher_date:%d-%b-%Y}; this needs {fmt_qty(qty)}.')
    return msgs


def fmt_qty(q):
    q = qty3(q)
    return f'{q:,.3f}'.rstrip('0').rstrip('.') if q % 1 else f'{int(q):,}'


# ─────────────────────────────────────────────────────────────────────────────
# Reports
# ─────────────────────────────────────────────────────────────────────────────

def stock_summary(tenant, from_date, to_date, godown=None, category=None):
    items = StockItem.objects.filter(tenant=tenant, is_service=False)
    if category:
        items = items.filter(category=category)
    items = list(items)
    moves = _movements(tenant, items, to_date)
    rows, totals = [], defaultdict(lambda: ZERO)
    for item in items:
        r = run_item(item, moves.get(item.id, []), from_date, to_date)
        closing_qty = r['by_godown'].get(godown.id, ZERO) if godown else r['closing_qty']
        if not any([r['opening_qty'], r['in_qty'], r['out_qty'], closing_qty]) and not item.is_active:
            continue
        avg = (r['closing_value'] / r['closing_qty']) if r['closing_qty'] > 0 else ZERO
        closing_value = money(closing_qty * avg) if godown else r['closing_value']
        margin = r['sale_value'] - r['sold_cost']
        row = {
            'id': str(item.id), 'code': item.code, 'name': item.name, 'category': item.category, 'unit': item.unit,
            'opening_qty': r['opening_qty'], 'opening_value': r['opening_value'],
            'in_qty': r['in_qty'], 'in_value': r['in_value'], 'out_qty': r['out_qty'], 'out_cost': r['out_cost'],
            'closing_qty': qty3(closing_qty), 'closing_value': closing_value, 'avg_rate': money(avg),
            'sale_value': r['sale_value'], 'gross_margin': money(margin),
            'margin_pct': round(float(margin / r['sale_value'] * 100), 1) if r['sale_value'] else None,
            'reorder_level': item.reorder_level, 'below_reorder': bool(item.reorder_level and closing_qty <= item.reorder_level),
            'negative': closing_qty < 0,
        }
        rows.append(row)
        for k in ('opening_value', 'in_value', 'out_cost', 'closing_value', 'sale_value', 'gross_margin'):
            totals[k] += row[k]
    rows.sort(key=lambda r: (r['category'] or '~', r['name']))
    return {'from_date': from_date, 'to_date': to_date, 'godown': godown.name if godown else None, 'rows': rows,
            'totals': {k: money(v) for k, v in totals.items()},
            'below_reorder': sum(1 for r in rows if r['below_reorder']), 'negative': sum(1 for r in rows if r['negative'])}


def item_ledger(item, from_date, to_date):
    moves = _movements(item.tenant, [item], to_date).get(item.id, [])
    r = run_item(item, moves, from_date, to_date)
    rows, q, v = [], r['opening_qty'], r['opening_value']
    vouchers = {m.voucher_id for m in moves if m.voucher_id}
    vmap = {x.id: x for x in Voucher.objects.filter(id__in=vouchers).select_related('party_ledger')}
    for m in moves:
        if m.date < from_date:
            continue
        cost = r['costs'].get(m.id, ZERO)
        q += d(m.qty_in) - d(m.qty_out)
        v += cost if m.qty_in else -cost
        vch = vmap.get(m.voucher_id)
        rows.append({
            'id': str(m.id), 'date': m.date, 'kind': m.kind, 'kind_label': m.get_kind_display(), 'godown': m.godown.name if m.godown else '',
            'voucher_id': str(m.voucher_id) if m.voucher_id else None, 'voucher_number': vch.voucher_number if vch else '',
            'party': vch.party_ledger.name if vch and vch.party_ledger else (m.journal.narration if m.journal else ''),
            'qty_in': m.qty_in, 'qty_out': m.qty_out, 'value': money(cost), 'sale_value': m.sale_value,
            'balance_qty': qty3(q), 'balance_value': money(v), 'cancelled': m.is_cancelled,
        })
    return {'item': {'id': str(item.id), 'name': item.name, 'unit': item.unit, 'code': item.code},
            'from_date': from_date, 'to_date': to_date, 'opening_qty': r['opening_qty'], 'opening_value': r['opening_value'],
            'rows': rows, 'closing_qty': r['closing_qty'], 'closing_value': r['closing_value']}


# ─────────────────────────────────────────────────────────────────────────────
# Stock journals (transfer, adjustment, consumption)
# ─────────────────────────────────────────────────────────────────────────────

@transaction.atomic
def create_journal(tenant, user, kind, on_date, lines, narration=''):
    from .services import assert_date_open, audit, fail
    if kind not in dict(StockJournal.KINDS):
        fail('Choose transfer, adjustment or consumption.')
    assert_date_open(tenant, on_date)
    if not lines:
        fail('Add at least one item.')
    count = StockJournal.objects.filter(tenant=tenant).count() + 1
    j = StockJournal.objects.create(tenant=tenant, number=f'STJ/{count:05d}', date=on_date, kind=kind,
                                    narration=narration[:300], created_by=user)
    moves = []
    for n, l in enumerate(lines, start=1):
        item = StockItem.objects.filter(tenant=tenant, pk=l.get('item'), is_service=False).first()
        if not item:
            fail(f'Line {n}: choose a stock item.')
        godown = Godown.objects.filter(tenant=tenant, pk=l.get('godown')).first() if l.get('godown') else None
        qty = qty3(l.get('qty'))
        if kind == 'TRANSFER':
            to = Godown.objects.filter(tenant=tenant, pk=l.get('to_godown')).first()
            if not to or qty <= 0 or (godown and godown.id == to.id):
                fail(f'Line {n}: choose two different godowns and a quantity above zero.')
            moves += [StockMovement(tenant=tenant, item=item, godown=godown, date=on_date, kind='TRANSFER', qty_out=qty, journal=j),
                      StockMovement(tenant=tenant, item=item, godown=to, date=on_date, kind='TRANSFER', qty_in=qty, journal=j)]
        elif kind == 'ADJUST':
            if qty == 0:
                fail(f'Line {n}: enter the quantity found extra (plus) or short (minus).')
            moves.append(StockMovement(tenant=tenant, item=item, godown=godown, date=on_date, kind='ADJUST', journal=j,
                                       qty_in=qty if qty > 0 else ZERO, qty_out=-qty if qty < 0 else ZERO,
                                       value_in=money(l.get('value')) if qty > 0 and l.get('value') else ZERO))
        else:
            if qty <= 0:
                fail(f'Line {n}: enter the quantity used.')
            moves.append(StockMovement(tenant=tenant, item=item, godown=godown, date=on_date, kind='CONSUME', qty_out=qty, journal=j))
    StockMovement.objects.bulk_create(moves)
    audit(tenant, user, 'CREATE', 'StockJournal', j.id, f'{j.number} {j.get_kind_display()}', lines=len(lines))
    return j


@transaction.atomic
def cancel_journal(journal, user):
    from .services import assert_date_open, audit
    assert_date_open(journal.tenant, journal.date)
    journal.is_cancelled = True
    journal.save(update_fields=['is_cancelled'])
    journal.movements.update(is_cancelled=True)
    audit(journal.tenant, user, 'CANCEL', 'StockJournal', journal.id, journal.number)


# ─────────────────────────────────────────────────────────────────────────────
# Month-end stock valuation journal
# ─────────────────────────────────────────────────────────────────────────────

def ensure_ledgers(tenant):
    s = _settings(tenant)
    changed = []
    if not s.stock_ledger_id:
        group = AccountGroup.objects.filter(tenant=tenant, system_code='STOCK_IN_HAND').first()
        led = Ledger.objects.filter(tenant=tenant, name='Stock-in-Hand').first() or \
            Ledger.objects.create(tenant=tenant, name='Stock-in-Hand', group=group, is_system=True)
        s.stock_ledger = led
        changed.append('stock_ledger')
    if not s.stock_change_ledger_id:
        group = AccountGroup.objects.filter(tenant=tenant, system_code='PURCHASE_ACCOUNTS').first()
        led = Ledger.objects.filter(tenant=tenant, name='Changes in Inventories').first() or \
            Ledger.objects.create(tenant=tenant, name='Changes in Inventories', group=group, is_system=True)
        s.stock_change_ledger = led
        changed.append('stock_change_ledger')
    if changed:
        s.save(update_fields=changed)
    return s


def valuation_preview(tenant, as_of):
    from .services import ledger_balance
    s = ensure_ledgers(tenant)
    value = stock_value(tenant, as_of)
    book = ledger_balance(s.stock_ledger, as_of)
    pending = Voucher.objects.filter(tenant=tenant, status__in=[VoucherStatus.PENDING_APPROVAL],
                                     reference_number__startswith='STOCK-').exists()
    from .erp_link import uses_erp_stock
    erp = uses_erp_stock(tenant)
    return {'as_of': as_of, 'stock_value': value, 'book_value': money(book), 'difference': money(value - book),
            'source': 'ERP' if erp else 'FINANCE',
            'source_note': ('Stock value from the ERP Inventory module: quantity on hand today × batch cost '
                            '(QC-rejected stock left out). Post it on the last day of the month for a month-end figure.') if erp else '',
            'stock_ledger': s.stock_ledger.name, 'change_ledger': s.stock_change_ledger.name, 'pending': pending,
            'last': [{'as_of': v.as_of, 'stock_value': v.stock_value, 'book_value': v.book_value,
                      'voucher_id': str(v.voucher_id) if v.voucher_id else None,
                      'voucher_number': v.voucher.voucher_number if v.voucher else ''}
                     for v in StockValuation.objects.filter(tenant=tenant).select_related('voucher')[:6]]}


@transaction.atomic
def post_valuation(tenant, user, as_of):
    """Posts the stock-value adjustment as a journal (it follows the normal approval rules)."""
    from .services import audit, fail, refresh_totals, submit_voucher
    p = valuation_preview(tenant, as_of)
    if p['pending']:
        fail('A stock valuation journal is already waiting for approval. Approve or reject it first.')
    diff = p['difference']
    s = _settings(tenant)
    voucher = None
    if diff:
        voucher = Voucher.objects.create(
            tenant=tenant, voucher_type=VoucherType.JOURNAL, voucher_date=as_of, created_by=user, entry_mode='journal',
            reference_number=f'STOCK-{as_of:%Y%m%d}',
            narration=f'Closing stock valued at {p["stock_value"]:,.2f} on {as_of:%d-%b-%Y} '
                      f'({"ERP Inventory, batch cost" if p.get("source") == "ERP" else "weighted average"}); books showed {p["book_value"]:,.2f}.',
        )
        up = diff > 0
        VoucherLine.objects.create(voucher=voucher, line_no=1, ledger=s.stock_ledger, side=Side.DR if up else Side.CR, amount=abs(diff))
        VoucherLine.objects.create(voucher=voucher, line_no=2, ledger=s.stock_change_ledger, side=Side.CR if up else Side.DR, amount=abs(diff))
        refresh_totals(voucher)
        voucher = submit_voucher(voucher, user)
    StockValuation.objects.create(tenant=tenant, as_of=as_of, stock_value=p['stock_value'], book_value=p['book_value'],
                                  voucher=voucher, created_by=user)
    audit(tenant, user, 'VALUE', 'Stock', tenant.id, f'Stock {as_of:%d-%b-%Y}', value=str(p['stock_value']), difference=str(diff))
    return voucher, p


def needs_valuation(tenant, month_end):
    """For the close checklist: is the Stock-in-Hand ledger in line with the stock value at month end?"""
    s = _settings(tenant)
    from .erp_link import erp_has_stock, uses_erp_stock
    if uses_erp_stock(tenant):
        return valuation_preview(tenant, month_end) if erp_has_stock(tenant) else None
    if not s.inventory_enabled or not StockItem.objects.filter(tenant=tenant).exists():
        return None
    p = valuation_preview(tenant, month_end)
    return p
