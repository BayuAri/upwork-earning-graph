"""The website's settings, adjusted to run inside the macOS app."""

import os

from desktop.environment import WEBSITE, data_dir
from upwork_earning_graph.settings import *  # noqa: F401,F403
from upwork_earning_graph.settings import BASE_DIR, MIDDLEWARE, TEMPLATES

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(data_dir() / "earning-graph.sqlite3"),
        "OPTIONS": {"timeout": 20},
    }
}

ROOT_URLCONF = "desktop.urls"
MIDDLEWARE = [
    (
        "desktop.middleware.DesktopTokenMiddleware"
        if name == "upworkapi.middleware.UpworkTokenRefreshMiddleware"
        else name
    )
    for name in MIDDLEWARE
]
# EARNING_GRAPH_SITE points a development build at a local website.
EARNING_GRAPH_SITE = os.environ.get("EARNING_GRAPH_SITE") or WEBSITE
TEMPLATES[0]["DIRS"] = [
    os.path.join(BASE_DIR, "templates"),
    os.path.join(BASE_DIR, "desktop", "templates"),
]

# Nothing sits in front of the app, so forwarded headers are never genuine.
SECURE_PROXY_SSL_HEADER = None
USE_X_FORWARDED_HOST = False

# The app window has no browser buttons, so pages show their own.
DESKTOP_APP = True
