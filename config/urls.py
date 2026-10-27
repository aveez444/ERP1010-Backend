"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static


urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/accounts/', include('apps.accounts.urls')),
    path('api/customers/', include('apps.customers.urls')),
    path('api/enquiries/', include('apps.enquiries.urls')),
    path('api/quotations/', include('apps.quotations.urls')),
    path('api/orders/', include('apps.orders.urls')),
    path('api/proforma/', include('apps.proforma.urls')),
    path('api/dashboard/', include('apps.dashboard.urls')),
    path('api/notifications/', include('apps.notifications.urls')),
    path('api/reports/', include('apps.reports.urls')),
    path("api/products/", include("apps.products.urls")),
    path('api/documents/', include('apps.documents.urls')),
    path('api/custom-reports/', include('apps.custom_reports.urls')),  # Changed from 'api/reports/'
    path('api/logistics/', include('apps.logistics.urls')),
    path('api/logistics/dashboard/', include('apps.logistics_dashboard.urls')),
    path('api/vendors/',   include('apps.vendors.urls')),
    path('api/inventory/', include('apps.inventory.urls')),
    path('api/purchase/',  include('apps.purchase.urls')),
    path('api/qc/',        include('apps.qc.urls')),
    # Add to your main urlpatterns:
    path('api/projects/', include('apps.projects.urls')),
    path('api/engineering/', include('apps.engineering.urls')),
    path('api/mrp/', include('apps.mrp.urls')),
    path('api/production/', include('apps.production.urls')),
    path('api/finance/', include('apps.finance.urls')),
    path('api/field-service/', include('apps.field_service.urls')),
    path('api/crm-link/', include('apps.crm_link.urls')),
    path('api/hr/', include('apps.hr.urls')),
]

urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)