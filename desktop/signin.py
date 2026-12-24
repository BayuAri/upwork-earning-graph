"""Receive Upwork's sign-in callback from the user's normal browser.

The app window and the browser do not share cookies, so the browser cannot
finish the sign-in itself. Instead:

1. ``/auth/`` in the app window stores the OAuth state in the app's session,
   starts a listener on this Mac and opens the browser.
2. Upwork (with the user's own API key) or the Earning Graph website sends the
   browser to the listener. It accepts the request only if the state matches,
   and keeps the query string in memory.
3. The app window, which has been polling, opens the page that finishes the
   sign-in in the app's session: ``/callback/`` or ``/desktop/signin/finish/``.

The port is open only between steps 1 and 2 (10 minutes at most).
"""

import hmac
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

TIMEOUT_SECONDS = 600

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Earning Graph</title></head>
<body style="font: 17px -apple-system, sans-serif; text-align: center; padding: 15vh 2rem">
<h1 style="font-size: 1.6rem">%s</h1><p>%s</p></body></html>"""


class SignIn:
    def __init__(self, state: str, callback_url: str, verifier: str = ""):
        self.state = state
        self.verifier = verifier  # only for sign-in through the website
        self.query = None
        self.error = None
        self.expires = time.monotonic() + TIMEOUT_SECONDS
        parsed = urlparse(callback_url)
        self._path = parsed.path.rstrip("/")
        # Raises OSError when another program already uses the port.
        self._server = HTTPServer(("127.0.0.1", parsed.port), self._handler())
        self._server.timeout = 0.5
        self.port = self._server.server_address[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        try:
            while (
                not self._stop.is_set()
                and not self.finished
                and time.monotonic() < self.expires
            ):
                self._server.handle_request()
        finally:
            self._server.server_close()

    @property
    def finished(self) -> bool:
        return self.query is not None or self.error is not None

    @property
    def expired(self) -> bool:
        return not self.finished and time.monotonic() >= self.expires

    def close(self):
        self._stop.set()
        self._thread.join(timeout=3)

    def receive(self, target: str) -> bool:
        """Accept a callback request if it belongs to this sign-in."""
        parsed = urlparse(target)
        if parsed.path.rstrip("/") != self._path:
            return False
        params = parse_qs(parsed.query)
        state = params.get("state", [""])[0]
        if not hmac.compare_digest(state.encode(), self.state.encode()):
            return False
        if params.get("error"):
            self.error = params.get("error_description", params["error"])[0]
        elif params.get("code"):
            self.query = parsed.query
        else:
            return False
        return True

    def _handler(self):
        signin = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5

            def do_GET(self):
                if not signin.receive(self.path):
                    status = 400
                    title = "This sign-in link is not valid"
                    text = "Go back to Earning Graph and start the sign-in again."
                elif signin.error:
                    status = 200
                    title = "Sign-in was not completed"
                    text = "Go back to Earning Graph to try again."
                else:
                    status = 200
                    title = "You can go back to Earning Graph"
                    text = "The app is finishing the sign-in. You can close this tab."
                body = (PAGE % (title, text)).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass  # the request line contains the sign-in code

        return Handler


_lock = threading.Lock()
_current = None


def start(state: str, callback_url: str, verifier: str = "") -> SignIn:
    """Begin a sign-in, replacing any earlier one."""
    global _current
    with _lock:
        if _current:
            _current.close()
            _current = None
        _current = SignIn(state, callback_url, verifier)
        return _current


def get(state) -> "SignIn | None":
    """The running sign-in, if it was started by the session with this state."""
    with _lock:
        if _current and state and hmac.compare_digest(_current.state, str(state)):
            return _current
    return None
