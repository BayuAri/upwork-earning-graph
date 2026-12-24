import os
import socket
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import requests
from django.conf import settings
from django.http import HttpResponse
from django.test import SimpleTestCase, TestCase, override_settings

from oauthlib.oauth2 import InvalidGrantError

from desktop import credentials, environment, signin, website

TEMPLATES = [
    {
        **settings.TEMPLATES[0],
        "DIRS": [
            os.path.join(settings.BASE_DIR, "templates"),
            os.path.join(settings.BASE_DIR, "desktop", "templates"),
        ],
    }
]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class CredentialTests(SimpleTestCase):
    def test_callback_url_must_be_local(self):
        ok = credentials.check_callback_url
        self.assertEqual(ok("http://127.0.0.1:8000/callback/"), "")
        self.assertEqual(ok("http://localhost:8000/callback"), "")
        for bad in (
            "https://upwork.example.com/callback/",
            "http://127.0.0.1/callback/",
            "http://127.0.0.1:80/callback/",
            "http://127.0.0.1:99999/callback/",
            "",
        ):
            self.assertTrue(ok(bad), bad)

    @override_settings(
        UPWORK_PUBLIC_KEY="", UPWORK_SECRET_KEY="", UPWORK_CALLBACK_URL=""
    )
    def test_round_trip(self):
        store = {}
        keychain = MagicMock()
        keychain.set_password.side_effect = lambda s, a, v: store.update({(s, a): v})
        keychain.get_password.side_effect = lambda s, a: store.get((s, a))
        with patch("desktop.credentials._keychain", return_value=keychain):
            self.assertFalse(credentials.load())
            self.assertFalse(credentials.has_own_key())
            credentials.save("pub", "sec", credentials.DEFAULT_CALLBACK_URL)
            credentials.apply("", "", "")
            self.assertTrue(credentials.load())
            with patch.dict(os.environ, {"EARNING_GRAPH_HOME": "/tmp/test-copy"}):
                self.assertFalse(credentials.load())
        self.assertEqual(settings.UPWORK_SECRET_KEY, "sec")
        self.assertTrue(credentials.has_own_key())


class EnvironmentTests(SimpleTestCase):
    def test_old_cache_is_removed(self):
        with tempfile.TemporaryDirectory() as d:
            old, new = Path(d) / "a.djcache", Path(d) / "b.djcache"
            old.touch()
            new.touch()
            past = time.time() - 25 * 3600
            os.utime(old, (past, past))
            environment.purge_old_cache(Path(d))
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())


class SignInTests(SimpleTestCase):
    def setUp(self):
        self.base = f"http://127.0.0.1:{free_port()}/callback"
        self.signin = signin.SignIn("good-state", self.base + "/")
        self.addCleanup(self.signin.close)

    def test_rejects_other_requests_then_accepts(self):
        for bad in (
            "/?code=x&state=wrong",
            "/?code=x",
            "/?state=good-state",
            "/other?code=x&state=good-state",
        ):
            self.assertEqual(get(self.base + bad)[0], 400, bad)
        self.assertFalse(self.signin.finished)
        status, body = get(self.base + "?code=abc&state=good-state")
        self.assertEqual(status, 200)
        self.assertIn("go back to Earning Graph", body)
        self.assertNotIn("abc", body)
        self.assertEqual(self.signin.query, "code=abc&state=good-state")

    def test_port_closes_after_callback(self):
        get(self.base + "?code=abc&state=good-state")
        self.signin._thread.join(timeout=3)
        with self.assertRaises(urllib.error.URLError):
            get(self.base + "?code=abc&state=good-state")

    def test_declined(self):
        get(self.base + "?error=access_denied&state=good-state")
        self.assertEqual(self.signin.error, "access_denied")
        self.assertIsNone(self.signin.query)


@override_settings(
    ROOT_URLCONF="desktop.urls",
    TEMPLATES=TEMPLATES,
    MIDDLEWARE=[
        m.replace(
            "upworkapi.middleware.UpworkTokenRefreshMiddleware",
            "desktop.middleware.DesktopTokenMiddleware",
        )
        for m in settings.MIDDLEWARE
    ],
    EARNING_GRAPH_SITE="https://site.example",
    UPWORK_PUBLIC_KEY="pub",
    UPWORK_SECRET_KEY="sec",
)
class DesktopViewTests(TestCase):
    @override_settings(UPWORK_CALLBACK_URL="")
    def test_setup_saves_key_and_never_shows_secret(self):
        with patch("desktop.credentials._keychain") as keychain:
            response = self.client.post(
                "/desktop/setup/",
                {
                    "public_key": "pub",
                    "secret_key": "top-secret",
                    "callback_url": "https://example.com/",
                },
            )
            self.assertContains(response, "must start with")
            self.assertNotContains(response, "top-secret")
            keychain.assert_not_called()
            response = self.client.post(
                "/desktop/setup/",
                {
                    "public_key": "pub",
                    "secret_key": "top-secret",
                    "callback_url": credentials.DEFAULT_CALLBACK_URL,
                },
            )
        self.assertRedirects(response, "/")
        keychain.return_value.set_password.assert_called_once()
        self.assertNotContains(self.client.get("/desktop/setup/"), "top-secret")

    @patch("desktop.views.open_in_browser")
    def test_browser_sign_in_reaches_the_app_session(self, open_browser):
        callback = f"http://127.0.0.1:{free_port()}/callback/"
        with self.settings(UPWORK_CALLBACK_URL=callback):
            response = self.client.get("/auth/")
            self.addCleanup(lambda: signin._current.close())
            self.assertRedirects(response, "/desktop/signin/")
            status = "/desktop/signin/status/"
            self.assertEqual(self.client.get(status).json()["status"], "waiting")

            upwork = urlparse(open_browser.call_args.args[0])
            self.assertEqual(upwork.hostname, "www.upwork.com")
            state = parse_qs(upwork.query)["state"][0]
            get(f"{callback}?code=the-code&state={state}")

            # Another session on this Mac cannot pick up the code.
            self.assertEqual(
                self.client_class().get(status).json()["status"], "expired"
            )
            data = self.client.get(status).json()
            self.assertEqual(data["status"], "ok")

            with patch("upworkapi.views.auth.upwork_client") as upwork_client:
                upwork_client.get_client.return_value.get_access_token.side_effect = (
                    RuntimeError("stop here")
                )
                self.client.get(data["next"])
            sent = upwork_client.get_client.return_value.get_access_token.call_args
            self.assertEqual(sent.args[0], f"{callback}?code=the-code&state={state}")

    @patch("desktop.views.open_in_browser")
    def test_busy_port_is_explained(self, open_browser):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            with self.settings(
                UPWORK_CALLBACK_URL=f"http://127.0.0.1:{port}/callback/"
            ):
                response = self.client.get("/auth/", follow=True)
        self.assertContains(response, f"Another program is using port {port}")
        open_browser.assert_not_called()

    # --- sign-in through the website (no own API key) ---

    def start_website_signin(self):
        with patch("desktop.website.available", return_value=True), patch(
            "desktop.views.open_in_browser"
        ) as open_browser:
            response = self.client.get("/auth/")
        self.addCleanup(lambda: signin._current.close())
        self.assertRedirects(response, "/desktop/signin/")
        url = urlparse(open_browser.call_args.args[0])
        self.assertEqual(url.netloc + url.path, "site.example/app/authorize/")
        return {k: v[0] for k, v in parse_qs(url.query).items()}

    @override_settings(UPWORK_SECRET_KEY="")
    def test_website_sign_in(self):
        sent = self.start_website_signin()
        self.assertEqual(set(sent), {"port", "state", "challenge"})
        get(
            f"http://127.0.0.1:{sent['port']}/callback/?code=once&state={sent['state']}"
        )
        data = self.client.get("/desktop/signin/status/").json()
        self.assertEqual(data["next"], "/desktop/signin/finish/")
        self.assertNotIn("once", str(data))

        token = {"access_token": "AT", "refresh_token": "RT", "expires_in": 86400}
        with patch("desktop.website.requests.post") as post, patch(
            "desktop.views.sign_in_with_token", return_value=HttpResponse("in")
        ) as finish:
            post.return_value = MagicMock(status_code=200, json=lambda: token)
            self.assertContains(self.client.get(data["next"]), "in")
            self.assertEqual(finish.call_args.args[2]["access_token"], "AT")
            form = post.call_args.kwargs["data"]
            self.assertEqual(form["code"], "once")
            from upworkapi.views.app_signin import challenge_for

            self.assertEqual(challenge_for(form["verifier"]), sent["challenge"])
            self.assertRedirects(self.client.get(data["next"]), "/")
            self.assertEqual(post.call_count, 1)

    @override_settings(UPWORK_SECRET_KEY="")
    @patch("desktop.views.open_in_browser")
    @patch("desktop.website.requests.get")
    def test_website_without_app_sign_in(self, site_get, open_browser):
        site_get.return_value = MagicMock(status_code=404)
        response = self.client.get("/auth/", follow=True)
        self.assertContains(response, "through site.example is not available")
        site_get.side_effect = requests.ConnectionError()
        self.assertContains(self.client.get("/auth/", follow=True), "not available")
        open_browser.assert_not_called()

    def expired_session(self):
        session = self.client.session
        session["token"] = {
            "access_token": "old",
            "refresh_token": "RT",
            "expires_at": 1,
        }
        session.save()

    @override_settings(UPWORK_SECRET_KEY="")
    @patch("desktop.website.requests.post")
    def test_renewal_goes_through_the_website(self, post):
        self.expired_session()
        post.side_effect = requests.ConnectionError()
        response = self.client.get("/about/")
        self.assertContains(response, "You are still signed in", status_code=503)
        self.assertEqual(self.client.session["token"]["access_token"], "old")

        post.side_effect = None
        post.return_value = MagicMock(
            status_code=200, json=lambda: {"access_token": "new", "expires_in": 86400}
        )
        self.assertEqual(self.client.get("/about/").status_code, 200)
        token = self.client.session["token"]
        self.assertEqual((token["access_token"], token["refresh_token"]), ("new", "RT"))
        self.assertAlmostEqual(token["expires_at"], time.time() + 86400, delta=60)
        # ...so the next expiry is noticed too.
        session = self.client.session
        session["token"] = {**token, "expires_at": time.time() - 1}
        session.save()
        self.client.get("/about/")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(post.call_args.args[0], "https://site.example/app/refresh/")

    @patch("desktop.website.requests.post")
    @patch("upworkapi.middleware._refresh_token")
    def test_own_key_renews_directly_with_upwork(self, refresh, post):
        refresh.return_value = {"access_token": "new", "expires_in": 86400}
        self.expired_session()
        with self.settings(UPWORK_CALLBACK_URL=credentials.DEFAULT_CALLBACK_URL):
            self.client.get("/about/")
        refresh.assert_called_once()
        post.assert_not_called()

    def test_removing_the_key_signs_out(self):
        self.expired_session()
        with self.settings(UPWORK_CALLBACK_URL=credentials.DEFAULT_CALLBACK_URL), patch(
            "desktop.credentials._keychain"
        ) as keychain:
            response = self.client.post("/desktop/setup/", {"forget": "1"})
            self.assertRedirects(response, "/")
            keychain.return_value.delete_password.assert_called_once()
            self.assertFalse(credentials.has_own_key())
        self.assertNotIn("token", self.client.session)

    def test_website_endpoints_are_off_in_the_app(self):
        for path in ("/app/", "/app/authorize/", "/app/token/", "/app/refresh/"):
            self.assertEqual(self.client.get(path).status_code, 404, path)


@override_settings(EARNING_GRAPH_SITE="https://site.example/")
class WebsiteTests(SimpleTestCase):
    @patch("desktop.website.requests.post")
    def test_errors(self, post):
        post.return_value = MagicMock(status_code=400)
        with self.assertRaises(InvalidGrantError):
            website.fetch_token("c", "v")
        post.return_value = MagicMock(status_code=200, json=lambda: {})
        with self.assertRaises(requests.RequestException):
            website.fetch_token("c", "v")
        with self.assertRaises(InvalidGrantError):
            website.refresh_token({"access_token": "a"})
