# core/compression.py

from django.middleware.gzip import GZipMiddleware


class JsonGZipMiddleware(GZipMiddleware):
    """
    Gzip JSON API responses. Big lists (e.g. /api/enquiries/ is several MB)
    shrink about 15x, so pages load much faster over the internet.

    Left untouched on purpose:
      - /api/accounts/ (sign-in, tokens, password reset)
      - file downloads / streaming responses (PDFs, Excel, images)
      - anything that is not JSON
    Browsers that don't send "Accept-Encoding: gzip" get the normal response.
    """

    def process_response(self, request, response):
        if request.path.startswith('/api/accounts/'):
            return response
        if response.streaming:
            return response
        if not response.get('Content-Type', '').startswith('application/json'):
            return response
        return super().process_response(request, response)
