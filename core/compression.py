# core/compression.py

from django.middleware.gzip import GZipMiddleware


class ApiGZipMiddleware(GZipMiddleware):
    """
    Gzip API responses (the enquiry list shrinks from ~100 KB to ~6 KB on the wire).
    Sign-in / token endpoints are left uncompressed so tokens are never sent through gzip (BREACH-style attacks).
    """
    SKIP_PREFIXES = ('/api/accounts/',)

    def process_response(self, request, response):
        if request.path.startswith(self.SKIP_PREFIXES):
            return response
        return super().process_response(request, response)
