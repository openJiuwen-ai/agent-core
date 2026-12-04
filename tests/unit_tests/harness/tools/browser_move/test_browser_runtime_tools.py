#!/usr/bin/env python
# coding: utf-8
# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from openjiuwen.core.foundation.llm import ToolMessage
from openjiuwen.core.foundation.tool import McpServerConfig, McpToolCard, Tool, ToolCard
from openjiuwen.core.foundation.tool.mcp.base import MCPTool, McpToolResult
from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs
from openjiuwen.harness.tools.browser_move.clients.stdio_client import BrowserMoveStdioClient
from openjiuwen.harness.tools.browser_move.playwright_runtime.config import (
    BrowserRunGuardrails,
    build_playwright_mcp_config,
)
from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserAgentRuntime, BrowserRuntimeRail
from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime_tools import (
    BrowserBatchInteractTool,
    BrowserCancelTool,
    BrowserClearCancelTool,
    BrowserCustomActionTool,
    BrowserListActionsTool,
    BrowserProbeCardsTool,
    BrowserProbeInteractivesTool,
    BrowserRuntimeHealthTool,
    build_browser_runtime_tools,
)


def _run(coro):
    return asyncio.run(coro)


def _make_runtime() -> BrowserAgentRuntime:
    mcp_cfg = McpServerConfig(
        server_id="test",
        server_name="test",
        server_path="stdio://playwright",
        client_type="stdio",
        params={"cwd": "."},
    )
    return BrowserAgentRuntime(
        provider="openai",
        api_key="test-key",
        api_base="https://example.invalid/v1",
        model_name="test-model",
        mcp_cfg=mcp_cfg,
        guardrails=BrowserRunGuardrails(max_steps=3, max_failures=1, timeout_s=30, retry_once=False),
    )


def test_build_browser_runtime_tools_returns_helper_tools_by_default() -> None:
    tools = build_browser_runtime_tools(_make_runtime())
    assert len(tools) == 4


def test_each_tool_is_tool_subclass() -> None:
    for tool in build_browser_runtime_tools(_make_runtime()):
        assert isinstance(tool, Tool)


def test_each_tool_has_tool_card() -> None:
    for tool in build_browser_runtime_tools(_make_runtime()):
        assert isinstance(tool.card, ToolCard)


def test_default_helper_tool_names() -> None:
    names = [tool.card.name for tool in build_browser_runtime_tools(_make_runtime())]
    assert names == [
        "browser_probe_interactives",
        "browser_probe_cards",
        "browser_batch_interact",
        "browser_phase",
    ]


def test_helper_tool_classes() -> None:
    probe_interactives, probe_cards, batch_interact, phase = build_browser_runtime_tools(_make_runtime())
    assert isinstance(probe_interactives, BrowserProbeInteractivesTool)
    assert isinstance(probe_cards, BrowserProbeCardsTool)
    assert isinstance(batch_interact, BrowserBatchInteractTool)
    assert phase.card.name == "browser_phase"


def test_language_en_uses_non_empty_descriptions() -> None:
    tools = build_browser_runtime_tools(_make_runtime(), language="en")
    for tool in tools:
        assert tool.card.description
        assert any(ch.isascii() and ch.isalpha() for ch in tool.card.description)


def test_tool_ids_are_non_empty() -> None:
    for tool in build_browser_runtime_tools(_make_runtime()):
        assert tool.card.id


def test_cancel_tool_calls_cancel_run() -> None:
    runtime = _make_runtime()
    runtime.ensure_runtime_ready = AsyncMock()
    runtime.cancel_run = AsyncMock(return_value={"ok": True, "session_id": "s1", "request_id": None, "error": None})
    tool = BrowserCancelTool(runtime)
    result = _run(tool.invoke({"session_id": "s1"}))
    runtime.ensure_runtime_ready.assert_called_once()
    runtime.cancel_run.assert_called_once_with(session_id="s1", request_id=None)
    assert result.success is True


def test_clear_cancel_tool_calls_runtime_clear_cancel() -> None:
    runtime = _make_runtime()
    runtime.ensure_runtime_ready = AsyncMock()
    runtime.clear_cancel = AsyncMock(return_value={"ok": True, "session_id": "s1", "request_id": "r1", "error": None})
    tool = BrowserClearCancelTool(runtime)
    result = _run(tool.invoke({"session_id": "s1", "request_id": "r1"}))
    runtime.ensure_runtime_ready.assert_called_once()
    runtime.clear_cancel.assert_called_once_with(session_id="s1", request_id="r1")
    assert result.success is True


def test_list_actions_tool_uses_runtime_api() -> None:
    runtime = _make_runtime()
    runtime.list_actions = AsyncMock(return_value={"ok": True, "actions": ["echo"], "details": {"echo": {}}})
    tool = BrowserListActionsTool(runtime)
    result = _run(tool.invoke({}))
    runtime.list_actions.assert_called_once()
    assert result.success is True
    assert result.data["actions"] == ["echo"]


def test_custom_action_tool_uses_runtime_api() -> None:
    runtime = _make_runtime()
    runtime.run_custom_action = AsyncMock(return_value={"ok": True, "session_id": "s1"})
    tool = BrowserCustomActionTool(runtime)
    result = _run(
        tool.invoke(
            {
                "action": "echo",
                "session_id": "s1",
                "request_id": "r1",
                "params": {"text": "hello"},
            }
        )
    )
    runtime.run_custom_action.assert_called_once_with(
        action="echo",
        session_id="s1",
        request_id="r1",
        params={"text": "hello"},
    )
    assert result.success is True


def test_probe_interactives_tool_uses_runtime_api() -> None:
    runtime = _make_runtime()
    runtime.probe_interactives = AsyncMock(
        return_value={
            "ok": True,
            "elements": [
                {
                    "id": "e1",
                    "role": "button",
                    "text": "Next",
                    "selector_hint": "button:nth-of-type(1)",
                }
            ],
            "error": None,
        }
    )

    tool = BrowserProbeInteractivesTool(runtime)

    result = _run(
        tool.invoke(
            {
                "max_items": 20,
                "viewport_only": True,
                "query": "next",
            }
        )
    )

    runtime.probe_interactives.assert_called_once_with(
        max_items=20,
        viewport_only=True,
        query="next",
    )
    assert result.success is True
    assert result.data["elements"][0]["text"] == "Next"


def test_probe_cards_tool_uses_runtime_api() -> None:
    runtime = _make_runtime()
    runtime.probe_cards = AsyncMock(
        return_value={
            "ok": True,
            "cards": [
                {
                    "id": "card_1",
                    "title": "Book",
                    "price": "£10.00",
                    "selector_hint": "article.product_pod",
                }
            ],
            "error": None,
        }
    )

    tool = BrowserProbeCardsTool(runtime)

    result = _run(
        tool.invoke(
            {
                "max_cards": 20,
                "viewport_only": True,
                "include_buttons": True,
                "query": "book",
            }
        )
    )

    runtime.probe_cards.assert_called_once_with(
        max_cards=20,
        viewport_only=True,
        include_buttons=True,
        query="book",
    )
    assert result.success is True
    assert result.data["cards"][0]["title"] == "Book"


def test_runtime_health_tool_uses_runtime_api() -> None:
    runtime = _make_runtime()
    runtime.runtime_health = AsyncMock(
        return_value={
            "ok": False,
            "started": False,
            "last_heartbeat_ok": None,
            "provider": "openai",
            "api_base": "https://example.invalid/v1",
            "model_name": "test-model",
        }
    )
    tool = BrowserRuntimeHealthTool(runtime)
    result = _run(tool.invoke({}))
    runtime.runtime_health.assert_called_once()
    assert result.success is True
    assert result.data["started"] is False


def test_batch_interact_tool_uses_runtime_api_for_realistic_form_flow() -> None:
    runtime = _make_runtime()
    runtime.batch_interact = AsyncMock(
        return_value={
            "ok": True,
            "steps": [
                {"index": 0, "op": "fill", "ok": True},
                {"index": 1, "op": "autocomplete", "ok": True},
                {"index": 2, "op": "select_option", "ok": True},
            ],
            "error": None,
        }
    )
    tool = BrowserBatchInteractTool(runtime)
    steps = [
        {"op": "fill", "label": "First name", "value": "John"},
        {
            "op": "autocomplete",
            "placeholder": "From",
            "value": "Singapore",
            "choose_text": "Singapore (SIN)",
        },
        {"op": "select_option", "label": "Nationality", "option_text": "Singapore"},
    ]

    result = _run(
        tool.invoke(
            {
                "steps": steps,
                "timeout_ms": 3000,
                "wait_after_each_ms": 50,
                "continue_on_error": False,
                "global_timeout_ms": 15000,
                "generation_id": "g3",
                "session_id": "sess-batch",
                "request_id": "req-batch",
            }
        )
    )

    runtime.batch_interact.assert_called_once_with(
        steps=steps,
        generation_id="g3",
        timeout_ms=3000,
        condition_timeout_ms=None,
        wait_after_each_ms=50,
        continue_on_error=False,
        global_timeout_ms=15000,
        session_id="sess-batch",
        request_id="req-batch",
    )
    assert result.success is True
    assert result.data["steps"][1]["op"] == "autocomplete"


def test_batch_interact_tool_reports_runtime_error() -> None:
    runtime = _make_runtime()
    runtime.batch_interact = AsyncMock(
        return_value={
            "ok": False,
            "error": "browser_code_executor_not_ready",
            "steps_requested": 1,
        }
    )
    tool = BrowserBatchInteractTool(runtime)

    result = _run(
        tool.invoke(
            {
                "steps": [{"op": "click", "text": "Search"}],
                "generation_id": "g0",
            }
        )
    )

    assert result.success is False
    assert result.error == "browser_code_executor_not_ready"
    assert result.data["steps_requested"] == 1


@pytest.mark.parametrize(
    ("is_error", "response_text"),
    [
        pytest.param(True, "### Error\nTimeoutError: Timeout 750ms exceeded.", id="playwright-timeout"),
        pytest.param(True, "Search could not be completed. Please try again.", id="ordinary-error-text"),
        pytest.param(False, "### Result\nWaited for New results", id="successful-wait"),
    ],
)
def test_single_batch_wait_preserves_mcp_outcome_through_browser_client_and_rail(
    is_error: bool, response_text: str,
) -> None:
    runtime = _make_runtime()
    runtime.ensure_runtime_ready = AsyncMock()
    client = BrowserMoveStdioClient(runtime.service.mcp_cfg)
    client._session = SimpleNamespace(
        call_tool=AsyncMock(
            return_value=CallToolResult(
                isError=is_error,
                content=[TextContent(type="text", text=response_text)],
            )
        )
    )
    native_tool = MCPTool(
        client,
        McpToolCard(
            name="browser_wait_for",
            server_name="test",
            description="Wait for visible text",
            input_params={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        ),
    )
    runtime.resolve_playwright_tool = AsyncMock(return_value=native_tool)
    helper = BrowserBatchInteractTool(runtime)
    rail = BrowserRuntimeRail(runtime)
    rail._status_logger = None

    async def exercise():
        native_result = await native_tool.invoke({"text": "New results"})
        result = await helper.invoke(
            {"generation_id": "g0", "steps": [{"op": "wait_for_text", "text": "New results"}]}
        )
        inputs = ToolCallInputs(
            tool_name="browser_batch_interact",
            tool_result=result,
            tool_msg=ToolMessage(
                tool_call_id="wait-results",
                content=helper.render_for_llm(result),
            ),
        )
        await rail.after_tool_call(AgentCallbackContext(agent=None, inputs=inputs))
        return native_result, result, inputs

    native_result, result, inputs = _run(exercise())
    expected_success = not is_error
    if is_error:
        assert isinstance(native_result, McpToolResult)
        assert native_result.success is False
        assert native_result.data == {"result": response_text}
        assert native_result.error == response_text
        assert result.error == response_text
        if inputs.tool_msg.content.startswith("{"):
            assert json.loads(inputs.tool_msg.content)["error"] == response_text
        else:
            assert response_text in inputs.tool_msg.content
    else:
        assert native_result == {"result": response_text}
        assert result.error is None
    assert result.success is expected_success
    assert result.data["ok"] is expected_success
    assert result.data["status"] == ("failed" if is_error else "completed")
    assert result.data["execution_mode"] == "primitive"
    assert result.data["steps"][0]["ok"] is expected_success
    assert result.data["conditions"][0]["ok"] is expected_success
    assert inputs.tool_result["ok"] is expected_success
    assert inputs.tool_msg.metadata["success"] is expected_success
    runtime.resolve_playwright_tool.assert_awaited_once_with("browser_wait_for")
    assert client._session.call_tool.await_count == 2
    client._session.call_tool.assert_awaited_with("browser_wait_for", arguments={"text": "New results"})


def test_screenshot_reaches_agent_as_image_through_browser_client_and_rail() -> None:
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    runtime = _make_runtime()
    client = BrowserMoveStdioClient(build_playwright_mcp_config())
    client._session = SimpleNamespace(
        call_tool=AsyncMock(
            return_value=CallToolResult(
                content=[
                    TextContent(type="text", text="### Result\n- [Screenshot of viewport](page.png)"),
                    ImageContent(type="image", data=png, mimeType="image/png"),
                ]
            )
        )
    )
    native_tool = MCPTool(
        client,
        McpToolCard(name="browser_take_screenshot", server_name="playwright-official", description="Screenshot"),
    )
    rail = BrowserRuntimeRail(runtime)
    rail._status_logger = None

    async def exercise():
        native_result = await native_tool.invoke({})
        inputs = ToolCallInputs(
            tool_name="mcp_playwright-official_browser_take_screenshot",
            tool_args={},
            tool_result=native_result,
            tool_msg=ToolMessage(tool_call_id="shot", content=native_tool.render_for_llm(native_result)),
        )
        await rail.after_tool_call(AgentCallbackContext(agent=None, inputs=inputs))
        return inputs

    inputs = _run(exercise())

    message = ReActAgent._build_multimodal_tool_results_message([inputs.tool_result])
    assert message is not None
    assert message.content[-1] == {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}}
    assert "Screenshot of viewport" in inputs.tool_msg.content
    assert png not in inputs.tool_msg.content
    assert "[binary content" not in inputs.tool_msg.content


def test_batch_interact_schema_supports_single_action_and_exposes_condition_waits() -> None:
    tool = BrowserBatchInteractTool(_make_runtime())
    steps_schema = tool.card.input_params["properties"]["steps"]
    operations = steps_schema["items"]["properties"]["op"]["enum"]

    assert steps_schema["minItems"] == 1
    assert steps_schema["maxItems"] == 25
    assert "generation_id" in tool.card.input_params["required"]
    assert "target_id" in steps_schema["items"]["properties"]
    assert "ref" in steps_schema["items"]["properties"]
    assert "option_target_id" in steps_schema["items"]["properties"]
    assert "wait_for_url" in operations
    assert "wait_for_first_card_title" not in operations
    assert "wait_for_sort_state" in operations
    assert "wait_for_result_count" not in operations
    assert "wait_for_dom_text_change" not in operations
    assert "wait_for_stable" not in operations
    assert "wait_for_tab" in operations
    assert "sleep" not in operations
    step_properties = steps_schema["items"]["properties"]
    assert "min_tabs" in step_properties
    assert "title_contains" in step_properties
    assert "activate" in step_properties
    assert "ms" not in step_properties
    assert "wait_after_ms" not in step_properties
    assert "wait_after_type_ms" not in step_properties
    assert "wait_after_each_ms" not in tool.card.input_params["properties"]
    assert "default 2500" in (
        tool.card.input_params["properties"]["timeout_ms"]["description"].lower()
    )


def test_batch_interact_schema_offers_no_screenshot_step() -> None:
    # A batch step never shows its screenshot to the model, and the rail refuses it.
    tool = BrowserBatchInteractTool(_make_runtime())
    steps_schema = tool.card.input_params["properties"]["steps"]
    step_properties = steps_schema["items"]["properties"]

    assert "screenshot" not in step_properties["op"]["enum"]
    assert "screenshot" not in steps_schema["description"]
    assert "path" not in step_properties
    assert "full_page" not in step_properties
