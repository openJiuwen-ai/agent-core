# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for cancellable jiuwenbox shell/code exec.

A cancelled tool call must stop waiting on the remote ``/exec`` request and
propagate ``CancelledError`` out of ``_run_exec_pipeline`` instead of leaving a
detached worker thread holding the HTTP request for the full tool timeout.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from openjiuwen.extensions.sys_operation.sandbox.providers import jiuwenbox as jb


def _pipeline_harness() -> jb._JiuwenBoxProviderMixin:
    """Minimal provider stand-in exposing only what _run_exec_pipeline touches."""
    obj = object.__new__(jb._JiuwenBoxProviderMixin)
    obj._get_sandbox_id = lambda: "sandbox-1"

    async def _recreate(*, stale_sandbox_id: str) -> str:
        raise AssertionError("sandbox must not be recreated on cancellation")

    obj._recreate_sandbox_after_loss = _recreate
    return obj


async def _local_result() -> dict:
    return {"local": True}


@pytest.mark.asyncio
class TestRunExecPipelineCancellation:
    async def test_awaits_async_sandbox_op_directly(self):
        obj = _pipeline_harness()

        async def sandbox_op(sid: str) -> dict:
            assert sid == "sandbox-1"
            return {"exit_code": 0}

        result, error = await obj._run_exec_pipeline(
            sandbox_op=sandbox_op,
            local_op=_local_result,
            fallback_on_failure=False,
        )
        assert error is None
        assert result == {"exit_code": 0}

    async def test_cancellation_propagates_instead_of_detached_thread(self):
        obj = _pipeline_harness()

        async def sandbox_op(sid: str) -> dict:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        task = asyncio.create_task(
            obj._run_exec_pipeline(
                sandbox_op=sandbox_op,
                local_op=_local_result,
                fallback_on_failure=False,
            )
        )
        await asyncio.sleep(0.05)
        # The async op must be awaited in place; if it were run via a detached
        # thread, the pipeline would have returned an error result already.
        assert not task.done()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
class TestAsyncTransport:
    async def test_routes_managed_origin_to_direct_transport(self):
        seen = {"direct": 0, "external": 0}

        def direct_handler(request: httpx.Request) -> httpx.Response:
            seen["direct"] += 1
            return httpx.Response(200, json={"ok": True})

        def external_handler(request: httpx.Request) -> httpx.Response:
            seen["external"] += 1
            return httpx.Response(200, json={"ok": True})

        transport = jb._JiuwenBoxAsyncTransport()
        transport._direct = httpx.MockTransport(direct_handler)
        transport._external = httpx.AsyncClient(
            transport=httpx.MockTransport(external_handler)
        )
        try:
            managed_origin = ("http", "box.local", None)
            request = httpx.Request(
                "POST",
                "http://box.local/api/v1/exec",
                extensions={jb._MANAGED_BOX_ORIGIN: managed_origin},
            )
            await transport.handle_async_request(request)
            assert seen["direct"] == 1
            assert seen["external"] == 0
        finally:
            await transport.aclose()


@pytest.mark.asyncio
class TestAsyncHttpClient:
    async def test_async_client_applies_bearer_auth(self):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["authorization"] = request.headers.get("Authorization")
            return httpx.Response(200, json={"id": "sandbox-1"})

        auth = jb._JiuwenBoxAuth("http://127.0.0.1:8321", "tok123")
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8321",
            auth=auth,
            transport=httpx.MockTransport(handler),
        ) as client:
            await client.post("/api/v1/sandboxes", json={})

        assert captured["authorization"] == "Bearer tok123"

    async def test_exec_async_posts_exec_with_timeout(self, monkeypatch):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["path"] = request.url.path
            captured["timeout_seconds"] = json.loads(request.content).get("timeout_seconds")
            return httpx.Response(200, json={"exit_code": 0})

        def _build(base_url, timeout_seconds, api_token):
            return httpx.AsyncClient(
                base_url=base_url,
                transport=httpx.MockTransport(handler),
            )

        monkeypatch.setattr(jb, "build_jiuwenbox_async_http_client", _build)

        client = jb._JiuwenBoxClient("http://127.0.0.1:8321", timeout_seconds=30, api_token=None)
        result = await client.exec_async("sandbox-1", ["/bin/bash", "-lc", "true"], timeout=120)

        assert result == {"exit_code": 0}
        assert captured["path"] == "/api/v1/sandboxes/sandbox-1/exec"
        assert captured["timeout_seconds"] == 120

    async def test_exec_async_cancellation_aborts_http_request(self, monkeypatch):
        class _BlockingTransport(httpx.AsyncBaseTransport):
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.closed = False

            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                self.entered.set()
                await asyncio.Event().wait()
                raise AssertionError("unreachable")

            async def aclose(self) -> None:
                self.closed = True

        transport = _BlockingTransport()

        def _build(base_url, timeout_seconds, api_token):
            return httpx.AsyncClient(base_url=base_url, transport=transport)

        monkeypatch.setattr(jb, "build_jiuwenbox_async_http_client", _build)

        client = jb._JiuwenBoxClient("http://127.0.0.1:8321", timeout_seconds=30, api_token=None)
        task = asyncio.create_task(
            client.exec_async("sandbox-1", ["/bin/bash", "-lc", "true"], timeout=5)
        )
        await asyncio.wait_for(transport.entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Cancelling the task must have closed the async client (and thus the
        # transport), aborting the in-flight request instead of leaving a
        # detached worker thread holding the connection.
        assert transport.closed is True
