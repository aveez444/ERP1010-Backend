from datetime import date

from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import TenantUser
from apps.hr.models import Employee
from apps.stock.models import StockBalance, WarehouseKind
from core.viewsets import TenantModelViewSet

from apps.products.models import Product

from . import planning, services
from .models import OpMode, ProductionLog, WOOperation, WOStatus, WorkOrder
from .serializers import (LogCreateSerializer, MoveInput, MovementSerializer, ProductionLogSerializer, ReceiptSerializer,
                          ReceiveInput, SendJobWorkInput, SetOperationInput, WorkOrderListSerializer, WorkOrderSerializer)


def _is_manager(request):
    return request.user.is_superuser or TenantUser.objects.filter(user=request.user, tenant=request.tenant, role='manager').exists()


def _require_manager(request):
    if not _is_manager(request):
        raise PermissionDenied("Only managers can do this.")


def _err(e):
    return ValidationError({'detail': str(e)})


def _date(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise ValidationError({'detail': f"Bad date: {s}"})


class WorkOrderViewSet(TenantModelViewSet):
    queryset = WorkOrder.objects.select_related('item', 'item__unit', 'bom', 'parent', 'issue_from', 'output_to',
                                                'created_by', 'released_by')
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        return WorkOrderListSerializer if self.action == 'list' else WorkOrderSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if self.action == 'list':
            qs = qs.prefetch_related('operations')
        else:
            qs = qs.prefetch_related('materials__item__unit', 'operations__process_type', 'operations__work_centre',
                                     'operations__vendor', 'operations__job_work_orders__vendor')
        if p.get('status'):
            qs = qs.filter(status__in=p['status'].split(','))
        if p.get('item'):
            qs = qs.filter(item_id=p['item'])
        if p.get('late') == 'true':
            qs = qs.filter(planned_end__lt=timezone.localdate(), status__in=[WOStatus.RELEASED, WOStatus.IN_PROGRESS])
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(wo_number__icontains=s) | Q(item__part_no__icontains=s) | Q(item__name__icontains=s)
                           | Q(sales_order_ref__icontains=s))
        return qs.order_by('-created_at')

    def create(self, request):
        _require_manager(request)
        s = WorkOrderSerializer(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        d = dict(s.validated_data)
        item, qty = d.pop('item'), d.pop('quantity')
        try:
            wo = services.create_work_order(request.tenant, item, qty, request.user, **d)
        except services.ProductionError as e:
            raise _err(e)
        return Response(WorkOrderSerializer(self.get_queryset().get(pk=wo.pk), context={'request': request}).data, status=201)

    def update(self, request, *args, **kwargs):
        _require_manager(request)
        wo = self.get_object()
        if wo.status not in (WOStatus.DRAFT, WOStatus.RELEASED, WOStatus.IN_PROGRESS):
            raise ValidationError({'detail': f"{wo.wo_number} is {wo.get_status_display().lower()}."})
        data = request.data
        if 'item_id' in data and str(data['item_id']) != str(wo.item_id):
            raise ValidationError({'item_id': "The item cannot change; cancel and create a new work order."})
        if 'quantity' in data and str(data['quantity']) != str(wo.quantity):
            try:
                services.resize_draft(wo, data['quantity'])
            except services.ProductionError as e:
                raise _err(e)
        s = WorkOrderSerializer(wo, data={k: v for k, v in data.items() if k not in ('quantity', 'item_id')},
                                partial=True, context={'request': request})
        s.is_valid(raise_exception=True)
        s.save()
        return Response(WorkOrderSerializer(self.get_queryset().get(pk=wo.pk), context={'request': request}).data)

    def destroy(self, request, *args, **kwargs):
        _require_manager(request)
        wo = self.get_object()
        if wo.status != WOStatus.DRAFT:
            raise ValidationError({'detail': "Only drafts can be deleted; cancel or close the work order instead."})
        wo.delete()
        return Response(status=204)

    def _done(self, request, wo):
        return Response(WorkOrderSerializer(self.get_queryset().get(pk=wo.pk), context={'request': request}).data)

    def _run(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except services.ProductionError as e:
            raise _err(e)

    @action(detail=True, methods=['post'])
    def release(self, request, pk=None):
        _require_manager(request)
        return self._done(request, self._run(services.release, self.get_object(), request.user))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        _require_manager(request)
        return self._done(request, self._run(services.cancel, self.get_object()))

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        """Body: {"write_off": true} to write off material left in WIP. Without it, leftovers are listed (400)."""
        _require_manager(request)
        try:
            wo = services.close_work_order(self.get_object(), request.user, write_off=bool(request.data.get('write_off')))
        except services.LeftoverMaterial as e:
            raise ValidationError({'detail': str(e), 'leftovers': services._jsonable(e.rows)})
        except services.ProductionError as e:
            raise _err(e)
        return self._done(request, wo)

    @action(detail=True, methods=['get'])
    def leftovers(self, request, pk=None):
        return Response(services._jsonable(services.leftovers(self.get_object())))

    @action(detail=True, methods=['get'])
    def shortage(self, request, pk=None):
        return Response(services.shortage(self.get_object()))

    @action(detail=True, methods=['post'], url_path='create-children')
    def create_children(self, request, pk=None):
        _require_manager(request)
        made = self._run(services.create_child_orders, self.get_object(), request.user)
        return Response({'created': [{'id': str(w.pk), 'wo_number': w.wo_number, 'part_no': w.item.part_no,
                                      'quantity': w.quantity} for w in made]})

    @action(detail=True, methods=['post'], url_path='set-operation')
    def set_operation(self, request, pk=None):
        _require_manager(request)
        wo = self.get_object()
        s = SetOperationInput(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        d = dict(s.validated_data)
        op = d.pop('operation')
        if op.work_order_id != wo.pk:
            raise ValidationError({'operation': "Not a step of this order."})
        self._run(services.set_operation, op, **d)
        return self._done(request, wo)

    @action(detail=True, methods=['get'], url_path='issue-plan')
    def issue_plan(self, request, pk=None):
        """Per material: batches on hand at the issue location, oldest first, with a suggested split."""
        wo = self.get_object()
        wh = request.query_params.get('warehouse') or (str(wo.issue_from_id) if wo.issue_from_id else None)
        out = []
        for m in wo.materials.select_related('item'):
            if not m.item.is_stockable:
                continue
            bals = (StockBalance.objects.filter(tenant=request.tenant, item=m.item, warehouse_id=wh, quantity__gt=0)
                    .select_related('batch').order_by('batch__received_on', 'batch__created_at'))
            left = m.to_issue
            rows = []
            for b in bals:
                take = min(left, b.quantity)
                left -= take
                rows.append({'batch': str(b.batch_id) if b.batch_id else None, 'batch_no': b.batch.batch_no if b.batch else '',
                             'heat_no': b.batch.heat_no if b.batch else '', 'available': b.quantity, 'suggested': take})
            out.append({'material': m.pk, 'part_no': m.item.part_no, 'name': m.item.name, 'tracking': m.item.tracking,
                        'to_issue': m.to_issue, 'short': max(left, 0), 'batches': rows})
        return Response(out)

    def _move(self, request, fn):
        wo = self.get_object()
        s = MoveInput(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        d = s.validated_data
        mv = self._run(fn, wo, d['lines'], warehouse=d.get('warehouse'), user=request.user, posted_on=d.get('posted_on'),
                       remarks=d.get('remarks', ''))
        return Response(MovementSerializer(mv).data, status=201)

    @action(detail=True, methods=['post'])
    def issue(self, request, pk=None):
        return self._move(request, services.issue_material)

    @action(detail=True, methods=['post'], url_path='return')
    def return_(self, request, pk=None):
        return self._move(request, services.return_material)

    @action(detail=True, methods=['post'])
    def receive(self, request, pk=None):
        wo = self.get_object()
        s = ReceiveInput(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        rc = self._run(services.receive_output, wo, s.validated_data, request.user)
        return Response(ReceiptSerializer(rc).data, status=201)

    @action(detail=True, methods=['post'], url_path='send-job-work')
    def send_job_work(self, request, pk=None):
        wo = self.get_object()
        s = SendJobWorkInput(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        d = dict(s.validated_data)
        op = d.pop('operation')
        if op.work_order_id != wo.pk:
            raise ValidationError({'operation': "Not a step of this order."})
        jwo = self._run(services.create_job_work_order, op, user=request.user, **d)
        return Response({'id': str(jwo.pk), 'jwo_number': jwo.jwo_number}, status=201)

    @action(detail=True, methods=['get'], url_path='cost-card')
    def cost_card(self, request, pk=None):
        wo = self.get_object()
        if wo.status == WOStatus.CLOSED and wo.cost_card:
            return Response(wo.cost_card)
        return Response(services._jsonable(services.cost_card(wo)))

    @action(detail=True, methods=['get'])
    def history(self, request, pk=None):
        wo = self.get_object()
        return Response({
            'movements': MovementSerializer(wo.material_movements.all(), many=True).data,
            'logs': ProductionLogSerializer(wo.logs.select_related('operation', 'operator', 'work_centre', 'created_by',
                                                                    'work_order__item'), many=True).data,
            'receipts': ReceiptSerializer(wo.receipts.select_related('warehouse', 'batch', 'created_by'), many=True).data,
        })


class ProductionLogViewSet(mixins.ListModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet):
    serializer_class = ProductionLogSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = ProductionLog.objects.filter(tenant=self.request.tenant).select_related(
            'operation', 'work_order__item', 'operator', 'work_centre', 'created_by')
        p = self.request.query_params
        if p.get('date'):
            qs = qs.filter(log_date=p['date'])
        if p.get('from'):
            qs = qs.filter(log_date__gte=p['from'])
        if p.get('to'):
            qs = qs.filter(log_date__lte=p['to'])
        if p.get('operator'):
            qs = qs.filter(operator_id=p['operator'])
        if p.get('work_centre'):
            qs = qs.filter(work_centre_id=p['work_centre'])
        if p.get('work_order'):
            qs = qs.filter(work_order_id=p['work_order'])
        if p.get('shift'):
            qs = qs.filter(shift=p['shift'])
        return qs.order_by('-log_date', '-created_at')

    def create(self, request):
        s = LogCreateSerializer(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        d = dict(s.validated_data)
        op = d.pop('operation')
        try:
            log = services.log_production(op, d, request.user)
        except services.ProductionError as e:
            raise _err(e)
        return Response(ProductionLogSerializer(log).data, status=201)

    def destroy(self, request, *args, **kwargs):
        log = self.get_object()
        if not (_is_manager(request) or log.created_by_id == request.user.id):
            raise PermissionDenied("Only the person who entered it or a manager can delete a shift log.")
        try:
            services.delete_log(log)
        except services.ProductionError as e:
            raise _err(e)
        return Response(status=204)


class OperatorsView(APIView):
    """Active employees, for choosing the operator on a shift log."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = Employee.objects.filter(tenant=request.tenant, status__in=['ACTIVE', 'ON_NOTICE']).select_related('department', 'designation')
        return Response([{'id': e.pk, 'code': e.employee_code, 'name': e.full_name,
                          'department': e.department.name if e.department_id else '',
                          'designation': e.designation.name if e.designation_id else ''}
                         for e in qs.order_by('first_name', 'last_name')])


class ShopFloorView(APIView):
    """In-house steps with work still to do, for the shift-log screen."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        ops = (WOOperation.objects.filter(work_order__tenant=request.tenant, mode=OpMode.IN_HOUSE,
                                          work_order__status__in=[WOStatus.RELEASED, WOStatus.IN_PROGRESS])
               .select_related('work_order__item', 'work_centre').order_by('work_order__planned_end', 'work_order__wo_number', 'sequence'))
        wc = request.query_params.get('work_centre')
        if wc:
            ops = ops.filter(work_centre_id=wc)
        out = []
        cache = {}
        for op in ops:
            wo = op.work_order
            if wo.pk not in cache:
                cache[wo.pk] = services.in_house_ops(wo)
            limit = services._op_limit(wo, next(o for o in cache[wo.pk] if o.pk == op.pk))
            ready = limit - op.good_qty - op.reject_qty
            if ready <= 0:
                continue
            out.append({'operation': op.pk, 'work_order': str(wo.pk), 'wo_number': wo.wo_number, 'part_no': wo.item.part_no,
                        'item_name': wo.item.name, 'priority': wo.priority, 'planned_end': wo.planned_end,
                        'sequence': op.sequence, 'name': op.name, 'work_centre': str(op.work_centre_id) if op.work_centre_id else None,
                        'work_centre_code': op.work_centre.code if op.work_centre_id else '',
                        'std_minutes_per_piece': op.std_minutes_per_piece, 'quantity': wo.quantity, 'done': op.good_qty,
                        'rejected': op.reject_qty, 'ready': ready})
        return Response(out)


class DashboardView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        t = request.tenant
        today = timezone.localdate()
        open_qs = WorkOrder.objects.filter(tenant=t, status__in=[WOStatus.RELEASED, WOStatus.IN_PROGRESS, WOStatus.COMPLETED])
        counts = {s: WorkOrder.objects.filter(tenant=t, status=s).count() for s in ('DRAFT', 'RELEASED', 'IN_PROGRESS', 'COMPLETED')}
        late = open_qs.filter(planned_end__lt=today).exclude(status=WOStatus.COMPLETED)
        logs_today = ProductionLog.objects.filter(tenant=t, log_date=today)
        agg = logs_today.aggregate(g=Sum('good_qty'), r=Sum('reject_qty'), m=Sum('minutes'))
        wip = StockBalance.objects.filter(tenant=t, warehouse__kind=WarehouseKind.WIP, quantity__gt=0).select_related('item')
        wip_value = sum((b.quantity * (b.item.average_cost or 0) for b in wip), 0)
        recent = WorkOrder.objects.filter(tenant=t, status=WOStatus.CLOSED).order_by('-closed_at')[:8]
        closed = []
        for w in recent:
            c = w.cost_card or {}
            tot = next((x for x in c.get('summary', []) if x.get('head') == 'Total'), {})
            closed.append({'id': str(w.pk), 'wo_number': w.wo_number, 'part_no': w.item.part_no, 'good': w.completed_qty,
                           'quantity': w.quantity, 'standard': tot.get('standard'), 'actual': tot.get('actual'),
                           'variance': tot.get('variance'), 'per_piece': c.get('per_piece')})
        by_wc = {}
        for l in logs_today.select_related('work_centre'):
            k = l.work_centre.code if l.work_centre_id else '—'
            r = by_wc.setdefault(k, {'work_centre': k, 'good': 0, 'rejected': 0, 'minutes': 0})
            r['good'] += l.good_qty
            r['rejected'] += l.reject_qty
            r['minutes'] += l.minutes
        return Response({
            'counts': counts, 'late': WorkOrderListSerializer(late.prefetch_related('operations')[:20], many=True).data,
            'late_count': late.count(), 'today': {'good': agg['g'] or 0, 'rejected': agg['r'] or 0, 'minutes': agg['m'] or 0,
                                                  'by_work_centre': list(by_wc.values())},
            'wip_value': round(wip_value, 2), 'recently_closed': closed,
        })


class MRPView(APIView):
    """GET: run MRP now (nothing stored). POST {lines: [{item, quantity, need_date, order_by, sales_ref}]}: create
    draft work orders (make) and one purchase indent (buy). Managers only for POST."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(services._jsonable(planning.run_mrp(request.tenant)))

    def post(self, request):
        _require_manager(request)
        raw = request.data.get('lines') or []
        if not raw:
            raise ValidationError({'detail': "Choose the lines to convert."})
        ids = [l.get('item') for l in raw]
        items = {str(p.pk): p for p in Product.objects.filter(tenant=request.tenant, pk__in=ids).select_related('unit')}
        lines = []
        for l in raw:
            item = items.get(str(l.get('item')))
            if not item:
                raise ValidationError({'detail': f"Unknown item {l.get('item')}."})
            lines.append({'item': item, 'quantity': l.get('quantity'), 'need_date': _date(l.get('need_date')),
                          'order_by': _date(l.get('order_by')), 'sales_ref': (l.get('sales_ref') or '')[:80]})
        try:
            out = planning.convert(request.tenant, lines, request.user)
        except (planning.PlanningError, services.ProductionError) as e:
            raise _err(e)
        return Response(services._jsonable(out), status=201)


class CapacityView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            weeks = min(max(int(request.query_params.get('weeks', 6)), 1), 26)
        except ValueError:
            weeks = 6
        return Response(services._jsonable(planning.capacity_load(request.tenant, weeks)))


class YieldReportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        p = request.query_params
        return Response(services._jsonable(services.material_yield(request.tenant, _date(p.get('from')), _date(p.get('to')),
                                                                   p.get('item') or None)))
