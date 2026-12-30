# coding: utf-8
"""Tool discovery must traverse the complete MCP catalogue."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.types import ListToolsResult, Tool, ToolAnnotations

from openjiuwen.core.foundation.tool import McpServerConfig
from openjiuwen.core.foundation.tool.mcp.client.playwright_client import PlaywrightClient
from openjiuwen.core.foundation.tool.mcp.client.sse_client import SseClient
from openjiuwen.core.foundation.tool.mcp.client.stdio_client import StdioClient
from openjiuwen.core.foundation.tool.mcp.client.streamable_http_client import StreamableHttpClient


@pytest.fixture(params=[StdioClient, SseClient, StreamableHttpClient, PlaywrightClient])
def client(request):
    kind = "streamable-http" if request.param is StreamableHttpClient else request.param.__client_name__
    config = McpServerConfig(server_name="demo", server_path="http://localhost", client_type=kind)
    instance = request.param(config)
    instance._session = AsyncMock()
    return instance


def page(names, cursor=None):
    return ListToolsResult(
        tools=[Tool(name=name, description=name, inputSchema={"type": "object"},
                    annotations=ToolAnnotations(readOnlyHint=False)) for name in names],
        nextCursor=cursor,
    )


@pytest.mark.asyncio
async def test_discovery_and_lookup_follow_opaque_cursors(client):
    pages = [page(["inventory"], "a+/="), page([], "b"), page(["submit_task", "stop_task"])]
    fetch = client._session.list_tools
    fetch.side_effect = pages * 2
    cards = await client.list_tools()
    assert [card.name for card in cards] == ["inventory", "submit_task", "stop_task"]
    assert cards[-1].annotations == {"readOnlyHint": False}
    assert (await client.get_tool_info("stop_task")).name == "stop_task"
    assert fetch.await_count == 6
    for i in (0, 3):
        assert not fetch.await_args_list[i].kwargs
        assert fetch.await_args_list[i + 1].kwargs["params"].cursor == "a+/="
        assert fetch.await_args_list[i + 2].kwargs["params"].cursor == "b"


@pytest.mark.asyncio
async def test_single_page_no_extra_request(client):
    client._session.list_tools.return_value = page(["only"])
    assert len(await client.list_tools()) == 1
    client._session.list_tools.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_cursor_cycle_is_not_partial_success(client):
    client._session.list_tools.side_effect = [page([], "a"), page([], "b"), page([], "a")]
    with pytest.raises(RuntimeError, match="repeated cursor"):
        await client.list_tools()


@pytest.mark.asyncio
async def test_second_page_error_propagates(client):
    client._session.list_tools.side_effect = [page(["inventory"], "a"), ValueError("page unavailable")]
    with pytest.raises(ValueError, match="page unavailable"):
        await client.list_tools()


@pytest.mark.asyncio
async def test_second_page_respects_timeout(client):
    async def fetch(params=None):
        if params is None:
            return page([], "a")
        await asyncio.sleep(1)
        return page([])

    client._session.list_tools.side_effect = fetch
    with pytest.raises(TimeoutError):
        await client.list_tools(timeout=0.05)
