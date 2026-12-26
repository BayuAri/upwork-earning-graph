"""Earning Graph as a macOS app: a local server and a window showing it."""

import sys
import threading

from desktop import environment


def start_server():
    """Start Django on a free local port and return (server, base URL)."""
    environment.prepare()

    import django

    django.setup()

    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from waitress.server import create_server

    call_command("migrate", interactive=False, verbosity=0)
    call_command("clearsessions")

    # StaticFilesHandler also serves CSS and JS with DEBUG off.
    application = StaticFilesHandler(get_wsgi_application())
    server = create_server(application, host="127.0.0.1", port=0, threads=8)
    threading.Thread(target=server.run, daemon=True).start()
    return server, f"http://127.0.0.1:{server.effective_port}"


def smoke_test() -> int:
    """Check a build without opening a window or reading the Keychain."""
    import tempfile
    import urllib.request
    from os import environ

    with tempfile.TemporaryDirectory() as home:
        environ["EARNING_GRAPH_HOME"] = home
        _, base = start_server()
        from django.conf import settings

        from desktop import credentials

        checks = [("/", "Authentication")]
        ok = True
        for round_ in (1, 2):
            for path, text in checks:
                with urllib.request.urlopen(base + path, timeout=20) as r:
                    found = r.status == 200 and text in r.read().decode()
                print(f"{'ok  ' if found else 'FAIL'} {path}")
                ok = ok and found
            if round_ == 1:
                credentials.apply("k", "s", credentials.DEFAULT_CALLBACK_URL)
                checks = [
                    ("/", "Authentication"),
                    ("/about/", "Earning Graph"),
                    ("/static/js/highcharts.js", "Highcharts"),
                    ("/static/css/bootstrap.min.css", "Bootstrap"),
                    ("/admin/login/", "Django administration"),
                    ("/desktop/setup/", "You are using your own API key"),
                ]
        from keyring.backends.macOS import Keyring  # noqa: F401  (is it bundled?)
        import webview  # noqa: F401

        ok = ok and settings.DEBUG is False
        print("Smoke test passed" if ok else "Smoke test FAILED")
        return 0 if ok else 1


def main() -> int:
    if "--smoke-test" in sys.argv:
        return smoke_test()

    server, base = start_server()

    import webview
    from webview.menu import Menu, MenuAction, MenuSeparator

    from desktop import credentials

    try:
        credentials.load()
    except Exception as exc:  # Keychain locked or access refused
        print(f"Keychain not readable: {type(exc).__name__}", file=sys.stderr)

    webview.settings["ALLOW_DOWNLOADS"] = True
    window = webview.create_window(
        environment.APP_NAME, base + "/", width=1360, height=900, min_size=(900, 600)
    )

    def go(path):
        return lambda: window.load_url(base + path)

    menu = [
        Menu(
            "Go",
            [
                MenuAction("Home", go("/")),
                MenuAction("Back", lambda: window.evaluate_js("history.back()")),
                MenuAction("Reload", lambda: window.evaluate_js("location.reload()")),
                MenuSeparator(),
                MenuAction("Should I Apply?", go("/market/feasibility/")),
                MenuAction("Market Insight", go("/market/insight/")),
                MenuAction("My Proposals", go("/proposals/")),
                MenuSeparator(),
                MenuAction("Use Your Own API Key…", go("/desktop/setup/")),
            ],
        )
    ]
    webview.start(
        menu=menu,
        private_mode=False,  # stay signed in between launches
        storage_path=str(environment.data_dir() / "webview"),
    )
    server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
