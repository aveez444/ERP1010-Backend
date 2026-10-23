# core/tenant_middleware.py

from django.http import JsonResponse
from apps.tenants.models import Tenant
import re

class TenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Define public endpoints that don't need tenant header
        public_paths = [
            '/admin/',
            '/media/',
            '/api/accounts/login/',
            '/api/accounts/token/refresh/',
            # Add these password reset endpoints
            '/api/accounts/forgot-password/',
            '/api/accounts/validate-reset-token/',
            '/api/accounts/reset-password/',
            '/api/crm-link/webhook/',          # the CRM's messages: the address names the company, the signature proves it
        ]
        
        # Check if current path is public
        for path in public_paths:
            if request.path.startswith(path):
                return self.get_response(request)
        
        # For all other endpoints, require tenant header
        tenant_id = request.headers.get('X-Tenant-ID')

        # Finance API keys belong to one company, so programs using one need no tenant header.
        if not tenant_id and request.path.startswith('/api/finance/'):
            from apps.finance.apikeys import find, raw_from_request
            raw = raw_from_request(request)
            if raw:
                key = find(raw)
                if not key or not key.is_active:
                    return JsonResponse({"error": "This API key is not valid or has been switched off."}, status=401)
                request.tenant = key.tenant
                return self.get_response(request)

        if not tenant_id:
            return JsonResponse(
                {"error": "X-Tenant-ID header missing"},
                status=400
            )

        try:
            tenant = Tenant.objects.get(
                id=tenant_id,
                is_active=True
            )
            request.tenant = tenant
        except Tenant.DoesNotExist:
            return JsonResponse(
                {"error": "Invalid or inactive tenant"},
                status=404
            )

        return self.get_response(request)