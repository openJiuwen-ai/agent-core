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
from typing import Any, Dict

import pytest

from openjiuwen.core.foundation.llm import ToolCall
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.runner import Runner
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
        try:
            am.add_ability(tool.card, tool)
            tc = _tool_call("hang_default")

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
            assert "timed out" in str(raised.tool_message.content)
            assert raised.tool_message.tool_call_id == "tc-hang_e2e"
        finally:
            am.remove_ability("hang_e2e")
            await Runner.stop()

    _run_async(_run())


# ---------------------------------------------------------------------------
# Arguments-derived deadline
#
# The 300s default used to cap tools that declare their own per-call timeout.
# Log evidence from production: a bash call carrying ``timeout: 900`` failed
# with ``Tool 'bash' timed out after 300.0s``, because the ToolCard declared no
# ``resilience.timeout_s`` and the arguments were never consulted.
# ---------------------------------------------------------------------------


def test_timeout_seconds_from_args_parsing() -> None:
    """Argument-declared timeouts are read from every supported key shape."""
    parse = AbilityManager._timeout_seconds_from_args
    # seconds-family keys
    assert parse({"timeout": 600}) == 600.0
    assert parse({"timeout_seconds": 600}) == 600.0
    assert parse({"timeout_sec": 600}) == 600.0
    # millisecond keys win, so a ms value can never be read as seconds
    assert parse({"timeout_ms": 600000}) == 600.0
    assert parse({"timeoutMs": 600000}) == 600.0
    assert parse({"timeout_ms": 5000, "timeout": 600}) == 5.0
    # a bare value above the ms threshold is milliseconds
    assert parse({"timeout": 600000}) == 600.0
    assert parse({"timeout": 10000}) == 10000.0
    # numeric strings are accepted
    assert parse({"timeout": "600"}) == 600.0


def test_timeout_seconds_from_args_rejects_unusable_values() -> None:
    parse = AbilityManager._timeout_seconds_from_args
    assert parse({"timeout": 0}) is None
    assert parse({"timeout": -1}) is None
    # bool is an int subclass; True must not become a 1s budget
    assert parse({"timeout": True}) is None
    assert parse({"timeout": "abc"}) is None
    assert parse({"command": "ls"}) is None
    assert parse(["timeout"]) is None
    assert parse(None) is None


def test_resolve_call_timeout_for_args_derives_from_declared_timeout() -> None:
    """A declared timeout lifts the outer deadline past the 300s default."""
    resolve = AbilityManager._resolve_call_timeout_for_args
    grace = am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    # the reported case: timeout=600 must survive well past 300s
    resolved = resolve(_tool_card("bash"), {"timeout": 600})
    assert resolved == 600.0 + grace
    assert resolved > am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    # the exact user scenario: a ~420s script
    assert resolve(_tool_card("bash"), {"timeout": 420}) == 420.0 + grace
    # the outer deadline must exceed the inner one so partial output survives
    assert resolve(_tool_card("bash"), {"timeout": 600}) > 600.0


def test_resolve_call_timeout_for_args_clamps_to_hard_limit() -> None:
    resolve = AbilityManager._resolve_call_timeout_for_args
    grace = am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    hard = am_mod.MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
    assert resolve(_tool_card("bash"), {"timeout": 7200}) == hard + grace
    assert resolve(_tool_card("bash"), {"timeout": 3600}) == hard + grace


def test_resolve_call_timeout_for_args_precedence() -> None:
    """A positive card declaration is authoritative; exemption yields to args."""
    resolve = AbilityManager._resolve_call_timeout_for_args
    grace = am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    default = am_mod.DEFAULT_TOOL_CALL_TIMEOUT

    # positive card declaration wins over the arguments
    assert resolve(_tool_card("t", timeout_s=10.0), {"timeout": 600}) == 10.0

    # exempt card (timeout_s=None) + declared timeout -> derived from args,
    # which is a tighter backstop than jumping to the 3600s hard limit
    assert resolve(_tool_card("bash", timeout_s=None), {"timeout": 600}) == 600.0 + grace

    # exempt card with no argument timeout -> no outer deadline at this layer;
    # the call site applies MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
    assert resolve(_tool_card("bash", timeout_s=None), {"command": "ls"}) is None
    assert resolve(_tool_card("bash", timeout_s=0), {"command": "ls"}) is None

    # malformed card value is not authoritative and must not shadow the args
    assert resolve(_tool_card("t", timeout_s="nope"), {"timeout": 600}) == 600.0 + grace
    # ...while keeping the legacy default when no args are declared
    assert resolve(_tool_card("t", timeout_s="nope"), {"x": 1}) == default


def test_resolve_call_timeout_for_args_falls_back_to_legacy_default() -> None:
    resolve = AbilityManager._resolve_call_timeout_for_args
    default = am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    assert resolve(_tool_card("read_file"), {"path": "/x"}) == default
    assert resolve(None, {}) == default
    # even without a card, a declared timeout still lifts the deadline
    assert resolve(None, {"timeout": 600}) == 600.0 + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S


def test_real_bash_card_without_resilience_is_lifted_by_arguments() -> None:
    """End-to-end on the real BashTool card: the 300s cap no longer applies."""
    bash_card = _real_tool_card("bash")
    # The stock card still declares nothing - untouched by this change.
    assert "resilience" not in bash_card.properties
    # Legacy resolution alone still yields the 300s default (unchanged contract).
    assert AbilityManager._resolve_call_timeout(bash_card) == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    # But the invocation path now derives from the call's own timeout.
    resolved = AbilityManager._resolve_call_timeout_for_args(bash_card, {"timeout": 600})
    assert resolved == 600.0 + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S


def test_timeout_message_names_the_limiting_layer() -> None:
    """The model must be able to self-correct from the timeout message."""
    msg = AbilityManager._describe_timeout_layer("bash", 630.0, {"timeout": 600})
    assert "630" in msg
    assert "600" in msg
    assert "timed out" in msg
    # points at the non-blocking escape hatch instead of inviting a blind retry
    assert "background" in msg.lower()

    no_declaration = AbilityManager._describe_timeout_layer("read_file", 300.0, {"path": "/x"})
    assert "declared no timeout" in no_declaration


def test_build_tool_invoke_kwargs_forwards_budget_to_mcp_tools() -> None:
    """Only MCP tools receive the resolved per-call timeout kwarg."""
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

    assert AbilityManager._build_tool_invoke_kwargs(mcp_tool, 120.0) == {"timeout": 120.0}
    assert AbilityManager._build_tool_invoke_kwargs(plain_tool, 120.0) == {}


@pytest.mark.parametrize("name", ["bash", "powershell", "code"])
@pytest.mark.parametrize("value", [10001, 30000, "10001"])
def test_shell_bare_timeout_keeps_schema_seconds(name, value):
    card = _tool_card(name, timeout_s=None)
    assert AbilityManager._resolve_call_timeout_for_args(card, {"timeout": value}) == (
        am_mod.MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    )
    # Explicit milliseconds and unknown tools keep their existing semantics.
    assert AbilityManager._resolve_call_timeout_for_args(card, {"timeout_ms": 10001}) == (
        10.001 + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    )
    assert AbilityManager._resolve_call_timeout_for_args(_tool_card("other"), {"timeout": 10001}) == (
        10.001 + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    )


@pytest.mark.parametrize("value", [float("inf"), float("nan"), "inf", "nan", True, 10**400])
def test_invalid_timeout_values_do_not_disable_outer_protection(value):
    assert AbilityManager._timeout_seconds_from_args({"timeout": value}) is None
    card = _tool_card("other", timeout_s=value)
    assert AbilityManager._resolve_call_timeout(card) == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    assert AbilityManager._resolve_call_timeout_for_args(card, {}) == am_mod.DEFAULT_TOOL_CALL_TIMEOUT
    assert AbilityManager._resolve_call_timeout_for_args(card, {"timeout": 42}) == (
        42 + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S
    )


def test_explicit_long_card_timeout_remains_authoritative():
    assert AbilityManager._resolve_call_timeout_for_args(
        _tool_card("other", timeout_s=7200), {"timeout": 12}
    ) == 7200


def test_timeout_message_explains_argument_cap():
    limit = am_mod.MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
    message = AbilityManager._describe_timeout_layer(
        "code", limit + am_mod.TOOL_CALL_TIMEOUT_SETTLE_GRACE_S, {"timeout": 30000}
    )
    assert f"capped at {limit:g}s" in message
