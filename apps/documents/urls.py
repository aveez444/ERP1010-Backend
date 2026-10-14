# apps/documents/urls.py

from django.urls import path
from .views import (
    QuotationPDFView,
    ProformaPDFView,
    OrderAcknowledgementPDFView,
    QuotationDocumentDataView,
    ProformaDocumentDataView,
    OrderAcknowledgementDocumentDataView,
    InvoiceDocumentDataView,
    LetterheadView,
    CompanyDocumentListView,
    CompanyDocumentDetailView,
)

urlpatterns = [
    # Document JSON Data API for React Document Engine
    path('quotation/<uuid:pk>/data/', QuotationDocumentDataView.as_view(), name='quotation-data'),
    path('proforma/<uuid:pk>/data/', ProformaDocumentDataView.as_view(), name='proforma-data'),
    path('oa/<uuid:pk>/data/', OrderAcknowledgementDocumentDataView.as_view(), name='oa-data'),
    path('invoice/<uuid:pk>/data/', InvoiceDocumentDataView.as_view(), name='invoice-data'),
    path('document-data/quotation/<uuid:pk>/', QuotationDocumentDataView.as_view(), name='quotation-document-data'),
    path('document-data/proforma/<uuid:pk>/', ProformaDocumentDataView.as_view(), name='proforma-document-data'),
    path('document-data/oa/<uuid:pk>/', OrderAcknowledgementDocumentDataView.as_view(), name='oa-document-data'),
    path('document-data/invoice/<uuid:pk>/', InvoiceDocumentDataView.as_view(), name='invoice-document-data'),

    # Quotation PDF (legacy/fallback)
    path('quotation/<uuid:pk>/pdf/', QuotationPDFView.as_view(), name='quotation-pdf'),
    
    # Proforma PDF (legacy/fallback)
    path('proforma/<uuid:pk>/pdf/', ProformaPDFView.as_view(), name='proforma-pdf'),
    
    # OA PDF (legacy/fallback)
    path('oa/<uuid:pk>/pdf/', OrderAcknowledgementPDFView.as_view(), name='oa-pdf'),
    
    # Letterhead config
    path('letterhead/', LetterheadView.as_view(), name='letterhead'),

    # Document Repository
    path('repository/', CompanyDocumentListView.as_view(), name='document-repository-list'),
    path('repository/<uuid:pk>/', CompanyDocumentDetailView.as_view(), name='document-repository-detail'),
]