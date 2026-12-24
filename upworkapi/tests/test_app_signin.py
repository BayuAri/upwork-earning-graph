from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from oauthlib.oauth2 import InvalidGrantError

from upworkapi.views.app_signin import challenge_for

VERIFIER = "v" * 60
STATE = "app-state-0123456789-abcdef"
TOKEN = {
    "access_token": "AT",
    "refresh_token": "RT",
    "token_type": "Bearer",
    "expires_in": 86400,
    "expires_at": 1,
}


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    UPWORK_SECRET_KEY="server-secret",
)
class AppSignInTests(TestCase):
    def setUp(self):
        cache.clear()
        self.upwork = MagicMock()
        self.upwork.get_authorization_url.return_value = (
            "https://www.upwork.com/authorize?state=upwork-state",
            "upwork-state",
        )
        self.upwork.get_access_token.return_value = dict(TOKEN)
        for module in ("app_signin", "auth"):
            p = patch(
                f"upworkapi.views.{module}.upwork_client.get_client",
                return_value=self.upwork,
            )
            p.start()
            self.addCleanup(p.stop)

    def authorize(self, **changes):
        query = {
            "port": "54321",
            "state": STATE,
            "challenge": challenge_for(VERIFIER),
            **changes,
        }
        return self.client.get("/app/authorize/", query)

    def sign_in(self):
        self.authorize()
        response = self.client.get("/callback/?code=upwork-code&state=upwork-state")
        self.assertEqual(response.status_code, 302)
        url = urlparse(response["Location"])
        self.assertEqual((url.scheme, url.netloc), ("http", "127.0.0.1:54321"))
        return {k: v[0] for k, v in parse_qs(url.query).items()}, response

    def swap(self, code, verifier=VERIFIER):
        # A separate client that enforces CSRF, like the real app.
        return Client(enforce_csrf_checks=True).post(
            "/app/token/", {"code": code, "verifier": verifier}
        )

    def test_full_sign_in(self):
        result, response = self.sign_in()
        self.assertEqual(result["state"], STATE)
        self.assertNotIn("AT", response["Location"])
        response = self.swap(result["code"])
        self.assertEqual(
            response.json(),
            {k: v for k, v in TOKEN.items() if k != "expires_at"},
        )
        self.assertIn("no-store", response["Cache-Control"])
        # Nothing stays on the website.
        self.assertFalse(User.objects.exists())
        self.assertNotIn("token", self.client.session)
        self.assertNotIn("app_signin", self.client.session)

    def test_code_works_once(self):
        result, _ = self.sign_in()
        self.assertEqual(self.swap(result["code"]).status_code, 200)
        self.assertEqual(self.swap(result["code"]).status_code, 400)

    def test_wrong_verifier_gets_nothing_and_burns_the_code(self):
        result, _ = self.sign_in()
        self.assertEqual(self.swap(result["code"], "x" * 60).status_code, 400)
        self.assertEqual(self.swap(result["code"]).status_code, 400)

    def test_rejects_bad_requests(self):
        for changes in (
            {"port": "80"},
            {"port": "99999"},
            {"port": "8000@evil.example"},
            {"state": "short"},
            {"state": STATE + "&x=\n"},
            {"challenge": "plain"},
        ):
            self.assertEqual(self.authorize(**changes).status_code, 400, changes)
        self.upwork.get_authorization_url.assert_not_called()

    def test_declined_is_reported_to_the_app(self):
        self.authorize()
        response = self.client.get("/callback/?error=access_denied&state=upwork-state")
        self.assertIn("error=access_denied", response["Location"])
        self.assertNotIn("code=", response["Location"])

    def test_other_state_is_not_an_app_sign_in(self):
        self.authorize()
        self.client.get("/callback/?error=x&state=another")
        self.assertIn("app_signin", self.client.session)

    @patch("upworkapi.middleware.OAuth2Session")
    def test_refresh(self, session):
        session.return_value.refresh_token.return_value = {
            **TOKEN,
            "access_token": "AT2",
        }
        app = Client(enforce_csrf_checks=True)
        response = app.post("/app/refresh/", {"refresh_token": "RT"})
        self.assertEqual(response.json()["access_token"], "AT2")
        self.assertNotContains(response, "server-secret")
        sent = session.return_value.refresh_token.call_args.kwargs
        self.assertEqual(sent["refresh_token"], "RT")
        self.assertEqual(sent["client_secret"], "server-secret")

        session.return_value.refresh_token.side_effect = InvalidGrantError()
        response = app.post("/app/refresh/", {"refresh_token": "old"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(app.post("/app/refresh/").status_code, 400)
        self.assertEqual(app.get("/app/refresh/").status_code, 405)
