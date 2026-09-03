# apps/production/urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .views import (
    WorkCenterViewSet,
    RoutingTemplateViewSet,
    ProductionBatchViewSet,
    ProductionOrderViewSet,
    ProductionOperationViewSet,
    ProductionDocumentViewSet,
    FATDetailsViewSet,
    ProductionDashboardView,
)

router = DefaultRouter()
router.register(r'work-centers', WorkCenterViewSet, basename='work-center')
router.register(r'routing-templates', RoutingTemplateViewSet, basename='routing-template')
router.register(r'batches', ProductionBatchViewSet, basename='production-batch')
router.register(r'orders', ProductionOrderViewSet, basename='production-order')
router.register(r'operations', ProductionOperationViewSet, basename='production-operation')
router.register(r'documents', ProductionDocumentViewSet, basename='production-document')
router.register(r'fat', FATDetailsViewSet, basename='production-fat')

urlpatterns = [
    path('', include(router.urls)),
    path('dashboard/<str:view>/', ProductionDashboardView.as_view(), name='production-dashboard'),
]