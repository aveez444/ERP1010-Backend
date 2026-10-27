# core/pagination.py

from rest_framework.pagination import PageNumberPagination


def stable_order(queryset):
    """
    A list without a fixed order can show the same row on two pages and skip another (the database may return
    rows in any order between two page requests). Unsorted lists are paged newest first instead.
    """
    if getattr(queryset, 'ordered', True):
        return queryset
    names = {f.name for f in queryset.model._meta.get_fields()}
    return queryset.order_by('-created_at', '-pk') if 'created_at' in names else queryset.order_by('-pk')


class CustomPageNumberPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 10000

    def paginate_queryset(self, queryset, request, view=None):
        return super().paginate_queryset(stable_order(queryset), request, view)
