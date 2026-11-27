from rest_framework.permissions import SAFE_METHODS, BasePermission

from apps.accounts.models import TenantUser


class ReadMemberWriteManager(BasePermission):
    """
    Any member of the company can read engineering data.
    Changing it needs the company's manager role, or the matching Django model permission
    (so an engineer who is not a manager can be given access in Django admin).
    """
    message = "Only managers (or users given engineering permissions) can change BOMs, routings and work centres."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return True
        if request.user.is_superuser:
            return True
        role = TenantUser.objects.filter(user=request.user, tenant=request.tenant).values_list('role', flat=True).first()
        if role == 'manager':
            return True
        model = getattr(getattr(view, 'queryset', None), 'model', None)
        if model is None:
            return False
        action = {'POST': 'add', 'PUT': 'change', 'PATCH': 'change', 'DELETE': 'delete'}.get(request.method, 'change')
        return request.user.has_perm(f"{model._meta.app_label}.{action}_{model._meta.model_name}")
