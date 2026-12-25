# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for BrowserMoveStdioClient isError preservation and cloud retry policy."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.foundation.tool import McpServerConfig, McpToolCard
from openjiuwen.core.foundation.tool.mcp.base import MCPTool
from openjiuwen.harness.tools.browser_move.clients.stdio_client import (
    BrowserMcpToolError,
    BrowserMoveStdioClient,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import (
    BROWSER_MCP_RETRY_POLICY_PARAM,
)


def _make_client(*, retry_policy: str = "") -> BrowserMoveStdioClient:
    params: dict[str, Any] = {
        "command": "npx",
        "args": ["@playwright/mcp"],
        "timeout_s": 5.0,
    }
    if retry_policy:
        params[BROWSER_MCP_RETRY_POLICY_PARAM] = retry_policy
    cfg = McpServerConfig(
        server_id="playwright_official_stdio__s1" if retry_policy else "playwright_official_stdio",
        server_name="playwright-official-s1" if retry_policy else "playwright-official",
        server_path="stdio://playwright",
        client_type="stdio",
        params=params,
    )
    return BrowserMoveStdioClient(cfg)


def _mcp_result(text: str, *, is_error: bool = False) -> SimpleNamespace:
    return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=is_error)


class TestCloudRetryPolicy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool_name,arguments",
        [
            ("browser_snapshot", {}),
            ("playwright-official-s1.browser_take_screenshot", {}),
            ("browser_console_messages", {}),
            ("browser_network_requests", {}),
            ("browser_tabs", {"action": "list"}),
            ("browser_tabs", {"action": " LIST "}),
        ],
    )
    async def test_cloud_read_only_tools_retry_once_on_timeout_and_transport_error(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> None:
        client = _make_client(retry_policy="read_only_once")
        call_count = 0

        async def _flaky_call(name: str, arguments: dict[str, Any]):
            del name, arguments
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise asyncio.TimeoutError("slow read")
            return _mcp_result("ok-after-retry")

        client._session = SimpleNamespace(call_tool=_flaky_call)
        client._reconnect = AsyncMock(return_value=True)

        content, is_error = await client.call_tool_with_meta(tool_name, arguments)
        assert content == "ok-after-retry"
        assert is_error is False
        assert call_count == 2
        assert client._reconnect.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool_name,arguments",
        [
            ("browser_click", {"ref": "e1"}),
            ("browser_type", {"ref": "e2", "text": "hello"}),
            ("browser_fill_form", {"fields": []}),
            ("browser_press_key", {"key": "Enter"}),
            ("browser_run_code", {"code": "() => 1"}),
            ("browser_run_code_unsafe", {"code": "() => 1"}),
            ("browser_tabs", {"action": "new"}),
            ("browser_tabs", {"action": "close", "index": 0}),
            ("browser_tabs", {"action": "select", "index": 0}),
            ("browser_tabs", {}),
            ("browser_tabs", {"action": "unknown"}),
            ("browser_navigate", {"url": "https://example.com"}),
        ],
    )
    @pytest.mark.parametrize("failure_mode", ["timeout", "transport"])
    async def test_cloud_mutating_and_non_list_tab_tools_never_retry(
        self, tool_name: str, arguments: dict[str, Any], failure_mode: str
    ) -> None:
        client = _make_client(retry_policy="read_only_once")
        call_count = 0

        async def _fail_once(name: str, arguments: dict[str, Any]):
            del name, arguments
            nonlocal call_count
            call_count += 1
            if failure_mode == "timeout":
                raise asyncio.TimeoutError("timed out after send")
            raise RuntimeError("Stream closed unexpectedly")

        client._session = SimpleNamespace(call_tool=_fail_once)
        client._reconnect = AsyncMock(return_value=True)

        with pytest.raises(RuntimeError, match="operation outcome unknown"):
            await client.call_tool_with_meta(tool_name, arguments)

        assert call_count == 1
        assert client._reconnect.await_count == 0


class TestIsErrorPreservationAndMixedClientIsolation:
    @pytest.mark.asyncio
    async def test_is_error_preserved_through_mcp_tool_and_never_retried(self) -> None:
        client = _make_client(retry_policy="read_only_once")
        call_count = 0

        async def _return_error(name: str, arguments: dict[str, Any]):
            del name, arguments
            nonlocal call_count
            call_count += 1
            return _mcp_result("Target page has been closed", is_error=True)

        client._session = SimpleNamespace(call_tool=_return_error)
        client._reconnect = AsyncMock(return_value=True)

        card = McpToolCard(
            id="playwright_official_stdio__s1.playwright-official-s1.browser_tabs",
            name="browser_tabs",
            server_name="playwright-official-s1",
            description="tabs",
            input_params={
                "type": "object",
                "properties": {"action": {"type": "string"}},
            },
        )
        mcp_tool = MCPTool(mcp_client=client, tool_info=card)
        tool_out = await mcp_tool.invoke({"action": "list"})

        assert tool_out == {"result": "Target page has been closed", "is_error": True}
        assert call_count == 1
        assert client._reconnect.await_count == 0

        # Direct call_tool on cloud client raises BrowserMcpToolError.
        with pytest.raises(BrowserMcpToolError, match="Target page has been closed"):
            await client.call_tool("browser_tabs", {"action": "list"})
        assert call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", ["local_then_cloud", "cloud_then_local"])
    async def test_mixed_local_and_cloud_clients_do_not_interfere(self, order: str) -> None:
        if order == "local_then_cloud":
            local_client = _make_client(retry_policy="")
            cloud_client = _make_client(retry_policy="read_only_once")
        else:
            cloud_client = _make_client(retry_policy="read_only_once")
            local_client = _make_client(retry_policy="")

        local_calls = 0

        async def _local_click(name: str, arguments: dict[str, Any]):
            del name, arguments
            nonlocal local_calls
            local_calls += 1
            if local_calls == 1:
                raise asyncio.TimeoutError("local transient timeout")
            return _mcp_result("clicked")

        cloud_calls = 0

        async def _cloud_click(name: str, arguments: dict[str, Any]):
            del name, arguments
            nonlocal cloud_calls
            cloud_calls += 1
            raise asyncio.TimeoutError("cloud write timeout")

        local_client._session = SimpleNamespace(call_tool=_local_click)
        local_client._reconnect = AsyncMock(return_value=True)
        cloud_client._session = SimpleNamespace(call_tool=_cloud_click)
        cloud_client._reconnect = AsyncMock(return_value=True)

        # Local driver keeps legacy retry-once behavior for browser_click.
        local_out = await local_client.call_tool("browser_click", {"ref": "e1"})
        assert local_out == "clicked"
        assert local_calls == 2
        assert local_client._reconnect.await_count == 1

        # Cloud client strictly sends browser_click once.
        with pytest.raises(RuntimeError, match="operation outcome unknown"):
            await cloud_client.call_tool("browser_click", {"ref": "e1"})
        assert cloud_calls == 1
        assert cloud_client._reconnect.await_count == 0

    @pytest.mark.asyncio
    async def test_run_owner_does_not_leak_retry_policy_to_stdio_server_params(self) -> None:
        client = _make_client(retry_policy="read_only_once")
        captured: dict[str, Any] = {}

        def _fake_params(**kwargs: Any):
            captured.update(kwargs)
            raise RuntimeError("stop-before-spawn")

        with patch("mcp.StdioServerParameters", side_effect=_fake_params):
            connected = await client.connect(timeout=5.0)

        assert connected is False
        assert BROWSER_MCP_RETRY_POLICY_PARAM not in captured
        assert BROWSER_MCP_RETRY_POLICY_PARAM not in (captured.get("env") or {})
        assert captured.get("command") == "npx"
