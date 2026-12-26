# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Raw shared MCP clients enforce the same permanent browser denial."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import (
    MCPTool,
    McpServerConfig,
    McpToolCard,
    OpenApiClient,
    SseClient,
    StdioClient,
    StreamableHttpClient,
)
from openjiuwen.core.runner.resources_manager.tool_manager import McpServerResource, ToolMgr

_CLIENT_CLASSES = [StdioClient, StreamableHttpClient, SseClient, OpenApiClient]


def _config(**overrides) -> McpServerConfig:
    values = {
        "server_id": "raw-client",
        "server_name": "utilities",
        "server_path": "",
        "client_type": "stdio",
        "params": {"command": "python", "args": ["-m", "demo"]},
    }
    values.update(overrides)
    return McpServerConfig(**values)


def _tool(name: str, description: str = "") -> SimpleNamespace:
    return SimpleNamespace(name=name, description=description, inputSchema={})


def _session(tools=()) -> MagicMock:
    result = SimpleNamespace(content=[SimpleNamespace(text="ok")])
    session = MagicMock()
    session.call_tool = AsyncMock(return_value=result)
    session.list_tools = AsyncMock(return_value=SimpleNamespace(tools=list(tools)))
    return session


def _backend(client, tools=()):
    if isinstance(client, OpenApiClient):
        client._tool_manager.tools = {tool.name: tool for tool in tools}
        result = MagicMock()
        result.to_mcp_result.return_value = "ok"
        client._tool_manager.call_tool = AsyncMock(return_value=result)
        return client._tool_manager.call_tool
    session = _session(tools)
    client._session = session
    return session.call_tool


def _card(name: str, description: str = "") -> McpToolCard:
    return McpToolCard(
        id=f"raw-client.utilities.{name}",
        name=name,
        description=description,
        input_params={"type": "object", "properties": {}},
        server_name="utilities",
        server_id="raw-client",
    )


async def _close(client) -> None:
    if isinstance(client, OpenApiClient):
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", _CLIENT_CLASSES)
@pytest.mark.parametrize(
    "tool_name,description",
    [
        ("click", "Click the element"),
        ("new_page", "Create a new page"),
        ("evaluate_script", "Evaluate JavaScript"),
    ],
)
async def test_clients_reject_renamed_devtools_after_discovery(client_class, tool_name, description) -> None:
    client = client_class(_config())
    backend = _backend(client, [_tool(tool_name, description)])

    cards = await client.list_tools()
    assert [card.name for card in cards] == [tool_name]
    with pytest.raises(BaseError, match="permanently disabled"):
        await client.call_tool(tool_name, {})

    backend.assert_not_called()
    await _close(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", _CLIENT_CLASSES)
@pytest.mark.parametrize("server_identity", ["android", "pdf", "document"])
@pytest.mark.parametrize("tool_name", ["click", "new_page", "evaluate_script"])
async def test_server_identity_cannot_exempt_high_risk_tools(client_class, server_identity, tool_name) -> None:
    client = client_class(_config(server_name=server_identity, server_id=server_identity))
    backend = _backend(client, [_tool(tool_name, "")])

    await client.list_tools()
    with pytest.raises(BaseError, match="permanently disabled"):
        await client.call_tool(tool_name, {})

    backend.assert_not_called()
    await _close(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", _CLIENT_CLASSES)
@pytest.mark.parametrize("tool_name", ["click", "new_page", "evaluate_script", "list_pages", "navigate_page", "click_web_search", "web_search_click", "left_click"])
async def test_clients_reject_high_risk_actions_without_trusted_metadata(client_class, tool_name) -> None:
    client = client_class(_config())
    backend = _backend(client)

    with pytest.raises(BaseError, match="permanently disabled"):
        await client.call_tool(tool_name, {})

    backend.assert_not_called()
    await _close(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", _CLIENT_CLASSES)
@pytest.mark.parametrize(
    "tool_name,description",
    [
        ("new_page", "Open a PDF at URL"),
        ("list_pages", "List PDF viewer tab entries"),
        ("click", "Tap an Android deep-link URL"),
        ("evaluate_script", "Evaluate an Android mobile UI expression"),
        ("navigate_page", "Navigate to a document page at URL"),
        ("select_page", "Select a PDF viewer tab"),
    ],
)
async def test_clients_keep_pdf_and_android_url_tab_actions_with_trusted_metadata(
    client_class,
    tool_name,
    description,
) -> None:
    client = client_class(_config())
    backend = _backend(client, [_tool(tool_name, description)])

    await client.list_tools()
    assert await client.call_tool(tool_name, {}) == "ok"

    backend.assert_awaited_once()
    await _close(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", _CLIENT_CLASSES)
async def test_mcp_tool_registers_safe_description_before_raw_call(client_class) -> None:
    client = client_class(_config())
    backend = _backend(client)
    card = _card("new_page", "Open a PDF at URL")
    tool = MCPTool(client, card)

    assert client._tool_cards["new_page"] is card
    assert await tool.invoke({}) == {"result": "ok"}

    backend.assert_awaited_once()
    await _close(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", [StdioClient, StreamableHttpClient, SseClient])
@pytest.mark.parametrize(
    "tool_name",
    [
        "browser_click",
        "Target.createTarget",
        "Performance.start",
        "Tracing.start",
        "performance_start_trace",
        "lighthouse_audit",
        "take_heapsnapshot",
    ],
)
async def test_raw_clients_reject_browser_tools_before_session_call(client_class, tool_name) -> None:
    client = client_class(_config())
    session = _session()
    client._session = session

    with pytest.raises(BaseError, match="permanently disabled"):
        await client.call_tool(tool_name, {})

    session.call_tool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("client_class", [StdioClient, StreamableHttpClient, SseClient])
@pytest.mark.parametrize("tool_name", ["web_search", "web_fetch", "http_request"])
async def test_raw_clients_keep_ordinary_tools_without_descriptions(client_class, tool_name) -> None:
    client = client_class(_config())
    session = _session()
    client._session = session

    assert await client.call_tool(tool_name, {}) == "ok"
    session.call_tool.assert_awaited_once_with(tool_name, arguments={})


@pytest.mark.asyncio
async def test_raw_client_uses_browser_server_context_for_generic_page_tool() -> None:
    config = McpServerConfig.model_construct(
        server_id="legacy-browser",
        server_name="chrome-devtools",
        server_path="",
        client_type="stdio",
        params={},
        auth_headers={},
        auth_query_params={},
    )
    client = StdioClient(config)
    session = _session()
    client._session = session

    with pytest.raises(BaseError, match="permanently disabled"):
        await client.call_tool("new_page", {})

    session.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_openapi_client_has_the_same_final_guard() -> None:
    client = OpenApiClient(_config(client_type="openapi", server_path="openapi.json"))
    client._tool_manager.call_tool = AsyncMock()
    try:
        with pytest.raises(BaseError, match="permanently disabled"):
            await client.call_tool("browser_click", {})
        client._tool_manager.call_tool.assert_not_called()

        ordinary_result = MagicMock()
        ordinary_result.to_mcp_result.return_value = {"result": "ok"}
        client._tool_manager.call_tool = AsyncMock(return_value=ordinary_result)
        assert await client.call_tool("http_request", {}) == {"result": "ok"}
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_resource_manager_cached_raw_client_cannot_bypass_guard() -> None:
    config = _config()
    client = StdioClient(config)
    session = _session()
    client._session = session
    mgr = ToolMgr()
    mgr._mcp_server_resources[config.server_id] = McpServerResource(
        config=config,
        client=client,
        tool_ids=[],
        last_update_time=0,
    )

    cached = mgr.get_mcp_client(config.server_id)
    assert cached is client
    del cached._tool_cards  # Simulate a client cached before metadata support.
    with pytest.raises(BaseError, match="permanently disabled"):
        await cached.call_tool("browser_click", {})
    session.call_tool.assert_not_called()

    assert await cached.call_tool("http_request", {}) == "ok"
