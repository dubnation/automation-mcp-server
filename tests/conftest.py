"""Shared fixtures: a local HTTP server for dummy pages and a helper config."""

from __future__ import annotations

import http.server
import socketserver
import threading
from pathlib import Path

import pytest

import config as config_module

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class _Handler(http.server.SimpleHTTPRequestHandler):
    """Serves FIXTURES plus a few redirect endpoints for gate tests."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FIXTURES), **kwargs)

    def log_message(self, *args):  # keep test output quiet
        pass

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/redirect-to-self":
            self._redirect("/static_page.html")
        elif path == "/redirect-to-private":
            self._redirect("http://127.0.0.1:9/never-reachable")
        elif path == "/redirect-to-localhost":
            self._redirect(f"http://localhost:{self.server.server_address[1]}/x")
        elif path == "/redirect-self-forever":
            self._redirect("/redirect-self-forever")
        else:
            super().do_GET()


@pytest.fixture()
def http_base_url():
    """Serve tests/fixtures (+ redirect endpoints) on a random 127.0.0.1 port."""
    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler) as httpd:
        httpd.daemon_threads = True
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            httpd.shutdown()
            httpd.server_close()


@pytest.fixture()
def cfg(tmp_path):
    """Permissive test config (local testing allowed)."""
    return config_module.Config(
        {
            "allowlist": ["*"],
            "allow_private_addresses": True,
            "min_interval_seconds": 15,
        },
        config_path=tmp_path / "config.json",
    )
