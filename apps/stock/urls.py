from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (BatchViewSet, StockBalanceViewSet, StockDocumentViewSet, StockMovementViewSet, StockSummaryView,
                    WarehouseViewSet)

router = DefaultRouter()
router.register(r'warehouses', WarehouseViewSet, basename='warehouse')
router.register(r'batches', BatchViewSet, basename='batch')
router.register(r'balances', StockBalanceViewSet, basename='stock-balance')
router.register(r'ledger', StockMovementViewSet, basename='stock-ledger')
router.register(r'documents', StockDocumentViewSet, basename='stock-document')

urlpatterns = [
    path('summary/', StockSummaryView.as_view(), name='stock-summary'),
    path('', include(router.urls)),
]
