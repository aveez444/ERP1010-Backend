from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register('orders', views.JobWorkOrderViewSet, basename='jw-order')
router.register('challans', views.JobWorkChallanViewSet, basename='jw-challan')
router.register('receipts', views.JobWorkReceiptViewSet, basename='jw-receipt')

urlpatterns = [
    path('settings/', views.SettingsView.as_view()),
    path('dashboard/', views.DashboardView.as_view()),
    path('ageing/', views.AgeingView.as_view()),
    path('process-loss/', views.ProcessLossView.as_view()),
    path('itc04/', views.ITC04View.as_view()),
    path('bills/', views.JobWorkBillView.as_view()),
    path('', include(router.urls)),
]
