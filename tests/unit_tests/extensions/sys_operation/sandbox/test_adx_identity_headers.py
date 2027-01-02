# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ADX client request identity headers and CLIENT span attributes."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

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


class _Response:
    def __init__(self, body: bytes = b"{}", status: int = 200, headers: dict[str, str] | None = None):
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _lower_headers(request) -> dict[str, str]:
    return {key.lower(): value for key, value in request.header_items()}


def test_adx_request_sends_identity_and_operation_headers(monkeypatch, tracing):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    tracer_provider, exporter = tracing
    tracer = tracer_provider.get_tracer("test.parent")
    tool_span = tracer.start_span("execute_tool shell")
    tool_span.set_attribute("gen_ai.conversation.id", "session-1")
    tool_span.set_attribute("openjiuwen.gateway.request_id", "gw-request-1")
    tool_span.set_attribute("openjiuwen.request.id", "internal-request-ignored")
    push_tool_span("shell", tool_span)
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = _lower_headers(request)
        return _Response(b'{"ok":true}', headers={"x-request-id": "adx-server-request-1"})

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        adx._adx_request(
            "POST",
            "http://adx.test/direct/env-1/invoke",
            payload={"action": "process.exec", "args": {}},
            action="process.exec",
            environment_id="env-1",
        )
    finally:
        pop_tool_span("shell")
        tool_span.end()

    headers = captured["headers"]
    assert headers["x-agentos-session-id"] == "session-1"
    assert headers["x-agentos-parent-request-id"] == "gw-request-1"
    assert headers["x-request-id"]
    assert headers["x-request-id"] == headers["x-adx-request-id"]

    client = next(span for span in exporter.get_finished_spans() if span.name == "adx.process.exec")
    assert client.attributes["environment.id"] == "env-1"
    assert client.attributes["adx.environment_id"] == "env-1"
    assert client.attributes["gen_ai.conversation.id"] == "session-1"
    assert client.attributes["parent_request_id"] == "gw-request-1"
    assert client.attributes["adx.request_id"] == "adx-server-request-1"


def test_identity_headers_fall_back_to_external_request_id(monkeypatch, tracing):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    tracer_provider, _ = tracing
    tool_span = tracer_provider.get_tracer("test.parent").start_span("execute_tool shell")
    tool_span.set_attribute("openjiuwen.request.id", "external-request-1")
    push_tool_span("shell", tool_span)
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = _lower_headers(request)
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        adx._adx_request("GET", "http://adx.test/api/instances", action="environment.state", environment_id="env-1")
    finally:
        pop_tool_span("shell")
        tool_span.end()

    assert captured["headers"]["x-agentos-parent-request-id"] == "external-request-1"
    assert "x-agentos-session-id" not in captured["headers"]


def test_identity_headers_skip_unusable_values(monkeypatch, tracing):
    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    tracer_provider, _ = tracing
    tool_span = tracer_provider.get_tracer("test.parent").start_span("execute_tool shell")
    tool_span.set_attribute("gen_ai.conversation.id", "session-\r\nbad")
    tool_span.set_attribute("openjiuwen.gateway.request_id", "请求-1")
    push_tool_span("shell", tool_span)
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = _lower_headers(request)
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        adx._adx_request("GET", "http://adx.test/api/instances", action="environment.state")
    finally:
        pop_tool_span("shell")
        tool_span.end()

    headers = captured["headers"]
    assert "x-agentos-session-id" not in headers
    assert "x-agentos-parent-request-id" not in headers
    assert headers["x-adx-request-id"] == headers["x-request-id"]


def test_invoke_retries_reuse_the_operation_request_id(monkeypatch, tracing):
    adx_provider = _provider()
    attempts: list[dict[str, str]] = []

    def fake_urlopen(request, timeout=30):
        attempts.append(_lower_headers(request))
        if len(attempts) == 1:
            return _Response(
                json.dumps({"error": {"code": "ENV_RESUMING", "requestForwarded": False}}).encode(),
                status=503,
            )
        return _Response(b'{"stdout":"ok","exit_code":0}')

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(adx.time, "sleep", lambda _seconds: None)

    result = adx_provider._invoke("env-1", "process.exec", {}, timeout=30)

    assert result == {"stdout": "ok", "exit_code": 0}
    assert len(attempts) == 2
    assert attempts[0]["x-adx-request-id"] == attempts[1]["x-adx-request-id"]
    assert attempts[0]["x-request-id"] == attempts[1]["x-request-id"]


def test_explicit_resume_request_id_is_not_overwritten(monkeypatch, tracing):
    _, exporter = tracing
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = _lower_headers(request)
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    adx._adx_request(
        "POST",
        "http://adx.test/api/environment/v1/environments/env-1/resume",
        payload={},
        headers={"X-ADX-Request-ID": "resume-stable-1"},
        action="environment.resume",
        environment_id="env-1",
    )

    assert captured["headers"]["x-adx-request-id"] == "resume-stable-1"
    assert captured["headers"]["x-request-id"] == "resume-stable-1"
    span = next(s for s in exporter.get_finished_spans() if s.name == "adx.environment.resume")
    assert span.attributes["adx.request_id"] == "resume-stable-1"


def test_create_records_environment_name_and_resolved_identity(monkeypatch, tracing):
    _, exporter = tracing
    adx_provider = _provider()
    created = base64.b64encode(json.dumps({"environmentId": "env-created"}).encode()).decode()
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = _lower_headers(request)
        return _Response(
            json.dumps({"data": created}).encode(),
            headers={"x-request-id": "create-op-1"},
        )

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)

    environment_id, _ = adx_provider._create_instance()

    assert environment_id == "env-created"
    assert captured["headers"]["x-adx-request-id"]
    span = next(s for s in exporter.get_finished_spans() if s.name == "adx.environment.create")
    assert span.attributes["environment.name"] == adx_provider._environment_name()
    assert span.attributes["environment.id"] == "env-created"
    assert span.attributes["adx.environment_id"] == "env-created"
    assert span.attributes["adx.request_id"] == "create-op-1"


def test_ended_inherited_spans_do_not_supply_identity(monkeypatch, tracing):
    from opentelemetry import context as otel_context
    from opentelemetry.trace import set_span_in_context

    from openjiuwen.extensions.observability.span_context import (
        pop_tool_span,
        push_tool_span,
        set_current_agent_span,
    )

    tracer_provider, _ = tracing
    tracer = tracer_provider.get_tracer("test.parent")
    ended_agent = tracer.start_span("agent.old")
    ended_agent.set_attribute("gen_ai.conversation.id", "session-old")
    ended_agent.set_attribute("openjiuwen.gateway.request_id", "gw-old")
    ended_agent.end()
    tool_span = tracer.start_span("execute_tool shell")
    tool_span.set_attribute("gen_ai.conversation.id", "session-new")
    tool_span.set_attribute("openjiuwen.gateway.request_id", "gw-new")
    push_tool_span("shell", tool_span)
    set_current_agent_span(ended_agent)
    token = otel_context.attach(set_span_in_context(ended_agent))
    captured = {}

    def fake_urlopen(request, timeout=30):
        captured["headers"] = _lower_headers(request)
        return _Response(b"{}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)
    try:
        adx._adx_request("GET", "http://adx.test/api/instances", action="environment.state")
    finally:
        otel_context.detach(token)
        set_current_agent_span(None)
        pop_tool_span("shell")
        tool_span.end()

    headers = captured["headers"]
    assert headers["x-agentos-session-id"] == "session-new"
    assert headers["x-agentos-parent-request-id"] == "gw-new"


def test_create_conflict_retry_uses_a_fresh_operation_request_id(monkeypatch, tracing):
    _, exporter = tracing
    adx_provider = _provider()
    created = base64.b64encode(json.dumps({"environmentId": "env-created"}).encode()).decode()
    post_headers: list[dict[str, str]] = []

    def fake_urlopen(request, timeout=30):
        path = request.full_url.split("?", 1)[0]
        if path.endswith("/environments"):
            post_headers.append(_lower_headers(request))
            if len(post_headers) == 1:
                return _Response(
                    json.dumps(
                        {"error": {"environmentId": "env-conflict", "code": "ENV_EXISTS"}}
                    ).encode(),
                    status=409,
                )
            return _Response(json.dumps({"data": created}).encode())
        if "/api/instances" in path:
            return _Response(b"[]")
        raise AssertionError(f"unexpected url {request.full_url}")

    monkeypatch.setattr(adx.urllib.request, "urlopen", fake_urlopen)

    environment_id, _ = adx_provider._create_instance()

    assert environment_id == "env-created"
    assert len(post_headers) == 2
    assert post_headers[0]["x-adx-request-id"]
    assert post_headers[0]["x-adx-request-id"] != post_headers[1]["x-adx-request-id"]
    assert post_headers[0]["x-request-id"] == post_headers[0]["x-adx-request-id"]
    assert post_headers[1]["x-request-id"] == post_headers[1]["x-adx-request-id"]
    create_spans = [s for s in exporter.get_finished_spans() if s.name == "adx.environment.create"]
    assert len(create_spans) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "action"), [("GET", "download"), ("POST", "upload")])
async def test_file_request_sends_identity_and_operation_headers(monkeypatch, tracing, method, action):
    from opentelemetry.trace import SpanKind

    from openjiuwen.extensions.observability.span_context import pop_tool_span, push_tool_span

    tracer_provider, exporter = tracing
    adx_provider = _provider()
    tool_span = tracer_provider.get_tracer("test.parent").start_span("execute_tool fs")
    tool_span.set_attribute("gen_ai.conversation.id", "session-file-1")
    tool_span.set_attribute("openjiuwen.gateway.request_id", "gw-file-1")
    push_tool_span("fs", tool_span)
    captured = {}

    class _ResponseContext:
        status = 200

        async def __aenter__(self):
            return SimpleNamespace(status=self.status, headers={"x-request-id": "adx-file-1"})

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
        async with adx_provider._file_request(
            "env-1", method, "/workspace/data.bin", **request_kwargs
        ) as response:
            assert response.status == 200
            # File traffic keeps the enclosing tool span; it exports no CLIENT
            # span of its own, so only the identity headers are observable.
            assert exporter.get_finished_spans() == ()
    finally:
        pop_tool_span("fs")
        tool_span.end()

    headers = captured["headers"]
    assert headers["x-agentos-session-id"] == "session-file-1"
    assert headers["x-agentos-parent-request-id"] == "gw-file-1"
    assert headers["x-request-id"] == headers["x-adx-request-id"]
    assert headers["traceparent"] == (
        f"00-{tool_span.context.trace_id:032x}-{tool_span.context.span_id:016x}-01"
    )
    finished = exporter.get_finished_spans()
    assert [span for span in finished if span.kind == SpanKind.CLIENT] == []
    assert not [span for span in finished if span.name == f"adx.environment.file.{action}"]
