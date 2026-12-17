# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tests for per-agent MCP schema and execution allowlists."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import McpServerConfig, ToolInfo
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import (
    AbilityExecutionError,
    AbilityManager,
)


def _server(
    server_id: str = "playwright_official_stdio",
    server_name: str = "playwright-official",
) -> McpServerConfig:
    return McpServerConfig(
        server_id=server_id,
        server_name=server_name,
        server_path="stdio://playwright",
        client_type="stdio",
    )


def _tool_infos() -> list[ToolInfo]:
    return [
        ToolInfo(name="browser_click", description="click", parameters={}),
        ToolInfo(name="browser_pdf_save", description="pdf", parameters={}),
        ToolInfo(name="browser_mouse_click_xy", description="vision", parameters={}),
    ]


async def _visible_names(manager: AbilityManager, tool_infos: list[ToolInfo]) -> set[str]:
    with patch.object(
        Runner.resource_mgr,
        "get_mcp_tool_infos",
        new=AsyncMock(return_value=tool_infos),
    ):
        visible = await manager.list_tool_info()
    return {tool.name for tool in visible}


@pytest.mark.asyncio
async def test_mcp_allowlist_filters_model_visible_schemas_and_cached_cards() -> None:
    config = _server()
    manager = AbilityManager()
    manager.add(config)
    manager.set_mcp_tool_allowlist(config, ["browser_click", "browser_pdf_save"])

    visible_names = await _visible_names(manager, _tool_infos())

    assert visible_names == {
        "mcp_playwright-official_browser_click",
        "mcp_playwright-official_browser_pdf_save",
    }
    assert "mcp_playwright-official_browser_mouse_click_xy" not in manager._tools


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocked_name",
    [
        "mcp_playwright-official_browser_mouse_click_xy",
        "playwright_official_stdio.playwright-official.browser_mouse_click_xy",
    ],
)
async def test_mcp_allowlist_rejects_disallowed_direct_calls(blocked_name: str) -> None:
    config = _server()
    manager = AbilityManager()
    manager.add(config)
    manager.set_mcp_tool_allowlist(config, ["browser_click"])
    tool_call = ToolCall(
        id="blocked-call",
        type="function",
        name=blocked_name,
        arguments="{}",
    )

    with pytest.raises(AbilityExecutionError, match="browser_mouse_click_xy.*not allowed"):
        await manager._execute_single_tool_call(tool_call, MagicMock())


@pytest.mark.asyncio
async def test_allowlist_is_scoped_to_one_mcp_server() -> None:
    playwright = _server()
    other = _server(server_id="other-server", server_name="other")
    manager = AbilityManager()
    manager.add([playwright, other])
    manager.set_mcp_tool_allowlist(playwright, ["browser_click"])

    async def get_infos(*, server_id: str) -> list[ToolInfo]:
        del server_id
        return _tool_infos()

    with patch.object(
        Runner.resource_mgr,
        "get_mcp_tool_infos",
        new=AsyncMock(side_effect=get_infos),
    ):
        visible = await manager.list_tool_info()

    visible_names = {tool.name for tool in visible}
    assert "mcp_playwright-official_browser_click" in visible_names
    assert "mcp_playwright-official_browser_pdf_save" not in visible_names
    assert "mcp_other_browser_click" in visible_names
    assert "mcp_other_browser_pdf_save" in visible_names
    assert "mcp_other_browser_mouse_click_xy" in visible_names


@pytest.mark.asyncio
async def test_none_allowlist_preserves_legacy_unrestricted_visibility() -> None:
    config = _server()
    manager = AbilityManager()
    manager.add(config)
    manager.set_mcp_tool_allowlist(config, None)

    visible_names = await _visible_names(manager, _tool_infos())

    assert visible_names == {
        "mcp_playwright-official_browser_click",
        "mcp_playwright-official_browser_pdf_save",
        "mcp_playwright-official_browser_mouse_click_xy",
    }


@pytest.mark.asyncio
async def test_two_task_allowlists_share_server_identity_but_expose_different_tools() -> None:
    shared_config = _server()
    core_task = AbilityManager()
    pdf_task = AbilityManager()
    core_task.add(shared_config)
    pdf_task.add(shared_config)
    core_task.set_mcp_tool_allowlist(shared_config, ["browser_click"])
    pdf_task.set_mcp_tool_allowlist(shared_config, ["browser_click", "browser_pdf_save"])
    get_infos = AsyncMock(side_effect=lambda **_: _tool_infos())

    with patch.object(Runner.resource_mgr, "get_mcp_tool_infos", new=get_infos):
        core_visible = {tool.name for tool in await core_task.list_tool_info()}
        pdf_visible = {tool.name for tool in await pdf_task.list_tool_info()}

    assert shared_config.server_id == "playwright_official_stdio"
    assert {call.kwargs["server_id"] for call in get_infos.await_args_list} == {
        shared_config.server_id
    }
    assert "mcp_playwright-official_browser_pdf_save" not in core_visible
    assert "mcp_playwright-official_browser_pdf_save" in pdf_visible


@pytest.mark.asyncio
async def test_config_allowed_tools_filters_model_visible_tools_without_explicit_call() -> None:
    """McpServerConfig.allowed_tools drives the allowlist on AbilityManager.add()."""
    config = _server()
    config = config.model_copy(update={"allowed_tools": ["browser_click", "browser_pdf_save"]})
    manager = AbilityManager()
    manager.add(config)

    visible_names = await _visible_names(manager, _tool_infos())

    assert visible_names == {
        "mcp_playwright-official_browser_click",
        "mcp_playwright-official_browser_pdf_save",
    }


@pytest.mark.asyncio
async def test_config_allowed_tools_default_none_exposes_every_tool() -> None:
    """Default allowed_tools=None preserves the legacy unrestricted behavior."""
    config = _server()
    assert config.allowed_tools is None
    manager = AbilityManager()
    manager.add(config)

    visible_names = await _visible_names(manager, _tool_infos())

    assert visible_names == {
        "mcp_playwright-official_browser_click",
        "mcp_playwright-official_browser_pdf_save",
        "mcp_playwright-official_browser_mouse_click_xy",
    }


@pytest.mark.asyncio
async def test_config_allowed_tools_empty_list_exposes_no_tools() -> None:
    config = _server().model_copy(update={"allowed_tools": []})
    manager = AbilityManager()
    manager.add(config)

    visible_names = await _visible_names(manager, _tool_infos())

    assert visible_names == set()


@pytest.mark.asyncio
async def test_config_allowed_tools_rejects_disallowed_execution() -> None:
    config = _server().model_copy(update={"allowed_tools": ["browser_click"]})
    manager = AbilityManager()
    manager.add(config)
    tool_call = ToolCall(
        id="blocked-call",
        type="function",
        name="mcp_playwright-official_browser_pdf_save",
        arguments="{}",
    )

    with pytest.raises(AbilityExecutionError, match="browser_pdf_save.*not allowed"):
        await manager._execute_single_tool_call(tool_call, MagicMock())


@pytest.mark.asyncio
async def test_config_allowed_tools_ignores_unknown_and_blank_names() -> None:
    config = _server().model_copy(
        update={"allowed_tools": ["browser_click", "  ", "no_such_tool", "browser_click"]}
    )
    manager = AbilityManager()
    manager.add(config)

    visible_names = await _visible_names(manager, _tool_infos())

    assert visible_names == {"mcp_playwright-official_browser_click"}


@pytest.mark.asyncio
async def test_config_allowed_tools_rejection_leaves_no_partial_registration() -> None:
    """A rejected server_id must fail the add atomically.

    The allowlist is applied before the server is mounted, so an empty
    server_id raises with no half-registered state — otherwise a retry would
    hit duplicate_mcp_server and skip the allowlist for good.
    """
    config = _server().model_copy(
        update={"server_id": "", "allowed_tools": ["browser_click"]}
    )
    manager = AbilityManager()

    with pytest.raises(ValueError, match="server_id is required"):
        manager.add(config)

    assert manager._mcp_servers == {}
    assert manager._mcp_tool_allowlists == {}

    fixed = config.model_copy(update={"server_id": "playwright_official_stdio"})
    manager.add(fixed)
    assert manager.get(fixed.server_name) is fixed
    assert manager._mcp_tool_allowlists[fixed.server_id] == frozenset({"browser_click"})


@pytest.mark.asyncio
async def test_duplicate_add_still_applies_config_allowed_tools() -> None:
    """A re-declared server with ``allowed_tools`` must tighten the mounted one.

    ``add`` returns duplicate_mcp_server and keeps the first mount, but the
    policy table is keyed by server_id — silently skipping the incoming
    allowlist would leave every tool exposed (fail-open).
    """
    config = _server()
    manager = AbilityManager()
    manager.add(config)

    tightened = config.model_copy(update={"allowed_tools": ["browser_click"]})
    result = manager.add(tightened)

    assert result.added is False
    assert result.reason == "duplicate_mcp_server"
    assert manager.get(config.server_name) is config  # first mount stays
    visible_names = await _visible_names(manager, _tool_infos())
    assert visible_names == {"mcp_playwright-official_browser_click"}


@pytest.mark.asyncio
async def test_duplicate_add_applies_allowlist_to_mounted_server_id() -> None:
    """A duplicate re-declaration tightens the MOUNTED server, not the incoming id.

    ``server_id`` defaults to a fresh uuid, so a re-declared server usually
    carries a new id; keying the policy by the incoming id would leave the
    declaration unread (fail-open) plus an orphaned entry. The policy lands
    on the mounted server's id instead.
    """
    config = _server()
    manager = AbilityManager()
    manager.add(config)

    other = McpServerConfig(
        server_id="other-server",
        server_name=config.server_name,
        server_path=config.server_path,
        client_type=config.client_type,
        allowed_tools=["browser_click"],
    )
    result = manager.add(other)

    assert result.added is False
    assert result.reason == "duplicate_mcp_server"
    assert manager.get(config.server_name) is config  # first mount stays
    # The mounted server (under its own server_id) is now restricted...
    visible_names = await _visible_names(manager, _tool_infos())
    assert visible_names == {"mcp_playwright-official_browser_click"}
    # ...and no orphaned policy entry was created for the incoming id.
    assert set(manager._mcp_tool_allowlists) == {config.server_id}


@pytest.mark.asyncio
async def test_get_mcp_tool_allowlist_distinguishes_explicit_clear() -> None:
    config = _server().model_copy(update={"allowed_tools": ["browser_click"]})
    manager = AbilityManager()
    manager.add(config)

    assert manager.get_mcp_tool_allowlist(config.server_id) == frozenset({"browser_click"})

    manager.set_mcp_tool_allowlist(config, None)
    # An explicit clear reads as None (unrestricted), not as the config's
    # stale allowed_tools — the property _publish relies on when preserving
    # a policy across a remove/re-add replacement.
    assert manager.get_mcp_tool_allowlist(config.server_id) is None
