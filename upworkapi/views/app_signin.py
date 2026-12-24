"""Sign-in for the Mac app, so its users need no Upwork API key.

The API secret stays on this server. The app opens ``/app/authorize/`` in the
user's browser; after Upwork approves, the normal ``/callback/`` hands over to
``finish()``, which sends a one-time code to the app on the same computer. The
app swaps it at ``/app/token/`` for that user's own Upwork token, proving with
a PKCE verifier that it is the app that started the sign-in. Later it renews
the token at ``/app/refresh/``.

Nothing is kept here: a token waits in the cache for a minute at most, and no
user is created or logged in on the website.
"""

import base64
import hashlib
import hmac
import logging
import re
import secrets
from urllib.parse import urlencode

from django.core.cache import cache
from django.http import HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from oauthlib.oauth2 import OAuth2Error

from upworkapi import middleware
from upworkapi.utils import upwork_client

logger = logging.getLogger(__name__)

SESSION_KEY = "app_signin"
CODE_SECONDS = 60
STATE_RX = re.compile(r"[A-Za-z0-9_-]{20,128}")
CHALLENGE_RX = re.compile(r"[A-Za-z0-9_-]{43}")
TOKEN_FIELDS = ("access_token", "refresh_token", "token_type", "expires_in")


def challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _cache_key(code: str) -> str:
    # Hashed, so that reading the cache does not reveal usable codes.
    return "app_signin:" + hashlib.sha256(code.encode()).hexdigest()


def _public_token(token) -> dict:
    return {k: token[k] for k in TOKEN_FIELDS if token.get(k) is not None}


@never_cache
@require_GET
def status(request):
    """Lets the app check that this website supports app sign-in."""
    return JsonResponse({"app_signin": 1})


@never_cache
@require_GET
def authorize(request):
    port = request.GET.get("port", "")
    state = request.GET.get("state", "")
    challenge = request.GET.get("challenge", "")
    if (
        not re.fullmatch(r"[0-9]{4,5}", port)
        or not 1024 <= int(port) <= 65535
        or not STATE_RX.fullmatch(state)
        or not CHALLENGE_RX.fullmatch(challenge)
    ):
        return HttpResponseBadRequest(
            "This sign-in link is not valid. Start again from the Earning Graph app."
        )
    url, upwork_state = upwork_client.get_client().get_authorization_url()
    request.session[SESSION_KEY] = {
        "upwork_state": upwork_state,
        "port": int(port),
        "state": state,
        "challenge": challenge,
    }
    return redirect(url)


def pending(request):
    """The app sign-in this callback belongs to, if any."""
    data = request.session.get(SESSION_KEY)
    state = request.GET.get("state") or ""
    if data and hmac.compare_digest(data["upwork_state"].encode(), state.encode()):
        return data
    return None


def finish(request, data, authorization_response):
    """Called by the website's callback view for app sign-ins."""
    del request.session[SESSION_KEY]
    result = {"state": data["state"]}
    if request.GET.get("error"):
        result["error"] = request.GET.get("error_description") or request.GET["error"]
    elif not request.GET.get("code"):
        result["error"] = "Upwork did not return a sign-in code."
    else:
        try:
            token = upwork_client.get_client().get_access_token(authorization_response)
        except Exception:
            logger.exception("App sign-in: Upwork did not return a token")
            result["error"] = "Upwork did not complete the sign-in."
        else:
            code = secrets.token_urlsafe(32)
            cache.set(
                _cache_key(code),
                {"token": _public_token(token), "challenge": data["challenge"]},
                CODE_SECONDS,
            )
            result["code"] = code
    # Always the user's own computer; only the port comes from the app.
    return HttpResponseRedirect(
        f"http://127.0.0.1:{data['port']}/callback/?{urlencode(result)}"
    )


@csrf_exempt  # called by the app, which has no cookies here
@never_cache
@require_POST
def token(request):
    key = _cache_key(request.POST.get("code", ""))
    saved = cache.get(key)
    # delete() reports whether the entry was still there: each code works once.
    if not saved or not cache.delete(key):
        return JsonResponse({"error": "invalid_grant"}, status=400)
    challenge = challenge_for(request.POST.get("verifier", ""))
    if not hmac.compare_digest(challenge, saved["challenge"]):
        return JsonResponse({"error": "invalid_grant"}, status=400)
    return JsonResponse(saved["token"])


@csrf_exempt
@never_cache
@require_POST
def refresh(request):
    refresh_token = request.POST.get("refresh_token", "")
    if not refresh_token or len(refresh_token) > 4096:
        return JsonResponse({"error": "invalid_request"}, status=400)
    try:
        # Without an access token oauthlib has nothing to send but this.
        renewed = middleware._refresh_token({"refresh_token": refresh_token})
    except OAuth2Error:
        return JsonResponse({"error": "invalid_grant"}, status=400)
    except Exception:
        logger.exception("App token renewal failed")
        return JsonResponse({"error": "temporarily_unavailable"}, status=503)
    return JsonResponse(_public_token(renewed))
