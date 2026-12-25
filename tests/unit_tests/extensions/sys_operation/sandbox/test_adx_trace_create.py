# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ADX client trace propagation and terminal create failure tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from openjiuwen.extensions.sys_operation.sandbox.providers import adx


def _provider():
    provider = object.__new__(adx.AdxShellProvider)
    provider._instance = None
    provider._auth_headers = {"X-Auth": "test"}
    provider._timeout_seconds = 30
    provider._executor = "runsc"
    provider.endpoint = SimpleNamespace(base_url="http://adx.test")
    provider.config = None
    return provider


@pytest.fixture(name="tracing")
def tracing_fixture(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(adx, "_adx_tracer", lambda: provider.get_tracer("test.adx"))
    try:
        yield provider, exporter
    finally:
        provider.shutdown()


def _terminal_rootfs_body():
    return {
        "code": 409,
        "data": None,
        "message": "sandboxd: rootfs preparation: local rootfs path /x.img: no such file or directory",
        "error": {
            "code": "UNAVAILABLE",
            "retry": "never",
            "outcome": "terminal",
            "environmentId": "default-tools-x",
        },
    }


class _Response:
    def __init__(self, body: bytes = b"{}", status: int = 200):
        self._body = body
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_trace_headers_normalize_traceparent_flags_and_reject_malformed(monkeypatch):
    from opentelemetry import propagate

    trace_id = "a" * 32
    span_id = "b" * 16
    monkeypatch.setattr(
        propagate,
        "inject",
        lambda carrier, context=None: carrier.update(
            {"traceparent": f"00-{trace_id}-{span_id}-03"}
        ),
    )

    headers = adx._trace_headers()

    assert headers == {
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "X-Trace-Id": trace_id,
    }

    monkeypatch.setattr(
        propagate,
        "inject",
        lambda carrier, context=None: carrier.update(
            {"traceparent": f"00-{trace_id}-{span_id}"}
        ),
    )
    monkeypatch.delenv("TRACEPARENT", raising=False)

    assert adx._trace_headers() == {}


def test_process_exec_request_exports_client_span_as_tool_child(monkeypatch, tracing):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    provider, exporter = tracing
    tracer = provider.get_tracer("test.parent")
    tool_span = tracer.start_span("execute_tool shell")
    push_tool_span("shell", tool_span)
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        return _Response(b'{"ok":true}')

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        _provider()._invoke("env-1", "process.exec", {"cmd": "echo hi"}, timeout=30)
    finally:
        pop_tool_span("shell")
        tool_span.end()

    spans = exporter.get_finished_spans()
    client = next(span for span in spans if span.name == "adx.environment.invoke")
    assert client.kind == SpanKind.CLIENT
    assert client.parent.span_id == tool_span.context.span_id
    assert client.context.trace_id == tool_span.context.trace_id
    assert client.attributes["http.request.method"] == "POST"
    assert client.attributes["server.address"] == "adx.test"
    assert client.attributes["url.path"] == "/direct/env-1/invoke"
    assert client.attributes["adx.action"] == "process.exec"
    assert client.attributes["adx.environment_id"] == "env-1"
    assert client.attributes["http.response.status_code"] == 200
    traceparent = captured["headers"]["traceparent"]
    assert traceparent == (
        f"00-{tool_span.context.trace_id:032x}-{client.context.span_id:016x}-01"
    )
    assert captured["headers"]["x-trace-id"] == f"{tool_span.context.trace_id:032x}"


@pytest.mark.parametrize(
    ("action", "method", "url", "expected_name", "environment_id"),
    [
        (
            "environment.create",
            "POST",
            "http://adx.test/api/environment/v1/environments",
            "adx.environment.create",
            None,
        ),
        (
            "environment.state",
            "GET",
            "http://adx.test/api/instances?instance_id=env-1",
            "adx.environment.state",
            "env-1",
        ),
        (
            "environment.resume",
            "POST",
            "http://adx.test/api/environment/v1/environments/env-1/resume",
            "adx.environment.resume",
            "env-1",
        ),
        (
            "environment.delete",
            "DELETE",
            "http://adx.test/api/environment/v1/environments/env-1",
            "adx.environment.delete",
            "env-1",
        ),
    ],
)
def test_control_plane_requests_export_client_spans_as_tool_children(
    monkeypatch, tracing, action, method, url, expected_name, environment_id
):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    provider, exporter = tracing
    tracer = provider.get_tracer("test.parent")
    tool_span = tracer.start_span("execute_tool shell")
    push_tool_span("shell", tool_span)
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        status, body = adx._adx_request(
            method,
            url,
            payload={} if method == "POST" else None,
            action=action,
            environment_id=environment_id,
        )
    finally:
        pop_tool_span("shell")
        tool_span.end()

    assert status == 200
    assert body == {}
    client = next(span for span in exporter.get_finished_spans() if span.name == expected_name)
    assert client.kind == SpanKind.CLIENT
    assert client.parent.span_id == tool_span.context.span_id
    assert client.context.trace_id == tool_span.context.trace_id
    assert client.attributes["adx.action"] == action
    assert client.attributes["http.request.method"] == method
    if environment_id:
        assert client.attributes["adx.environment_id"] == environment_id
    traceparent = captured["headers"]["traceparent"]
    assert traceparent == (
        f"00-{tool_span.context.trace_id:032x}-{client.context.span_id:016x}-01"
    )
    assert captured["headers"]["x-trace-id"] == f"{tool_span.context.trace_id:032x}"


@pytest.mark.parametrize(
    "action",
    ["file.read", "file.write", "file.list", "file.search", "file.exists"],
)
def test_file_invoke_actions_do_not_export_client_spans(monkeypatch, tracing, action):
    _, exporter = tracing

    def fake_urlopen(request, timeout=30):
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)

    status, body = adx._adx_request(
        "POST",
        "http://adx.test/direct/env-1/invoke",
        payload={"action": action},
        action=action,
        environment_id="env-1",
        span_name="adx.environment.invoke",
    )

    assert status == 200
    assert body == {}
    assert exporter.get_finished_spans() == ()


def test_non_process_exec_request_propagates_tool_traceparent_without_span(monkeypatch, tracing):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    provider, exporter = tracing
    tracer = provider.get_tracer("test.parent")
    tool_span = tracer.start_span("execute_tool fs")
    push_tool_span("fs", tool_span)
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = {
            key.lower(): value for key, value in request.header_items()
        }
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        _provider()._invoke("env-1", "file.read", {"path": "/workspace/a.txt"}, timeout=30)
    finally:
        pop_tool_span("fs")
        tool_span.end()

    assert [span for span in exporter.get_finished_spans() if span.kind == SpanKind.CLIENT] == []
    assert captured["headers"]["traceparent"] == (
        f"00-{tool_span.context.trace_id:032x}-{tool_span.context.span_id:016x}-01"
    )
    assert captured["headers"]["x-trace-id"] == f"{tool_span.context.trace_id:032x}"


def test_process_exec_request_marks_http_error_span(monkeypatch, tracing):
    _, exporter = tracing

    def fake_urlopen(request, timeout=30):
        return _Response(b'{"message":"backend down"}', status=503)

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)

    status, body = adx._adx_request(
        "POST",
        "http://adx.test/direct/env-1/invoke",
        payload={"action": "process.exec"},
        action="process.exec",
        environment_id="env-1",
        span_name="adx.environment.invoke",
    )

    assert status == 503
    assert body == {"message": "backend down"}
    span = next(span for span in exporter.get_finished_spans() if span.name == "adx.environment.invoke")
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["http.response.status_code"] == 503
    assert span.attributes["error.type"] == "HTTP_503"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "action"),
    [("GET", "download"), ("POST", "upload")],
)
async def test_file_request_propagates_parent_without_exporting_span(monkeypatch, tracing, method, action):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    provider, exporter = tracing
    tracer = provider.get_tracer("test.parent")
    tool_span = tracer.start_span("execute_tool fs")
    push_tool_span("fs", tool_span)
    captured = {}

    class _ResponseContext:
        status = 200

        async def __aenter__(self):
            return SimpleNamespace(status=self.status)

        async def __aexit__(self, *exc):
            return False

    class _Session:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def request(self, method, url, **kwargs):
            captured["headers"] = {key.lower(): value for key, value in kwargs["headers"].items()}
            return _ResponseContext()

    monkeypatch.setattr(adx.aiohttp, "ClientSession", _Session)
    request_kwargs = {"data": b"payload", "size": 7} if method == "POST" else {}
    try:
        async with _provider()._file_request("env-1", method, "/workspace/data.bin", **request_kwargs) as response:
            assert response.status == 200
            assert exporter.get_finished_spans() == ()
    finally:
        pop_tool_span("fs")
        tool_span.end()

    assert [span for span in exporter.get_finished_spans() if span.kind == SpanKind.CLIENT] == []
    assert captured["headers"]["traceparent"] == (
        f"00-{tool_span.context.trace_id:032x}-{tool_span.context.span_id:016x}-01"
    )
    assert captured["headers"]["x-trace-id"] == f"{tool_span.context.trace_id:032x}"
    if method == "POST":
        assert captured["headers"]["content-type"] == "application/octet-stream"
        assert captured["headers"]["content-length"] == "7"


def test_terminal_create_409_skips_conflict_recovery(monkeypatch):
    provider = _provider()
    calls = []

    def fake_request(
        method,
        url,
        *,
        payload=None,
        headers=None,
        timeout=30,
        action="",
        environment_id=None,
        environment_name=None,
        span_name=None,
        request_id=None,
    ):
        calls.append((method, url))
        return 409, _terminal_rootfs_body()

    monkeypatch.setattr(adx, "_adx_request", fake_request)

    with pytest.raises(adx.AdxTerminalError) as raised:
        provider._create_instance()

    assert raised.value.status == 409
    assert raised.value.code == "UNAVAILABLE"
    assert raised.value.retry == "never"
    assert raised.value.outcome == "terminal"
    assert len(calls) == 1


def test_terminal_create_failure_is_negatively_cached(monkeypatch):
    provider = _provider()
    monkeypatch.setattr(adx._AdxProviderMixin, "_shared_instances", {})
    monkeypatch.setattr(adx._AdxProviderMixin, "_shared_failures", {})
    monkeypatch.setattr(adx, "ADX_CREATE_FAILURE_TTL_SECONDS", 60.0)
    now = [100.0]
    monkeypatch.setattr(adx.time, "monotonic", lambda: now[0])
    create_calls = []

    def fake_request(
        method,
        url,
        *,
        payload=None,
        headers=None,
        timeout=30,
        action="",
        environment_id=None,
        environment_name=None,
        span_name=None,
        request_id=None,
    ):
        create_calls.append(action)
        if now[0] <= 160.0:
            return 409, _terminal_rootfs_body()
        return 200, {"data": {"environmentId": "env-1"}}

    monkeypatch.setattr(adx, "_adx_request", fake_request)
    for _ in range(10):
        with pytest.raises(adx.AdxTerminalError) as raised:
            provider._ensure_shared_instance()
        assert raised.value.status == 409
    assert create_calls == ["environment.create"]

    now[0] = 150.0
    with pytest.raises(adx.AdxTerminalError):
        provider._ensure_shared_instance()
    assert create_calls == ["environment.create"]

    now[0] = 161.0
    assert provider._ensure_shared_instance() == ("env-1", "supervisor")
    assert adx._AdxProviderMixin._shared_failures == {}
    assert provider._ensure_shared_instance() == ("env-1", "supervisor")
    assert create_calls == ["environment.create", "environment.create"]


def test_clear_shared_for_scope_drops_terminal_failures(monkeypatch):
    provider = _provider()
    key = provider._shared_scope_key()
    failures = {
        key: adx._TerminalFailure(
            expires_at=200.0,
            status=409,
            message="rootfs missing",
            code="UNAVAILABLE",
            retry="never",
            outcome="terminal",
        )
    }
    monkeypatch.setattr(adx._AdxProviderMixin, "_shared_instances", {})
    monkeypatch.setattr(adx._AdxProviderMixin, "_shared_failures", failures)

    assert adx._AdxProviderMixin.clear_shared_for_scope("http://adx.test") == []
    assert failures == {}
