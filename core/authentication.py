from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework.exceptions import AuthenticationFailed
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
