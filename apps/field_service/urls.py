# apps/field_service/urls.py

from rest_framework.routers import DefaultRouter
from .views import (
    EngineerProfileViewSet,
    ServiceContractViewSet,
    ServiceTicketViewSet,
    ServiceVisitViewSet,
    ServiceDocumentViewSet,
    ServiceVisitPhotoViewSet,
)

router = DefaultRouter()

router.register(r'engineers', EngineerProfileViewSet, basename='engineers')
router.register(r'contracts', ServiceContractViewSet, basename='contracts')
router.register(r'tickets', ServiceTicketViewSet, basename='tickets')
router.register(r'visits', ServiceVisitViewSet, basename='visits')
router.register(r'documents', ServiceDocumentViewSet, basename='documents')
router.register(r'visit-photos', ServiceVisitPhotoViewSet, basename='visit-photos')

urlpatterns = router.urls
