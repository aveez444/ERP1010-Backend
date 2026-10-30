from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import ClientSupportTicketViewSet, AdminSupportTicketViewSet

router = DefaultRouter()
router.register(r'tickets', ClientSupportTicketViewSet, basename='client-support-ticket')
router.register(r'admin/tickets', AdminSupportTicketViewSet, basename='admin-support-ticket')

urlpatterns = [
    path('', include(router.urls)),
]
