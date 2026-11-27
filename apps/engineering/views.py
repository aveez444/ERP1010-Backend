from django.db.models import Count, ProtectedError, Q
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.viewsets import TenantModelViewSet
from apps.products.models import Product
from .models import BOM, BOMLine, BOMStatus, ManufacturingSettings, ProcessType, WorkCentre
from .permissions import ReadMemberWriteManager
from .serializers import (BOMListSerializer, BOMSerializer, ManufacturingSettingsSerializer,
                          ProcessTypeSerializer, WorkCentreSerializer)
from . import services


def _bom_error_response(exc):
    msg = exc.args[0] if exc.args else str(exc)
    return Response({'detail': msg if isinstance(msg, str) else 'This BOM cannot be activated.',
                     'problems': msg if isinstance(msg, list) else [msg]},
                    status=status.HTTP_400_BAD_REQUEST)


class ManufacturingSettingsView(APIView):
    """GET/PATCH /api/engineering/settings/ — overhead % for the company."""
    permission_classes = [ReadMemberWriteManager]
    queryset = ManufacturingSettings.objects.all()

    def get(self, request):
        return Response(ManufacturingSettingsSerializer(ManufacturingSettings.for_tenant(request.tenant)).data)

    def patch(self, request):
        obj = ManufacturingSettings.for_tenant(request.tenant)
        ser = ManufacturingSettingsSerializer(obj, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        changed = services.roll_up(request.tenant)   # overhead changes every standard cost
        return Response({**ser.data, 'items_recosted': len(changed)})


class ProcessTypeViewSet(TenantModelViewSet):
    queryset = ProcessType.objects.all()
    serializer_class = ProcessTypeSerializer
    permission_classes = [ReadMemberWriteManager]
    pagination_class = None

    def get_queryset(self):
        ProcessType.ensure_defaults(self.request.tenant)
        qs = super().get_queryset()
        if self.request.query_params.get('active') == 'true':
            qs = qs.filter(is_active=True)
        return qs

    def perform_destroy(self, instance):
        if instance.operations.exists():
            raise ValidationError("This process type is used in routings. Mark it inactive instead.")
        instance.delete()


class WorkCentreViewSet(TenantModelViewSet):
    queryset = WorkCentre.objects.all()
    serializer_class = WorkCentreSerializer
    permission_classes = [ReadMemberWriteManager]
    pagination_class = None

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get('active') == 'true':
            qs = qs.filter(is_active=True)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(Q(code__icontains=search) | Q(name__icontains=search))
        return qs

    def perform_update(self, serializer):
        old_rate = serializer.instance.hourly_rate
        wc = serializer.save()
        if wc.hourly_rate != old_rate:
            # Re-cost every item whose active routing uses this work centre, and their parents.
            item_ids = set(BOM.objects.filter(tenant=wc.tenant, status=BOMStatus.ACTIVE, operations__work_centre=wc)
                           .values_list('item_id', flat=True))
            for item in Product.objects.filter(id__in=item_ids):
                services.roll_up_item_and_parents(item)

    def perform_destroy(self, instance):
        try:
            instance.delete()
        except ProtectedError:
            raise ValidationError("This work centre is used in routings. Mark it inactive instead.")


class BOMViewSet(TenantModelViewSet):
    """
    /api/engineering/boms/                 list (?item=, ?status=, ?search=) / create a draft
    /api/engineering/boms/{id}/            read / update (draft only) / delete (draft only)
    /api/engineering/boms/{id}/activate/   make it the item's active BOM, re-cost item and parents
    /api/engineering/boms/{id}/new_revision/  copy into a new draft revision of the same item
    /api/engineering/boms/{id}/copy_to/    {"item_id": ...} copy into a new draft BOM of another item
    /api/engineering/boms/{id}/cost/       standard cost breakdown per piece
    /api/engineering/boms/{id}/check/      problems that would stop activation
    """
    queryset = BOM.objects.select_related('item', 'item__unit', 'created_by', 'activated_by')
    permission_classes = [ReadMemberWriteManager]

    def get_serializer_class(self):
        return BOMListSerializer if self.action == 'list' else BOMSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action == 'list':
            qs = qs.annotate(line_count=Count('lines', distinct=True), operation_count=Count('operations', distinct=True)
                             ).order_by('item__part_no', '-revision')
        else:
            qs = qs.prefetch_related('lines__component__unit', 'operations__work_centre',
                                     'operations__process_type', 'operations__default_vendor')
        p = self.request.query_params
        if p.get('item'):
            qs = qs.filter(item_id=p['item'])
        if p.get('status'):
            qs = qs.filter(status__in=[s.strip().upper() for s in p['status'].split(',')])
        if p.get('search'):
            qs = qs.filter(Q(item__part_no__icontains=p['search']) | Q(item__name__icontains=p['search']))
        return qs

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)

    def perform_destroy(self, instance):
        if instance.status != BOMStatus.DRAFT:
            raise ValidationError("Only a draft BOM can be deleted. Active and obsolete revisions are kept as history.")
        instance.delete()

    @action(detail=True, methods=['post'])
    def activate(self, request, pk=None):
        bom = self.get_object()
        try:
            recosted = services.activate(bom, request.user)
        except services.BOMError as exc:
            return _bom_error_response(exc)
        bom.refresh_from_db()
        return Response({'message': f"{bom.item.part_no} rev {bom.revision} is now the active BOM.",
                         'bom': BOMSerializer(bom, context=self.get_serializer_context()).data,
                         'recosted': recosted})

    @action(detail=True, methods=['post'])
    def new_revision(self, request, pk=None):
        source = self.get_object()
        new = services.clone_bom(source, user=request.user,
                                 change_note=request.data.get('change_note', '') or f"From rev {source.revision}")
        return Response(BOMSerializer(new, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def copy_to(self, request, pk=None):
        source = self.get_object()
        target = Product.objects.filter(tenant=request.tenant, id=request.data.get('item_id')).first()
        if not target:
            raise ValidationError({'item_id': "Choose the item to copy this BOM to."})
        if not target.is_manufactured:
            raise ValidationError({'item_id': f"{target.part_no} is not marked as manufactured."})
        try:
            new = services.clone_bom(source, target_item=target, user=request.user)
        except services.BOMError as exc:
            return _bom_error_response(exc)
        return Response(BOMSerializer(new, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'])
    def cost(self, request, pk=None):
        try:
            return Response(services.cost_breakdown(self.get_object()))
        except services.BOMError as exc:
            return _bom_error_response(exc)

    @action(detail=True, methods=['get'])
    def check(self, request, pk=None):
        problems = services.validate_for_activation(self.get_object())
        return Response({'ok': not problems, 'problems': problems})


class WhereUsedView(APIView):
    """GET /api/engineering/where-used/{item_id}/ — BOMs that use this item as a component."""
    permission_classes = [ReadMemberWriteManager]
    queryset = BOMLine.objects.all()

    def get(self, request, item_id):
        item = Product.objects.filter(tenant=request.tenant, id=item_id).first()
        if not item:
            raise NotFound("Item not found.")
        rows = (BOMLine.objects.filter(bom__tenant=request.tenant, component=item)
                .select_related('bom__item').order_by('bom__item__part_no', '-bom__revision'))
        return Response({
            'item': {'id': str(item.id), 'part_no': item.part_no, 'name': item.name},
            'used_in': [{
                'bom_id': str(r.bom_id), 'part_no': r.bom.item.part_no, 'item_name': r.bom.item.name,
                'revision': r.bom.revision, 'status': r.bom.status,
                'quantity': str(r.quantity), 'scrap_percent': str(r.scrap_percent),
            } for r in rows],
        })


class RollUpView(APIView):
    """POST /api/engineering/costing/roll-up/ — recalculate standard cost of every manufactured item."""
    permission_classes = [ReadMemberWriteManager]
    queryset = BOM.objects.all()

    def post(self, request):
        try:
            changed = services.roll_up(request.tenant)
        except services.BOMError as exc:
            return _bom_error_response(exc)
        return Response({'items_recosted': len(changed), 'costs': changed})
