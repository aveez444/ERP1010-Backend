# apps/finance/dimensions.py
"""
Analysis tags (dimensions) and branch scoping for reports.

A voucher carries tags {dimension_id: value_id} — e.g. Department = Sales, Project = Pune plant.
A line may override them. When the voucher is posted every ledger entry keeps its own copy, so
reports can cut the books by any tag, by branch, or both, without changing a single posting.

  clean_tags()   check tags sent by the entry screen belong to this company
  line_tags()    the tags that apply to one line (voucher tags + the line's own)
  tag_errors()   'Department is required on expense lines' style checks before posting
  scope()        branch / tag filter for Trial Balance, P&L and Balance Sheet
  tag_pnl()      profit & loss with one column per tag value
"""

from collections import defaultdict

from django.db.models import Q, Sum
from rest_framework.exceptions import ValidationError

from .models import Ledger, LedgerEntry, Nature
from .models_p3 import Branch, Dimension, DimensionValue

ZERO_TAGS = {}
NATURE_WORDS = {'EXPENSE': 'expense', 'INCOME': 'income', 'ASSET': 'asset', 'LIABILITY': 'liability'}


def clean_tags(tenant, tags):
    """{dimension_id: value_id} with blanks removed; raises if a tag is not this company's."""
    if not tags:
        return {}
    if not isinstance(tags, dict):
        raise ValidationError({'detail': 'Tags must be {dimension: value}.'})
    tags = {str(k): str(v) for k, v in tags.items() if v}
    if not tags:
        return {}
    values = {str(v.id): v for v in DimensionValue.objects.filter(tenant=tenant, id__in=list(tags.values()))
              .select_related('dimension')}
    for dim_id, val_id in tags.items():
        v = values.get(val_id)
        if not v or str(v.dimension_id) != dim_id:
            raise ValidationError({'detail': 'One of the tags is not valid for this company. Reload the page and choose again.'})
    return tags


def line_tags(voucher, line):
    merged = {**(voucher.tags or {}), **(getattr(line, 'tags', None) or {})}
    return {k: v for k, v in merged.items() if v}


def tag_errors(voucher, lines):
    required = [d for d in Dimension.objects.filter(tenant=voucher.tenant, is_active=True) if d.required_for]
    errors = []
    for d in required:
        missing = [l for l in lines if l.ledger.nature in d.required_for and not line_tags(voucher, l).get(str(d.id))]
        if missing:
            kinds = ' / '.join(NATURE_WORDS.get(n, n.lower()) for n in d.required_for)
            errors.append(f'Choose a {d.name} — it is required on {kinds} lines ("{missing[0].ledger.name}").')
    return errors


def tag_labels(tenant, tags):
    """{dimension_id: value_id} → [{'dimension', 'value'}] for display."""
    if not tags:
        return []
    vals = DimensionValue.objects.filter(tenant=tenant, id__in=list(tags.values())).select_related('dimension')
    return [{'dimension_id': str(v.dimension_id), 'dimension': v.dimension.name, 'value_id': str(v.id), 'value': v.name}
            for v in sorted(vals, key=lambda v: (v.dimension.sequence, v.dimension.name))]


# ─────────────────────────────────────────────────────────────────────────────
# Report scope: one branch and / or one tag value
# ─────────────────────────────────────────────────────────────────────────────

def scope(tenant, branch=None, dimension=None, value=None):
    """
    Returns (entry_q, openings, label). branch='HO' means the head office (vouchers with no branch).
    Ledger opening balances belong to the head office, so a branch or tag view leaves them out.
    """
    q, openings, label = None, True, []
    if branch:
        if branch == 'HO':
            q, label = Q(branch__isnull=True), ['Head office']
        else:
            b = Branch.objects.filter(tenant=tenant, pk=branch).first()
            if not b:
                raise ValidationError({'detail': 'Choose a valid branch.'})
            q, openings, label = Q(branch=b), False, [b.name]
    if dimension and value:
        v = DimensionValue.objects.filter(tenant=tenant, pk=value, dimension_id=dimension).select_related('dimension').first()
        if not v:
            raise ValidationError({'detail': 'Choose a valid tag.'})
        tq = Q(**{f'tags__{dimension}': str(v.id)})
        q = tq if q is None else q & tq
        openings = False
        label.append(f'{v.dimension.name}: {v.name}')
    return q, openings, ' · '.join(label)


def scope_from_request(request):
    p = request.query_params
    return scope(request.tenant, p.get('branch') or None, p.get('dimension') or None, p.get('value') or None)


# ─────────────────────────────────────────────────────────────────────────────
# Profit & loss by tag value
# ─────────────────────────────────────────────────────────────────────────────

def tag_pnl(tenant, dimension_id, from_date, to_date, branch=None):
    dim = Dimension.objects.filter(tenant=tenant, pk=dimension_id).first()
    if not dim:
        raise ValidationError({'detail': 'Choose a tag type (e.g. Department).'})
    values = list(dim.values.all())
    cols = [{'id': str(v.id), 'name': v.name} for v in values] + [{'id': '', 'name': 'Not tagged'}]
    qs = LedgerEntry.objects.filter(tenant=tenant, entry_date__gte=from_date, entry_date__lte=to_date,
                                    ledger__nature__in=[Nature.INCOME, Nature.EXPENSE])
    if branch == 'HO':
        qs = qs.filter(branch__isnull=True)
    elif branch:
        qs = qs.filter(branch_id=branch)
    known = {c['id'] for c in cols}
    cells = defaultdict(lambda: defaultdict(lambda: 0))
    for r in qs.values('ledger_id', 'tags').annotate(dr=Sum('debit'), cr=Sum('credit')):
        tag = (r['tags'] or {}).get(str(dim.id), '')
        tag = tag if tag in known else ''
        cells[r['ledger_id']][tag] += (r['dr'] or 0) - (r['cr'] or 0)

    ledgers = {l.id: l for l in Ledger.objects.filter(tenant=tenant, id__in=list(cells)).select_related('group')}
    sections = {'INCOME': [], 'EXPENSE': []}
    totals = {'INCOME': defaultdict(lambda: 0), 'EXPENSE': defaultdict(lambda: 0)}
    for lid, by_tag in cells.items():
        l = ledgers[lid]
        sign = -1 if l.nature == Nature.INCOME else 1
        amounts = {c['id']: sign * by_tag.get(c['id'], 0) for c in cols}
        if not any(amounts.values()):
            continue
        row = {'ledger_id': str(lid), 'name': l.name, 'group': l.group.name, 'amounts': amounts,
               'total': sum(amounts.values())}
        sections[l.nature].append(row)
        for k, v in amounts.items():
            totals[l.nature][k] += v
    for rows in sections.values():
        rows.sort(key=lambda r: (r['group'], r['name']))
    net = {c['id']: totals['INCOME'][c['id']] - totals['EXPENSE'][c['id']] for c in cols}
    used = [c for c in cols if c['id'] or any(r['amounts'][''] for s in sections.values() for r in s)]
    return {
        'dimension': {'id': str(dim.id), 'name': dim.name}, 'from_date': from_date, 'to_date': to_date,
        'columns': used, 'income': sections['INCOME'], 'expense': sections['EXPENSE'],
        'total_income': dict(totals['INCOME']), 'total_expense': dict(totals['EXPENSE']), 'net': net,
        'grand': {'income': sum(totals['INCOME'].values()), 'expense': sum(totals['EXPENSE'].values()),
                  'net': sum(net.values())},
    }
