from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register('work-orders', views.WorkOrderViewSet, basename='work-order')
router.register('logs', views.ProductionLogViewSet, basename='production-log')

urlpatterns = [
    path('dashboard/', views.DashboardView.as_view()),
    path('operators/', views.OperatorsView.as_view()),
    path('shop-floor/', views.ShopFloorView.as_view()),
    path('reports/yield/', views.YieldReportView.as_view()),
    path('planning/mrp/', views.MRPView.as_view()),
    path('planning/capacity/', views.CapacityView.as_view()),
    path('', include(router.urls)),
]
