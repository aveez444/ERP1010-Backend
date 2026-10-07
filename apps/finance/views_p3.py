# apps/finance/views_p3.py
"""
Phase 3 API: branches & GSTINs, analysis tags, inventory, cheques & supplier payment runs, bank feeds,
report centre (saved views + scheduled e-mails), group consolidation, API keys & webhooks, login
security for administrators, direct e-invoice / e-way bill, and the mobile home screen.

Business rules live in the matching modules; these views check permissions, parse input and shape responses.
"""

import re
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import TenantUser

from . import (
    access, apikeys, cheques, consolidation, dimensions, feeds, gsp, inventory, payments, report_center, webhooks,
)
from .models import Ledger, LedgerKind, Voucher, VoucherStatus
from .models_ext import FinanceRole
from .models_p3 import (
    ApiKey, BankFeed, Branch, ChequeBook, Cheque, ConsolidationGroup, ConsolidationMember, Dimension, DimensionValue,
    Godown, IntercompanyLedger, PaymentBatch, ReportRun, ReportSchedule, SavedReport, StockItem, StockJournal, Webhook,
    WebhookDelivery,
)
from .services import audit, get_settings
from .views import FINANCE_PERMISSIONS, _date_range, _parse_date
from .views_ext import TenantFKMixin, TenantViewSet


def _require(request, cap):
    access.require(request, cap)


def _require_any(request, *caps):
    if not any(access.has(request, c) for c in caps):
        access.require(request, caps[0])


def _bank(request, pk):
    l = Ledger.objects.filter(tenant=request.tenant, pk=pk, kind=LedgerKind.BANK).first() if pk else None
    if not l:
        raise ValidationError({'detail': 'Choose a bank account.'})
    return l


def _name(u):
    return (u.get_full_name() or u.username) if u else ''


def _download(content, filename, content_type):
    resp = HttpResponse(content, content_type=content_type)
    resp['Content-Disposition'] = f'attachment; filename="{filename}"'
    return resp


XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


# ─────────────────────────────────────────────────────────────────────────────
# Branches and GSTINs
# ─────────────────────────────────────────────────────────────────────────────

class BranchSerializer(serializers.ModelSerializer):
    voucher_count = serializers.SerializerMethodField()

    class Meta:
        model = Branch
        fields = ('id', 'code', 'name', 'gstin', 'state', 'address_line1', 'address_line2', 'city', 'pincode', 'phone',
                  'email', 'own_series', 'is_active', 'voucher_count')

    def get_voucher_count(self, obj):
        return obj.vouchers.count()

    def validate_code(self, value):
        value = (value or '').strip().upper()
        if not re.match(r'^[A-Z0-9]{2,3}$', value):
            raise serializers.ValidationError('Use 2 or 3 letters or digits, e.g. MUM — it goes into voucher numbers.')
        return value

    def validate_gstin(self, value):
        from .guardian import gstin_valid
        value = (value or '').strip().upper()
        if value and not gstin_valid(value):
            raise serializers.ValidationError('This GSTIN is not valid — check the 15 characters (the last one is a check digit).')
        return value

    def validate(self, attrs):
        gstin = attrs.get('gstin', getattr(self.instance, 'gstin', ''))
        if gstin and not attrs.get('state', getattr(self.instance, 'state', '')):
            from .gst import STATE_CODES
            attrs['state'] = next((k.title() for k, v in STATE_CODES.items() if v == gstin[:2]), '')
        if self.instance and 'code' in attrs and attrs['code'] != self.instance.code and self.instance.vouchers.exclude(voucher_number='').exists():
            raise serializers.ValidationError({'code': 'This branch already has numbered vouchers, so its code cannot change.'})
        return attrs


class BranchViewSet(TenantViewSet):
    queryset = Branch.objects.all()
    serializer_class = BranchSerializer

    def perform_create(self, serializer):
        _require(self.request, 'settings.manage')
        b = serializer.save(tenant=self.request.tenant)
        audit(self.request.tenant, self.request.user, 'CREATE', 'Branch', b.id, b.name, gstin=b.gstin)

    def perform_update(self, serializer):
        _require(self.request, 'settings.manage')
        b = serializer.save()
        audit(self.request.tenant, self.request.user, 'UPDATE', 'Branch', b.id, b.name, fields=sorted(self.request.data.keys()))

    def perform_destroy(self, instance):
        _require(self.request, 'settings.manage')
        if instance.vouchers.exists():
            raise ValidationError({'detail': f'{instance.name} has vouchers. Switch it off instead.'})
        audit(self.request.tenant, self.request.user, 'DELETE', 'Branch', instance.id, instance.name)
        instance.delete()


class GstinsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        from .gst import gstins
        return Response(gstins(request.tenant))


# ─────────────────────────────────────────────────────────────────────────────
# Analysis tags (dimensions)
# ─────────────────────────────────────────────────────────────────────────────

class DimensionValueSerializer(serializers.ModelSerializer):
    class Meta:
        model = DimensionValue
        fields = ('id', 'dimension', 'code', 'name', 'is_active')


class DimensionSerializer(serializers.ModelSerializer):
    values = DimensionValueSerializer(many=True, read_only=True)

    class Meta:
        model = Dimension
        fields = ('id', 'name', 'required_for', 'sequence', 'is_active', 'values')

    def validate_required_for(self, value):
        value = [v for v in (value or []) if v in ('EXPENSE', 'INCOME', 'ASSET', 'LIABILITY')]
        return sorted(set(value))


class DimensionViewSet(TenantViewSet):
    queryset = Dimension.objects.all()
    serializer_class = DimensionSerializer
    write_cap = 'masters.manage'

    def get_queryset(self):
        return Dimension.objects.filter(tenant=self.request.tenant).prefetch_related('values')

    def perform_destroy(self, instance):
        _require(self.request, 'masters.manage')
        from .models import LedgerEntry
        if LedgerEntry.objects.filter(tenant=self.request.tenant, tags__has_key=str(instance.id)).exists():
            raise ValidationError({'detail': f'Posted entries are tagged with {instance.name}. Switch it off instead.'})
        instance.delete()


class DimensionValueViewSet(TenantFKMixin, TenantViewSet):
    queryset = DimensionValue.objects.all()
    serializer_class = DimensionValueSerializer
    write_cap = 'masters.manage'

    def perform_create(self, serializer):
        _require(self.request, 'masters.manage')
        dim = serializer.validated_data['dimension']
        if dim.tenant_id != self.request.tenant.id:
            raise ValidationError({'detail': 'Invalid tag type.'})
        serializer.save(tenant=self.request.tenant)

    def perform_destroy(self, instance):
        _require(self.request, 'masters.manage')
        from .models import LedgerEntry, Voucher as V
        key = str(instance.dimension_id)
        if LedgerEntry.objects.filter(tenant=self.request.tenant, **{f'tags__{key}': str(instance.id)}).exists() or \
                V.objects.filter(tenant=self.request.tenant, **{f'tags__{key}': str(instance.id)}).exists():
            raise ValidationError({'detail': f'"{instance.name}" is used on vouchers. Switch it off instead.'})
        instance.delete()


class TagPnlView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        from_date, to_date = _date_range(request)
        return Response(dimensions.tag_pnl(request.tenant, request.query_params.get('dimension'), from_date, to_date,
                                           request.query_params.get('branch') or None))


# ─────────────────────────────────────────────────────────────────────────────
# Inventory
# ─────────────────────────────────────────────────────────────────────────────

class GodownSerializer(TenantFKMixin, serializers.ModelSerializer):
    branch_name = serializers.CharField(source='branch.name', read_only=True, default=None)

    class Meta:
        model = Godown
        fields = ('id', 'name', 'branch', 'branch_name', 'is_active')


class GodownViewSet(TenantViewSet):
    queryset = Godown.objects.all()
    serializer_class = GodownSerializer
    write_cap = 'inventory.manage'

    def perform_destroy(self, instance):
        _require(self.request, 'inventory.manage')
        if instance.movements.exists():
            raise ValidationError({'detail': f'{instance.name} has stock movements. Switch it off instead.'})
        instance.delete()


class StockItemSerializer(TenantFKMixin, serializers.ModelSerializer):
    sales_ledger_name = serializers.CharField(source='sales_ledger.name', read_only=True, default=None)
    purchase_ledger_name = serializers.CharField(source='purchase_ledger.name', read_only=True, default=None)

    class Meta:
        model = StockItem
        fields = ('id', 'code', 'name', 'category', 'unit', 'hsn', 'gst_rate', 'is_service', 'sales_ledger', 'sales_ledger_name',
                  'purchase_ledger', 'purchase_ledger_name', 'sale_rate', 'purchase_rate', 'reorder_level', 'opening_qty',
                  'opening_value', 'opening_godown', 'is_active')
        read_only_fields = ('code',)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get('opening_qty', 0) < 0 or attrs.get('opening_value', 0) < 0:
            raise serializers.ValidationError({'opening_qty': 'Opening stock cannot be negative.'})
        return attrs


class StockItemViewSet(TenantViewSet):
    queryset = StockItem.objects.all()
    serializer_class = StockItemSerializer
    write_cap = 'inventory.manage'

    def get_queryset(self):
        qs = StockItem.objects.filter(tenant=self.request.tenant).select_related('sales_ledger', 'purchase_ledger')
        s = self.request.query_params.get('search')
        if s:
            qs = qs.filter(Q(name__icontains=s) | Q(code__icontains=s) | Q(hsn__icontains=s) | Q(category__icontains=s))
        return qs

    def perform_create(self, serializer):
        _require(self.request, 'inventory.manage')
        item = serializer.save(tenant=self.request.tenant)
        audit(self.request.tenant, self.request.user, 'CREATE', 'StockItem', item.id, item.name)

    def perform_destroy(self, instance):
        _require(self.request, 'inventory.manage')
        if instance.movements.exists():
            raise ValidationError({'detail': f'{instance.name} has stock movements. Switch it off instead.'})
        instance.delete()

    @action(detail=True, methods=['get'])
    def ledger(self, request, pk=None):
        from_date, to_date = _date_range(request)
        return Response(inventory.item_ledger(self.get_object(), from_date, to_date))


class StockSummaryView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require_any(request, 'reports.view', 'inventory.manage')
        from_date, to_date = _date_range(request)
        p = request.query_params
        godown = Godown.objects.filter(tenant=request.tenant, pk=p.get('godown')).first() if p.get('godown') else None
        data = inventory.stock_summary(request.tenant, from_date, to_date, godown, p.get('category') or None)
        data['enabled'] = get_settings(request.tenant).inventory_enabled
        return Response(data)


class StockOnHandView(APIView):
    """GET ?items=id,id&date=&godown= → {item_id: qty} for the entry screen."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        p = request.query_params
        on = _parse_date(p.get('date'), timezone.localdate())
        godown = Godown.objects.filter(tenant=request.tenant, pk=p.get('godown')).first() if p.get('godown') else None
        ids = [i for i in (p.get('items') or '').split(',') if i][:50]
        out = {}
        for item in StockItem.objects.filter(tenant=request.tenant, id__in=ids, is_service=False):
            out[str(item.id)] = inventory.on_hand(request.tenant, item, on, godown)
        return Response(out)


class StockJournalView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        rows = StockJournal.objects.filter(tenant=request.tenant).select_related('created_by').prefetch_related('movements__item', 'movements__godown')[:100]
        return Response([{
            'id': str(j.id), 'number': j.number, 'date': j.date, 'kind': j.kind, 'kind_label': j.get_kind_display(),
            'narration': j.narration, 'is_cancelled': j.is_cancelled, 'created_by': _name(j.created_by),
            'lines': [{'item': m.item.name, 'godown': m.godown.name if m.godown else '', 'qty_in': m.qty_in, 'qty_out': m.qty_out}
                      for m in j.movements.all()],
        } for j in rows])

    def post(self, request):
        _require(request, 'inventory.manage')
        d = request.data
        j = inventory.create_journal(request.tenant, request.user, d.get('kind'), _parse_date(d.get('date'), timezone.localdate()),
                                     d.get('lines') or [], d.get('narration') or '')
        return Response({'id': str(j.id), 'number': j.number}, status=status.HTTP_201_CREATED)


class StockJournalCancelView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk):
        _require(request, 'inventory.manage')
        j = StockJournal.objects.filter(tenant=request.tenant, pk=pk, is_cancelled=False).first()
        if not j:
            raise ValidationError({'detail': 'Stock journal not found.'})
        inventory.cancel_journal(j, request.user)
        return Response({'ok': True})


class StockValuationView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require_any(request, 'reports.view', 'inventory.manage')
        as_of = _parse_date(request.query_params.get('as_of'), timezone.localdate())
        return Response(inventory.valuation_preview(request.tenant, as_of))

    def post(self, request):
        _require(request, 'inventory.manage')
        as_of = _parse_date(request.data.get('as_of'), timezone.localdate())
        voucher, p = inventory.post_valuation(request.tenant, request.user, as_of)
        return Response({**p, 'voucher_id': str(voucher.id) if voucher else None,
                         'voucher_status': voucher.status if voucher else None,
                         'voucher_number': voucher.voucher_number if voucher else ''})


# ─────────────────────────────────────────────────────────────────────────────
# Cheques
# ─────────────────────────────────────────────────────────────────────────────

class ChequeRegisterView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require_any(request, 'payments.manage', 'reports.view')
        p = request.query_params
        bank = _bank(request, p['bank']) if p.get('bank') else None
        rows = cheques.register(request.tenant, bank, p.get('status') or None, _parse_date(p.get('from_date'), None),
                                _parse_date(p.get('to_date'), None))
        banks = Ledger.objects.filter(tenant=request.tenant, kind=LedgerKind.BANK, is_active=True).order_by('name')
        return Response({'rows': rows, 'banks': [{'id': str(b.id), 'name': b.name, 'account_number': b.account_number,
                                                 'books': cheques.books_status(request.tenant, b),
                                                 'next_number': cheques.next_number(request.tenant, b)[0]} for b in banks]})

    def post(self, request):
        _require(request, 'payments.manage')
        d = request.data
        v = Voucher.objects.filter(tenant=request.tenant, pk=d.get('voucher')).first()
        if not v:
            raise ValidationError({'detail': 'Choose the payment voucher.'})
        c = cheques.issue(v, request.user, d.get('number') or None, d.get('payee') or None, _parse_date(d.get('cheque_date'), None))
        return Response(cheques.print_data(c, request.tenant.company_name), status=status.HTTP_201_CREATED)


class ChequeActionView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _cheque(self, request, pk):
        c = Cheque.objects.filter(tenant=request.tenant, pk=pk).select_related('bank_ledger').first()
        if not c:
            raise ValidationError({'detail': 'Cheque not found.'})
        return c

    def get(self, request, pk, act):
        _require(request, 'payments.manage')
        if act != 'print':
            raise ValidationError({'detail': 'Unknown action.'})
        return Response(cheques.print_data(self._cheque(request, pk), get_settings(request.tenant).legal_name or request.tenant.company_name))

    def post(self, request, pk, act):
        _require(request, 'payments.manage')
        c = self._cheque(request, pk)
        if act == 'printed':
            cheques.mark_printed(c, request.user)
        elif act in ('cancel', 'spoil'):
            cheques.cancel(c, request.user, request.data.get('reason') or '', spoilt=act == 'spoil')
        else:
            raise ValidationError({'detail': 'Unknown action.'})
        return Response({'id': str(c.id), 'status': c.status})


class ChequeSpoiltView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        _require(request, 'payments.manage')
        bank = _bank(request, request.data.get('bank'))
        number = str(request.data.get('number') or '').strip()
        if not number:
            raise ValidationError({'detail': 'Enter the cheque number.'})
        c = cheques.record_spoilt(request.tenant, bank, number, request.user, request.data.get('reason') or '')
        return Response({'id': str(c.id)}, status=status.HTTP_201_CREATED)


class ChequeBookView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        _require(request, 'payments.manage')
        d = request.data
        bank = _bank(request, d.get('bank'))
        try:
            first, last = int(str(d.get('first_number')).strip()), int(str(d.get('last_number')).strip())
        except (TypeError, ValueError):
            raise ValidationError({'detail': 'Enter the first and last cheque numbers of the book.'})
        if last < first or last - first > 999:
            raise ValidationError({'detail': 'The last number must be after the first (at most 1,000 leaves).'})
        digits = max(len(str(d.get('first_number')).strip()), 6)
        for b in ChequeBook.objects.filter(tenant=request.tenant, bank_ledger=bank):
            if first <= b.last_number and last >= b.first_number:
                raise ValidationError({'detail': f'These numbers overlap the book {b.first_number}–{b.last_number}.'})
        b = ChequeBook.objects.create(tenant=request.tenant, bank_ledger=bank, first_number=first, last_number=last, digits=digits,
                                      received_on=_parse_date(d.get('received_on'), timezone.localdate()))
        audit(request.tenant, request.user, 'CREATE', 'ChequeBook', b.id, f'{bank.name} {first}–{last}')
        return Response(cheques.books_status(request.tenant, bank), status=status.HTTP_201_CREATED)

    def patch(self, request):
        _require(request, 'payments.manage')
        b = ChequeBook.objects.filter(tenant=request.tenant, pk=request.data.get('id')).first()
        if not b:
            raise ValidationError({'detail': 'Cheque book not found.'})
        b.is_active = bool(request.data.get('is_active'))
        b.save(update_fields=['is_active'])
        return Response(cheques.books_status(request.tenant, b.bank_ledger))


class ChequeLayoutView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk):
        return Response(cheques.layout_for(_bank(request, pk)))

    def put(self, request, pk):
        _require(request, 'payments.manage')
        bank = _bank(request, pk)
        out = cheques.save_layout(request.tenant, bank, request.data)
        audit(request.tenant, request.user, 'UPDATE', 'ChequeLayout', bank.id, bank.name)
        return Response(out)


class PositivePayView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'payments.manage')
        bank = _bank(request, request.query_params.get('bank'))
        from_date, to_date = _date_range(request)
        content, n = cheques.positive_pay_csv(request.tenant, bank, from_date, to_date)
        audit(request.tenant, request.user, 'EXPORT', 'PositivePay', bank.id, f'{bank.name}: {n} cheques')
        return _download(content, f'positive_pay_{bank.name[:20].replace(" ", "_")}_{to_date:%Y%m%d}.csv', 'text/csv')


# ─────────────────────────────────────────────────────────────────────────────
# Supplier payment runs and bank files
# ─────────────────────────────────────────────────────────────────────────────

class PayableBillsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'payments.manage')
        due_by = _parse_date(request.query_params.get('due_by'), timezone.localdate() + timedelta(days=7))
        return Response(payments.payable_bills(request.tenant, due_by))


class PaymentBatchesView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'payments.manage')
        return Response([payments.batch_row(b) for b in PaymentBatch.objects.filter(tenant=request.tenant).select_related('bank_ledger')[:50]])

    def post(self, request):
        _require(request, 'payments.manage')
        d = request.data
        batch = payments.create_batch(request.tenant, request.user, _bank(request, d.get('bank')),
                                      _parse_date(d.get('payment_date'), timezone.localdate()), d.get('mode') or 'NEFT',
                                      d.get('items') or [], d.get('note') or '')
        return Response(payments.batch_row(batch), status=status.HTTP_201_CREATED)


class PaymentBatchView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _batch(self, request, pk):
        b = PaymentBatch.objects.filter(tenant=request.tenant, pk=pk).select_related('bank_ledger').first()
        if not b:
            raise ValidationError({'detail': 'Payment batch not found.'})
        return b

    def get(self, request, pk, act=None):
        _require(request, 'payments.manage')
        b = self._batch(request, pk)
        if act == 'file':
            content, filename, skipped = payments.bank_file(b, request.user)
            resp = _download(content, filename, 'text/csv')
            resp['X-Skipped'] = str(skipped)
            return resp
        payments.refresh_lines(b)
        return Response(payments.batch_row(b))

    def post(self, request, pk, act=None):
        _require(request, 'payments.manage')
        b = self._batch(request, pk)
        if act == 'vouchers':
            payments.make_vouchers(b, request.user)
        elif act == 'done':
            b.status = 'DONE'
            b.save(update_fields=['status'])
            audit(request.tenant, request.user, 'DONE', 'PaymentBatch', b.id, b.number)
        else:
            raise ValidationError({'detail': 'Unknown action.'})
        return Response(payments.batch_row(b))

    def delete(self, request, pk, act=None):
        _require(request, 'payments.manage')
        b = self._batch(request, pk)
        if b.status != 'DRAFT':
            raise ValidationError({'detail': 'Only a draft batch can be deleted. Cancel its payment vouchers instead.'})
        audit(request.tenant, request.user, 'DELETE', 'PaymentBatch', b.id, b.number)
        b.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class BankFileFormatView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk):
        return Response({**payments.file_format(_bank(request, pk)), 'fields': payments.FIELDS,
                         'presets': {k: {'label': v['label'], 'columns': v['columns'], 'header': v['header']} for k, v in payments.PRESETS.items()}})

    def put(self, request, pk):
        _require(request, 'payments.manage')
        bank = _bank(request, pk)
        out = payments.save_format(request.tenant, bank, request.data)
        audit(request.tenant, request.user, 'UPDATE', 'BankFileFormat', bank.id, bank.name, columns=len(out['columns']))
        return Response(out)


# ─────────────────────────────────────────────────────────────────────────────
# Bank feeds
# ─────────────────────────────────────────────────────────────────────────────

class BankFeedSerializer(TenantFKMixin, serializers.ModelSerializer):
    bank_name = serializers.CharField(source='bank_ledger.name', read_only=True)
    password_found = serializers.SerializerMethodField()
    recent_files = serializers.SerializerMethodField()

    class Meta:
        model = BankFeed
        fields = ('id', 'bank_ledger', 'bank_name', 'source', 'folder_path', 'imap_host', 'imap_user', 'imap_password_env',
                  'imap_folder', 'sender_filter', 'pdf_password_env', 'is_active', 'last_checked', 'last_status',
                  'password_found', 'recent_files')
        read_only_fields = ('last_checked', 'last_status')

    def get_password_found(self, obj):
        import os
        return {'imap': bool(obj.imap_password_env and os.environ.get(obj.imap_password_env)),
                'pdf': bool(obj.pdf_password_env and os.environ.get(obj.pdf_password_env))}

    def get_recent_files(self, obj):
        return [{'file_name': f.file_name, 'status': f.status, 'message': f.message, 'created_at': f.created_at}
                for f in obj.files.all()[:8]]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        bank = attrs.get('bank_ledger', getattr(self.instance, 'bank_ledger', None))
        if bank and bank.kind != LedgerKind.BANK:
            raise serializers.ValidationError({'bank_ledger': 'Choose a bank ledger.'})
        for f in ('imap_password_env', 'pdf_password_env'):
            if attrs.get(f) and not re.match(r'^[A-Z][A-Z0-9_]{2,59}$', attrs[f]):
                raise serializers.ValidationError({f: 'Use the name of a line in backend\\.env, in capitals, e.g. HDFC_STATEMENT_PASSWORD.'})
        source = attrs.get('source', getattr(self.instance, 'source', 'FOLDER'))
        if source == 'FOLDER' and not attrs.get('folder_path', getattr(self.instance, 'folder_path', '')):
            raise serializers.ValidationError({'folder_path': 'Enter the folder the statements are saved in.'})
        if source == 'IMAP' and not attrs.get('imap_host', getattr(self.instance, 'imap_host', '')):
            raise serializers.ValidationError({'imap_host': 'Enter the mail server, e.g. imap.gmail.com.'})
        return attrs


class BankFeedViewSet(TenantViewSet):
    queryset = BankFeed.objects.all()
    serializer_class = BankFeedSerializer
    write_cap = 'integrations.manage'

    def get_queryset(self):
        return BankFeed.objects.filter(tenant=self.request.tenant).select_related('bank_ledger').prefetch_related('files')

    @action(detail=True, methods=['post'])
    def check(self, request, pk=None):
        _require_any(request, 'integrations.manage', 'banking.reconcile')
        feed = self.get_object()
        results = feeds.poll(feed)
        return Response({'last_status': feed.last_status, 'files': [{'file_name': r.file_name, 'status': r.status, 'message': r.message}
                                                                    for r in results]})


# ─────────────────────────────────────────────────────────────────────────────
# Report centre
# ─────────────────────────────────────────────────────────────────────────────

def _saved_row(s, request):
    return {'id': str(s.id), 'name': s.name, 'report': s.report, 'report_label': report_center.REPORTS.get(s.report, {}).get('label', s.report),
            'params': s.params, 'shared': s.shared, 'owner': _name(s.owner), 'mine': s.owner_id == request.user.id,
            'schedules': [_schedule_row(x) for x in s.schedules.all()]}


def _schedule_row(x):
    return {'id': str(x.id), 'saved_report': str(x.saved_report_id), 'frequency': x.frequency, 'frequency_label': x.get_frequency_display(),
            'weekday': x.weekday, 'day_of_month': x.day_of_month, 'hour': x.hour, 'recipients': x.recipients, 'is_active': x.is_active,
            'next_run_at': x.next_run_at, 'last_run_at': x.last_run_at, 'last_status': x.last_status}


def _visible_saved(request):
    return SavedReport.objects.filter(tenant=request.tenant).filter(Q(shared=True) | Q(owner=request.user))


def _clean_params(report, params):
    if report not in report_center.REPORTS:
        raise ValidationError({'detail': 'Choose a report.'})
    allowed = {'period', 'from_date', 'to_date', 'as_of', 'as_of_date', 'branch', 'dimension', 'value', 'month'}
    params = {k: str(v) for k, v in (params or {}).items() if k in allowed and v not in (None, '')}
    if report == 'tag_pnl' and not params.get('dimension'):
        raise ValidationError({'detail': 'Choose the tag type for this report.'})
    return params


class ReportCenterView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'reports.view')
        from .collect import email_ready
        saved = _visible_saved(request).select_related('owner').prefetch_related('schedules')
        runs = ReportRun.objects.filter(tenant=request.tenant, saved_report__in=saved).select_related('saved_report')[:30]
        return Response({
            'reports': [{'key': k, **v} for k, v in report_center.REPORTS.items()], 'periods': report_center.PERIODS,
            'as_of': report_center.AS_OF, 'saved': [_saved_row(s, request) for s in saved], 'email_ready': email_ready(),
            'can_schedule': access.has(request, 'reports.schedule'),
            'runs': [{'id': str(r.id), 'name': r.saved_report.name, 'status': r.status, 'message': r.message,
                      'emailed_to': r.emailed_to, 'created_at': r.created_at, 'has_file': bool(r.file)} for r in runs],
        })


class SavedReportsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request):
        _require(request, 'reports.view')
        d = request.data
        name = (d.get('name') or '').strip()
        if not name:
            raise ValidationError({'detail': 'Give the view a name.'})
        s = SavedReport.objects.create(tenant=request.tenant, name=name[:100], report=d.get('report'),
                                       params=_clean_params(d.get('report'), d.get('params')), owner=request.user,
                                       shared=bool(d.get('shared', True)))
        return Response(_saved_row(s, request), status=status.HTTP_201_CREATED)


class SavedReportView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _saved(self, request, pk, edit=False):
        s = _visible_saved(request).filter(pk=pk).first()
        if not s:
            raise ValidationError({'detail': 'Saved view not found.'})
        if edit and s.owner_id != request.user.id and not access.has(request, 'reports.schedule'):
            raise PermissionDenied('Only the person who saved this view can change it.')
        return s

    def get(self, request, pk, act=None):
        _require(request, 'reports.view')
        s = self._saved(request, pk)
        try:
            title, subtitle, columns, rows = report_center.run_report(request.tenant, s.report, s.params)
        except ValueError as exc:
            raise ValidationError({'detail': str(exc)})
        if act == 'download':
            content = report_center.to_xlsx(title, subtitle, columns, rows, request.tenant.company_name)
            return _download(content, f'{report_center.safe_name(s.name)}.xlsx', XLSX)
        return Response({'title': title, 'subtitle': subtitle, 'columns': columns,
                         'rows': [{k: v for k, v in r.items()} for r in rows[:300]], 'total_rows': len(rows)})

    def patch(self, request, pk, act=None):
        s = self._saved(request, pk, edit=True)
        d = request.data
        if 'name' in d:
            s.name = (d['name'] or s.name).strip()[:100]
        if 'params' in d:
            s.params = _clean_params(s.report, d['params'])
        if 'shared' in d:
            s.shared = bool(d['shared'])
        s.save()
        return Response(_saved_row(s, request))

    def delete(self, request, pk, act=None):
        s = self._saved(request, pk, edit=True)
        s.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ReportSchedulesView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _fill(self, x, d):
        if 'frequency' in d:
            if d['frequency'] not in dict(ReportSchedule.FREQ):
                raise ValidationError({'detail': 'Choose daily, weekly or monthly.'})
            x.frequency = d['frequency']
        for f, lo, hi in (('weekday', 0, 6), ('day_of_month', 1, 28), ('hour', 0, 23)):
            if f in d:
                try:
                    v = int(d[f])
                except (TypeError, ValueError):
                    raise ValidationError({'detail': f'{f} must be a number.'})
                if not lo <= v <= hi:
                    raise ValidationError({'detail': f'{f} must be between {lo} and {hi}.'})
                setattr(x, f, v)
        if 'recipients' in d:
            from django.core.exceptions import ValidationError as DjVE
            try:
                to = report_center.recipients_list(d['recipients'])
            except DjVE:
                raise ValidationError({'detail': 'One of the e-mail addresses is not valid.'})
            if not to:
                raise ValidationError({'detail': 'Enter at least one e-mail address.'})
            x.recipients = ', '.join(to)
        if 'is_active' in d:
            x.is_active = bool(d['is_active'])
        x.next_run_at = report_center.next_run(x)

    def post(self, request, pk=None):
        _require(request, 'reports.schedule')
        s = _visible_saved(request).filter(pk=request.data.get('saved_report')).first()
        if not s:
            raise ValidationError({'detail': 'Save the report view first.'})
        x = ReportSchedule(tenant=request.tenant, saved_report=s, created_by=request.user)
        self._fill(x, {'frequency': 'WEEKLY', **request.data})
        x.save()
        audit(request.tenant, request.user, 'CREATE', 'ReportSchedule', x.id, f'{s.name} {x.get_frequency_display()}', to=x.recipients)
        return Response(_schedule_row(x), status=status.HTTP_201_CREATED)

    def patch(self, request, pk=None):
        _require(request, 'reports.schedule')
        x = ReportSchedule.objects.filter(tenant=request.tenant, pk=pk).first()
        if not x:
            raise ValidationError({'detail': 'Schedule not found.'})
        self._fill(x, request.data)
        x.save()
        return Response(_schedule_row(x))

    def delete(self, request, pk=None):
        _require(request, 'reports.schedule')
        ReportSchedule.objects.filter(tenant=request.tenant, pk=pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ReportSendNowView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk):
        _require(request, 'reports.schedule')
        x = ReportSchedule.objects.filter(tenant=request.tenant, pk=pk).select_related('saved_report').first()
        if not x:
            raise ValidationError({'detail': 'Schedule not found.'})
        run = report_center.run_saved(x.saved_report, x)
        x.last_run_at, x.last_status = timezone.now(), run.message or 'Done'
        x.save(update_fields=['last_run_at', 'last_status'])
        return Response({'status': run.status, 'message': run.message, 'run_id': str(run.id)})


class ReportRunFileView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk):
        _require(request, 'reports.view')
        r = ReportRun.objects.filter(tenant=request.tenant, pk=pk, saved_report__in=_visible_saved(request)).first()
        if not r or not r.file:
            raise ValidationError({'detail': 'File not found.'})
        return FileResponse(r.file.open('rb'), as_attachment=True, filename=r.file.name.rsplit('/', 1)[-1])


# ─────────────────────────────────────────────────────────────────────────────
# Group consolidation
# ─────────────────────────────────────────────────────────────────────────────

def _group(request, pk):
    g = ConsolidationGroup.objects.filter(tenant=request.tenant, pk=pk).first()
    if not g:
        raise ValidationError({'detail': 'Group not found.'})
    return g


def _group_row(g):
    return {'id': str(g.id), 'name': g.name, 'parent': g.tenant.company_name, 'parent_id': str(g.tenant_id),
            'members': [{'id': m.id, 'company_id': str(m.company_id), 'company': m.company.company_name, 'code': m.company.subdomain,
                         'ownership_pct': m.ownership_pct, 'acquired_on': m.acquired_on,
                         'investment_ledger': str(m.investment_ledger_id) if m.investment_ledger_id else None,
                         'investment_ledger_name': m.investment_ledger.name if m.investment_ledger else None}
                        for m in g.members.select_related('company', 'investment_ledger')],
            'intercompany': [{'id': x.id, 'ledger_id': str(x.ledger_id), 'ledger': x.ledger.name, 'company': x.ledger.tenant.company_name,
                              'company_id': str(x.ledger.tenant_id), 'counterparty': x.counterparty.company_name,
                              'counterparty_id': str(x.counterparty_id)}
                             for x in g.intercompany.select_related('ledger__tenant', 'counterparty')]}


class GroupsView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'consolidation.manage')
        return Response([_group_row(g) for g in consolidation.groups_for(request.tenant)])

    def post(self, request):
        _require(request, 'consolidation.manage')
        name = (request.data.get('name') or '').strip()
        if not name:
            raise ValidationError({'detail': 'Give the group a name.'})
        g = ConsolidationGroup.objects.create(tenant=request.tenant, name=name[:120], created_by=request.user)
        audit(request.tenant, request.user, 'CREATE', 'ConsolidationGroup', g.id, g.name)
        return Response(_group_row(g), status=status.HTTP_201_CREATED)


class GroupView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request, pk, act=None):
        _require(request, 'consolidation.manage')
        g = _group(request, pk)
        if act == 'report':
            from_date, to_date = _date_range(request)
            data = consolidation.consolidate(g, from_date, to_date)
            if request.query_params.get('download'):
                cols, rows = consolidation.to_rows_for_excel(data)
                content = report_center.to_xlsx(f'Consolidated — {g.name}', f'{from_date:%d %b %Y} to {to_date:%d %b %Y}', cols, rows)
                return _download(content, f'Consolidated_{report_center.safe_name(g.name)}_{to_date:%Y%m%d}.xlsx', XLSX)
            return Response(data)
        if act == 'ledgers':
            company_id = request.query_params.get('company')
            allowed = {str(g.tenant_id)} | {str(m.company_id) for m in g.members.all()}
            if company_id not in allowed:
                raise ValidationError({'detail': 'That company is not in this group.'})
            ledgers = Ledger.objects.filter(tenant_id=company_id, is_active=True, kind__in=[LedgerKind.CUSTOMER, LedgerKind.VENDOR, LedgerKind.GENERAL]) \
                .select_related('group').order_by('name')
            return Response([{'id': str(l.id), 'name': l.name, 'group': l.group.name, 'nature': l.nature} for l in ledgers])
        return Response(_group_row(g))

    def post(self, request, pk, act=None):
        _require(request, 'consolidation.manage')
        g = _group(request, pk)
        d = request.data
        if act == 'members':
            inv = Ledger.objects.filter(tenant=request.tenant, pk=d.get('investment_ledger')).first() if d.get('investment_ledger') else None
            consolidation.add_member(g, d.get('code'), d.get('ownership_pct'), _parse_date(d.get('acquired_on'), None), inv, request.user)
        elif act == 'intercompany':
            allowed = {str(g.tenant_id)} | {str(m.company_id) for m in g.members.all()}
            ledger = Ledger.objects.filter(pk=d.get('ledger'), tenant_id__in=allowed).first()
            if not ledger or str(d.get('counterparty')) not in allowed or str(d.get('counterparty')) == str(ledger.tenant_id):
                raise ValidationError({'detail': 'Choose a ledger of one group company and the other group company it deals with.'})
            IntercompanyLedger.objects.get_or_create(group=g, ledger=ledger, defaults={'counterparty_id': d['counterparty']})
            audit(request.tenant, request.user, 'MARK', 'IntercompanyLedger', ledger.id, f'{ledger.name} ({ledger.tenant.company_name})')
        else:
            raise ValidationError({'detail': 'Unknown action.'})
        return Response(_group_row(g))

    def patch(self, request, pk, act=None):
        _require(request, 'consolidation.manage')
        g = _group(request, pk)
        if request.data.get('name'):
            g.name = request.data['name'].strip()[:120]
            g.save(update_fields=['name'])
        return Response(_group_row(g))

    def delete(self, request, pk, act=None):
        _require(request, 'consolidation.manage')
        g = _group(request, pk)
        audit(request.tenant, request.user, 'DELETE', 'ConsolidationGroup', g.id, g.name)
        g.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class GroupMemberView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _member(self, request, pk):
        m = ConsolidationMember.objects.filter(pk=pk, group__tenant=request.tenant).select_related('group').first()
        if not m:
            raise ValidationError({'detail': 'Member not found.'})
        return m

    def patch(self, request, pk):
        _require(request, 'consolidation.manage')
        m = self._member(request, pk)
        d = request.data
        if 'ownership_pct' in d:
            pct = Decimal(str(d['ownership_pct'] or 0))
            if not 0 < pct <= 100:
                raise ValidationError({'detail': 'Ownership must be more than 0% and at most 100%.'})
            m.ownership_pct = pct
        if 'acquired_on' in d:
            m.acquired_on = _parse_date(d['acquired_on'], None)
        if 'investment_ledger' in d:
            m.investment_ledger = Ledger.objects.filter(tenant=request.tenant, pk=d['investment_ledger']).first() if d['investment_ledger'] else None
        m.save()
        return Response(_group_row(m.group))

    def delete(self, request, pk):
        _require(request, 'consolidation.manage')
        m = self._member(request, pk)
        g = m.group
        IntercompanyLedger.objects.filter(group=g).filter(Q(ledger__tenant=m.company) | Q(counterparty=m.company)).delete()
        m.delete()
        return Response(_group_row(g))


class IntercompanyDeleteView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def delete(self, request, pk):
        _require(request, 'consolidation.manage')
        IntercompanyLedger.objects.filter(pk=pk, group__tenant=request.tenant).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class GroupLinkCodeView(APIView):
    """POST → a one-time code (valid 7 days) the parent company enters to add this company to its group."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'settings.manage')
        member_of = ConsolidationMember.objects.filter(company=request.tenant).select_related('group__tenant')
        return Response({'member_of': [{'group': m.group.name, 'parent': m.group.tenant.company_name, 'ownership_pct': m.ownership_pct}
                                       for m in member_of]})

    def post(self, request):
        _require(request, 'settings.manage')
        return Response({'code': consolidation.make_link_code(request.tenant, request.user), 'valid_days': 7})


# ─────────────────────────────────────────────────────────────────────────────
# API keys and webhooks
# ─────────────────────────────────────────────────────────────────────────────

def _key_row(k):
    m = getattr(k.user, 'finance_member', None)
    return {'id': str(k.id), 'name': k.name, 'prefix': f'apf_{k.prefix}_…', 'role': m.role.name if m else '',
            'role_id': str(m.role_id) if m else None, 'allowed_ips': k.allowed_ips, 'expires_on': k.expires_on, 'is_active': k.is_active,
            'last_used_at': k.last_used_at, 'use_count': k.use_count, 'created_by': _name(k.created_by), 'created_at': k.created_at}


class ApiKeysView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'integrations.manage')
        return Response([_key_row(k) for k in ApiKey.objects.filter(tenant=request.tenant).select_related('user__finance_member__role', 'created_by')])

    def post(self, request):
        _require(request, 'integrations.manage')
        d = request.data
        name = (d.get('name') or '').strip()
        role = FinanceRole.objects.filter(tenant=request.tenant, pk=d.get('role')).first()
        if not name or not role:
            raise ValidationError({'detail': 'Give the key a name and choose the role it works with.'})
        if 'users.manage' in role.capabilities and not access.has(request, 'users.manage'):
            raise PermissionDenied('Only someone who manages users can make a key with an administrator role.')
        for ip in [x.strip() for x in (d.get('allowed_ips') or '').split(',') if x.strip()]:
            import ipaddress
            try:
                ipaddress.ip_network(ip, strict=False)
            except ValueError:
                raise ValidationError({'detail': f'"{ip}" is not an IP address or range.'})
        key, raw = apikeys.create(request.tenant, request.user, name, role, _parse_date(d.get('expires_on'), None), d.get('allowed_ips') or '')
        audit(request.tenant, request.user, 'CREATE', 'ApiKey', key.id, name, role=role.name)
        return Response({**_key_row(key), 'key': raw}, status=status.HTTP_201_CREATED)


class ApiKeyRevokeView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk):
        _require(request, 'integrations.manage')
        k = ApiKey.objects.filter(tenant=request.tenant, pk=pk).first()
        if not k:
            raise ValidationError({'detail': 'Key not found.'})
        apikeys.revoke(k)
        audit(request.tenant, request.user, 'REVOKE', 'ApiKey', k.id, k.name)
        return Response(_key_row(k))


class WebhookSerializer(serializers.ModelSerializer):
    recent = serializers.SerializerMethodField()

    class Meta:
        model = Webhook
        fields = ('id', 'name', 'url', 'events', 'is_active', 'failure_count', 'created_at', 'recent')
        read_only_fields = ('failure_count', 'created_at')

    def get_recent(self, obj):
        return [{'id': str(d.id), 'event': d.event, 'status': d.status, 'attempts': d.attempts, 'response_code': d.response_code,
                 'created_at': d.created_at} for d in obj.deliveries.all()[:5]]

    def validate_events(self, value):
        value = [e for e in (value or []) if e in webhooks.EVENTS or e == '*']
        if not value:
            raise serializers.ValidationError('Choose at least one event.')
        return value

    def validate_url(self, value):
        if not value.startswith('https://') and not re.match(r'^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?/', value):
            raise serializers.ValidationError('Use an https:// address (http:// is allowed only for localhost while testing).')
        return value


class WebhookViewSet(TenantViewSet):
    queryset = Webhook.objects.all()
    serializer_class = WebhookSerializer
    write_cap = 'integrations.manage'

    def get_queryset(self):
        _require(self.request, 'integrations.manage')
        return Webhook.objects.filter(tenant=self.request.tenant).prefetch_related('deliveries')

    def create(self, request, *args, **kwargs):
        _require(request, 'integrations.manage')
        ser = self.get_serializer(data=request.data)
        ser.is_valid(raise_exception=True)
        hook = ser.save(tenant=request.tenant, secret=webhooks.new_secret(), created_by=request.user)
        audit(request.tenant, request.user, 'CREATE', 'Webhook', hook.id, hook.name, url=hook.url)
        return Response({**self.get_serializer(hook).data, 'secret': hook.secret}, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def test(self, request, pk=None):
        _require(request, 'integrations.manage')
        d = webhooks.send_test(self.get_object())
        return Response({'status': d.status, 'response_code': d.response_code, 'response_body': d.response_body})

    @action(detail=True, methods=['post'])
    def secret(self, request, pk=None):
        _require(request, 'integrations.manage')
        hook = self.get_object()
        hook.secret = webhooks.new_secret()
        hook.save(update_fields=['secret'])
        audit(request.tenant, request.user, 'ROTATE', 'Webhook', hook.id, hook.name)
        return Response({'secret': hook.secret})

    @action(detail=True, methods=['get'])
    def deliveries(self, request, pk=None):
        hook = self.get_object()
        return Response([{'id': str(d.id), 'event': d.event, 'status': d.status, 'attempts': d.attempts, 'response_code': d.response_code,
                          'response_body': d.response_body, 'next_attempt_at': d.next_attempt_at, 'delivered_at': d.delivered_at,
                          'created_at': d.created_at} for d in hook.deliveries.all()[:100]])


class WebhookRetryView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def post(self, request, pk):
        _require(request, 'integrations.manage')
        d = WebhookDelivery.objects.filter(tenant=request.tenant, pk=pk).select_related('webhook').first()
        if not d:
            raise ValidationError({'detail': 'Delivery not found.'})
        d.attempts = 0
        d = webhooks.deliver(d)
        return Response({'status': d.status, 'response_code': d.response_code})


API_DOCS = [
    ('Ledgers', [('GET', '/api/finance/ledgers/lookup/', 'All active ledgers with today\'s balance'),
                 ('GET', '/api/finance/ledgers/?search=acme', 'Search ledgers (paged)'),
                 ('POST', '/api/finance/ledgers/', 'Create a ledger: {name, group, gstin, state, …}'),
                 ('GET', '/api/finance/ledgers/{id}/statement/?from_date=&to_date=', 'Ledger statement'),
                 ('GET', '/api/finance/ledgers/{id}/bills/', 'Pending bills of a party')]),
    ('Vouchers', [('GET', '/api/finance/vouchers/?from_date=&to_date=&voucher_type=SALES', 'List vouchers (paged)'),
                  ('POST', '/api/finance/vouchers/', 'Create a draft: {voucher_type, voucher_date, narration, lines: [{ledger, side, amount, bill_type, bill_reference}]}'),
                  ('POST', '/api/finance/vouchers/{id}/submit/', 'Post it (or send for approval)'),
                  ('POST', '/api/finance/vouchers/{id}/cancel/', 'Cancel a posted voucher: {reason}')]),
    ('Reports', [('GET', '/api/finance/reports/trial-balance/?from_date=&to_date=&branch=', 'Trial balance'),
                 ('GET', '/api/finance/reports/profit-loss/?from_date=&to_date=', 'Profit & loss'),
                 ('GET', '/api/finance/reports/balance-sheet/?as_of=', 'Balance sheet'),
                 ('GET', '/api/finance/reports/outstanding/?kind=receivable', 'Receivables / payables with ageing'),
                 ('GET', '/api/finance/inventory/summary/', 'Stock summary')]),
    ('Banking', [('POST', '/api/finance/banking/import/', 'Upload a statement (multipart: bank_ledger, file)'),
                 ('GET', '/api/finance/banking/summary/', 'Reconciliation status of every bank')]),
]


class DeveloperInfoView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        _require(request, 'integrations.manage')
        return Response({'events': webhooks.EVENTS, 'docs': [{'section': s, 'endpoints': [{'method': m, 'path': p, 'text': t} for m, p, t in eps]}
                                                             for s, eps in API_DOCS],
                         'roles': [{'id': str(r.id), 'name': r.name} for r in FinanceRole.objects.filter(tenant=request.tenant)]})


# Login security: in the ERP, sign-in (passwords, sessions) is handled by the ERP's own accounts app.
# The standalone Finance 2-step login / SSO screens are not part of the ERP build.


# ─────────────────────────────────────────────────────────────────────────────
# Direct e-invoice / e-way bill
# ─────────────────────────────────────────────────────────────────────────────

class GspStatusView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        return Response(gsp.status(request.tenant))


class GspActionView(APIView):
    permission_classes = FINANCE_PERMISSIONS

    def _voucher(self, request, pk):
        v = Voucher.objects.filter(tenant=request.tenant, pk=pk, status=VoucherStatus.POSTED).select_related('party_ledger', 'branch').first()
        if not v:
            raise ValidationError({'detail': 'Posted invoice not found.'})
        return v

    def get(self, request, pk, act):
        v = self._voucher(request, pk)
        from .models_ext import EInvoice
        e = EInvoice.objects.filter(voucher=v).first()
        if act != 'qr' or not e or not e.signed_qr:
            raise ValidationError({'detail': 'No signed QR code for this invoice.'})
        return Response({'qr': gsp.qr_png(e.signed_qr), 'irn': e.irn, 'ack_number': e.ack_number, 'ack_date': e.ack_date,
                         'sandbox': get_settings(request.tenant).gsp_mode == 'SANDBOX'})

    def post(self, request, pk, act):
        _require(request, 'tax.manage')
        v = self._voucher(request, pk)
        if act == 'irn':
            obj, mode = gsp.generate_irn(v, request.user)
            return Response({'irn': obj.irn, 'ack_number': obj.ack_number, 'ack_date': obj.ack_date, 'mode': mode,
                             'qr': gsp.qr_png(obj.signed_qr)})
        if act == 'cancel':
            obj = gsp.cancel_irn(v, request.user, str(request.data.get('reason') or ''), request.data.get('remark') or '')
            return Response({'irn': obj.irn, 'is_cancelled': obj.is_cancelled})
        if act == 'eway':
            obj, mode = gsp.eway_by_irn(v, request.user, request.data)
            return Response({'ewb_number': obj.ewb_number, 'ewb_date': obj.ewb_date, 'valid_upto': obj.valid_upto, 'mode': mode})
        raise ValidationError({'detail': 'Unknown action.'})


# ─────────────────────────────────────────────────────────────────────────────
# Mobile home
# ─────────────────────────────────────────────────────────────────────────────

class MobileHomeView(APIView):
    """Everything the phone home screen shows, in one call."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        from .services import compute_balances
        tenant = request.tenant
        today = timezone.localdate()
        caps = access.capabilities(tenant, request.user)
        out = {'company': tenant.company_name, 'today': today, 'capabilities': sorted(caps)}
        if 'reports.view' in caps:
            ledgers = list(Ledger.objects.filter(tenant=tenant, kind__in=[LedgerKind.CASH, LedgerKind.BANK, LedgerKind.CUSTOMER, LedgerKind.VENDOR]))
            bal = compute_balances(tenant, today, today, ledgers)
            cash = [{'name': l.name, 'kind': l.kind, 'balance': bal[l.id]['closing']} for l in ledgers
                    if l.kind in (LedgerKind.CASH, LedgerKind.BANK) and l.is_active]
            out.update({
                'cash_bank': sorted(cash, key=lambda c: -c['balance'])[:8], 'cash_total': sum((c['balance'] for c in cash), Decimal('0')),
                'receivable': sum((bal[l.id]['closing'] for l in ledgers if l.kind in (LedgerKind.CUSTOMER, LedgerKind.VENDOR) and bal[l.id]['closing'] > 0), Decimal('0')),
                'payable': -sum((bal[l.id]['closing'] for l in ledgers if l.kind in (LedgerKind.CUSTOMER, LedgerKind.VENDOR) and bal[l.id]['closing'] < 0), Decimal('0')),
            })
        if 'voucher.approve' in caps:
            pend = Voucher.objects.filter(tenant=tenant, status=VoucherStatus.PENDING_APPROVAL).exclude(created_by=request.user) \
                .select_related('party_ledger', 'created_by').order_by('voucher_date')[:25]
            out['approvals'] = [{'id': str(v.id), 'type': v.get_voucher_type_display(), 'date': v.voucher_date, 'amount': v.amount,
                                 'party': v.party_ledger.name if v.party_ledger else '', 'narration': v.narration[:120],
                                 'by': _name(v.created_by), 'has_attachment': bool(v.attachment)} for v in pend]
        out['my_drafts'] = Voucher.objects.filter(tenant=tenant, created_by=request.user, status__in=[VoucherStatus.DRAFT, VoucherStatus.REJECTED]).count()
        return Response(out)


class MobileLinkView(APIView):
    """The address a phone on the same Wi-Fi can open (start.py with FINANCE_LAN=1)."""
    permission_classes = FINANCE_PERMISSIONS

    def get(self, request):
        import os
        url = os.environ.get('FINANCE_LAN_URL', '')
        return Response({'lan_url': url, 'qr': gsp.qr_png(url) if url else None,
                         'public_url': os.environ.get('FINANCE_PUBLIC_URL', '')})

