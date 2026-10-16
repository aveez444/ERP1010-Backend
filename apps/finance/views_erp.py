# apps/finance/views_erp.py
"""
Finance → ERP link screens and the small status API the ERP screens use.

  GET/PATCH /finance/erp-link/settings/          on/off, auto-post, default ledgers, stock source, default access
  GET       /finance/erp-link/documents/         every ERP document sent to Finance, with its voucher and status
  POST      /finance/erp-link/documents/<id>/retry/
  POST      /finance/erp-link/actions/           {action: sync_parties | backfill | retry_all}
  GET       /finance/erp-link/status/?type=SALES_INVOICE&ids=a,b   voucher / paid status for ERP pages
  GET       /finance/erp-link/bank-accounts/     bank and cash ledgers, for "Pay advance" on a PO
"""
from django.db.models import Count, Q
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import access, erp_link
from .models import Ledger, LedgerKind
from .models_erp import ErpDocStatus, ErpDocType, ErpDocument, ErpPartyLink
from .models_ext import FinanceRole
from .views import FINANCE_PERMISSIONS, _require


def _ledger(obj):
    return {'id': str(obj.id), 'name': obj.name} if obj else None


def _settings_payload(tenant):
    s = erp_link.link_settings(tenant)
    sales, purchase = erp_link.sales_ledger(tenant), erp_link.purchase_ledger(tenant)
    lh_state = ''
    try:
        lh_state = tenant.letterhead.company_state or ''
    except Exception:
        pass
    from .services import get_settings
    fs = get_settings(tenant)
    warnings = []
    if lh_state and fs.company_state and not erp_link.same_state(lh_state, fs.company_state):
        warnings.append(f'The ERP letterhead says your state is "{lh_state}" but Finance settings say "{fs.company_state}". '
                        'Sales invoices follow the letterhead (as printed); purchases follow Finance. Make them the same.')
    if not s.receipt_bank_ledger_id:
        warnings.append('Choose the bank account customer payments go into, otherwise proforma payments wait here.')
    return {
        'enabled': s.enabled, 'auto_post': s.auto_post, 'stock_source': s.stock_source,
        'stock_source_effective': 'ERP' if erp_link.uses_erp_stock(tenant) else 'FINANCE',
        'sales_ledger': _ledger(s.sales_ledger), 'purchase_ledger': _ledger(s.purchase_ledger),
        'receipt_bank_ledger': _ledger(s.receipt_bank_ledger),
        'sales_ledger_effective': _ledger(sales), 'purchase_ledger_effective': _ledger(purchase),
        'manager_role': _ledger(s.manager_role), 'employee_role': _ledger(s.employee_role),
        'roles': [{'id': str(r.id), 'name': r.name} for r in FinanceRole.objects.filter(tenant=tenant).order_by('name')],
        'letterhead_state': lh_state, 'finance_state': fs.company_state, 'finance_ready': fs.is_initialized,
        'parties': dict(ErpPartyLink.objects.filter(tenant=tenant).values_list('kind').annotate(n=Count('id'))),
        'warnings': warnings,
    }


class ErpLinkSettingsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        return Response(_settings_payload(request.tenant))

    def patch(self, request):
        _require(request, 'settings.manage')
        s = erp_link.link_settings(request.tenant)
        d = request.data
        changed = []
        for f in ('enabled', 'auto_post'):
            if f in d:
                setattr(s, f, bool(d[f]))
                changed.append(f)
        if 'stock_source' in d:
            if d['stock_source'] not in dict(s.STOCK_SOURCES):
                raise ValidationError({'detail': 'Unknown stock source.'})
            s.stock_source = d['stock_source']
            changed.append('stock_source')
        rules = {'sales_ledger': {'group__nature': 'INCOME'}, 'purchase_ledger': {'group__nature': 'EXPENSE'},
                 'receipt_bank_ledger': {'kind': LedgerKind.BANK}}
        for f, flt in rules.items():
            if f in d:
                val = d[f] or None
                if val and not Ledger.objects.filter(tenant=request.tenant, pk=val, is_active=True, **flt).exists():
                    raise ValidationError({'detail': {'sales_ledger': 'Choose an income ledger.', 'purchase_ledger': 'Choose an expense / purchase ledger.',
                                                      'receipt_bank_ledger': 'Choose a bank account.'}[f]})
                setattr(s, f'{f}_id', val)
                changed.append(f)
        for f in ('manager_role', 'employee_role'):
            if f in d:
                val = d[f] or None
                if val and not FinanceRole.objects.filter(tenant=request.tenant, pk=val).exists():
                    raise ValidationError({'detail': 'Choose one of your Finance roles.'})
                setattr(s, f'{f}_id', val)
                changed.append(f)
        s.save()
        from .services import audit
        audit(request.tenant, request.user, 'UPDATE', 'ErpLinkSettings', request.tenant.id, 'ERP link settings', fields=changed)
        return Response(_settings_payload(request.tenant))


def _doc_row(doc):
    status, note = erp_link.effective_status(doc)
    v = doc.voucher
    pos = erp_link.bill_position(doc)
    return {
        'id': str(doc.id), 'doc_type': doc.doc_type, 'doc_type_label': doc.get_doc_type_display(),
        'erp_id': doc.erp_id, 'erp_number': doc.erp_number, 'doc_date': doc.doc_date, 'party': doc.party_name,
        'amount': doc.amount, 'status': status, 'status_label': ErpDocStatus(status).label,
        'error': note or doc.error, 'attempts': doc.attempts,
        'voucher_id': str(v.id) if v else None, 'voucher_number': v.voucher_number if v else '',
        'voucher_status': v.status if v else None, 'voucher_status_label': v.get_status_display() if v else '',
        'paid': pos['paid'] if pos else None, 'pending': pos['pending'] if pos else None,
        'created_at': doc.created_at, 'updated_at': doc.updated_at,
    }


class ErpDocumentsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        qs = ErpDocument.objects.filter(tenant=request.tenant).select_related('voucher')
        p = request.query_params
        if p.get('type'):
            qs = qs.filter(doc_type=p['type'])
        if p.get('q'):
            qs = qs.filter(Q(erp_number__icontains=p['q']) | Q(party_name__icontains=p['q']) | Q(voucher__voucher_number__icontains=p['q']))
        rows = [_doc_row(d) for d in qs[:1000]]
        counts = {k: 0 for k in ErpDocStatus.values}
        for r in rows:
            counts[r['status']] += 1
        if p.get('status'):
            wanted = p['status'].split(',')
            rows = [r for r in rows if r['status'] in wanted]
        return Response({'counts': counts, 'results': rows[:500], 'types': [{'id': k, 'label': v} for k, v in ErpDocType.choices]})


class ErpDocumentRetryView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk):
        _require(request, 'voucher.create')
        doc = ErpDocument.objects.filter(tenant=request.tenant, pk=pk).first()
        if not doc:
            raise ValidationError({'detail': 'Document not found.'})
        doc = erp_link.retry(doc, request.user)
        return Response(_doc_row(doc))


class ErpActionsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        act = request.data.get('action')
        tenant = request.tenant
        if act == 'sync_parties':
            _require(request, 'masters.manage')
            c, v, problems = erp_link.sync_all_parties(tenant, request.user)
            return Response({'message': f'{c} customers and {v} vendors are linked to ledgers.', 'problems': problems})
        if act == 'backfill':
            _require(request, 'settings.manage')
            n = erp_link.backfill(tenant, request.user)
            return Response({'message': f'{n} earlier ERP documents were sent to Finance.' if n else 'Nothing earlier was missing.'})
        if act == 'retry_all':
            _require(request, 'voucher.create')
            n = erp_link.process_pending(tenant, request.user)
            return Response({'message': f'{n} document(s) are now in the books.' if n else 'Nothing more could be posted — see the reasons listed.'})
        raise ValidationError({'detail': 'Unknown action.'})


class ErpStatusView(APIView):
    """For ERP screens: has this invoice / bill / payment reached the books, and how much is still unpaid?"""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        doc_type = request.query_params.get('type')
        ids = [i for i in (request.query_params.get('ids') or '').split(',') if i][:200]
        if doc_type not in ErpDocType.values or not ids:
            raise ValidationError({'detail': 'Give type and ids.'})
        can_open = access.has(request, 'reports.view')
        qs = ErpDocument.objects.filter(tenant=request.tenant, doc_type=doc_type, erp_id__in=ids).select_related('voucher')
        if doc_type == ErpDocType.PO_ADVANCE:
            qs = ErpDocument.objects.filter(tenant=request.tenant, doc_type=doc_type, payload__po__in=ids).select_related('voucher')
        out = {}
        for d in qs:
            row = _doc_row(d)
            row['can_open'] = can_open
            key = d.payload.get('po') if doc_type == ErpDocType.PO_ADVANCE else d.erp_id
            if doc_type == ErpDocType.PO_ADVANCE:
                out.setdefault(key, []).append(row)
            else:
                out[key] = row
        return Response({'finance_ready': erp_link.finance_ready(request.tenant), 'enabled': erp_link.link_settings(request.tenant).enabled,
                         'documents': out})


class ErpBankAccountsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        rows = Ledger.objects.filter(tenant=request.tenant, kind__in=[LedgerKind.BANK, LedgerKind.CASH], is_active=True).order_by('kind', 'name')
        return Response({'finance_ready': erp_link.finance_ready(request.tenant),
                         'can_pay': access.has(request, 'voucher.create'),
                         'accounts': [{'id': str(l.id), 'name': l.name, 'kind': l.kind} for l in rows]})
