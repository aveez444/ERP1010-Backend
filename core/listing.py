# core/listing.py
#
# Helpers for fast list screens: optional paging and cheap user display names.

from rest_framework.pagination import PageNumberPagination


class OptionalPagination(PageNumberPagination):
    """
    Pages only when the caller asks for it (?page= or ?page_size=).
    Without those params the full list is returned exactly as before, so older screens keep working.
    """
    page_size = 25
    page_size_query_param = 'page_size'
    max_page_size = 500

    def paginate_queryset(self, queryset, request, view=None):
        if 'page' not in request.query_params and 'page_size' not in request.query_params:
            return None
        from core.pagination import stable_order
        return super().paginate_queryset(stable_order(queryset), request, view)


def display_name(user):
    """'First Last', falling back to username. Uses only already-loaded columns (no extra query)."""
    if not user:
        return None
    full = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return full or user.username


def split_param(request, name):
    """?status=NEW,LOST → ['NEW', 'LOST'] (empty list when not given)."""
    raw = request.query_params.get(name, '')
    return [v.strip() for v in raw.split(',') if v.strip()]
