# apps/documents/urls.py

from django.urls import path
from .views import (
    QuotationPDFView,
    ProformaPDFView,
    OrderAcknowledgementPDFView,
    LetterheadView,
    CompanyDocumentListView,
    CompanyDocumentDetailView,
)

urlpatterns = [
    # Quotation PDF
    path('quotation/<uuid:pk>/pdf/', QuotationPDFView.as_view(), name='quotation-pdf'),
    
    # Proforma PDF
    path('proforma/<uuid:pk>/pdf/', ProformaPDFView.as_view(), name='proforma-pdf'),
    
    # OA PDF
    path('oa/<uuid:pk>/pdf/', OrderAcknowledgementPDFView.as_view(), name='oa-pdf'),
    
    # Letterhead config
    path('letterhead/', LetterheadView.as_view(), name='letterhead'),

    # Document Repository
    path('repository/', CompanyDocumentListView.as_view(), name='document-repository-list'),
    path('repository/<uuid:pk>/', CompanyDocumentDetailView.as_view(), name='document-repository-detail'),
]