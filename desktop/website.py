"""Sign in through the Earning Graph website, which holds the API secret.

The other half is ``upworkapi/views/app_signin.py``. Only sign-in and token
renewal go through the website; everything else goes straight to Upwork.
"""

import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode, urlparse

import requests
from django.conf import settings
from oauthlib.oauth2 import InvalidGrantError

TIMEOUT = 30


def _url(path: str) -> str:
    return settings.EARNING_GRAPH_SITE.rstrip("/") + path


def host() -> str:
    return urlparse(settings.EARNING_GRAPH_SITE).netloc


def available() -> bool:
    """Is the website up, and does it support signing in from the app?"""
    try:
        r = requests.get(_url("/app/"), timeout=TIMEOUT, allow_redirects=False)
        return r.status_code == 200 and r.json().get("app_signin") == 1
    except (requests.RequestException, ValueError, AttributeError):
        return False


def new_secrets():
    """(state, verifier) for one sign-in."""
    return secrets.token_urlsafe(32), secrets.token_urlsafe(48)


def authorize_url(port: int, state: str, verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    query = urlencode({"port": port, "state": state, "challenge": challenge})
    return _url("/app/authorize/") + "?" + query


def _post(path: str, data: dict) -> dict:
    r = requests.post(_url(path), data=data, timeout=TIMEOUT, allow_redirects=False)
    if r.status_code == 400:
        raise InvalidGrantError()
    r.raise_for_status()
    token = r.json()
    if not isinstance(token, dict) or not token.get("access_token"):
        raise requests.RequestException("The website did not return a token")
    # Must be stored with the token: without it the token is never renewed.
    token["expires_at"] = time.time() + int(token.get("expires_in") or 3600)
    return token


def fetch_token(code: str, verifier: str) -> dict:
    return _post("/app/token/", {"code": code, "verifier": verifier})


def refresh_token(token: dict) -> dict:
    old = token.get("refresh_token")
    if not old:
        raise InvalidGrantError()
    return {"refresh_token": old, **_post("/app/refresh/", {"refresh_token": old})}
