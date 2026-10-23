# apps/production/views.py
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.viewsets import TenantModelViewSet
from core.mixins import ModelPermissionMixin
from apps.accounts.models import TenantUser
from apps.projects.models import Project

from .models import (
    WorkCenter,
    WorkCenterAssignment,
    RoutingTemplate,
    ProductionBatch,
    ProductionOrder,
    ProductionOperation,
    ProductionHold,
    ProductionDocument,
    FATDetails,
    FATPunchListItem,
    OperationStatus,
    ProductionOrderStatus,
)
from .serializers import (
    WorkCenterSerializer,
    RoutingTemplateSerializer,
    ProductionBatchSerializer,
    ProductionOrderListSerializer,
    ProductionOrderDetailSerializer,
    ProductionOperationSerializer,
    OperationLogEntrySerializer,
    LogProgressSerializer,
    ProductionHoldSerializer,
    RaiseHoldSerializer,
    CreateProductionOrderSerializer,
    ProductionDocumentSerializer,
    FATDetailsSerializer,
    FATPunchListItemSerializer,
)
from . import services


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_tenant_user(request):
    return TenantUser.objects.filter(user=request.user, tenant=request.tenant).first()


def _require_production_role(request):
    tu = _get_tenant_user(request)
    if not tu or tu.role not in ('manager', 'project_manager', 'production_supervisor'):
        raise PermissionDenied("You don't have permission to perform this action.")


# ─────────────────────────────────────────────────────────────────────────────
# Master data
# ─────────────────────────────────────────────────────────────────────────────

class WorkCenterViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = WorkCenterSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return (WorkCenter.objects
                .filter(tenant=self.request.tenant)
                .prefetch_related('assigned_operators__tenant_user__user')
                .order_by('code'))

    @action(detail=True, methods=['post'], url_path='assign-operator')
    def assign_operator(self, request, pk=None):
        """
        POST /api/production/work-centers/{id}/assign-operator/  { "user_id": <id> }
        Sets this as the operator's home work center — drives their
        'My Tasks' queue. Passing user_id again for a different work
        center moves them; there's no separate 'unassign' — reassign to
        null via the same endpoint with user_id and no change, or set
        work_center to another station.
        """
        _require_production_role(request)
        work_center = self.get_object()
        user_id = request.data.get('user_id')
        if not user_id:
            return Response({"detail": "user_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        tenant_user = get_object_or_404(TenantUser, user__id=user_id, tenant=request.tenant, is_active=True)
        assignment, _ = WorkCenterAssignment.objects.update_or_create(
            tenant_user=tenant_user, defaults={'work_center': work_center}
        )
        return Response({
            'user_id': user_id,
            'username': tenant_user.user.username,
            'work_center': work_center.code,
        })


class RoutingTemplateViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = RoutingTemplateSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return (RoutingTemplate.objects
                .filter(tenant=self.request.tenant)
                .prefetch_related('steps')
                .order_by('item_category', 'name'))


# ─────────────────────────────────────────────────────────────────────────────
# Batch
# ─────────────────────────────────────────────────────────────────────────────

class ProductionBatchViewSet(ModelPermissionMixin, TenantModelViewSet):
    serializer_class = ProductionBatchSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = ProductionBatch.objects.filter(tenant=self.request.tenant).select_related('project', 'item')
        project_id = self.request.query_params.get('project')
        if project_id:
            qs = qs.filter(project__id=project_id)
        return qs.order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(tenant=self.request.tenant, created_by=self.request.user)


# ─────────────────────────────────────────────────────────────────────────────
# Production Order
# ─────────────────────────────────────────────────────────────────────────────

class ProductionOrderViewSet(ModelPermissionMixin, TenantModelViewSet):
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        if self.action in ('list',):
            return ProductionOrderListSerializer
        return ProductionOrderDetailSerializer

    def get_queryset(self):
        qs = (ProductionOrder.objects
              .filter(tenant=self.request.tenant)
              .select_related('project', 'item', 'batch', 'parent_order')
              .prefetch_related('operations', 'sub_orders'))

        params = self.request.query_params
        if params.get('project'):
            qs = qs.filter(project__id=params['project'])
        if params.get('batch'):
            qs = qs.filter(batch__id=params['batch'])
        if params.get('status'):
            qs = qs.filter(status=params['status'].upper())
        if params.get('top_level_only') == 'true':
            qs = qs.filter(parent_order__isnull=True)

        return qs.order_by('-created_at')

    @action(detail=False, methods=['post'], url_path='create')
    def create_order(self, request):
        """
        POST /api/production/orders/create/
        Creates a ProductionOrder and clones its routing (see services.create_production_order).
        """
        _require_production_role(request)
        serializer = CreateProductionOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        project = get_object_or_404(Project, id=data['project_id'], tenant=request.tenant)

        from apps.inventory.models import ItemMaster
        item = get_object_or_404(ItemMaster, id=data['item_id'], tenant=request.tenant)

        routing_template = None
        if data.get('routing_template_id'):
            routing_template = get_object_or_404(
                RoutingTemplate, id=data['routing_template_id'], tenant=request.tenant
            )

        batch = None
        if data.get('batch_id'):
            batch = get_object_or_404(ProductionBatch, id=data['batch_id'], tenant=request.tenant)

        parent_order = None
        if data.get('parent_order_id'):
            parent_order = get_object_or_404(
                ProductionOrder, id=data['parent_order_id'], tenant=request.tenant
            )

        engineering_package = None
        if data.get('engineering_package_id'):
            from apps.engineering.models import EngineeringPackage
            engineering_package = get_object_or_404(
                EngineeringPackage, id=data['engineering_package_id'], tenant=request.tenant
            )

        try:
            order = services.create_production_order(
                tenant=request.tenant,
                project=project,
                item=item,
                created_by=request.user,
                routing_template=routing_template,
                batch=batch,
                parent_order=parent_order,
                engineering_package=engineering_package,
                unit_serial=data.get('unit_serial', ''),
                quantity=data.get('quantity', 1),
                planned_start=data.get('planned_start'),
                planned_end=data.get('planned_end'),
            )
            return Response(
                ProductionOrderDetailSerializer(order).data, status=status.HTTP_201_CREATED
            )
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], url_path='progress')
    def progress(self, request, pk=None):
        """GET /api/production/orders/{id}/progress/ — quick rollup for a status widget."""
        order = self.get_object()
        return Response({
            'production_order_number': order.production_order_number,
            'status': order.status,
            'progress_pct': round(float(order.progress_pct), 1),
            'open_holds': ProductionHold.objects.filter(
                operation__production_order=order, resolved_at__isnull=True
            ).count(),
        })

    @action(detail=True, methods=['post'], url_path='release')
    def release_order(self, request, pk=None):
        """POST /api/production/orders/{id}/release/ — release order to the shop floor."""
        _require_production_role(request)
        order = self.get_object()
        if order.status not in (ProductionOrderStatus.PLANNING,):
            return Response({"detail": f"Order cannot be released from status {order.status}."}, status=status.HTTP_400_BAD_REQUEST)

        # If order has no operations, attempt to populate from routing template
        if order.operations.count() == 0:
            tpl = services.resolve_routing_template(order.item, getattr(order.item, 'category', None))
            if tpl and tpl.steps.exists():
                step_map = {}
                for s in tpl.steps.order_by('sequence'):
                    op = ProductionOperation.objects.create(
                        production_order=order,
                        routing_step=s,
                        sequence=s.sequence,
                        name=s.name,
                        work_center=s.work_center,
                        planned_hours=s.standard_hours,
                        planned_qty=order.quantity,
                    )
                    step_map[s.id] = op
                for s in tpl.steps.all():
                    if s.depends_on_step_id:
                        op = step_map[s.id]
                        op.depends_on = step_map.get(s.depends_on_step_id)
                        op.save(update_fields=['depends_on'])

        order.status = ProductionOrderStatus.RELEASED
        order.save(update_fields=['status', 'updated_at'])
        return Response(ProductionOrderDetailSerializer(order).data)

    @action(detail=True, methods=['post'], url_path='populate-routing')
    def populate_routing(self, request, pk=None):
        """POST /api/production/orders/{id}/populate-routing/ — populate operations from template."""
        _require_production_role(request)
        order = self.get_object()
        tpl_id = request.data.get('routing_template_id')
        if tpl_id:
            tpl = get_object_or_404(RoutingTemplate, id=tpl_id, tenant=request.tenant)
        else:
            tpl = services.resolve_routing_template(order.item, getattr(order.item, 'category', None))

        if not tpl or not tpl.steps.exists():
            return Response({"detail": "No steps found on the routing template."}, status=status.HTTP_400_BAD_REQUEST)

        step_map = {}
        for s in tpl.steps.order_by('sequence'):
            op = ProductionOperation.objects.create(
                production_order=order,
                routing_step=s,
                sequence=s.sequence,
                name=s.name,
                work_center=s.work_center,
                planned_hours=s.standard_hours,
                planned_qty=order.quantity,
            )
            step_map[s.id] = op
        for s in tpl.steps.all():
            if s.depends_on_step_id:
                op = step_map[s.id]
                op.depends_on = step_map.get(s.depends_on_step_id)
                op.save(update_fields=['depends_on'])

        order.refresh_from_db()
        return Response(ProductionOrderDetailSerializer(order).data)


# ─────────────────────────────────────────────────────────────────────────────
# Production Operation
# ─────────────────────────────────────────────────────────────────────────────

class ProductionOperationViewSet(ModelPermissionMixin, viewsets.ModelViewSet):
    serializer_class = ProductionOperationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (ProductionOperation.objects
              .filter(production_order__tenant=self.request.tenant)
              .select_related('production_order', 'production_order__item', 'work_center', 'depends_on')
              .prefetch_related('log_entries', 'holds'))

        params = self.request.query_params
        if params.get('production_order'):
            qs = qs.filter(production_order__id=params['production_order'])
        if params.get('work_center'):
            qs = qs.filter(work_center__id=params['work_center'])
        if params.get('status'):
            qs = qs.filter(status=params['status'].upper())

        return qs.order_by('production_order', 'sequence')

    @action(detail=False, methods=['get'], url_path='my-tasks')
    def my_tasks(self, request):
        """
        GET /api/production/operations/my-tasks/
        The operator's queue — every open (not-yet-completed) operation
        sitting at the requesting user's assigned work center, across all
        orders. Returns [] rather than an error if the user has no work
        center assignment yet, so the frontend can show an empty state
        instead of an error banner.
        """
        tenant_user = _get_tenant_user(request)
        assignment = getattr(tenant_user, 'work_center_assignment', None) if tenant_user else None
        if not assignment or not assignment.work_center_id:
            return Response([])

        qs = (self.get_queryset()
              .filter(work_center_id=assignment.work_center_id)
              .exclude(status=OperationStatus.COMPLETED))
        return Response(self.get_serializer(qs, many=True).data)

    @action(detail=True, methods=['post'], url_path='log-progress')
    def log_progress(self, request, pk=None):
        """
        POST /api/production/operations/{id}/log-progress/
        The daily confirmation — see services.log_operation_progress.
        """
        operation = self.get_object()
        serializer = LogProgressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            services.log_operation_progress(
                operation, request.user,
                date=data['date'],
                hours_logged=data['hours_logged'],
                qty_completed_today=data['qty_completed_today'],
                qty_rejected_today=data['qty_rejected_today'],
                notes=data['notes'],
            )
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        operation.refresh_from_db()
        return Response(ProductionOperationSerializer(operation).data)

    @action(detail=True, methods=['post'], url_path='hold')
    def hold(self, request, pk=None):
        """POST /api/production/operations/{id}/hold/"""
        _require_production_role(request)
        operation = self.get_object()
        serializer = RaiseHoldSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        hold = services.raise_hold(
            operation, request.user,
            reason=data['reason'], notes=data['notes'], ncr_id=data['ncr_id'],
        )
        return Response(ProductionHoldSerializer(hold).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='holds/(?P<hold_id>[^/.]+)/resolve')
    def resolve_hold(self, request, pk=None, hold_id=None):
        """POST /api/production/operations/{id}/holds/{hold_id}/resolve/"""
        _require_production_role(request)
        operation = self.get_object()
        hold = get_object_or_404(ProductionHold, id=hold_id, operation=operation)

        try:
            services.resolve_hold(hold, request.user)
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(ProductionHoldSerializer(hold).data)


# ─────────────────────────────────────────────────────────────────────────────
# Documents
# ─────────────────────────────────────────────────────────────────────────────

class ProductionDocumentViewSet(ModelPermissionMixin, viewsets.ModelViewSet):
    serializer_class = ProductionDocumentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = ProductionDocument.objects.filter(
            production_order__tenant=self.request.tenant
        ) | ProductionDocument.objects.filter(
            operation__production_order__tenant=self.request.tenant
        )
        params = self.request.query_params
        if params.get('production_order'):
            qs = qs.filter(production_order__id=params['production_order'])
        if params.get('operation'):
            qs = qs.filter(operation__id=params['operation'])
        return qs.order_by('-uploaded_at')

    def perform_create(self, serializer):
        serializer.save(uploaded_by=self.request.user)


# ─────────────────────────────────────────────────────────────────────────────
# FAT (Factory Acceptance Test)
# ─────────────────────────────────────────────────────────────────────────────

class FATDetailsViewSet(ModelPermissionMixin, viewsets.ModelViewSet):
    """
    /api/production/fat/

    FATDetails has no tenant field of its own (same situation as
    ProductionDocument) — it's scoped through production_order__tenant,
    so this can't use TenantModelViewSet directly.
    """
    serializer_class = FATDetailsSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (FATDetails.objects
              .filter(production_order__tenant=self.request.tenant)
              .select_related('production_order', 'inspection_order')
              .prefetch_related('punch_list'))

        params = self.request.query_params
        if params.get('production_order'):
            qs = qs.filter(production_order__id=params['production_order'])
        if params.get('project'):
            qs = qs.filter(production_order__project__id=params['project'])
        if params.get('result'):
            qs = qs.filter(result=params['result'].upper())

        return qs.order_by('scheduled_date')

    @action(detail=True, methods=['post'], url_path='punch-list')
    def add_punch_item(self, request, pk=None):
        """POST /api/production/fat/{id}/punch-list/ — log a snag found during FAT."""
        _require_production_role(request)
        fat = self.get_object()
        serializer = FATPunchListItemSerializer(data={**request.data, 'fat': fat.id})
        serializer.is_valid(raise_exception=True)
        serializer.save(fat=fat)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='punch-list/(?P<item_id>[^/.]+)/resolve')
    def resolve_punch_item(self, request, pk=None, item_id=None):
        """POST /api/production/fat/{id}/punch-list/{item_id}/resolve/"""
        _require_production_role(request)
        fat = self.get_object()
        item = get_object_or_404(FATPunchListItem, id=item_id, fat=fat)
        item.resolved_by = request.user
        item.resolved_at = timezone.now()
        item.resolution_notes = request.data.get('resolution_notes', item.resolution_notes)
        item.save(update_fields=['resolved_by', 'resolved_at', 'resolution_notes'])
        return Response(FATPunchListItemSerializer(item).data)


# ─────────────────────────────────────────────────────────────────────────────
# Manager dashboard
# ─────────────────────────────────────────────────────────────────────────────

class ProductionDashboardView(APIView):
    """
    GET /api/production/dashboard/holds/?project=<uuid>
    GET /api/production/dashboard/rollup/?project=<uuid>
    GET /api/production/dashboard/work-center-load/
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, view):
        project = None
        if request.query_params.get('project'):
            project = get_object_or_404(Project, id=request.query_params['project'], tenant=request.tenant)

        if view == 'holds':
            holds = services.get_open_holds(request.tenant, project=project)
            return Response(ProductionHoldSerializer(holds, many=True).data)

        if view == 'rollup':
            if not project:
                return Response({"detail": "project is required for rollup view."}, status=400)
            return Response(services.get_project_rollup(project))

        if view == 'work-center-load':
            return Response(list(services.get_work_center_load(request.tenant)))

        return Response({"detail": "Unknown dashboard view."}, status=status.HTTP_404_NOT_FOUND)