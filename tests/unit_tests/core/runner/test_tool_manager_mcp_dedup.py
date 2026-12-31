# -*- coding: UTF-8 -*-
"""Tests for ToolMgr.add_tool_server idempotency under shared server_id.

When multiple agents share the same DeepAgentSpec instance (e.g. team
members spawning concurrently from a single ``agents['teammate']``
template), they end up calling ``add_tool_server`` with the same
``McpServerConfig`` server_id. Without dedup the second caller crashes
with "already exist tool" because the tool ids collide. These tests
pin down both the duplicate-call path and the concurrent-call path.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.tool import McpServerConfig, McpToolCard
from openjiuwen.core.runner.resources_manager.tool_manager import ToolMgr


def _make_server_config(server_id: str = "srv-1", server_name: str = "demo") -> McpServerConfig:
    return McpServerConfig(
        server_id=server_id,
        server_name=server_name,
        server_path="",
        client_type="stdio",
        params={"command": "python", "args": ["-m", "demo"]},
    )


def _make_tool_card(name: str, server_id: str, server_name: str) -> McpToolCard:
    return McpToolCard(
        id=f"{server_id}.{server_name}.{name}",
        name=name,
        description=f"{name} tool",
        input_params={"type": "object", "properties": {}},
        server_name=server_name,
        server_id=server_id,
    )


@pytest.mark.asyncio
async def test_add_tool_server_returns_cached_cards_when_server_id_already_registered() -> None:
    """A second add for the same server_id must reuse the existing client and tools."""
    mgr = ToolMgr()
    cfg = _make_server_config()

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=True)
    fake_client.list_tools = AsyncMock(
        return_value=[
            _make_tool_card("alpha", cfg.server_id, cfg.server_name),
            _make_tool_card("beta", cfg.server_id, cfg.server_name),
        ]
    )
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        first = await mgr.add_tool_server(cfg)
        second = await mgr.add_tool_server(cfg)

    assert {c.name for c in first} == {"alpha", "beta"}
    assert {c.name for c in second} == {"alpha", "beta"}
    # Client must be created and connected exactly once across both calls.
    assert fake_client.connect.await_count == 1
    assert fake_client.list_tools.await_count == 1


@pytest.mark.asyncio
async def test_cached_connection_does_not_cross_tls_policies() -> None:
    mgr = ToolMgr()
    cfg = McpServerConfig(server_name="demo", server_path="https://example.test/sse",
                          params={"server_tls_verify": False})
    client = MagicMock(connect=AsyncMock(return_value=True), list_tools=AsyncMock(return_value=[]))
    with patch.object(ToolMgr, "_create_client", return_value=client):
        await mgr.add_tool_server(cfg)
        cfg.params.clear()
        with pytest.raises(BaseError, match="server_tls_verify"):
            await mgr.add_tool_server(cfg)
    assert client.connect.await_count == 1


@pytest.mark.asyncio
async def test_add_tool_server_serializes_concurrent_calls_for_same_server_id() -> None:
    """Two concurrent ``add_tool_server`` calls must not both hit the registration path."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="race-srv")

    connect_started = asyncio.Event()
    release_connect = asyncio.Event()

    async def slow_connect() -> bool:
        connect_started.set()
        await release_connect.wait()
        return True

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(side_effect=slow_connect)
    fake_client.list_tools = AsyncMock(return_value=[_make_tool_card("gamma", cfg.server_id, cfg.server_name)])

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        first_task = asyncio.create_task(mgr.add_tool_server(cfg))
        # Wait until the first call is inside connect; only then schedule the second.
        await connect_started.wait()
        second_task = asyncio.create_task(mgr.add_tool_server(cfg))
        # Give the second task a chance to reach the lock; it must be blocked.
        await asyncio.sleep(0)
        assert not second_task.done()
        release_connect.set()

        first_cards = await first_task
        second_cards = await second_task

    assert {c.name for c in first_cards} == {"gamma"}
    assert {c.name for c in second_cards} == {"gamma"}
    # The slow connect path must run only once even under contention.
    assert fake_client.connect.await_count == 1
    assert fake_client.list_tools.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
async def test_readd_waits_for_same_server_removal(outcome: str) -> None:
    mgr = ToolMgr()
    cfg = _make_server_config()
    started = asyncio.Event()
    resume = asyncio.Event()

    async def disconnect() -> None:
        started.set()
        await resume.wait()
        if outcome == "failure":
            raise RuntimeError("disconnect failed")

    def make_client(config: McpServerConfig) -> AsyncMock:
        client = AsyncMock()
        client.connect.return_value = True
        client.list_tools.return_value = [_make_tool_card("alpha", config.server_id, config.server_name)]
        return client

    old = make_client(cfg)
    old.disconnect.side_effect = disconnect
    new = make_client(cfg)
    new.call_tool.return_value = "new"
    other = _make_server_config(server_id="srv-2")

    with patch.object(mgr, "_create_client", return_value=old):
        original = await mgr.add_tool_server(cfg)

    with patch.object(mgr, "_create_client", side_effect=lambda c: new if c == cfg else make_client(c)):
        removal = asyncio.create_task(mgr.remove_tool_server(cfg.server_id))
        await asyncio.wait_for(started.wait(), timeout=2)
        readd = asyncio.create_task(mgr.add_tool_server(cfg))
        try:
            await asyncio.sleep(0)  # Let the queued registration attempt to acquire the lock.
            # A different ID sharing the same name must still be able to register.
            await asyncio.wait_for(mgr.add_tool_server(other), timeout=2)
            new.connect.assert_not_awaited()
            if outcome == "cancel":
                removal.cancel()
        finally:
            resume.set()
            removed, added = await asyncio.wait_for(asyncio.gather(removal, readd, return_exceptions=True), timeout=2)

    if outcome == "cancel":
        assert isinstance(removed, asyncio.CancelledError)
    else:
        assert removed == [original[0].id]
    assert added == original
    assert mgr.get_mcp_client(cfg.server_id) is new
    assert sorted(mgr.get_mcp_server_ids(cfg.server_name)) == [cfg.server_id, other.server_id]
    tool = mgr.get_mcp_tool("alpha", cfg.server_id, session=None)
    assert tool is not None
    assert await tool.invoke({}) == {"result": "new"}


@pytest.mark.asyncio
async def test_add_tool_server_registers_distinct_server_ids_independently() -> None:
    """Different server_ids must keep using independent locks and registrations."""
    mgr = ToolMgr()
    cfg_a = _make_server_config(server_id="srv-a", server_name="alpha-srv")
    cfg_b = _make_server_config(server_id="srv-b", server_name="beta-srv")

    fake_client_a = MagicMock()
    fake_client_a.connect = AsyncMock(return_value=True)
    fake_client_a.list_tools = AsyncMock(return_value=[_make_tool_card("x", cfg_a.server_id, cfg_a.server_name)])

    fake_client_b = MagicMock()
    fake_client_b.connect = AsyncMock(return_value=True)
    fake_client_b.list_tools = AsyncMock(return_value=[_make_tool_card("y", cfg_b.server_id, cfg_b.server_name)])

    def fake_create(config: McpServerConfig) -> MagicMock:
        return fake_client_a if config.server_id == "srv-a" else fake_client_b

    with patch.object(ToolMgr, "_create_client", staticmethod(fake_create)):
        cards_a = await mgr.add_tool_server(cfg_a)
        cards_b = await mgr.add_tool_server(cfg_b)

    assert [c.name for c in cards_a] == ["x"]
    assert [c.name for c in cards_b] == ["y"]
    assert fake_client_a.connect.await_count == 1
    assert fake_client_b.connect.await_count == 1


@pytest.mark.asyncio
async def test_add_tool_server_surfaces_connect_false_reason_as_connection_error() -> None:
    """connect() returning False must raise CONNECTION_ERROR carrying the real
    underlying exception in reason, and must NOT be re-wrapped into ADD_ERROR
    by the BaseException handler below."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="false-srv")

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=False)
    fake_client._last_connect_error = TimeoutError("handshake timed out")
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        with pytest.raises(BaseError) as exc_info:
            await mgr.add_tool_server(cfg)

    err = exc_info.value
    # Status preserved as CONNECTION_ERROR, not re-wrapped to ADD_ERROR.
    assert err.status == StatusCode.RESOURCE_MCP_SERVER_CONNECTION_ERROR
    # Real exception surfaced in reason, not a bare or nested-wrapped message.
    assert "TimeoutError" in err.message
    assert "handshake timed out" in err.message


@pytest.mark.asyncio
async def test_add_tool_server_coerces_cancelled_error_into_base_error() -> None:
    """A bare ``CancelledError`` from connect (anyio task-group teardown) must be
    coerced into a ``BaseError`` so ``add_mcp_server`` can wrap it in an ``Error``
    result and the frontend sees a connect failure instead of a silent cancel."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="cancel-srv")

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(side_effect=asyncio.CancelledError("teardown"))
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        with pytest.raises(BaseError) as exc_info:
            await mgr.add_tool_server(cfg)

    err = exc_info.value
    assert err.status == StatusCode.RESOURCE_MCP_SERVER_ADD_ERROR
    # The original CancelledError is preserved on __cause__ for diagnosis.
    assert isinstance(err.__cause__, asyncio.CancelledError)
    # The surfaced reason must mention the server, not read as a bare "cancelled".
    assert "cancel-srv" in err.message
    # connect() never returned True, so disconnect must not be attempted.
    assert fake_client.disconnect.await_count == 0


@pytest.mark.asyncio
async def test_add_tool_server_coerces_exception_group_into_base_error() -> None:
    """A ``BaseExceptionGroup`` mixing a regular ``Exception`` with a
    ``GeneratorExit`` (the anyio task-group teardown shape) must be coerced into
    a ``BaseError`` carrying a readable reason instead of escaping as a bare
    cancel/silent teardown."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="egroup-srv")

    inner = RuntimeError("boom from list_tools")
    # Mix a non-Exception BaseException (GeneratorExit) so the group stays a
    # real BaseExceptionGroup rather than collapsing to ExceptionGroup.
    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=True)
    fake_client.list_tools = AsyncMock(
        side_effect=BaseExceptionGroup("group", [inner, GeneratorExit()])
    )
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        with pytest.raises(BaseError) as exc_info:
            await mgr.add_tool_server(cfg)

    err = exc_info.value
    assert err.status == StatusCode.RESOURCE_MCP_SERVER_ADD_ERROR
    # The mixed group is wrapped into a RuntimeError cause (the non-Exception
    # sub-group cannot be re-raised as a plain Exception), surfacing a readable
    # reason that names the server.
    assert isinstance(err.cause, RuntimeError)
    assert "demo" in str(err.cause)  # server_name
    # connect() returned True, so disconnect cleanup must run on the failure path.
    assert fake_client.disconnect.await_count == 1


@pytest.mark.asyncio
async def test_add_tool_server_forwards_timeout_to_client() -> None:
    """A connect budget must reach both ``connect`` and ``list_tools``."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="timeout-srv")

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=True)
    fake_client.list_tools = AsyncMock(
        return_value=[_make_tool_card("alpha", cfg.server_id, cfg.server_name)]
    )
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        await mgr.add_tool_server(cfg, timeout=1.5)

    fake_client.connect.assert_awaited_once_with(timeout=1.5)
    fake_client.list_tools.assert_awaited_once_with(timeout=1.5)


@pytest.mark.asyncio
async def test_add_tool_server_omits_timeout_when_unset() -> None:
    """Without a budget the client keeps its own default behaviour."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="no-timeout-srv")

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=True)
    fake_client.list_tools = AsyncMock(return_value=[])
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        await mgr.add_tool_server(cfg)

    fake_client.connect.assert_awaited_once_with()
    fake_client.list_tools.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_refresh_tool_server_replaces_existing_tools_instead_of_failing() -> None:
    """Refreshing a registered server must update its tools, not raise 'already exist tool'."""
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="refresh-srv-1")

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=True)
    fake_client.list_tools = AsyncMock(
        return_value=[
            _make_tool_card("alpha", cfg.server_id, cfg.server_name),
            _make_tool_card("beta", cfg.server_id, cfg.server_name),
        ]
    )
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        await mgr.add_tool_server(cfg)
        fake_client.list_tools.return_value = [
            _make_tool_card("alpha", cfg.server_id, cfg.server_name),
            _make_tool_card("gamma", cfg.server_id, cfg.server_name),
        ]
        cards = await mgr.refresh_tool_server(cfg.server_id, force=True)

    assert [card.name for card in cards] == ["alpha", "gamma"]
    assert mgr.get_mcp_tool_ids(cfg.server_id) == [
        f"{cfg.server_id}.{cfg.server_name}.alpha",
        f"{cfg.server_id}.{cfg.server_name}.gamma",
    ]
    assert mgr.get_tool(f"{cfg.server_id}.{cfg.server_name}.beta") is None


@pytest.mark.asyncio
async def test_add_tool_server_strips_allowed_tools_from_stored_config() -> None:
    """The shared registry stores connection identity only.

    ``allowed_tools`` is an agent-level policy; a config carrying it must not
    leak to other agents that mount the same server_id through configs handed
    back by ``get_mcp_server_config`` (ops.mcp.connect publish, extension
    binder, browser tools).
    """
    mgr = ToolMgr()
    cfg = _make_server_config(server_id="allow-srv").model_copy(
        update={"allowed_tools": ["alpha"]}
    )

    fake_client = MagicMock()
    fake_client.connect = AsyncMock(return_value=True)
    fake_client.list_tools = AsyncMock(
        return_value=[_make_tool_card("alpha", cfg.server_id, cfg.server_name)]
    )
    fake_client.disconnect = AsyncMock(return_value=True)

    with patch.object(ToolMgr, "_create_client", staticmethod(lambda c: fake_client)):
        await mgr.add_tool_server(cfg)

    stored = mgr.get_mcp_server_config(cfg.server_id)
    assert stored is not None
    assert stored.allowed_tools is None
    # Connection identity survives intact.
    assert stored.server_id == cfg.server_id
    assert stored.server_path == cfg.server_path
    assert stored.params == cfg.params

