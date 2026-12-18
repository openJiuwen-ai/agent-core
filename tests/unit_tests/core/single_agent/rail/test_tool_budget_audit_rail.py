# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Self-contained pytest suite verifying ToolBudgetAuditRail against live openjiuwen 0.1.19.post2.

Exercises the real ``openjiuwen.core.single_agent.rail`` lifecycle:
- ``AgentRail`` subclass registration via ``AgentCallbackManager``,
- ``@rail(before=..., after=..., on_exception=...)`` execution semantics
  (including force-finish skipping the tool body while ``finally`` fires ``AFTER_TOOL_CALL``),
- Tool allowlist / denylist precedence,
- Per-tool call cap and total call budget enforcement,
- Deterministic secret redaction on audit summaries and opt-in in-place result redaction,
- Exception auditing on ``ON_TOOL_EXCEPTION``,
- Clean per-invoke state reset on ``BEFORE_INVOKE``.
"""
from __future__ import annotations

import asyncio
import uuid
import pytest

from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager
from openjiuwen.core.single_agent.rail import (
    AgentCallbackContext,
    AgentCallbackEvent,
    AgentRail,
    InvokeInputs,
    ToolCallInputs,
    rail as rail_decorator,
)
from openjiuwen.core.single_agent.rail import (
    ToolBudgetAuditConfig,
    ToolBudgetAuditRail,
)


class _HarnessAgent:
    """Minimal agent stub wired to the real openjiuwen AgentCallbackManager and @rail decorator."""

    def __init__(self) -> None:
        self.agent_id = f"test_agent_{uuid.uuid4().hex[:10]}"
        self.agent_callback_manager = AgentCallbackManager(self.agent_id)
        self.executed_tools: list[str] = []

    async def register_rail(self, instance: AgentRail) -> None:
        await self.agent_callback_manager.register_rail(instance, self)

    async def cleanup(self) -> None:
        await self.agent_callback_manager.clear()

    @rail_decorator(
        before=AgentCallbackEvent.BEFORE_TOOL_CALL,
        after=AgentCallbackEvent.AFTER_TOOL_CALL,
        on_exception=AgentCallbackEvent.ON_TOOL_EXCEPTION,
    )
    async def execute_tool(self, ctx: AgentCallbackContext, handler) -> dict:
        assert isinstance(ctx.inputs, ToolCallInputs)
        self.executed_tools.append(ctx.inputs.tool_name)
        result = handler(ctx.inputs.tool_args)
        ctx.inputs.tool_result = result
        return {"tool_result": result, "blocked_by_rail": False}


def test_inherits_agent_rail_and_only_registers_overridden_hooks() -> None:
    guard = ToolBudgetAuditRail()
    assert isinstance(guard, AgentRail)
    callbacks = guard.get_callbacks()
    expected_events = {
        AgentCallbackEvent.BEFORE_INVOKE,
        AgentCallbackEvent.AFTER_INVOKE,
        AgentCallbackEvent.BEFORE_TOOL_CALL,
        AgentCallbackEvent.AFTER_TOOL_CALL,
        AgentCallbackEvent.ON_TOOL_EXCEPTION,
    }
    assert set(callbacks.keys()) == expected_events
    assert guard.callback_priority(AgentCallbackEvent.BEFORE_TOOL_CALL) == 90


def test_config_validation_rejects_invalid_limits() -> None:
    with pytest.raises(ValueError, match="max_total_calls"):
        ToolBudgetAuditConfig(max_total_calls=0)
    with pytest.raises(ValueError, match="per_tool_limits"):
        ToolBudgetAuditConfig(per_tool_limits={"search": 0})
    with pytest.raises(ValueError, match="summary_max_chars"):
        ToolBudgetAuditConfig(summary_max_chars=8)


def test_allowlist_denylist_and_per_tool_total_budgets_via_real_rail_decorator() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        guard = ToolBudgetAuditRail(
            ToolBudgetAuditConfig(
                allowed_tools=["read_doc", "search_index", "delete_all"],
                denied_tools=["delete_all"],
                per_tool_limits={"search_index": 1},
                max_total_calls=2,
            )
        )
        await agent.register_rail(guard)
        try:
            ctx = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query="audit"))
            await ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            # 1) Denied tool takes precedence over allowed_tools and skips tool execution
            ctx.inputs = ToolCallInputs(tool_name="delete_all", tool_args={"target": "*"}, react_iteration=1)
            res_denied = await agent.execute_tool(ctx, lambda args: "SHOULD_NOT_RUN")
            assert res_denied["blocked_by_rail"] is True
            assert res_denied["reason"] == "tool_denied"
            assert agent.executed_tools == []

            # 2) Unlisted tool is blocked by allowed_tools
            ctx.inputs = ToolCallInputs(tool_name="shell_exec", tool_args={"cmd": "whoami"}, react_iteration=1)
            res_unlisted = await agent.execute_tool(ctx, lambda args: "SHOULD_NOT_RUN")
            assert res_unlisted["blocked_by_rail"] is True
            assert res_unlisted["reason"] == "tool_not_allowed"
            assert agent.executed_tools == []

            # 3) First allowed search_index call succeeds
            ctx.inputs = ToolCallInputs(tool_name="search_index", tool_args={"q": "alpha"}, react_iteration=2)
            res_ok1 = await agent.execute_tool(ctx, lambda args: {"hits": 3})
            assert res_ok1["blocked_by_rail"] is False
            assert agent.executed_tools == ["search_index"]

            # 4) Second search_index call hits per_tool_limits (1)
            ctx.inputs = ToolCallInputs(tool_name="search_index", tool_args={"q": "beta"}, react_iteration=2)
            res_per_tool = await agent.execute_tool(ctx, lambda args: {"hits": 5})
            assert res_per_tool["blocked_by_rail"] is True
            assert res_per_tool["reason"] == "per_tool_budget_exceeded"
            assert agent.executed_tools == ["search_index"]

            # 5) First read_doc call succeeds (reaches max_total_calls = 2)
            ctx.inputs = ToolCallInputs(tool_name="read_doc", tool_args={"id": "P1"}, react_iteration=3)
            res_ok2 = await agent.execute_tool(ctx, lambda args: "paragraph body")
            assert res_ok2["blocked_by_rail"] is False
            assert agent.executed_tools == ["search_index", "read_doc"]

            # 6) Next read_doc call hits max_total_calls (2)
            ctx.inputs = ToolCallInputs(tool_name="read_doc", tool_args={"id": "P2"}, react_iteration=3)
            res_total = await agent.execute_tool(ctx, lambda args: "paragraph 2")
            assert res_total["blocked_by_rail"] is True
            assert res_total["reason"] == "total_budget_exceeded"
            assert agent.executed_tools == ["search_index", "read_doc"]

            ctx.inputs = InvokeInputs(query="audit", result={"output": "done"})
            await ctx.fire(AgentCallbackEvent.AFTER_INVOKE)

            report = ctx.extra["tool_budget_audit"]
            assert report["total_calls"] == 2
            assert report["blocked_calls"] == 4
            assert report["error_calls"] == 0
            assert report["per_tool_counts"] == {"search_index": 1, "read_doc": 1}
            # Ensure AFTER_TOOL_CALL after force_finish did NOT double-record blocked calls
            assert len(report["entries"]) == 6
            assert [e["status"] for e in report["entries"]] == [
                "blocked",
                "blocked",
                "ok",
                "blocked",
                "ok",
                "blocked",
            ]
        finally:
            await agent.cleanup()

    asyncio.run(_run())


def test_secret_redaction_and_exception_audit_and_invoke_reset() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        custom_secret = "SUPER_SECRET_DEMO_VALUE_98765"
        guard = ToolBudgetAuditRail(
            ToolBudgetAuditConfig(
                allowed_tools=["fetch_meta", "failing_tool"],
                max_total_calls=5,
                redact_literals=[custom_secret],
                redact_tool_result=True,
            )
        )
        await agent.register_rail(guard)
        try:
            ctx = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query="run1"))
            await ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            # Args and tool_result both contain sensitive strings
            ctx.inputs = ToolCallInputs(
                tool_name="fetch_meta",
                tool_args={
                    "header": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
                    "custom": custom_secret,
                    "api_key": "api_key=my_private_value_12345",
                },
                react_iteration=1,
            )
            synthetic_api_token = "sk-" + "1234567890abcdefghijklmnop"
            synthetic_ant_token = "sk-" + "ant-" + "demo0123456789abcd"
            await agent.execute_tool(
                ctx,
                lambda args: f"returned token {synthetic_api_token} and {synthetic_ant_token} and {custom_secret}",
            )
            # Opt-in in-place redaction scrubs ctx.inputs.tool_result
            assert custom_secret not in str(ctx.inputs.tool_result)
            assert synthetic_api_token not in str(ctx.inputs.tool_result)
            assert synthetic_ant_token not in str(ctx.inputs.tool_result)
            assert "[REDACTED]" in str(ctx.inputs.tool_result)

            # Tool exception is audited with redacted exception text
            def _boom(_args):
                raise RuntimeError(f"upstream rejected {custom_secret}")

            ctx.inputs = ToolCallInputs(tool_name="failing_tool", tool_args={"x": 1}, react_iteration=2)
            with pytest.raises(RuntimeError):
                await agent.execute_tool(ctx, _boom)

            report1 = guard.get_report()
            assert report1["total_calls"] == 2
            assert report1["error_calls"] == 1
            assert len(report1["entries"]) == 2
            serialized = str(report1)
            assert custom_secret not in serialized
            assert "eyJhbGciOiJIUzI1NiJ9" not in serialized
            assert "sk-1234567890abcdefghijklmnop" not in serialized
            assert "my_private_value_12345" not in serialized
            assert report1["entries"][1]["status"] == "error"
            assert report1["entries"][1]["reason"] == "RuntimeError"

            # New invoke cleanly resets state when reset_on_invoke=True
            ctx2 = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query="run2"))
            await ctx2.fire(AgentCallbackEvent.BEFORE_INVOKE)
            report2 = guard.get_report()
            assert report2["total_calls"] == 0
            assert report2["blocked_calls"] == 0
            assert report2["error_calls"] == 0
            assert report2["entries"] == []
        finally:
            await agent.cleanup()

    asyncio.run(_run())
