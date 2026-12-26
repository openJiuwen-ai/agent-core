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


def test_adx_request_exports_client_span_as_tool_child(monkeypatch, tracing):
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
        return _Response(b'{"data":{"environmentId":"env-1"}}')

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        adx._adx_request(
            "POST",
            "http://adx.test/api/environment/v1/environments",
            payload={"name": "default-tools"},
            action="environment.create",
        )
    finally:
        pop_tool_span("shell")
        tool_span.end()

    spans = exporter.get_finished_spans()
    client = next(span for span in spans if span.name == "adx.environment.create")
    assert client.kind == SpanKind.CLIENT
    assert client.parent.span_id == tool_span.context.span_id
    assert client.context.trace_id == tool_span.context.trace_id
    assert client.attributes["http.request.method"] == "POST"
    assert client.attributes["server.address"] == "adx.test"
    assert client.attributes["url.path"] == "/api/environment/v1/environments"
    assert client.attributes["adx.action"] == "environment.create"
    assert client.attributes["http.response.status_code"] == 200
    traceparent = captured["headers"]["traceparent"]
    assert traceparent == (
        f"00-{tool_span.context.trace_id:032x}-{client.context.span_id:016x}-01"
    )
    assert captured["headers"]["x-trace-id"] == f"{tool_span.context.trace_id:032x}"


def test_adx_request_marks_http_error_span(monkeypatch, tracing):
    _, exporter = tracing

    def fake_urlopen(request, timeout=30):
        return _Response(b'{"message":"backend down"}', status=503)

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)

    status, body = adx._adx_request(
        "GET",
        "http://adx.test/api/instances",
        action="environment.state",
        environment_id="env-1",
    )

    assert status == 503
    assert body == {"message": "backend down"}
    span = next(span for span in exporter.get_finished_spans() if span.name == "adx.environment.state")
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["http.response.status_code"] == 503
    assert span.attributes["error.type"] == "HTTP_503"


@pytest.mark.asyncio
async def test_file_request_exports_client_span_until_response_closes(monkeypatch, tracing):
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
    try:
        async with _provider()._file_request("env-1", "GET", "/workspace/data.bin") as response:
            assert response.status == 200
            assert exporter.get_finished_spans() == ()
    finally:
        pop_tool_span("fs")
        tool_span.end()

    spans = exporter.get_finished_spans()
    client = next(span for span in spans if span.name == "adx.environment.file.download")
    assert client.kind == SpanKind.CLIENT
    assert client.parent.span_id == tool_span.context.span_id
    assert client.attributes["adx.action"] == "environment.file.download"
    assert client.attributes["adx.environment_id"] == "env-1"
    assert client.attributes["http.response.status_code"] == 200
    traceparent = captured["headers"]["traceparent"]
    assert traceparent.endswith(f"-{client.context.span_id:016x}-01")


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
        span_name=None,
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
        span_name=None,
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
