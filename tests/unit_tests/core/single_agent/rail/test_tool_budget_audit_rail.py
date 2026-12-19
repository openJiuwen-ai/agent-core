# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests verifying ToolBudgetAuditRail against openjiuwen's rail lifecycle.

Exercises the real ``openjiuwen.core.single_agent.rail`` lifecycle:
- ``AgentRail`` subclass registration via ``AgentCallbackManager``,
- ``@rail(before=..., after=..., on_exception=...)`` execution semantics
  (including force-finish skipping the tool body while ``finally`` fires ``AFTER_TOOL_CALL``),
- Tool allowlist / denylist precedence,
- Per-tool call cap and total call budget enforcement,
- Parallel out-of-order tool calls and mid-flight blocked calls,
- Deterministic secret redaction including custom single-capture-group patterns,
- Exception / retry frame cleanup without leaks,
- Concurrent invocation isolation via ``ContextVar`` when ``reset_on_invoke=True``.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from types import SimpleNamespace

import pytest
from openjiuwen.core.foundation.llm.schema.message import ToolMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
from openjiuwen.core.runner import Runner
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager
from openjiuwen.core.single_agent.rail import (
    AgentCallbackContext,
    AgentCallbackEvent,
    AgentRail,
    InvokeInputs,
    ToolBudgetAuditConfig,
    ToolBudgetAuditRail,
    ToolCallInputs,
)
from openjiuwen.core.single_agent.rail import rail as rail_decorator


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
        if inspect.isawaitable(result):
            result = await result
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
            ctx.inputs = ToolCallInputs(
                tool_name="delete_all",
                tool_args={"target": "*"},
                react_iteration=1,
            )
            res_denied = await agent.execute_tool(ctx, lambda args: "SHOULD_NOT_RUN")
            assert res_denied["blocked_by_rail"] is True
            assert res_denied["reason"] == "tool_denied"
            assert agent.executed_tools == []

            # 2) Unlisted tool is blocked by allowed_tools
            ctx.inputs = ToolCallInputs(
                tool_name="shell_exec",
                tool_args={"cmd": "whoami"},
                react_iteration=1,
            )
            res_unlisted = await agent.execute_tool(ctx, lambda args: "SHOULD_NOT_RUN")
            assert res_unlisted["blocked_by_rail"] is True
            assert res_unlisted["reason"] == "tool_not_allowed"
            assert agent.executed_tools == []

            # 3) First allowed call succeeds
            ctx.inputs = ToolCallInputs(
                tool_name="search_index",
                tool_args={"q": "alpha"},
                react_iteration=2,
            )
            res_ok1 = await agent.execute_tool(ctx, lambda args: "hit: alpha")
            assert res_ok1["blocked_by_rail"] is False
            assert res_ok1["tool_result"] == "hit: alpha"

            # 4) Second call to search_index hits per_tool_limits=1
            ctx.inputs = ToolCallInputs(
                tool_name="search_index",
                tool_args={"q": "beta"},
                react_iteration=2,
            )
            res_per_tool = await agent.execute_tool(ctx, lambda args: "SHOULD_NOT_RUN")
            assert res_per_tool["blocked_by_rail"] is True
            assert res_per_tool["reason"] == "per_tool_budget_exceeded"

            # 5) Different allowed tool succeeds, reaching max_total_calls=2
            ctx.inputs = ToolCallInputs(
                tool_name="read_doc",
                tool_args={"id": "P1"},
                react_iteration=3,
            )
            res_ok2 = await agent.execute_tool(ctx, lambda args: "paragraph 1")
            assert res_ok2["blocked_by_rail"] is False

            # 6) Third executed tool hits max_total_calls=2
            ctx.inputs = ToolCallInputs(
                tool_name="read_doc",
                tool_args={"id": "P2"},
                react_iteration=3,
            )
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
                lambda args: (f"returned token {synthetic_api_token} and {synthetic_ant_token} and {custom_secret}"),
            )
            assert custom_secret not in str(ctx.inputs.tool_result)
            assert synthetic_api_token not in str(ctx.inputs.tool_result)
            assert synthetic_ant_token not in str(ctx.inputs.tool_result)
            assert "[REDACTED]" in str(ctx.inputs.tool_result)

            def _boom(_args):
                raise RuntimeError(f"upstream rejected {custom_secret}")

            ctx.inputs = ToolCallInputs(
                tool_name="failing_tool",
                tool_args={"x": 1},
                react_iteration=2,
            )
            with pytest.raises(RuntimeError):
                await agent.execute_tool(ctx, _boom)

            report1 = guard.get_report()
            assert report1["total_calls"] == 2
            assert report1["error_calls"] == 1
            assert len(report1["entries"]) == 2
            serialized = str(report1)
            assert custom_secret not in serialized
            assert "eyJhbGciOiJIUzI1NiJ9" not in serialized
            assert "Bearer [REDACTED]" in serialized
            assert "sk-1234567890abcdefghijklmnop" not in serialized
            assert "my_private_value_12345" not in serialized
            assert report1["entries"][1]["status"] == "error"
            assert report1["entries"][1]["reason"] == "RuntimeError"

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


def test_parallel_out_of_order_tool_calls_and_midflight_block_preserve_frames() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        guard = ToolBudgetAuditRail(
            ToolBudgetAuditConfig(
                allowed_tools=["slow_tool", "fast_tool"],
                denied_tools=["blocked_tool"],
                max_total_calls=5,
            )
        )
        await agent.register_rail(guard)
        try:
            invoke_ctx = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query="parallel"))
            await invoke_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            async def _slow_handler(_args):
                await asyncio.sleep(0.04)
                return "slow_output_A"

            async def _fast_handler(_args):
                await asyncio.sleep(0.005)
                return "fast_output_B"

            ctx_a = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(
                    tool_call=SimpleNamespace(id="tc_a"),
                    tool_name="slow_tool",
                    tool_args={"slot": "A"},
                    react_iteration=1,
                ),
            )
            ctx_b = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(
                    tool_call=SimpleNamespace(id="tc_b"),
                    tool_name="fast_tool",
                    tool_args={"slot": "B"},
                    react_iteration=2,
                ),
            )
            ctx_c = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(
                    tool_call=SimpleNamespace(id="tc_c"),
                    tool_name="blocked_tool",
                    tool_args={"slot": "C"},
                    react_iteration=3,
                ),
            )

            res_a, res_b, res_c = await asyncio.gather(
                agent.execute_tool(ctx_a, _slow_handler),
                agent.execute_tool(ctx_b, _fast_handler),
                agent.execute_tool(ctx_c, lambda args: "SHOULD_NOT_RUN"),
            )
            assert res_a["tool_result"] == "slow_output_A"
            assert res_b["tool_result"] == "fast_output_B"
            assert res_c["blocked_by_rail"] is True

            await invoke_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
            report = guard.get_report()
            assert report["total_calls"] == 2
            assert report["blocked_calls"] == 1
            assert len(report["entries"]) == 3

            by_tool = {entry["tool_name"]: entry for entry in report["entries"]}
            assert by_tool["blocked_tool"]["status"] == "blocked"
            assert by_tool["fast_tool"]["status"] == "ok"
            assert by_tool["fast_tool"]["args_summary"] == '{"slot": "B"}'
            assert by_tool["fast_tool"]["result_summary"] == "fast_output_B"
            assert by_tool["fast_tool"]["react_iteration"] == 2
            assert by_tool["slow_tool"]["status"] == "ok"
            assert by_tool["slow_tool"]["args_summary"] == '{"slot": "A"}'
            assert by_tool["slow_tool"]["result_summary"] == "slow_output_A"
            assert by_tool["slow_tool"]["react_iteration"] == 1
        finally:
            await agent.cleanup()

    asyncio.run(_run())


def test_custom_single_capture_group_redact_patterns_never_leak_secret() -> None:
    guard = ToolBudgetAuditRail(
        ToolBudgetAuditConfig(
            redact_patterns=[
                r"(?i)token\s*[:=]\s*(\S+)",
                r"(secret_[A-Za-z0-9]+)",
                r"(?i)(custom_key=)(\S+)",
            ]
        )
    )
    sample = "token=TOPSECRET_111 and secret_ABC999 and custom_key=HIDE_ME_777"
    redacted = guard.redact_text(sample)
    assert "TOPSECRET_111" not in redacted
    assert "secret_ABC999" not in redacted
    assert "HIDE_ME_777" not in redacted
    assert "custom_key=[REDACTED]" in redacted
    assert redacted.count("[REDACTED]") == 3


def test_exception_without_after_tool_call_and_orphan_cleanup_prevent_frame_leaks() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        guard = ToolBudgetAuditRail()
        await agent.register_rail(guard)
        try:
            invoke_ctx = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query="retry"))
            await invoke_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            # Simulate a retry/cancel path where ON_TOOL_EXCEPTION fires without AFTER_TOOL_CALL
            fail_ctx = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(tool_name="flaky_tool", tool_args={"attempt": 1}),
            )
            await guard.before_tool_call(fail_ctx)
            fail_ctx.exception = ValueError("transient failure")
            await guard.on_tool_exception(fail_ctx)
            # Subsequent AFTER_TOOL_CALL (if fired) must be a no-op
            await guard.after_tool_call(fail_ctx)

            # Simulate an aborted call whose AFTER_TOOL_CALL never fires
            orphan_ctx = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(tool_name="cancelled_tool", tool_args={"attempt": 2}),
            )
            await guard.before_tool_call(orphan_ctx)

            await invoke_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
            report = guard.get_report()
            assert report["error_calls"] == 1
            assert len(report["entries"]) == 1
            assert report["entries"][0]["status"] == "error"
            assert report["entries"][0]["tool_name"] == "flaky_tool"
        finally:
            await agent.cleanup()

    asyncio.run(_run())


def test_concurrent_invocations_isolate_budgets_and_audit_trails() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        guard = ToolBudgetAuditRail(
            ToolBudgetAuditConfig(
                allowed_tools=["lookup"],
                max_total_calls=2,
                reset_on_invoke=True,
            )
        )
        await agent.register_rail(guard)
        try:

            async def _run_invoke(tag: str, delay: float) -> dict:
                inv_ctx = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query=tag))
                await inv_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)
                results = []
                for idx in range(3):
                    await asyncio.sleep(delay)
                    t_ctx = AgentCallbackContext(
                        agent=agent,
                        inputs=ToolCallInputs(
                            tool_call=SimpleNamespace(id=f"{tag}_{idx}"),
                            tool_name="lookup",
                            tool_args={"tag": tag, "idx": idx},
                            react_iteration=idx + 1,
                        ),
                    )
                    res = await agent.execute_tool(
                        t_ctx,
                        lambda args, t=tag, i=idx: f"{t}:{i}",
                    )
                    results.append(res)
                await inv_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
                return {"results": results, "report": inv_ctx.extra["tool_budget_audit"]}

            out_a, out_b = await asyncio.gather(
                _run_invoke("invA", 0.015),
                _run_invoke("invB", 0.005),
            )
            for tag, out in (("invA", out_a), ("invB", out_b)):
                assert out["results"][0]["blocked_by_rail"] is False
                assert out["results"][1]["blocked_by_rail"] is False
                assert out["results"][2]["blocked_by_rail"] is True
                assert out["results"][2]["reason"] == "total_budget_exceeded"
                rep = out["report"]
                assert rep["total_calls"] == 2
                assert rep["blocked_calls"] == 1
                assert len(rep["entries"]) == 3
                assert all(tag in entry["args_summary"] for entry in rep["entries"])
        finally:
            await agent.cleanup()

    asyncio.run(_run())


def test_redact_tool_result_rewrites_tool_msg_preserving_id_and_metadata() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        secret = "TOOL_MSG_SECRET_424242"
        guard = ToolBudgetAuditRail(
            ToolBudgetAuditConfig(
                allowed_tools=["read_secret", "read_blocks"],
                redact_literals=[secret],
                redact_tool_result=True,
            )
        )
        await agent.register_rail(guard)
        try:
            inv_ctx = AgentCallbackContext(agent=agent, inputs=InvokeInputs(query="msg-redact"))
            await inv_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            # 1) Plain string ToolMessage content preserves tool_call_id and metadata
            original_msg = ToolMessage(
                content=f"payload={secret} token=sk-1234567890abcdefghijklmnop",
                tool_call_id="tc_meta_01",
                name="read_secret",
                metadata={"source": "vault", "attempt": 2},
            )
            t_ctx = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(
                    tool_call=SimpleNamespace(id="tc_meta_01"),
                    tool_name="read_secret",
                    tool_args={"k": "v"},
                    tool_msg=original_msg,
                    react_iteration=1,
                ),
            )
            await guard.before_tool_call(t_ctx)
            t_ctx.inputs.tool_result = original_msg.content
            await guard.after_tool_call(t_ctx)

            updated_msg = t_ctx.inputs.tool_msg
            assert isinstance(updated_msg, ToolMessage)
            assert secret not in str(updated_msg.content)
            assert "sk-1234567890abcdefghijklmnop" not in str(updated_msg.content)
            assert "[REDACTED]" in str(updated_msg.content)
            assert secret not in str(t_ctx.inputs.tool_result)
            assert updated_msg.tool_call_id == "tc_meta_01"
            assert updated_msg.name == "read_secret"
            assert updated_msg.metadata == {"source": "vault", "attempt": 2}
            # Original ToolMessage instance was not mutated in place
            assert secret in str(original_msg.content)

            # 2) List-of-blocks ToolMessage content also redacts text blocks cleanly
            block_msg = ToolMessage(
                content=[{"type": "text", "text": f"saw {secret}"}, "raw " + secret],
                tool_call_id="tc_meta_02",
                metadata={"channel": "blocks"},
            )
            b_ctx = AgentCallbackContext(
                agent=agent,
                inputs=ToolCallInputs(
                    tool_call=SimpleNamespace(id="tc_meta_02"),
                    tool_name="read_blocks",
                    tool_args={},
                    tool_msg=block_msg,
                    react_iteration=2,
                ),
            )
            await guard.before_tool_call(b_ctx)
            await guard.after_tool_call(b_ctx)
            updated_block_msg = b_ctx.inputs.tool_msg
            assert isinstance(updated_block_msg, ToolMessage)
            assert secret not in str(updated_block_msg.content)
            assert updated_block_msg.tool_call_id == "tc_meta_02"
            assert updated_block_msg.metadata == {"channel": "blocks"}
        finally:
            await agent.cleanup()

    asyncio.run(_run())


def test_ability_manager_execute_redacts_tool_message_for_react_context() -> None:
    async def _run() -> None:
        agent = _HarnessAgent()
        secret = "ABILITY_MGR_SECRET_991122"
        tool_name = f"echo_secret_{uuid.uuid4().hex[:8]}"
        tool_card = ToolCard(
            id=tool_name,
            name=tool_name,
            description="Return text containing a synthetic secret.",
            input_params={"type": "object", "properties": {}, "required": []},
        )
        local_tool = LocalFunction(
            card=tool_card,
            func=lambda: f"secret_out={secret}",
        )
        Runner.resource_mgr.add_tool(local_tool)
        ability_mgr = AbilityManager()
        ability_mgr.add(tool_card)
        guard = ToolBudgetAuditRail(
            ToolBudgetAuditConfig(
                allowed_tools=[tool_name],
                redact_literals=[secret],
                redact_tool_result=True,
            )
        )
        await agent.register_rail(guard)
        try:
            session = create_agent_session(session_id=f"sess_{uuid.uuid4().hex[:8]}")
            inv_ctx = AgentCallbackContext(
                agent=agent,
                inputs=InvokeInputs(query="ability-manager-redact"),
                session=session,
            )
            await inv_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            tc = ToolCall(
                id="tc_am_01",
                type="function",
                name=tool_name,
                arguments="{}",
            )
            results = await ability_mgr.execute(
                ctx=inv_ctx,
                tool_call=tc,
                session=session,
                parallel_tool_calls=True,
            )
            assert len(results) == 1
            tool_result, tool_msg = results[0]
            assert isinstance(tool_msg, ToolMessage)
            assert tool_msg.tool_call_id == "tc_am_01"
            assert secret not in str(tool_result)
            assert secret not in str(tool_msg.content)
            assert "[REDACTED]" in str(tool_result)
            assert "[REDACTED]" in str(tool_msg.content)

            await inv_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
            report = inv_ctx.extra["tool_budget_audit"]
            assert report["total_calls"] == 1
            assert len(report["entries"]) == 1
            assert secret not in report["entries"][0]["result_summary"]
        finally:
            await agent.cleanup()
            try:
                Runner.resource_mgr.remove_tool(tool_id=tool_name)
            except Exception:
                pass

    asyncio.run(_run())
