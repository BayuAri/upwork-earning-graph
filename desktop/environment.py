"""Paths and environment variables for the desktop app.

``prepare()`` must run before Django settings are imported: the website's
settings read everything from the environment.
"""

import os
import secrets
import time
from pathlib import Path

APP_NAME = "Earning Graph"
# Holds the API secret and signs users in; see upworkapi/views/app_signin.py.
WEBSITE = "https://upwork.aijogja.com"
CACHE_MAX_AGE_SECONDS = 24 * 3600  # Upwork allows keeping API data for 24h


def data_dir() -> Path:
    override = os.environ.get("EARNING_GRAPH_HOME")
    if override:
        return Path(override)
    return Path.home() / "Library" / "Application Support" / APP_NAME


def cache_dir() -> Path:
    override = os.environ.get("EARNING_GRAPH_HOME")
    if override:
        return Path(override) / "cache"
    return Path.home() / "Library" / "Caches" / APP_NAME


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _django_secret(folder: Path) -> str:
    """A random key for this Mac, created on first run."""
    path = folder / "django-secret"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(50))
    return path.read_text()


def purge_old_cache(folder: Path) -> None:
    """Django only removes expired files when they are read again."""
    limit = time.time() - CACHE_MAX_AGE_SECONDS
    for path in folder.glob("*.djcache"):
        try:
            if path.stat().st_mtime < limit:
                path.unlink()
        except OSError:
            pass


def prepare() -> None:
    data = _private_dir(data_dir())
    cache = _private_dir(cache_dir())
    purge_old_cache(cache)
    os.environ.update(
        {
            "DJANGO_SETTINGS_MODULE": "desktop.settings",
            "SECRET_KEY": _django_secret(data),
            "DEBUG": "False",
            "ALLOWED_HOSTS": "127.0.0.1",
            "DATABASE_URL": "sqlite://:memory:",  # replaced in desktop.settings
            "DJANGO_CACHE_DIR": str(cache),
            "DJANGO_ADMINS": "",
            "GOOGLE_ANALYTICS_ID": "",
            "USE_AWS_S3": "False",
            # Filled in from the Keychain once Django is running.
            "UPWORK_PUBLIC_KEY": "",
            "UPWORK_SECRET_KEY": "",
            "UPWORK_CALLBACK_URL": "",
            # The sign-in callback is http://127.0.0.1, which never leaves the Mac.
            "OAUTHLIB_INSECURE_TRANSPORT": "1",
        }
    )
    for name in ("DJANGO_CACHE_LOCATION", "DJANGO_CACHE_BACKEND"):
        os.environ.pop(name, None)
