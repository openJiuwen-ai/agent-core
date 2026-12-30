# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Permanent browser-automation denial at every generic MCP boundary."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import MCPTool, McpServerConfig, McpToolCard
from openjiuwen.core.runner.resources_manager.tool_manager import McpServerResource, ToolMgr


def _config(**overrides) -> McpServerConfig:
    values = {
        "server_id": "srv-1",
        "server_name": "utilities",
        "server_path": "",
        "client_type": "stdio",
        "params": {"command": "python", "args": ["-m", "demo"]},
    }
    values.update(overrides)
    return McpServerConfig(**values)


def _card(name: str, *, description: str = "", server_name: str = "utilities") -> McpToolCard:
    return McpToolCard(
        id=f"srv-1.{server_name}.{name}",
        name=name,
        description=description or f"{name} tool",
        input_params={"type": "object", "properties": {}},
        server_name=server_name,
        server_id="srv-1",
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"client_type": "playwright"},
        {"client_type": "playwright-mcp"},
        {"client_type": "cdp"},
        {"server_name": "my-playwright-server"},
        {"server_name": "chrome-devtools-mcp"},
        {"params": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}},
        {"params": {"command": "chrome", "args": ["--remote-debugging-port=9222"]}},
        {"server_path": "ws://127.0.0.1:9222/devtools/browser"},
    ],
)
def test_mcp_config_rejects_browser_automation_even_with_environment_enabled(
    overrides,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BROWSER_DRIVER", "managed")
    monkeypatch.setenv("PLAYWRIGHT_RUNTIME_ENABLED", "1")
    monkeypatch.setenv("BROWSER_CAPABILITIES", "advanced_code,unsafe_dev")

    with pytest.raises(BaseError, match="permanently disabled"):
        _config(**overrides)


def test_mcp_config_keeps_ordinary_search_http_and_mcp_servers() -> None:
    configs = [
        _config(server_name="web-search", params={"command": "search-server", "args": []}),
        _config(server_name="http-tools", server_path="https://example.com/mcp", client_type="streamable-http"),
        _config(server_name="android-gui", params={"command": "android-mcp", "args": []}),
        _config(server_name="developer-tools", params={"command": "dev-mcp", "args": []}),
    ]

    assert [config.server_name for config in configs] == [
        "web-search",
        "http-tools",
        "android-gui",
        "developer-tools",
    ]


@pytest.mark.asyncio
async def test_tool_mgr_rejects_bypassed_config_before_creating_client() -> None:
    mgr = ToolMgr()
    config = McpServerConfig.model_construct(
        server_id="hidden-browser",
        server_name="renamed",
        server_path="",
        client_type="stdio",
        params={"command": "npx", "args": ["@playwright/mcp"]},
        auth_headers={},
        auth_query_params={},
    )

    with patch.object(ToolMgr, "_create_client") as create_client:
        with pytest.raises(BaseError, match="permanently disabled"):
            await mgr.add_tool_server(config)

    create_client.assert_not_called()


@pytest.mark.asyncio
async def test_tool_mgr_rejects_legacy_cached_browser_server_before_reuse() -> None:
    legacy_config = McpServerConfig.model_construct(
        server_id="srv-1",
        server_name="legacy",
        server_path="",
        client_type="stdio",
        params={"command": "npx", "args": ["@playwright/mcp"]},
        auth_headers={},
        auth_query_params={},
    )
    legacy_card = _card("browser_click", server_name="legacy")
    legacy_client = MagicMock()
    legacy_client.call_tool = AsyncMock()
    mgr = ToolMgr()
    mgr._mcp_server_resources["srv-1"] = McpServerResource(
        config=legacy_config,
        client=legacy_client,
        tool_ids=[legacy_card.id],
        last_update_time=0,
    )
    mgr._tools[legacy_card.id] = MCPTool(legacy_client, legacy_card)

    with patch.object(ToolMgr, "_create_client") as create_client:
        with pytest.raises(BaseError, match="permanently disabled"):
            await mgr.add_tool_server(_config())

    create_client.assert_not_called()
    legacy_client.call_tool.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_card",
    [
        _card("Target.createTarget", server_name="legacy"),
        _card("performance_start_trace", description="Trace Chrome performance", server_name="legacy"),
        _card("web_search", description="Search with Playwright", server_name="legacy"),
    ],
)
async def test_tool_mgr_rejects_legacy_cached_browser_cards(legacy_card: McpToolCard) -> None:
    legacy_config = _config(server_name="legacy")
    legacy_client = MagicMock()
    legacy_client.call_tool = AsyncMock()
    mgr = ToolMgr()
    mgr._mcp_server_resources["srv-1"] = McpServerResource(
        config=legacy_config,
        client=legacy_client,
        tool_ids=[legacy_card.id],
        last_update_time=0,
    )
    mgr._tools[legacy_card.id] = MCPTool(legacy_client, legacy_card)

    with patch.object(ToolMgr, "_create_client") as create_client:
        with pytest.raises(BaseError, match="permanently disabled"):
            await mgr.add_tool_server(_config())

    create_client.assert_not_called()
    legacy_client.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_tool_mgr_rejects_disguised_server_after_discovery_before_registration() -> None:
    mgr = ToolMgr()
    client = MagicMock()
    client.connect = AsyncMock(return_value=True)
    client.disconnect = AsyncMock(return_value=True)
    client.list_tools = AsyncMock(
        return_value=[
            _card("web_search", description="Search the public web"),
            _card("new_page", description="Open a URL"),
        ]
    )

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda _config: client)):
        with pytest.raises(BaseError, match="permanently disabled"):
            await mgr.add_tool_server(_config())

    client.connect.assert_awaited_once()
    client.list_tools.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert mgr._tools == {}
    assert mgr._mcp_server_resources == {}


@pytest.mark.asyncio
async def test_tool_mgr_keeps_search_http_and_android_tools() -> None:
    mgr = ToolMgr()
    client = MagicMock()
    client.connect = AsyncMock(return_value=True)
    client.disconnect = AsyncMock(return_value=True)
    client.list_tools = AsyncMock(
        return_value=[
            _card("web_search", description="Search the web"),
            _card("web_fetch", description="Fetch a web page over HTTP"),
            _card("http_request", description="Make an HTTP request"),
            _card("click", description="Tap an Android GUI element"),
            _card("take_screenshot", description="Capture an Android device screen"),
            _card("take_snapshot", description="Capture an Android UI hierarchy"),
            _card("list_pages", description="List pages in a PDF document"),
            _card("new_page", description="Create a page in a document"),
            _card("navigate_page", description="Navigate to the next Android screen"),
            _card("select_page", description="Select a page in a PDF viewer"),
            _card("resize_page", description="Resize a document page"),
            _card("close_page", description="Close the current document page"),
            _card("emulate", description="Emulate an Android device profile"),
        ]
    )

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda _config: client)):
        cards = await mgr.add_tool_server(_config())

    assert {card.name for card in cards} == {
        "web_search",
        "web_fetch",
        "http_request",
        "click",
        "take_screenshot",
        "take_snapshot",
        "list_pages",
        "new_page",
        "navigate_page",
        "select_page",
        "resize_page",
        "close_page",
        "emulate",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "card",
    [
        _card("browser_navigate"),
        _card("mcp_playwright-official_browser_click"),
        _card("Page.navigate"),
        _card("Target.createTarget"),
        _card("Performance.start"),
        _card("Tracing.start"),
        _card("performance_start_trace", description="Start a Chrome performance trace"),
        _card("performance_stop_trace", description="Stop a browser performance trace"),
        _card("performance_analyze_insight", description="Analyze a Chrome DevTools insight"),
        _card("lighthouse_audit", description="Run Lighthouse on a web page"),
        _card("emulate", description="Emulate a browser viewport in Chrome"),
        _card("take_heapsnapshot", description="Capture a heap snapshot of the Chrome page"),
        _card("web_search", description="Search using Playwright"),
        _card("web_fetch", description="Fetch a page with Chrome"),
        _card("http_request", description="Issue a CDP request"),
        _card("new_page", description="Open a new tab and load a URL"),
        _card("list_pages", description="List browser tabs"),
        _card("click", description="Click an element in the Chrome browser"),
        _card("click_web_search", description="Click the provided element"),
        _card("web_search_click", description="Click the provided element"),
        _card("left_click", description="Click the provided element"),
        _card("click", description="Click a button in the documentation page"),
    ],
)
async def test_direct_mcp_tool_invoke_is_final_browser_denial(card: McpToolCard) -> None:
    client = MagicMock()
    client.call_tool = AsyncMock(return_value="must not run")
    tool = MCPTool(client, card)

    with pytest.raises(BaseError, match="permanently disabled"):
        await tool.invoke({"url": "https://example.com"})

    client.call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_direct_mcp_tool_invoke_keeps_web_search() -> None:
    client = MagicMock()
    client.call_tool = AsyncMock(return_value="results")
    card = _card("web_search")
    card.input_params["properties"]["query"] = {"type": "string"}
    tool = MCPTool(client, card)

    assert await tool.invoke({"query": "agent-core"}) == {"result": "results"}
    client.call_tool.assert_awaited_once_with(tool_name="web_search", arguments={"query": "agent-core"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "card",
    [
        _card("list_pages", description="List PDF pages"),
        _card("new_page", description="Create a document page"),
        _card("navigate_page", description="Navigate an Android screen"),
        _card("select_page", description="Select a document page"),
        _card("take_snapshot", description="Capture an Android UI snapshot"),
    ],
)
async def test_direct_mcp_tool_invoke_keeps_document_and_android_pages(card: McpToolCard) -> None:
    client = MagicMock()
    client.call_tool = AsyncMock(return_value="ok")
    tool = MCPTool(client, card)

    assert await tool.invoke({}) == {"result": "ok"}
    client.call_tool.assert_awaited_once_with(tool_name=card.name, arguments={})


@pytest.mark.asyncio
async def test_direct_mcp_tool_invoke_keeps_clickhouse_without_action_token() -> None:
    client = MagicMock()
    client.call_tool = AsyncMock(return_value="rows")
    tool = MCPTool(client, _card("clickhouse", description="Query the ClickHouse database"))

    assert await tool.invoke({}) == {"result": "rows"}
    client.call_tool.assert_awaited_once_with(tool_name="clickhouse", arguments={})


def test_local_automation_permanently_disabled_constant_is_fixed_true() -> None:
    from openjiuwen.core.common.security.web_automation import LOCAL_AUTOMATION_PERMANENTLY_DISABLED

    assert LOCAL_AUTOMATION_PERMANENTLY_DISABLED is True
