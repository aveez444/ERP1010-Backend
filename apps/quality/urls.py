from django.urls import include, path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register('instruments', views.InstrumentViewSet, basename='qc-instrument')
router.register('plans', views.PlanViewSet, basename='qc-plan')
router.register('lots', views.LotViewSet, basename='qc-lot')
router.register('ncrs', views.NCRViewSet, basename='qc-ncr')
router.register('certificates', views.CertificateViewSet, basename='qc-certificate')

urlpatterns = [
    path('dashboard/', views.DashboardView.as_view()),
    path('settings/', views.SettingsView.as_view()),
    path('verify/<str:token>/', views.VerifyCertificateView.as_view()),
    path('', include(router.urls)),
]
