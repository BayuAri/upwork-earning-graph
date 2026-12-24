import requests
from django.shortcuts import render

from desktop import credentials, website
from upworkapi.middleware import UpworkTokenRefreshMiddleware


class DesktopTokenMiddleware(UpworkTokenRefreshMiddleware):
    """Renews the Upwork token with the user's own key or through the website."""

    exempt_paths = (*UpworkTokenRefreshMiddleware.exempt_paths, "/desktop/", "/logout")
    # Long reports must not outlive the token: only this middleware can renew it.
    leeway_seconds = 900

    def __call__(self, request):
        try:
            return super().__call__(request)
        except requests.RequestException:
            # Errors in pages never get here (Django handles those further in),
            # so this is the renewal itself.
            return render(request, "desktop/offline.html", status=503)

    def refresh(self, token):
        if credentials.has_own_key():
            return super().refresh(token)
        return website.refresh_token(token)
