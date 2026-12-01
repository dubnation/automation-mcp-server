"""Shared fixtures: a local HTTP server for dummy pages and a helper config."""

from __future__ import annotations

import http.server
import socketserver
import threading
from pathlib import Path

import pytest

import config as config_module

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture()
def http_base_url():
    """Serve tests/fixtures on a random 127.0.0.1 port for the duration of a test."""
    handler = http.server.SimpleHTTPRequestHandler
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as httpd:

        class ServeDirectory(handler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(FIXTURES), **kwargs)

        httpd.RequestHandlerClass = ServeDirectory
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
