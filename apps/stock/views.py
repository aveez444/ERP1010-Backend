from decimal import Decimal

from django.db.models import Q, Sum
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.engineering.permissions import ReadMemberWriteManager
from apps.products.models import Product
from core.viewsets import TenantModelViewSet
from . import services
from .models import Batch, StockBalance, StockDocument, StockMovement, Warehouse, WarehouseKind
from .serializers import (BatchSerializer, StockBalanceSerializer, StockDocumentSerializer, StockMovementSerializer,
                          WarehouseSerializer)


class WarehouseViewSet(TenantModelViewSet):
    queryset = Warehouse.objects.select_related('vendor')
    serializer_class = WarehouseSerializer
    permission_classes = [ReadMemberWriteManager]
    pagination_class = None

    def get_queryset(self):
        # Make sure the basic locations exist for a new company.
        for kind in (WarehouseKind.STORES, WarehouseKind.FINISHED, WarehouseKind.QUARANTINE, WarehouseKind.REJECTED):
            services.default_warehouse(self.request.tenant, kind)
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get('kind'):
            qs = qs.filter(kind__in=p['kind'].split(','))
        if p.get('active') == 'true':
            qs = qs.filter(is_active=True)
        return qs

    def perform_destroy(self, instance):
        if instance.movements.exists():
            raise ValidationError("This location has stock history. Mark it inactive instead.")
        instance.delete()


class BatchViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """Batches / heat numbers. Created by GRNs, production and stock entries; only heat no., MTC and remarks are editable."""
    queryset = Batch.objects.select_related('item', 'supplier')
    serializer_class = BatchSerializer
    permission_classes = [ReadMemberWriteManager]

    def get_queryset(self):
        qs = super().get_queryset().filter(tenant=self.request.tenant).annotate(on_hand=Sum('balances__quantity'))
        p = self.request.query_params
        if p.get('item'):
            qs = qs.filter(item_id=p['item'])
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(batch_no__icontains=s) | Q(heat_no__icontains=s) | Q(item__part_no__icontains=s))
        if p.get('in_stock') == 'true':
            qs = qs.filter(on_hand__gt=0)
        return qs.order_by('-created_at')

    @action(detail=True, methods=['get'])
    def trace(self, request, pk=None):
        """Where a batch came from (parent batches, down to foundry heats) and what it went into."""
        batch = self.get_object()

        def node(b, direction, depth=0):
            nxt = b.parents.all() if direction == 'up' else b.children.all()
            return {'id': str(b.id), 'batch_no': b.batch_no, 'heat_no': b.heat_no, 'part_no': b.item.part_no,
                    'item_name': b.item.name, 'source': b.source,
                    'links': [node(x, direction, depth + 1) for x in nxt.select_related('item')] if depth < 6 else []}

        movements = StockMovement.objects.filter(tenant=request.tenant, batch=batch).select_related('item', 'warehouse', 'batch')[:200]
        return Response({'made_from': node(batch, 'up'), 'used_in': node(batch, 'down'),
                         'movements': StockMovementSerializer(movements, many=True).data})


class StockBalanceViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """Current stock lines (item × location × batch). ?item= ?warehouse= ?kind= ?search= ?include_zero=true"""
    serializer_class = StockBalanceSerializer
    permission_classes = [ReadMemberWriteManager]

    def get_queryset(self):
        qs = StockBalance.objects.filter(tenant=self.request.tenant).select_related('item', 'item__unit', 'warehouse', 'batch')
        p = self.request.query_params
        if p.get('include_zero') != 'true':
            qs = qs.exclude(quantity=0)
        if p.get('item'):
            qs = qs.filter(item_id=p['item'])
        if p.get('warehouse'):
            qs = qs.filter(warehouse_id=p['warehouse'])
        if p.get('kind'):
            qs = qs.filter(warehouse__kind__in=p['kind'].split(','))
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(item__part_no__icontains=s) | Q(item__name__icontains=s) | Q(batch__batch_no__icontains=s)
                           | Q(batch__heat_no__icontains=s))
        return qs.order_by('item__part_no', 'warehouse__code', 'batch__batch_no')


class StockSummaryView(APIView):
    """GET /api/stock/summary/ — one row per item: total on hand, at job workers, value, below reorder level."""
    permission_classes = [ReadMemberWriteManager]
    queryset = StockBalance.objects.all()

    def get(self, request):
        p = request.query_params
        items = Product.objects.filter(tenant=request.tenant, is_stockable=True, is_active=True).select_related('unit')
        if p.get('item_type'):
            items = items.filter(item_type__in=p['item_type'].split(','))
        if p.get('search'):
            items = items.filter(Q(part_no__icontains=p['search']) | Q(name__icontains=p['search']))
        totals = {r['item']: r for r in StockBalance.objects.filter(tenant=request.tenant).values('item').annotate(
            on_hand=Sum('quantity'),
            at_job_workers=Sum('quantity', filter=Q(warehouse__kind=WarehouseKind.JOB_WORKER)),
            in_quarantine=Sum('quantity', filter=Q(warehouse__kind=WarehouseKind.QUARANTINE)),
        )}
        rows = []
        for it in items.order_by('part_no'):
            t = totals.get(it.id, {})
            on_hand = t.get('on_hand') or Decimal(0)
            if p.get('in_stock') == 'true' and on_hand <= 0:
                continue
            low = it.min_stock_level is not None and on_hand < it.min_stock_level
            if p.get('below_reorder') == 'true' and not low:
                continue
            rows.append({
                'item_id': str(it.id), 'part_no': it.part_no, 'name': it.name, 'item_type': it.item_type,
                'unit': it.unit.symbol if it.unit_id else '', 'on_hand': str(on_hand),
                'at_job_workers': str(t.get('at_job_workers') or 0), 'in_quarantine': str(t.get('in_quarantine') or 0),
                'average_cost': str(it.average_cost), 'value': str((on_hand * it.average_cost).quantize(Decimal('0.01'))),
                'reorder_level': str(it.min_stock_level) if it.min_stock_level is not None else None,
                'below_reorder': low,
            })
        total_value = sum(Decimal(r['value']) for r in rows)
        return Response({'count': len(rows), 'total_value': str(total_value), 'results': rows})


class StockMovementViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    """The stock ledger. ?item= ?warehouse= ?batch= ?type= ?reference_type= ?reference_id= ?from=YYYY-MM-DD ?to="""
    serializer_class = StockMovementSerializer
    permission_classes = [ReadMemberWriteManager]

    def get_queryset(self):
        qs = StockMovement.objects.filter(tenant=self.request.tenant).select_related('item', 'warehouse', 'batch', 'created_by')
        p = self.request.query_params
        for key, field in (('item', 'item_id'), ('warehouse', 'warehouse_id'), ('batch', 'batch_id'),
                           ('reference_type', 'reference_type'), ('reference_id', 'reference_id')):
            if p.get(key):
                qs = qs.filter(**{field: p[key]})
        if p.get('type'):
            qs = qs.filter(movement_type__in=p['type'].split(','))
        if p.get('from'):
            qs = qs.filter(posted_at__date__gte=p['from'])
        if p.get('to'):
            qs = qs.filter(posted_at__date__lte=p['to'])
        return qs


class StockDocumentViewSet(mixins.CreateModelMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                           viewsets.GenericViewSet):
    """Opening stock, adjustments and transfers. Posted when created; cannot be edited or deleted (post a reversing entry)."""
    serializer_class = StockDocumentSerializer
    permission_classes = [ReadMemberWriteManager]
    queryset = StockDocument.objects.all()

    def get_queryset(self):
        qs = StockDocument.objects.filter(tenant=self.request.tenant).select_related(
            'from_warehouse', 'to_warehouse', 'created_by').prefetch_related('lines__item', 'lines__batch')
        if self.request.query_params.get('doc_type'):
            qs = qs.filter(doc_type=self.request.query_params['doc_type'])
        return qs

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)
