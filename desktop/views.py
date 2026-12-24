import subprocess
from urllib.parse import parse_qs

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache

import requests
from oauthlib.oauth2 import OAuth2Error

from desktop import credentials, signin, website
from upworkapi.utils import upwork_client
from upworkapi.views.auth import sign_in_with_token


def open_in_browser(url: str) -> None:
    subprocess.run(["/usr/bin/open", url], check=True)


@never_cache
def auth(request):
    """Replaces the website's /auth/: sign in through the normal browser."""
    if not credentials.has_own_key():
        return _auth_through_website(request)
    client = upwork_client.get_client()
    url, state = client.get_authorization_url()
    request.session["upwork_oauth_state"] = state
    try:
        signin.start(state, settings.UPWORK_CALLBACK_URL)
    except OSError:
        port = settings.UPWORK_CALLBACK_URL.split(":")[2].split("/")[0]
        messages.error(
            request,
            f"Another program is using port {port}, which Upwork's sign-in needs. "
            "If the Earning Graph development server is running, stop it, then "
            "sign in again. You can start it again afterwards.",
        )
        return redirect("home")
    open_in_browser(url)
    return redirect("desktop_signin")


def _auth_through_website(request):
    if not website.available():
        messages.error(
            request,
            f"Sign-in through {website.host()} is not available right now. Check "
            "your internet connection and try again later.",
        )
        return redirect("home")
    state, verifier = website.new_secrets()
    request.session["upwork_oauth_state"] = state
    # Port 0: any free port, so nothing else can be in the way.
    current = signin.start(state, "http://127.0.0.1:0/callback/", verifier)
    open_in_browser(website.authorize_url(current.port, state, verifier))
    return redirect("desktop_signin")


@never_cache
def signin_finish(request):
    """Swap the website's one-time code for the user's Upwork token."""
    current = signin.get(request.session.get("upwork_oauth_state"))
    if current is None or not current.query or not current.verifier:
        messages.warning(request, "Please start the sign-in again.")
        return redirect("home")
    del request.session["upwork_oauth_state"]  # one try per sign-in
    try:
        code = parse_qs(current.query)["code"][0]
        token = website.fetch_token(code, current.verifier)
        client = upwork_client.get_client(token)
        return sign_in_with_token(request, client, token, {})
    except (requests.RequestException, OAuth2Error):
        messages.error(request, "The sign-in did not finish. Please try again.")
        return redirect("home")


@never_cache
def signin_wait(request):
    return render(request, "desktop/signin.html", {"page_title": "Sign in"})


@never_cache
def signin_status(request):
    current = signin.get(request.session.get("upwork_oauth_state"))
    if current is None or current.expired:
        return JsonResponse({"status": "expired"})
    if current.error:
        return JsonResponse({"status": "error", "message": current.error})
    if current.query:
        if current.verifier:
            url = reverse("desktop_signin_finish")
        else:
            url = f"{reverse('callback')}?{current.query}"
        return JsonResponse({"status": "ok", "next": url})
    return JsonResponse({"status": "waiting"})


@never_cache
def setup(request):
    values = {
        "public_key": settings.UPWORK_PUBLIC_KEY,
        "callback_url": settings.UPWORK_CALLBACK_URL
        or credentials.DEFAULT_CALLBACK_URL,
    }
    error = ""
    if request.method == "POST":
        values = {
            "public_key": request.POST.get("public_key", "").strip(),
            "callback_url": request.POST.get("callback_url", "").strip(),
        }
        if "forget" in request.POST:
            credentials.forget()
            request.session.flush()  # that sign-in belonged to the removed key
            messages.success(request, "API key removed. Please sign in again.")
            return redirect("home")
        secret = request.POST.get("secret_key", "").strip()
        if not values["public_key"] or not secret:
            error = "Enter both the key and the secret."
        else:
            error = credentials.check_callback_url(values["callback_url"])
        if not error:
            try:
                credentials.save(values["public_key"], secret, values["callback_url"])
            except Exception as exc:  # keyring raises its own error types
                error = f"macOS did not save the key in the Keychain ({type(exc).__name__})."
            else:
                request.session.flush()  # tokens only work with their own key
                messages.success(request, "API key saved. Please sign in again.")
                return redirect("home")
    return render(
        request,
        "desktop/setup.html",
        {
            "page_title": "Use your own API key",
            "error": error,
            "own_key": credentials.has_own_key(),
            "website": website.host(),
            **values,
        },
    )
