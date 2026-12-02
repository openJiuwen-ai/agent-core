# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"Loopback tests for JiuwenBox authentication and redirects."

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock

import pytest

from openjiuwen.extensions.sys_operation.sandbox.providers import jiuwenbox


@pytest.fixture
def jiuwenbox_endpoints(monkeypatch):
    "Run two origins without requiring a JiuwenBox deployment."
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(jiuwenbox, "_service_token_resolver", None)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.server.server_port, self.path, self.headers.get("Authorization")))
            if self.path == "/same":
                self.send_response(302)
                self.send_header("Location", "/target")
            elif self.path == "/cross":
                self.send_response(302)
                self.send_header("Location", other_url + "/target")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as origin,
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as other,
    ):
        base_url = f"http://127.0.0.1:{origin.server_port}"
        other_url = f"http://127.0.0.1:{other.server_port}"
        servers = (origin, other)
        workers = [Thread(target=server.serve_forever, daemon=True) for server in servers]
        for worker in workers:
            worker.start()
        try:
            yield base_url, origin.server_port, other.server_port, seen
        finally:
            for server in servers:
                server.shutdown()
            for worker in workers:
                worker.join()


def test_managed_token_stays_on_same_origin(jiuwenbox_endpoints):
    base_url, origin_port, other_port, seen = jiuwenbox_endpoints
    jiuwenbox.set_jiuwenbox_service_token_resolver(
        lambda endpoint: "managed-token" if endpoint == base_url else None
    )

    with jiuwenbox.build_jiuwenbox_http_client(base_url, timeout_seconds=2) as client:
        assert client.get("/same", follow_redirects=True).status_code == 200
        assert client.get("/cross", follow_redirects=True).status_code == 200

    assert seen == [
        (origin_port, "/same", "Bearer managed-token"),
        (origin_port, "/target", "Bearer managed-token"),
        (origin_port, "/cross", "Bearer managed-token"),
        (other_port, "/target", None),
    ]


@pytest.mark.parametrize(
    ("explicit_token", "managed_token", "expected_token"),
    [
        pytest.param("explicit-token", "managed-token", "explicit-token", id="explicit"),
        pytest.param(None, "managed-token", "managed-token", id="managed"),
        pytest.param(None, None, "env-token", id="environment-fallback"),
    ],
)
def test_credential_priority(jiuwenbox_endpoints, monkeypatch, explicit_token, managed_token, expected_token):
    base_url, origin_port, _, seen = jiuwenbox_endpoints
    monkeypatch.setenv("JIUWENBOX_API_TOKEN", "env-token")
    resolver = Mock(return_value=managed_token)
    jiuwenbox.set_jiuwenbox_service_token_resolver(resolver)

    with jiuwenbox.build_jiuwenbox_http_client(base_url, timeout_seconds=2, api_token=explicit_token) as client:
        assert client.get("/target").status_code == 200

    assert seen == [(origin_port, "/target", f"Bearer {expected_token}")]
    if explicit_token is None:
        resolver.assert_called_once_with(base_url)
    else:
        resolver.assert_not_called()
