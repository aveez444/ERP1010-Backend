from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from apps.accounts.models import TenantUser


class SingleDeviceJWTAuthentication(JWTAuthentication):
    """
    Custom JWT Authentication that validates the embedded session_key claim
    against the TenantUser's active session_key in the database.

    If the user logs in from a new device, a new session_key is written to the DB,
    causing requests from older tokens to return 401 Unauthorized.
    """

    def authenticate(self, request):
        header = self.get_header(request)
        if header is None:
            return None

        raw_token = self.get_raw_token(header)
        if raw_token is None:
            return None

        validated_token = self.get_validated_token(raw_token)
        user = self.get_user(validated_token)

        token_session_key = validated_token.get('session_key')
        if token_session_key:
            tenant_id = getattr(request, 'tenant_id', None)
            tu_qs = TenantUser.objects.filter(user=user)
            if tenant_id:
                tu_qs = tu_qs.filter(tenant_id=tenant_id)
            tenant_user = tu_qs.first()

            if tenant_user and str(tenant_user.session_key) != str(token_session_key):
                raise AuthenticationFailed("Session expired. Logged in from another device.")

        return user, validated_token


class TenantMemberJWTAuthentication(JWTAuthentication):
    """
    The normal JWT sign-in, plus: the company in the X-Tenant-ID header (request.tenant, set by
    core.tenant_middleware) must be the signed-in user's own company. Without this, a login of one company
    could read and change another company's data just by sending that company's id in the header.

    - Login of another company  -> 403 (stays signed in; the request is simply refused)
    - Membership switched off   -> 401 (the website signs the user out, as for an expired token)
    Requests without a company (login, password reset, Finance API keys) are not affected.
    """

    def authenticate(self, request):
        result = super().authenticate(request)
        tenant = getattr(request, 'tenant', None)
        if result is None or tenant is None:
            return result
        member = TenantUser.objects.filter(user=result[0], tenant=tenant).values_list('is_active', flat=True).first()
        if member is None:
            raise PermissionDenied('You do not belong to this company.')
        if not member:
            raise AuthenticationFailed('Your access to this company has been switched off.')
        return result
