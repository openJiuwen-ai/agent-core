from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, ToolCall, ToolMessage, UserMessage
from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
from openjiuwen.harness.personal_context import agent_support, context_pipeline
from tests.unit_tests.harness.personal_context.agent_runtime_helpers import (
    _FakeAgent,
    _FakeSession,
    _patch_agent_runtime,
)


@pytest.mark.asyncio
async def test_run_personal_context_agent_creates_unique_session_and_returns_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch, outputs_by_agent=[[AssistantMessage(content="  result  ")]], events=events
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=[UserMessage(content="summarize")],
        validate_result=lambda _text, _path: [],
    )

    assert output == "result"
    assert len(created["agents"]) == 1
    assert len(created["sessions"]) == 1
    session = created["sessions"][0]
    assert session.session_id.startswith("personal-context-agent-")
    assert len(session.session_id) > len("personal-context-agent-")
    assert [event[0] for event in events].count("clear_session") == 1
    assert [event[0] for event in events].count("tool_teardown") == 1
    assert [event[0] for event in events].count("context_processor_rail_uninit") == 1
    assert [event[0] for event in events].count("security_rail_uninit") == 1
    assert [event[0] for event in events].count("resilience_rail_uninit") == 1
    react_agent = created["agents"][0].react_agent
    assert [event for event, _ in react_agent.registered_callbacks] == [
        AgentCallbackEvent.BEFORE_MODEL_CALL,
        AgentCallbackEvent.AFTER_TOOL_CALL,
        AgentCallbackEvent.AFTER_REACT_ITERATION,
    ]
    assert [callback.__name__ for _, callback in react_agent.registered_callbacks] == [
        "personal_context_before_model_call_callback",
        "personal_context_after_tool_call_callback",
        "personal_context_after_react_iteration_callback",
    ]
    assert all(asyncio.iscoroutinefunction(callback) for _, callback in react_agent.registered_callbacks)
    assert react_agent.unregistered_callbacks == react_agent.registered_callbacks


@pytest.mark.asyncio
async def test_length_stop_continues_same_agent_before_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[
            [
                AssistantMessage(content="partial", finish_reason="length"),
                AssistantMessage(content="done", finish_reason="stop"),
            ]
        ],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    validation_calls: list[str] = []
    loop_thread = threading.get_ident()

    def validate(text: str, _path: Path) -> list[str]:
        assert threading.get_ident() != loop_thread
        validation_calls.append(text)
        return []

    messages = [UserMessage(content="build context")]

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=messages,
        validate_result=validate,
    )

    agent = created["agents"][0]
    assert output == "done"
    assert len(created["agents"]) == 1
    assert len(agent.invocations) == 2
    assert agent.invocations[0][1] is agent.invocations[1][1]
    assert validation_calls == ["done"]
    assert messages == [UserMessage(content="build context")]
    continuation = cast(dict[str, str], agent.invocations[1][0])["query"]
    assert "Continue the unfinished original" in continuation
    assert "no longer than 4000 characters" in continuation
    assert "validate" not in continuation.casefold()
    assert all(
        not (isinstance(message, AssistantMessage) and message.finish_reason in {"length", "max_tokens"})
        for message in agent.context_history
    )
    agent_support.validate_personal_context_messages(agent.context_history)


@pytest.mark.asyncio
async def test_length_continuation_exhausts_after_three_automatic_attempts(
    tmp_path: Path,
) -> None:
    events: list[tuple[str, Any]] = []
    outputs = [AssistantMessage(content=f"partial-{index}", finish_reason="length") for index in range(4)]
    agent = _FakeAgent(events, outputs)
    session = _FakeSession("session", events)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    validation_calls: list[str] = []

    with pytest.raises(BaseError, match="agent length continuation exhausted") as captured:
        await agent_support._invoke_and_validate(
            agent,
            session,
            [UserMessage(content="build context")],
            sandbox,
            lambda text, _path: validation_calls.append(text) or [],
            query="build context",
        )

    assert captured.value.details["fallback_allowed"] is False
    assert len(agent.invocations) == 4
    assert validation_calls == []
    assert all(not isinstance(message, AssistantMessage) for message in agent.context_history)
    agent_support.validate_personal_context_messages(agent.context_history)


@pytest.mark.asyncio
async def test_length_continuation_rejects_unsafe_history_without_appending_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []
    truncated = AssistantMessage(content="partial", finish_reason="max_tokens")
    agent = _FakeAgent(events, [truncated])
    session = _FakeSession("session", events)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    validation_calls: list[str] = []
    monkeypatch.setattr(
        agent_support,
        "_discard_length_limited_tail",
        lambda *_args, **_kwargs: False,
    )

    with pytest.raises(BaseError, match="agent length continuation history is unsafe") as captured:
        await agent_support._invoke_and_validate(
            agent,
            session,
            [UserMessage(content="build context")],
            sandbox,
            lambda text, _path: validation_calls.append(text) or [],
            query="build context",
        )

    assert captured.value.details["fallback_allowed"] is False
    assert len(agent.invocations) == 1
    assert validation_calls == []
    assert agent.context_history == [UserMessage(content="build context"), truncated]


@pytest.mark.asyncio
async def test_run_personal_context_agent_repairs_in_same_session_after_first_validation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[AssistantMessage(content="bad"), AssistantMessage(content="fixed")]],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    (sandbox / "tmp").mkdir()
    original_invoke = _FakeAgent.invoke

    async def invoke_with_preserved_sandbox(self: _FakeAgent, request: object, *, session: object) -> object:
        scratch = sandbox / "tmp" / "repair-notes.md"
        if not self.invocations:
            scratch.write_text("keep for first repair", encoding="utf-8")
        else:
            assert scratch.read_text(encoding="utf-8") == "keep for first repair"
        return await original_invoke(self, request, session=session)

    monkeypatch.setattr(_FakeAgent, "invoke", invoke_with_preserved_sandbox)
    validation_errors = iter([["invalid field token=secret"], []])
    messages = [UserMessage(content="summarize logical-1")]

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=messages,
        validate_result=lambda _text, _path: next(validation_errors),
    )

    assert output == "fixed"
    assert len(created["agents"]) == 1
    agent = created["agents"][0]
    assert len(agent.invocations) == 2
    assert agent.invocations[0][1] is agent.invocations[1][1]
    repair_request = cast(dict[str, str], agent.invocations[1][0])
    assert "secret" not in repair_request["query"]
    assert "修正" in repair_request["query"]
    assert len(messages) == 2
    assert isinstance(messages[-1], UserMessage)
    react_agent = agent.react_agent
    assert len(react_agent.registered_callbacks) == 3
    assert react_agent.unregistered_callbacks == react_agent.registered_callbacks
    assert [event[0] for event in events].count("security_rail_uninit") == 1
    assert [event[0] for event in events].count("resilience_rail_uninit") == 1


@pytest.mark.asyncio
async def test_agent_authored_pending_does_not_trigger_repair_and_keeps_multi_tool_history_contiguous(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[AssistantMessage(content="done")]],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    context = sandbox / "context"
    formal_context = tmp_path / "workspace" / "context"
    source_root = tmp_path / "workspace" / "source-meta"
    for root in (context, formal_context, source_root):
        root.mkdir(parents=True)
    for root in (context, formal_context):
        (root / "description.md").write_text("# Context\n", encoding="utf-8")
    context_baseline = context_pipeline._snapshot_managed_files(context)
    secret_sentinels = (
        "TOKEN_SENTINEL_1de4",
        "https://user:password@example.test/private?token=hidden",
        "D:\\private\\source\\secret.md",
    )
    tool_group: list[BaseMessage] = []

    async def invoke_with_pending_directory(
        self: _FakeAgent,
        request: object,
        *,
        session: object,
    ) -> object:
        page = context / "待整理" / "飞书" / "2026年08月" / "检索实践.md"
        page.parent.mkdir(parents=True)
        page.write_text(
            "# BM25 检索实践\n\n清晰语义。\n\n" + "\n".join(secret_sentinels) + "\n",
            encoding="utf-8",
        )
        context_pipeline._render_context_navigation(context)
        self.invocations.append((request, session))
        self._events.append(("invoke", request))
        query = request.get("query") if isinstance(request, dict) else ""
        if query:
            self.context_history.append(UserMessage(content=str(query)))
        calls = [
            ToolCall(id="call-first", type="function", name="read_file", arguments="{}"),
            ToolCall(id="call-second", type="function", name="list_files", arguments="{}"),
        ]
        group: list[BaseMessage] = [
            AssistantMessage(content="", tool_calls=calls),
            ToolMessage(content="first result", tool_call_id="call-first"),
            ToolMessage(content="second result", tool_call_id="call-second"),
        ]
        tool_group.extend(group)
        output = self._outputs.pop(0)
        self.context_history.extend([*group, cast(BaseMessage, output)])
        return output

    monkeypatch.setattr(_FakeAgent, "invoke", invoke_with_pending_directory)
    processed = {
        "documents": [
            {
                "logical_id": "notes/search",
                "revision_id": "rev-1",
                "title": "BM25 检索实践",
                "markdown": "清晰语义。\n",
            }
        ],
        "blocks": [],
        "deleted_ids": [],
    }

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=[UserMessage(content="整理上下文")],
        validate_result=lambda text, path: context_pipeline._validate_filesystem_agent_result(
            text,
            path,
            processed,
            context_baseline=context_baseline,
            materialized_baseline=None,
            inputs_baseline=None,
            baseline_root=formal_context,
            baseline_path_by_candidate=None,
            final_context_root=formal_context,
            source_root=source_root,
            alias_targets=None,
            deleted_source_ids=set(),
            baseline_managed_pages_by_source={},
            baseline_partition_path_by_identity={},
        ),
    )

    assert output == "done"
    agent = cast(_FakeAgent, created["agents"][0])
    assert len(agent.invocations) == 1
    group_start = next(index for index, message in enumerate(agent.context_history) if message is tool_group[0])
    assert agent.context_history[group_start : group_start + 3] == tool_group
    assert [id(message) for message in agent.context_history[group_start : group_start + 3]] == [
        id(message) for message in tool_group
    ]
    assert all(
        "normal_page_in_fallback" not in str(getattr(message, "content", "")) for message in agent.context_history
    )
    agent_support.validate_personal_context_messages(agent.context_history)
