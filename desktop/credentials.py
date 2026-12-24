"""The user's own Upwork API key, kept in the macOS Keychain.

Optional: without one, sign-in goes through the website (see website.py).
"""

import json
import os
from urllib.parse import urlparse

from django.conf import settings

SERVICE = "Earning Graph"
ACCOUNT = "upwork-api-key"
DEFAULT_CALLBACK_URL = "http://127.0.0.1:8000/callback/"


def _account() -> str:
    # A copy with its own data folder (for testing) also gets its own key.
    home = os.environ.get("EARNING_GRAPH_HOME")
    return f"{ACCOUNT}:{home}" if home else ACCOUNT


def _keychain():
    from keyring.backends.macOS import Keyring

    return Keyring()


def check_callback_url(url: str) -> str:
    """Return a message when the app cannot receive this callback, else ''."""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return "The callback URL is not valid."
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost"):
        return "The callback URL must start with http://127.0.0.1 or http://localhost."
    if not port or port < 1024:
        return "The callback URL needs a port of 1024 or higher, for example :8000."
    return ""


def apply(public_key: str, secret_key: str, callback_url: str) -> None:
    """Use this key for every request from now on."""
    settings.UPWORK_PUBLIC_KEY = public_key
    settings.UPWORK_SECRET_KEY = secret_key
    settings.UPWORK_CALLBACK_URL = callback_url


def save(public_key: str, secret_key: str, callback_url: str) -> None:
    value = json.dumps(
        {"public": public_key, "secret": secret_key, "callback": callback_url}
    )
    _keychain().set_password(SERVICE, _account(), value)
    apply(public_key, secret_key, callback_url)


def load() -> bool:
    raw = _keychain().get_password(SERVICE, _account())
    if not raw:
        return False
    try:
        value = json.loads(raw)
        apply(value["public"], value["secret"], value["callback"])
    except (ValueError, KeyError, TypeError):
        return False
    return True


def forget() -> None:
    """Remove the key; sign-in goes through the website again."""
    if _keychain().get_password(SERVICE, _account()):
        _keychain().delete_password(SERVICE, _account())
    apply("", "", "")


def has_own_key() -> bool:
    return bool(
        settings.UPWORK_PUBLIC_KEY
        and settings.UPWORK_SECRET_KEY
        and settings.UPWORK_CALLBACK_URL
    )
