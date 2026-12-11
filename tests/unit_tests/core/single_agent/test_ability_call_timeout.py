# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for AbilityManager call-level tool timeout.

Verifies that ``AbilityManager._execute_single_tool_call`` wraps
``tool.invoke`` in ``anyio.fail_after`` so a hanging tool cannot block the
task loop indefinitely.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.session.tracer import TraceExtAgentHandler, TracerHandlerRegistry, decorate_tool_with_trace
from openjiuwen.core.single_agent import ability_manager as am_mod
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.ability_manager import AbilityExecutionError
from openjiuwen.core.sys_operation import (
    LocalWorkConfig,
    OperationMode,
    SysOperation,
    SysOperationCard,
)


def _tool_card(
        name: str,
        *,
        timeout_s: Any = "unset",
        stateless: bool = False,
        idempotent: bool = True,
) -> ToolCard:
    """Build a ToolCard carrying a ``resilience.timeout_s`` property.

    ``timeout_s="unset"`` means the resilience block is omitted entirely,
    so the manager falls back to ``DEFAULT_TOOL_CALL_TIMEOUT``.
    """
    properties: Dict[str, Any] = {}
    if timeout_s != "unset":
        properties["resilience"] = {"timeout_s": timeout_s}
    return ToolCard(
        id=name,
        name=name,
        description=f"{name} desc",
        stateless=stateless,
        properties=properties,
        idempotent=idempotent,
    )


def _make_hang_tool(name: str, *, timeout_s: Any = "unset") -> LocalFunction:
    """A tool whose invoke awaits an Event that is never set."""
    card = _tool_card(name, timeout_s=timeout_s)

    async def _func(**_):  # noqa: ANN202
        await asyncio.Event().wait()  # never set → hangs forever
        return "unreachable"

    return LocalFunction(card=card, func=_func)


def _make_fast_tool(name: str, *, timeout_s: Any = "unset", delay: float = 0.0) -> LocalFunction:
    """A tool that returns a marker after an optional short delay."""
    card = _tool_card(name, timeout_s=timeout_s)

    async def _func(**_):  # noqa: ANN202
        if delay:
            await asyncio.sleep(delay)
        return f"{name}:ok"

    return LocalFunction(card=card, func=_func)


def _tool_call(name: str, *, args: str = "{}") -> ToolCall:
    return ToolCall(id=f"tc-{name}", type="function", name=name, arguments=args)


def _run_async(coro):
    return asyncio.run(coro)


@pytest.fixture
def traced_session():
    """Use real session tracing; mock only the external trace consumer."""
    handler = MagicMock(spec=TraceExtAgentHandler)
    name = "ability-timeout-regression"
    TracerHandlerRegistry.register_handler(name, handler)
    try:
        session = create_agent_session(session_id=name)
        assert session._inner.tracer().agent_handler_valid()
        yield session, handler
    finally:
        TracerHandlerRegistry.unregister_handler(name)


@pytest.mark.parametrize("traced", [False, True])
@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ({"command": "unused", "timeout": 3000}, 3030),
        ({"command": "unused", "timeout": 5000}, 3630),
        ({"command": "unused", "timeout": 3000, "run_in_background": True}, 300),
    ],
)
def test_bash_invocation_budget_survives_tracing(monkeypatch, traced_session, traced, inputs, expected):
    """Tracing must preserve Bash normalization, cleanup grace and background policy."""
    from openjiuwen.harness.tools.shell.bash._tool import BashTool

    monkeypatch.delenv("BASH_TOOL_MAX_TIMEOUT_SECONDS", raising=False)
    tool = BashTool(None)
    session, _ = traced_session
    wrapped = decorate_tool_with_trace(tool, session) if traced else tool
    assert (wrapped is not tool) == traced
    assert AbilityManager._resolve_invocation_timeout(wrapped, inputs, 300) == expected


@pytest.mark.parametrize("tool", [object(), SimpleNamespace(get_call_timeout=None)])
def test_invocation_budget_without_callable_hook_keeps_default(tool):
    assert AbilityManager._resolve_invocation_timeout(tool, {"timeout": 3000}, 42) == 42


@pytest.mark.parametrize("result", [MagicMock(), None, True, False, "60"])
def test_invocation_budget_with_non_numeric_hook_result_keeps_default(result):
    hook = MagicMock(return_value=result)
    tool = SimpleNamespace(get_call_timeout=hook)
    assert AbilityManager._resolve_invocation_timeout(tool, {}, 42) == 42
    hook.assert_called_once_with({}, default_timeout=42)


def test_invocation_budget_with_dynamic_mock_attribute_keeps_default():
    assert AbilityManager._resolve_invocation_timeout(MagicMock(), {}, 42) == 42


@pytest.mark.parametrize("timeout", [12, 12.5])
def test_invocation_budget_accepts_numeric_duck_typed_hook(timeout):
    tool = SimpleNamespace(get_call_timeout=lambda inputs, *, default_timeout: timeout)
    assert AbilityManager._resolve_invocation_timeout(tool, {}, 42) == timeout


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("custom_budget", [False, True])
def test_traced_tool_execution_honors_budget(monkeypatch, traced_session, registered, custom_budget):
    """Exercise real resource lookup and tracing in both AbilityManager dispatch paths."""
    async def _run():
        await Runner.start()
        manager = AbilityManager(owner_id="traced-timeout")
        tool = _make_fast_tool("traced_deadline", timeout_s=0.01, delay=0.05)
        session, handler = traced_session
        if custom_budget:
            monkeypatch.setattr(tool, "get_call_timeout", lambda inputs, *, default_timeout: 1.0)
        try:
            if registered:
                manager.add_ability(tool.card, tool)
            else:
                Runner.resource_mgr.add_tool(tool)
            wrapped = Runner.resource_mgr.get_tool(tool_id=tool.card.id, session=session)
            assert wrapped is not tool
            call = manager._execute_single_tool_call(_tool_call(tool.card.name), session=session)
            if custom_budget:
                result, _ = await asyncio.wait_for(call, timeout=2)
                assert result == "traced_deadline:ok"
                handler.on_plugin_end.assert_awaited_once()
                handler.on_plugin_error.assert_not_awaited()
            else:
                with pytest.raises(AbilityExecutionError, match="timed out"):
                    await asyncio.wait_for(call, timeout=2)
            handler.on_plugin_start.assert_awaited_once()
        finally:
            if registered:
                manager.remove_ability(tool.card.name)
            else:
                Runner.resource_mgr.remove_tool(tool_id=tool.card.id)
            await Runner.stop()

    _run_async(_run())


# Lazily-imported real tool classes. Construction is deferred so importing this
# test module does not pull the full harness tool tree unless a test that
# needs a real card actually runs.
_REAL_TOOL_CLS = {
    "read_file": ("openjiuwen.harness.tools.filesystem", "ReadFileTool"),
    "write_file": ("openjiuwen.harness.tools.filesystem", "WriteFileTool"),
    "edit_file": ("openjiuwen.harness.tools.filesystem", "EditFileTool"),
    "glob": ("openjiuwen.harness.tools.filesystem", "GlobTool"),
    "list_files": ("openjiuwen.harness.tools.filesystem", "ListDirTool"),
    "grep": ("openjiuwen.harness.tools.filesystem", "GrepTool"),
    "bash": ("openjiuwen.harness.tools.shell.bash._tool", "BashTool"),
    "powershell": ("openjiuwen.harness.tools.shell.powershell._tool", "PowerShellTool"),
    "code": ("openjiuwen.harness.tools.code", "CodeTool"),
    "free_search": ("openjiuwen.harness.tools.web.free_search", "WebFreeSearchTool"),
    "fetch_webpage": ("openjiuwen.harness.tools.web.fetch_webpage", "WebFetchWebpageTool"),
    "lsp": ("openjiuwen.harness.tools.lsp_tool._tool", "LspTool"),
}


def _make_sys_operation() -> SysOperation:
    """Build a minimal LOCAL SysOperation for tools that need one to construct."""
    return SysOperation(
        SysOperationCard(
            id="ability-timeout-test",
            mode=OperationMode.LOCAL,
            work_config=LocalWorkConfig(shell_allowlist=None, restrict_to_sandbox=False),
        )
    )


def _real_tool_card(expected_name: str, *, timeout_s: Any = "unset") -> ToolCard:
    """Return the real ToolCard from an *instantiated* system tool.

    Constructs the actual tool subclass registered in the codebase and returns
    its ``card`` (with an optional ``resilience.timeout_s`` overlay), so the
    test gates on the tool's true ``card.name`` — a drift between the real
    name and the rail/inventory would surface here instead of a stale string.

    Only the lightweight-tools path (free_search / fetch_webpage / lsp) skips
    the SysOperation; the rest receive a shared LOCAL SysOperation. No
    Runner.start() is needed: Tool construction only sets up the lifecycle
    invoke wrapper, it does not fire events.
    """
    import importlib

    if expected_name not in _REAL_TOOL_CLS:
        raise KeyError(f"no real tool mapping for {expected_name!r}")
    module_name, cls_name = _REAL_TOOL_CLS[expected_name]
    cls = getattr(importlib.import_module(module_name), cls_name)

    if expected_name in ("free_search", "fetch_webpage"):
        tool = cls()
    elif expected_name == "lsp":
        tool = cls(operation=None)
    else:
        tool = cls(operation=_make_sys_operation())

    card = tool.card
    assert card.name == expected_name, (
        f"real {cls_name}.card.name is {card.name!r}, expected {expected_name!r} "
        f"— the test inventory is stale"
    )
    if timeout_s != "unset":
        # Overlay a declared timeout on the real card for tests that need to
        # prove the name exemption *overrides* a declared value.
        card.properties = {**card.properties, "resilience": {"timeout_s": timeout_s}}
    return card


def test_resolve_call_timeout_reads_resilience_property() -> None:
    # Declared positive value is used verbatim.
    assert AbilityManager._resolve_call_timeout(_tool_card("t", timeout_s=42.0)) == 42.0
    # Declared None → exempt (no outer timeout).
    assert AbilityManager._resolve_call_timeout(_tool_card("t", timeout_s=None)) is None
    # Non-positive → exempt.
    assert AbilityManager._resolve_call_timeout(_tool_card("t", timeout_s=0)) is None
    assert AbilityManager._resolve_call_timeout(_tool_card("t", timeout_s=-1)) is None
    # Unset resilience block → default.
    assert AbilityManager._resolve_call_timeout(_tool_card("t", timeout_s="unset")) == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    # No card at all (fallback path) → default.
    assert AbilityManager._resolve_call_timeout(None) == am_mod.DEFAULT_TOOL_CALL_TIMEOUT


def test_resolve_call_timeout_garbage_value_falls_back_to_default() -> None:
    # Non-numeric declared value must not crash; fall back to default.
    card = ToolCard(
        id="t", name="t", description="d",
        properties={"resilience": {"timeout_s": "not-a-number"}},
        idempotent=True,
    )
    assert AbilityManager._resolve_call_timeout(card) == am_mod.DEFAULT_TOOL_CALL_TIMEOUT


def test_resolve_call_timeout_honors_declared_timeout_s() -> None:
    """``ToolCard.idempotent`` is not consulted by ``_resolve_call_timeout``;
    the timeout is governed solely by the ``resilience.timeout_s`` property
    and the default. A non-idempotent tool with a declared timeout_s must
    honor that value (no name-based exemption).

    Uses the real ``WriteFileTool`` / ``BashTool`` cards so the test gates
    on the tools' actual ``card.name``.
    """
    # Real WriteFileTool card, overlaid with a declared 10s → honored.
    card = _real_tool_card("write_file", timeout_s=10.0)
    assert AbilityManager._resolve_call_timeout(card) == 10.0

    # Real BashTool card with no resilience block → default timeout.
    assert (
        AbilityManager._resolve_call_timeout(_real_tool_card("bash"))
        == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    )


def test_resolve_call_timeout_ignores_idempotent_field() -> None:
    """``idempotent`` True/False does not change the resolved timeout — only
    the ``resilience`` property and the default matter.
    """
    # Same card, only idempotent differs → same timeout.
    idem_card = _tool_card("t", idempotent=True, timeout_s=42.0)
    non_idem_card = _tool_card("t", idempotent=False, timeout_s=42.0)
    assert AbilityManager._resolve_call_timeout(idem_card) == 42.0
    assert AbilityManager._resolve_call_timeout(non_idem_card) == 42.0

    # No resilience block → default, regardless of idempotent.
    assert (
        AbilityManager._resolve_call_timeout(_tool_card("a", idempotent=True))
        == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    )
    assert (
        AbilityManager._resolve_call_timeout(_tool_card("b", idempotent=False))
        == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    )


def test_resolve_call_timeout_idempotent_tool_still_uses_property() -> None:
    """Layer 0 must not over-reach: an idempotent tool's declared timeout_s
    is still honored (regression guard against the idempotent check
    swallowing tools that legitimately want a timeout).
    """
    # Idempotent + declared 42s → honored (Layer 0 does not exempt).
    card = _tool_card("search_like", idempotent=True, timeout_s=42.0)
    assert AbilityManager._resolve_call_timeout(card) == 42.0
    # Idempotent + no resilience block → default.
    assert (
        AbilityManager._resolve_call_timeout(_tool_card("glob_like", idempotent=True))
        == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    )


def test_hanging_tool_times_out_via_explicit_property() -> None:
    async def _run():
        await Runner.start()
        am = AbilityManager(owner_id="to-1")
        tool = _make_hang_tool("hang", timeout_s=0.2)
        try:
            am.add_ability(tool.card, tool)
            tc = _tool_call("hang")

            t0 = time.monotonic()
            with pytest.raises(AbilityExecutionError, match="timed out"):
                # Outer wait_for is a scaffolding guard only; the SUT's own
                # 0.2s fail_after is what must break the hang.
                await asyncio.wait_for(
                    am._execute_single_tool_call(tc, session=None),
                    timeout=2.0,
                )
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0, f"timeout did not fire promptly: {elapsed:.2f}s"
        finally:
            am.remove_ability("hang")
            await Runner.stop()

    _run_async(_run())


def test_default_timeout_used_when_no_resilience_property(monkeypatch) -> None:
    monkeypatch.setattr(am_mod, "DEFAULT_TOOL_CALL_TIMEOUT", 0.2)

    async def _run():
        await Runner.start()
        am = AbilityManager(owner_id="to-2")
        # No resilience property → falls back to (monkeypatched) default 0.2s.
        tool = _make_hang_tool("hang_default")
        tool.card.input_params = {
            "type": "object",
            "properties": {"timeout": {"type": "integer"}},
        }
        try:
            am.add_ability(tool.card, tool)
            # A timeout argument has no special meaning for ordinary tools.
            tc = _tool_call("hang_default", args='{"timeout": 900}')

            t0 = time.monotonic()
            with pytest.raises(AbilityExecutionError, match="timed out"):
                await asyncio.wait_for(
                    am._execute_single_tool_call(tc, session=None),
                    timeout=2.0,
                )
            elapsed = time.monotonic() - t0
            assert elapsed < 1.0
        finally:
            am.remove_ability("hang_default")
            await Runner.stop()

    _run_async(_run())


def test_fast_tool_unaffected_by_short_timeout() -> None:
    async def _run():
        await Runner.start()
        am = AbilityManager(owner_id="to-4")
        # Short 0.2s budget but the tool returns in 0.01s → must succeed.
        tool = _make_fast_tool("quick", timeout_s=0.2, delay=0.01)
        try:
            am.add_ability(tool.card, tool)
            tc = _tool_call("quick")
            result, _ = await asyncio.wait_for(
                am._execute_single_tool_call(tc, session=None),
                timeout=2.0,
            )
            assert result == "quick:ok"
        finally:
            am.remove_ability("quick")
            await Runner.stop()

    _run_async(_run())


def test_timeout_error_carries_tool_message_for_llm() -> None:
    """The ``AbilityExecutionError`` raised on timeout must carry a
    ``tool_message`` (content says 'timed out', correct tool_call_id), so
    ``execute()``'s existing error->ToolMessage rewrite path can hand the
    LLM a self-correcting message instead of leaving the round stuck.
    """

    async def _run():
        await Runner.start()
        am = AbilityManager(owner_id="to-5")
        tool = _make_hang_tool("hang_e2e", timeout_s=0.5)
        try:
            am.add_ability(tool.card, tool)
            tc = _tool_call("hang_e2e")
            raised: AbilityExecutionError | None = None
            try:
                await asyncio.wait_for(
                    am._execute_single_tool_call(tc, session=None),
                    timeout=2.0,
                )
            except AbilityExecutionError as e:
                raised = e
            assert raised is not None
            # the timeout error carries a tool_message that
            # execute()'s rewrite path will return to the LLM.
            assert raised.tool_message is not None
            assert raised.tool_message.content == (
                "Tool 'hang_e2e' execution failed: timed out after 0.5s."
            )
            assert raised.tool_message.tool_call_id == "tc-hang_e2e"
        finally:
            am.remove_ability("hang_e2e")
            await Runner.stop()

    _run_async(_run())


def test_build_tool_invoke_kwargs_forwards_budget_to_mcp_tools() -> None:
    """``_build_tool_invoke_kwargs`` is the single place both execution
    branches share (issue #1976 review): an MCP tool gets the resolved call
    timeout as the per-call ``timeout`` kwarg, ordinary tools keep their
    contract (no extra kwarg), and the callback-context kwarg stays opt-in.
    """
    from openjiuwen.core.foundation.tool import McpToolCard
    from openjiuwen.core.foundation.tool.mcp.base import MCPTool

    class _FakeMcpClient:
        async def call_tool(self, tool_name, arguments, **kwargs):
            return "mcp-result"

    mcp_card = McpToolCard(
        name="solve",
        description="",
        input_params={"type": "object", "properties": {}},
        server_name="sim-server",
    )
    mcp_tool = MCPTool(_FakeMcpClient(), mcp_card)

    plain_tool = _make_fast_tool("plain", timeout_s=5.0)

    # MCP tool: budget forwarded alongside the session kwarg.
    kwargs = AbilityManager._build_tool_invoke_kwargs(mcp_tool, 120.0, None, None)
    assert kwargs == {"session": None, "timeout": 120.0}

    # Ordinary tool: no timeout kwarg leaks into its invoke signature.
    kwargs = AbilityManager._build_tool_invoke_kwargs(plain_tool, 120.0, None, None)
    assert kwargs == {"session": None}

    # Callback context stays opt-in: only tools that accept it get the kwarg.
    class _ContextConsumer:
        accepts_tool_callback_context = True
        card = mcp_card

        async def invoke(self, inputs, **kwargs):  # noqa: ANN202
            return "ok"

    kwargs = AbilityManager._build_tool_invoke_kwargs(_ContextConsumer(), 60.0, "sess", "ctx")
    assert kwargs == {"session": "sess", "timeout": 60.0, "_tool_callback_context": "ctx"}
