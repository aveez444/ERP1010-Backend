# apps/field_service/urls.py

from rest_framework.routers import DefaultRouter
from .views import (
    EngineerProfileViewSet,
    ServiceContractViewSet,
    ServiceTicketViewSet,
    ServiceVisitViewSet,
    ServiceDocumentViewSet,
    ServiceVisitPhotoViewSet,
    OpenSiteViewSet,
    ServiceRequirementViewSet,
    ServiceEnquiryViewSet,
    ServiceQuotationViewSet,
    ServiceOAViewSet,
    ServiceInvoiceViewSet,
)

router = DefaultRouter()

router.register(r'engineers', EngineerProfileViewSet, basename='engineers')
router.register(r'contracts', ServiceContractViewSet, basename='contracts')
router.register(r'tickets', ServiceTicketViewSet, basename='tickets')
router.register(r'visits', ServiceVisitViewSet, basename='visits')
router.register(r'documents', ServiceDocumentViewSet, basename='documents')
router.register(r'visit-photos', ServiceVisitPhotoViewSet, basename='visit-photos')
router.register(r'open-sites', OpenSiteViewSet, basename='open-sites')
router.register(r'requirements', ServiceRequirementViewSet, basename='requirements')
router.register(r'enquiries', ServiceEnquiryViewSet, basename='service-enquiries')
router.register(r'quotations', ServiceQuotationViewSet, basename='service-quotations')
router.register(r'oa', ServiceOAViewSet, basename='service-oa')
router.register(r'invoices', ServiceInvoiceViewSet, basename='service-invoices')

urlpatterns = router.urls
