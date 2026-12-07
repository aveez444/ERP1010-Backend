from datetime import timedelta

from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import TenantUser
from core.viewsets import TenantModelViewSet

from . import documents, services
from .models import (CertStatus, Certificate, InspectionLot, InspectionPlan, LotOrigin, LotResult, LotStatus,
                     MeasuringInstrument, NCRStatus, NonConformance, QualitySettings, Stage)
from .serializers import (CertificateInput, CertificateSerializer, InstrumentSerializer, LotDetailSerializer,
                          LotListSerializer, ManualLotInput, NCRSerializer, PlanSerializer, ResultInput,
                          ResultSerializer, SettingsSerializer)


def _is_manager(request):
    return request.user.is_superuser or TenantUser.objects.filter(user=request.user, tenant=request.tenant, role='manager').exists()


def _require_manager(request):
    if not _is_manager(request):
        raise PermissionDenied("Only managers can do this.")


def _run(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except services.QualityError as e:
        raise ValidationError({'detail': str(e)})


class SettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(SettingsSerializer(QualitySettings.for_tenant(request.tenant)).data)

    def put(self, request):
        _require_manager(request)
        s = SettingsSerializer(QualitySettings.for_tenant(request.tenant), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data)


class InstrumentViewSet(TenantModelViewSet):
    queryset = MeasuringInstrument.objects.all()
    serializer_class = InstrumentSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['alert_days'] = QualitySettings.for_tenant(self.request.tenant).calibration_alert_days
        return ctx

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.query_params.get('active') == 'true':
            qs = qs.filter(is_active=True)
        return qs.order_by('code')

    def perform_create(self, s):
        _require_manager(self.request)
        s.save(tenant=self.request.tenant)

    def perform_update(self, s):
        _require_manager(self.request)
        s.save()

    def perform_destroy(self, obj):
        _require_manager(self.request)
        if LotResult.objects.filter(instrument=obj).exists():
            raise ValidationError({'detail': "Results were recorded with this instrument: mark it inactive instead."})
        obj.delete()


class PlanViewSet(TenantModelViewSet):
    queryset = InspectionPlan.objects.select_related('item').prefetch_related('characteristics')
    serializer_class = PlanSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset()
        p = self.request.query_params
        if p.get('stage'):
            qs = qs.filter(stage=p['stage'])
        if p.get('item'):
            qs = qs.filter(item_id=p['item'])
        if p.get('active') == 'true':
            qs = qs.filter(is_active=True)
        if p.get('search'):
            qs = qs.filter(Q(item__part_no__icontains=p['search']) | Q(item__name__icontains=p['search']) |
                           Q(standard_ref__icontains=p['search']))
        return qs.order_by('item__part_no', 'stage', '-revision')

    def create(self, request, *a, **kw):
        _require_manager(request)
        return super().create(request, *a, **kw)

    def update(self, request, *a, **kw):
        _require_manager(request)
        return super().update(request, *a, **kw)

    def destroy(self, request, *a, **kw):
        _require_manager(request)
        plan = self.get_object()
        if plan.lots.exists():
            raise ValidationError({'detail': "Lots were inspected to this plan: make it inactive instead."})
        plan.delete()
        return Response(status=204)


class LotViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        return LotListSerializer if self.action == 'list' else LotDetailSerializer

    def get_queryset(self):
        qs = InspectionLot.objects.filter(tenant=self.request.tenant).select_related(
            'item', 'batch', 'vendor', 'plan', 'warehouse', 'destination', 'work_order', 'grn_item__grn',
            'inspected_by', 'decided_by')
        if self.action != 'list':
            qs = qs.prefetch_related('results__instrument', 'results__recorded_by', 'ncrs')
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status__in=p['status'].split(','))
        if p.get('stage'):
            qs = qs.filter(stage=p['stage'])
        if p.get('decision'):
            qs = qs.filter(decision=p['decision'])
        if p.get('item'):
            qs = qs.filter(item_id=p['item'])
        if p.get('work_order'):
            qs = qs.filter(work_order_id=p['work_order'])
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(lot_no__icontains=s) | Q(item__part_no__icontains=s) | Q(item__name__icontains=s) |
                           Q(source_ref__icontains=s) | Q(customer_ref__icontains=s) | Q(batch__batch_no__icontains=s) |
                           Q(batch__heat_no__icontains=s))
        return qs.order_by('-created_at')

    def _detail(self, lot):
        return Response(LotDetailSerializer(self.get_queryset().get(pk=lot.pk), context={'request': self.request}).data)

    def create(self, request):
        s = ManualLotInput(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        d = s.validated_data
        wo = None
        if d.get('work_order'):
            from apps.production.models import WorkOrder
            wo = get_object_or_404(WorkOrder, pk=d['work_order'], tenant=request.tenant)
        lot = _run(services.create_lot, request.tenant, item=d['item'], stage=d['stage'], origin=LotOrigin.MANUAL,
                   quantity=d['quantity'], user=request.user, batch=d.get('batch'), warehouse=d.get('warehouse'),
                   destination=d.get('warehouse'), work_order=wo, source_ref=d.get('source_ref') or (wo.wo_number if wo else ''),
                   customer_ref=d.get('customer_ref') or (wo.sales_order_ref if wo else ''))
        return self._detail(lot)

    @action(detail=True, methods=['post'], url_path=r'results/(?P<rid>\d+)')
    def record(self, request, pk=None, rid=None):
        lot = self.get_object()
        res = get_object_or_404(LotResult, pk=rid, lot=lot)
        s = ResultInput(data=request.data, context={'request': request})
        s.is_valid(raise_exception=True)
        _run(services.record_result, res, s.validated_data, request.user)
        return self._detail(lot)

    @action(detail=True, methods=['post'], url_path='add-check')
    def add_check(self, request, pk=None):
        """An extra check on this lot only (not in the plan)."""
        lot = self.get_object()
        if lot.status not in (LotStatus.OPEN, LotStatus.IN_PROGRESS):
            raise ValidationError({'detail': "The lot is already decided."})
        from .serializers import CharacteristicSerializer
        s = CharacteristicSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        seq = (lot.results.order_by('-sequence').values_list('sequence', flat=True).first() or 0) + 10
        LotResult.objects.create(lot=lot, **{**s.validated_data, 'sequence': s.validated_data.get('sequence') or seq})
        return self._detail(lot)

    @action(detail=True, methods=['post'])
    def decide(self, request, pk=None):
        lot = self.get_object()
        d = request.data
        _run(services.decide, lot, d.get('accepted_qty'), d.get('rejected_qty'), remarks=d.get('remarks', ''),
             user=request.user, category=d.get('category'))
        return self._detail(lot)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        lot = self.get_object()
        _run(services.cancel_lot, lot, request.user)
        return self._detail(lot)

    @action(detail=True, methods=['get'], url_path='report-data')
    def report_data(self, request, pk=None):
        return Response(documents.lot_report_payload(self.get_object()))


class NCRViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    serializer_class = NCRSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = NonConformance.objects.filter(tenant=self.request.tenant).select_related(
            'item', 'batch', 'lot', 'vendor', 'work_order', 'raised_by', 'closed_by')
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status__in=p['status'].split(','))
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(ncr_no__icontains=s) | Q(item__part_no__icontains=s) | Q(vendor__name__icontains=s) |
                           Q(description__icontains=s))
        return qs.order_by('-created_at')

    def update(self, request, *a, **kw):
        ncr = self.get_object()
        if ncr.status == NCRStatus.CLOSED:
            raise ValidationError({'detail': "The NCR is closed."})
        kw['partial'] = True
        return super().update(request, *a, **kw)

    @action(detail=True, methods=['post'])
    def disposition(self, request, pk=None):
        _require_manager(request)
        ncr = _run(services.set_disposition, self.get_object(), request.data.get('disposition'),
                   request.data.get('remarks', ''), request.user)
        return Response(NCRSerializer(ncr).data)

    @action(detail=True, methods=['post'])
    def close(self, request, pk=None):
        _require_manager(request)
        d = request.data
        ncr = _run(services.close_ncr, self.get_object(), root_cause=d.get('root_cause', ''),
                   corrective_action=d.get('corrective_action', ''), preventive_action=d.get('preventive_action', ''),
                   user=request.user)
        return Response(NCRSerializer(ncr).data)


class CertificateViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.DestroyModelMixin, viewsets.GenericViewSet):
    serializer_class = CertificateSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (Certificate.objects.filter(tenant=self.request.tenant)
              .select_related('issued_by', 'replaces').prefetch_related('lines__item', 'lines__lot', 'lines__batch', 'replaced_by'))
        p = self.request.query_params
        if p.get('status'):
            qs = qs.filter(status__in=p['status'].split(','))
        if p.get('type'):
            qs = qs.filter(cert_type=p['type'])
        if p.get('search'):
            s = p['search']
            qs = qs.filter(Q(cert_no__icontains=s) | Q(customer_name__icontains=s) | Q(customer_po_ref__icontains=s) |
                           Q(sales_order_ref__icontains=s) | Q(lines__item__part_no__icontains=s) |
                           Q(lines__batch__heat_no__icontains=s)).distinct()
        return qs.order_by('-created_at')

    def _lines(self, request, raw):
        if raw is None:
            return None
        ids = [l.get('lot') for l in raw]
        lots = {str(l.pk): l for l in InspectionLot.objects.filter(tenant=request.tenant, pk__in=ids).select_related('item', 'batch')}
        out = []
        for l in raw:
            lot = lots.get(str(l.get('lot')))
            if not lot:
                raise ValidationError({'detail': "Lot not found."})
            out.append({'lot': lot, 'quantity': l.get('quantity'), 'description': l.get('description', ''),
                        'serial_nos': l.get('serial_nos', '')})
        return out

    def _save(self, request, cert):
        s = CertificateInput(data=request.data)
        s.is_valid(raise_exception=True)
        d = dict(s.validated_data)
        lines = self._lines(request, d.pop('lines', None))
        if cert._state.adding and lines is None:
            raise ValidationError({'detail': "Add at least one inspected lot."})
        cert = _run(services.save_certificate, cert, d, lines, request.user)
        return Response(CertificateSerializer(self.get_queryset().get(pk=cert.pk)).data, status=201)

    def create(self, request):
        return self._save(request, Certificate(tenant=request.tenant))

    def partial_update(self, request, pk=None):
        return self._save(request, self.get_object())

    def destroy(self, request, *a, **kw):
        cert = self.get_object()
        if cert.status != CertStatus.DRAFT:
            raise ValidationError({'detail': "Issued certificates stay on record: revoke instead."})
        cert.delete()
        return Response(status=204)

    @action(detail=True, methods=['post'])
    def issue(self, request, pk=None):
        _require_manager(request)
        cert = _run(services.issue_certificate, self.get_object(), request.user)
        return Response(CertificateSerializer(self.get_queryset().get(pk=cert.pk)).data)

    @action(detail=True, methods=['post'])
    def revoke(self, request, pk=None):
        _require_manager(request)
        cert = _run(services.revoke_certificate, self.get_object(), request.data.get('reason', ''), request.user)
        return Response(CertificateSerializer(self.get_queryset().get(pk=cert.pk)).data)

    @action(detail=True, methods=['post'])
    def reissue(self, request, pk=None):
        _require_manager(request)
        cert = _run(services.reissue, self.get_object(), request.user)
        return Response(CertificateSerializer(self.get_queryset().get(pk=cert.pk)).data, status=201)

    @action(detail=True, methods=['get'])
    def data(self, request, pk=None):
        """Payload for the React print document."""
        return Response(documents.certificate_payload(self.get_object()))

    @action(detail=False, methods=['get'], url_path='available-lots')
    def available_lots(self, request):
        p = request.query_params
        rows = services.certifiable_lots(request.tenant, p.get('item') or None, p.get('customer_ref') or None)
        return Response([{'lot': str(l.pk), 'lot_no': l.lot_no, 'stage': l.stage, 'item': str(l.item_id),
                          'part_no': l.item.part_no, 'item_name': l.item.name,
                          'batch_no': l.batch.batch_no if l.batch_id else '', 'heat_no': l.batch.heat_no if l.batch_id else '',
                          'accepted_qty': l.accepted_qty, 'available': left, 'customer_ref': l.customer_ref,
                          'work_order': l.work_order.wo_number if l.work_order_id else '',
                          'has_pressure_test': l.results.filter(kind='PRESSURE', result='PASS').exists(),
                          'decided_at': l.decided_at} for l, left in rows])


class VerifyCertificateView(APIView):
    """Public: what the QR code on a certificate opens. No login, no tenant header (see TenantMiddleware)."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, token):
        cert = (Certificate.objects.select_related('tenant', 'tenant__letterhead')
                .filter(verification_token=token).exclude(status=CertStatus.DRAFT).first())
        if not cert:
            return Response({'valid': False, 'status': 'NOT_FOUND'}, status=404)
        return Response(documents.verify_payload(cert))


class DashboardView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        t = request.tenant
        today = timezone.localdate()
        st = QualitySettings.for_tenant(t)
        open_lots = InspectionLot.objects.filter(tenant=t, status__in=[LotStatus.OPEN, LotStatus.IN_PROGRESS])
        by_stage = {s: open_lots.filter(stage=s).count() for s in Stage.values}
        overdue = open_lots.filter(due_on__lt=today).select_related('item', 'batch').order_by('due_on')
        since = today - timedelta(days=30)
        decided = InspectionLot.objects.filter(tenant=t, status=LotStatus.DECIDED, decided_at__date__gte=since)
        agg = decided.values('stage').annotate(a=Sum('accepted_qty'), r=Sum('rejected_qty'), n=Count('id'))
        rates = []
        for g in agg:
            tot = (g['a'] or 0) + (g['r'] or 0)
            rates.append({'stage': g['stage'], 'lots': g['n'], 'accepted': g['a'] or 0, 'rejected': g['r'] or 0,
                          'rejection_pct': round(float(g['r'] or 0) * 100 / float(tot), 2) if tot else None})
        vendors = (decided.filter(stage=Stage.INCOMING, vendor__isnull=False).values('vendor__name')
                   .annotate(a=Sum('accepted_qty'), r=Sum('rejected_qty'), n=Count('id')).order_by('-r')[:8])
        insts = MeasuringInstrument.objects.filter(tenant=t, is_active=True, calibration_due_on__isnull=False,
                                                   calibration_due_on__lte=today + timedelta(days=st.calibration_alert_days))
        ncr_open = NonConformance.objects.filter(tenant=t).exclude(status=NCRStatus.CLOSED)
        return Response({
            'open_lots': open_lots.count(), 'by_stage': by_stage,
            'overdue_lots': LotListSerializer(overdue[:15], many=True).data, 'overdue_count': overdue.count(),
            'rates_30d': rates,
            'vendors_30d': [{'vendor': v['vendor__name'], 'lots': v['n'], 'accepted': v['a'], 'rejected': v['r']} for v in vendors],
            'ncr_open': ncr_open.count(), 'ncr_awaiting_disposition': ncr_open.filter(status=NCRStatus.OPEN).count(),
            'instruments_due': [{'id': str(i.pk), 'code': i.code, 'name': i.name, 'due': i.calibration_due_on,
                                 'status': i.calibration_status(st.calibration_alert_days)} for i in insts.order_by('calibration_due_on')],
            'certificates_30d': Certificate.objects.filter(tenant=t, status=CertStatus.ISSUED, issued_at__date__gte=since).count(),
            'drafts': Certificate.objects.filter(tenant=t, status=CertStatus.DRAFT).count(),
        })
