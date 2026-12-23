import os
from django.contrib.auth import get_user_model
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed


class WorkHubAPIKeyAuthentication(BaseAuthentication):
    """Authenticate service-to-service requests from WorkHub via X-HRMS-API-KEY."""

    def authenticate(self, request):
        api_key = request.headers.get("X-HRMS-API-KEY")
        if not api_key:
            return None  # Fall back to normal JWT auth
        expected = os.getenv("WORKHUB_API_KEY", "")
        if not expected or api_key != expected:
            raise AuthenticationFailed("Invalid X-HRMS-API-KEY")
        User = get_user_model()
        service_user = User.objects.filter(is_superuser=True, is_active=True).first()
        if not service_user:
            raise AuthenticationFailed("No active service user configured")
        return (service_user, None)
