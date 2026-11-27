from datetime import date

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import TenantUser
from apps.engineering.models import BOM, BOMStatus, OperationMode
from apps.engineering.permissions import ReadMemberWriteManager
from apps.purchase.models import VendorInvoice
from apps.purchase import services as purchase_services
from core.viewsets import TenantModelViewSet

from . import itc04, services
from .models import (ChallanLine, ChallanStatus, JobWorkChallan, JobWorkOrder, JobWorkReceipt, JobWorkSettings,
                     JWOStatus)
from .serializers import (ChallanCreateSerializer, ChallanLineSerializer, JobWorkChallanSerializer,
                          JobWorkOrderSerializer, JobWorkReceiptSerializer, JobWorkSettingsSerializer,
                          ReceiptCreateSerializer)


def _is_manager(request):
    if request.user.is_superuser:
        return True
    return TenantUser.objects.filter(user=request.user, tenant=request.tenant, role='manager').exists()


def _require_manager(request):
    if not _is_manager(request):
        raise PermissionDenied("Only managers can do this.")


def _err(e):
    return ValidationError({'detail': str(e)})


def _parse_date(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise ValidationError({'detail': f"Bad date: {s}"})


class SettingsView(APIView):
    permission_classes = [ReadMemberWriteManager]

    def get(self, request):
        return Response(JobWorkSettingsSerializer(JobWorkSettings.for_tenant(request.tenant)).data)

    def patch(self, request):
        _require_manager(request)
        s = JobWorkSettingsSerializer(JobWorkSettings.for_tenant(request.tenant), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data)


# ───────────────────────────── orders
class JobWorkOrderViewSet(TenantModelViewSet):
    queryset = JobWorkOrder.objects.select_related('vendor', 'process_type', 'input_item', 'output_item', 'created_by')
    serializer_class = JobWorkOrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status__in=p['status'].split(','))
        if p.get('vendor'):
            qs = qs.filter(vendor_id=p['vendor'])
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(jwo_number__icontains=s) | Q(vendor__name__icontains=s) | Q(input_item__part_no__icontains=s)
                           | Q(output_item__part_no__icontains=s) | Q(work_order_ref__icontains=s))
        return qs.order_by('-created_at')

    def perform_create(self, serializer):
        tenant = self.request.tenant
        with transaction.atomic():
            serializer.save(tenant=tenant, jwo_number=services.next_jwo_number(tenant), created_by=self.request.user)

    def perform_update(self, serializer):
        if serializer.instance.status != JWOStatus.OPEN:
            raise ValidationError({'detail': "Only open orders can be edited."})
        serializer.save()

    def perform_destroy(self, instance):
        if instance.challans.exists():
            raise ValidationError({'detail': "Goods have been sent on this order. Cancel or close it instead."})
        instance.delete()

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        try:
            o = services.close_order(self.get_object())
        except services.JobWorkError as e:
            raise _err(e)
        return Response(self.get_serializer(o).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require_manager(request)
        try:
            o = services.cancel_order(self.get_object())
        except services.JobWorkError as e:
            raise _err(e)
        return Response(self.get_serializer(o).data)

    @action(detail=True, methods=['get'], url_path='pending-lines')
    def pending_lines(self, request, pk=None):
        """Challan lines of this order still (partly) with the job worker — the rows of a receipt."""
        o = self.get_object()
        lines = (ChallanLine.objects.filter(challan__order=o, challan__status__in=[ChallanStatus.OPEN, ChallanStatus.PARTIAL])
                 .select_related('challan', 'item', 'item__unit', 'batch').order_by('challan__challan_date', 'id'))
        out = []
        for l in lines:
            if l.pending <= 0:
                continue
            d = ChallanLineSerializer(l).data
            d.update({'challan_id': str(l.challan_id), 'challan_number': l.challan.challan_number,
                      'challan_date': l.challan.challan_date, 'days_out': l.challan.days_out})
            out.append(d)
        return Response(out)

    @action(detail=True, methods=['get'])
    def history(self, request, pk=None):
        o = self.get_object()
        ctx = {'request': request, 'jw_settings': JobWorkSettings.for_tenant(request.tenant)}
        challans = o.challans.select_related('vendor', 'from_warehouse', 'to_warehouse', 'order__process_type').prefetch_related('lines__item', 'lines__batch')
        receipts = o.receipts.select_related('vendor', 'to_warehouse', 'bill', 'order__output_item').prefetch_related(
            'lines__challan_line__challan', 'lines__challan_line__item', 'lines__output_batch', 'lines__debit_note')
        return Response({'challans': JobWorkChallanSerializer(challans, many=True, context=ctx).data,
                         'receipts': JobWorkReceiptSerializer(receipts, many=True, context=ctx).data})

    @action(detail=False, methods=['get'])
    def suggest(self, request):
        """
        Outside-process steps (JOB_WORK / EITHER) of active BOMs, each with the default job worker, rate and
        the item that goes out — to prefill a new order. ?output_item=<id> limits it to one item.
        """
        boms = (BOM.objects.filter(tenant=request.tenant, status=BOMStatus.ACTIVE,
                                   operations__mode__in=[OperationMode.JOB_WORK, OperationMode.EITHER])
                .select_related('item').prefetch_related('lines__component', 'operations__process_type',
                                                         'operations__default_vendor').distinct())
        if request.query_params.get('output_item'):
            boms = boms.filter(item_id=request.query_params['output_item'])
        same_item_codes = {'PAINTING', 'PLATING', 'LASER_MARKING', 'HEAT_TREATMENT', 'PACKING', 'TESTING'}
        out = []
        for bom in boms.order_by('item__part_no'):
            item = bom.item
            comps = [l for l in bom.lines.all() if l.component.is_stockable]
            main = max(comps, key=lambda l: l.quantity, default=None)
            for op in sorted(bom.operations.all(), key=lambda o: o.sequence):
                if op.mode not in (OperationMode.JOB_WORK, OperationMode.EITHER):
                    continue
                # Finishing processes work on the item itself (painting a finished trap); conversion processes
                # (machining) turn the main component (casting) into this item.
                on_item = (op.process_type and op.process_type.code in same_item_codes) or main is None
                src = None if on_item else main
                out.append({
                    'bom_operation_id': op.pk, 'bom_revision': bom.revision, 'sequence': op.sequence, 'name': op.name,
                    'mode': op.mode, 'process_type_id': str(op.process_type_id) if op.process_type_id else None,
                    'process_name': op.process_type.name if op.process_type else '',
                    'vendor_id': str(op.default_vendor_id) if op.default_vendor_id else None,
                    'vendor_name': op.default_vendor.name if op.default_vendor_id else '',
                    'rate': op.job_work_rate,
                    'input_item_id': str(src.component_id) if src else str(item.pk),
                    'input_part_no': src.component.part_no if src else item.part_no,
                    'input_name': src.component.name if src else item.name,
                    'input_per_piece': (src.quantity / bom.quantity) if src and bom.quantity else 1,
                    'output_item_id': str(item.pk), 'output_part_no': item.part_no, 'output_name': item.name,
                })
        return Response(out)


# ───────────────────────────── challans
class JobWorkChallanViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    queryset = JobWorkChallan.objects.select_related('vendor', 'order', 'order__process_type', 'from_warehouse',
                                                     'to_warehouse').prefetch_related('lines__item__unit', 'lines__batch')
    serializer_class = JobWorkChallanSerializer
    permission_classes = [IsAuthenticated]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if getattr(self.request, 'tenant', None) is not None:
            ctx['jw_settings'] = JobWorkSettings.for_tenant(self.request.tenant)
        return ctx

    def get_queryset(self):
        qs = super().get_queryset().filter(tenant=self.request.tenant)
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status__in=p['status'].split(','))
        if p.get('vendor'):
            qs = qs.filter(vendor_id=p['vendor'])
        if p.get('order'):
            qs = qs.filter(order_id=p['order'])
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(challan_number__icontains=s) | Q(vendor__name__icontains=s) | Q(order__jwo_number__icontains=s)
                           | Q(lines__item__part_no__icontains=s) | Q(lines__batch__heat_no__icontains=s)).distinct()
        return qs.order_by('-challan_date', '-created_at')

    def create(self, request):
        s = ChallanCreateSerializer(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        data = dict(s.validated_data)
        order = data.pop('order')
        try:
            ch = services.create_challan(order, data, request.user)
        except services.JobWorkError as e:
            raise _err(e)
        return Response(self.get_serializer(self.get_queryset().get(pk=ch.pk)).data, status=201)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require_manager(request)
        try:
            services.cancel_challan(self.get_object(), request.user)
        except services.JobWorkError as e:
            raise _err(e)
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)

    @action(detail=True, methods=['get'], url_path='print')
    def print_data(self, request, pk=None):
        """Everything a delivery challan (Rule 55) needs: consignor, consignee, goods, value, transport."""
        ch = self.get_object()
        t = request.tenant
        v = ch.vendor
        gstin, state_code, state = itc04.vendor_gst(v)
        addr = v.addresses.first()
        addr_text = ''
        if addr is not None:
            parts = [getattr(addr, f, '') for f in ('line1', 'line2', 'city', 'state', 'pincode')]
            addr_text = ', '.join(p for p in parts if p)
        t_gstin = (t.gstin or '').strip().upper()
        lines = []
        for l in ch.lines.all():
            lines.append({'part_no': l.item.part_no, 'name': l.item.name, 'hsn': l.hsn_code or l.item.hsn_code or '',
                          'batch_no': l.batch.batch_no if l.batch else '', 'heat_no': l.batch.heat_no if l.batch else '',
                          'uqc': itc04.uqc(l.item), 'quantity': l.quantity, 'rate': l.rate, 'value': l.value})
        return Response({
            'challan': self.get_serializer(ch).data,
            'consignor': {'name': t.company_name, 'gstin': t_gstin, 'address': t.company_address or '',
                          'state_code': t_gstin[:2] if t_gstin[:2].isdigit() else ''},
            'consignee': {'name': v.name, 'gstin': gstin, 'address': addr_text, 'state': state, 'state_code': state_code},
            'order': {'jwo_number': ch.order.jwo_number, 'process': ch.order.process_type.name if ch.order.process_type else '',
                      'output_part_no': ch.order.output_item.part_no, 'output_name': ch.order.output_item.name,
                      'instructions': ch.order.instructions},
            'lines': lines,
            'interstate': bool(t_gstin[:2] and state_code and t_gstin[:2] != state_code),
        })


# ───────────────────────────── receipts
class JobWorkReceiptViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    queryset = JobWorkReceipt.objects.select_related('vendor', 'order', 'order__output_item', 'to_warehouse', 'bill').prefetch_related(
        'lines__challan_line__challan', 'lines__challan_line__item', 'lines__challan_line__batch', 'lines__output_batch',
        'lines__debit_note')
    serializer_class = JobWorkReceiptSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset().filter(tenant=self.request.tenant)
        p = self.request.query_params
        if p.get('vendor'):
            qs = qs.filter(vendor_id=p['vendor'])
        if p.get('order'):
            qs = qs.filter(order_id=p['order'])
        if p.get('unbilled') == 'true':
            qs = qs.filter(bill__isnull=True, charge_amount__gt=0)
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(receipt_number__icontains=s) | Q(vendor__name__icontains=s) | Q(order__jwo_number__icontains=s)
                           | Q(vendor_challan_number__icontains=s))
        return qs.order_by('-receipt_date', '-created_at')

    def create(self, request):
        s = ReceiptCreateSerializer(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        data = dict(s.validated_data)
        order = data.pop('order')
        try:
            r = services.create_receipt(order, data, request.user)
        except services.JobWorkError as e:
            raise _err(e)
        return Response(self.get_serializer(self.get_queryset().get(pk=r.pk)).data, status=201)


class JobWorkBillView(APIView):
    """
    POST {vendor, invoice_number, invoice_date, amount?, tax_amount?, receipts: [ids]}
    Records the job worker's bill against the receipts it covers and checks it (good pieces × rate).
    amount / tax_amount default to the expected figures; enter the bill's own figures to check them.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from decimal import Decimal, InvalidOperation
        from apps.vendors.models import Vendor
        d = request.data
        vendor = Vendor.objects.filter(tenant=request.tenant, pk=d.get('vendor')).first()
        if not vendor:
            raise ValidationError({'vendor': "Choose the job worker."})
        if not (d.get('invoice_number') or '').strip():
            raise ValidationError({'invoice_number': "Enter the bill number."})
        ids = d.get('receipts') or []
        receipts = list(JobWorkReceipt.objects.filter(tenant=request.tenant, pk__in=ids, vendor=vendor))
        if not receipts or len(receipts) != len(set(ids)):
            raise ValidationError({'receipts': "Choose this job worker's receipts."})
        if any(r.bill_id for r in receipts):
            raise ValidationError({'receipts': "Some receipts are already billed."})
        exp_c = sum((r.charge_amount for r in receipts), Decimal(0))
        exp_t = sum((r.tax_amount for r in receipts), Decimal(0))
        try:
            amount = Decimal(str(d['amount'])) if d.get('amount') not in (None, '') else exp_c
            tax = Decimal(str(d['tax_amount'])) if d.get('tax_amount') not in (None, '') else exp_t
        except InvalidOperation:
            raise ValidationError({'amount': "Enter a number."})
        with transaction.atomic():
            inv = VendorInvoice.objects.create(
                tenant=request.tenant, vendor=vendor, invoice_number=d['invoice_number'].strip(),
                invoice_date=_parse_date(d.get('invoice_date')) or timezone.localdate(),
                amount=amount, tax_amount=tax, total_amount=amount + tax)
            JobWorkReceipt.objects.filter(pk__in=[r.pk for r in receipts]).update(bill=inv)
            result = purchase_services.three_way_match(inv)
        return Response({'invoice_id': str(inv.pk), 'invoice_number': inv.invoice_number, **result}, status=201)


# ───────────────────────────── reports
class DashboardView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        t = request.tenant
        services.send_ageing_alerts(t)        # cheap; also run by the daily command
        rows = services.open_challan_rows(t)
        st = JobWorkSettings.for_tenant(t)
        counts = {k: 0 for k in ('ok', 'due', 'warning', 'overdue')}
        for r in rows:
            counts[r['level']] += 1
        at_jw = services.stock_at_job_workers(t)
        unbilled = JobWorkReceipt.objects.filter(tenant=t, bill__isnull=True, charge_amount__gt=0)
        return Response({
            'settings': JobWorkSettingsSerializer(st).data,
            'open_orders': JobWorkOrder.objects.filter(tenant=t, status=JWOStatus.OPEN).count(),
            'open_challans': len({r['challan_id'] for r in rows}),
            'value_at_job_workers': sum((r['value'] for r in at_jw), 0),
            'level_counts': counts,
            'at_job_workers': at_jw,
            'ageing': rows[:50],
            'unbilled_receipts': unbilled.count(),
            'unbilled_amount': sum((r.charge_amount for r in unbilled), 0),
            'process_loss': services.process_loss(t)[:20],
        })


class AgeingView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = services.open_challan_rows(request.tenant, vendor=request.query_params.get('vendor') or None)
        lv = request.query_params.get('level')
        if lv:
            rows = [r for r in rows if r['level'] in lv.split(',')]
        return Response(rows)


class ProcessLossView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        p = request.query_params
        return Response(services.process_loss(request.tenant, _parse_date(p.get('from')), _parse_date(p.get('to'))))


class ITC04View(APIView):
    """GET ?fy=2026&period=2026-H1 → summary + rows. Add &format=xlsx to download the working file."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        t = request.tenant
        st = JobWorkSettings.for_tenant(t)
        today = timezone.localdate()
        fy_now = today.year if today.month >= 4 else today.year - 1
        try:
            fy = int(request.query_params.get('fy') or fy_now)
        except ValueError:
            raise ValidationError({'detail': "Bad financial year."})
        plist = itc04.periods(fy, st.itc04_frequency)
        key = request.query_params.get('period')
        period = next((p for p in plist if p['key'] == key), None)
        if period is None:   # latest period that has started
            started = [p for p in plist if p['from'] <= today] or plist[:1]
            period = started[-1]
        if request.query_params.get('export') == 'xlsx':
            content, _ = itc04.build_workbook(t, period['from'], period['to'], period['label'])
            resp = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            resp['Content-Disposition'] = f'attachment; filename="ITC04_{period["key"]}.xlsx"'
            return resp
        data = itc04.summary(t, period['from'], period['to'])
        return Response({'frequency': st.itc04_frequency, 'fy': fy, 'fy_options': list(range(fy_now - 3, fy_now + 1)),
                         'periods': plist, 'period': period, **data})
