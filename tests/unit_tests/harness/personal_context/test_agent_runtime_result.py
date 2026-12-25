from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.harness.personal_context import agent_support
from openjiuwen.harness.personal_context.status_codes import StatusCode
from tests.unit_tests.harness.personal_context.agent_runtime_helpers import (
    _FakeAgent,
    _patch_agent_runtime,
)


@pytest.mark.asyncio
async def test_run_personal_context_agent_rejects_invoke_error_with_closed_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[AssistantMessage(content="fixed")]],
        events=events,
    )
    original_invoke = _FakeAgent.invoke

    async def invoke_with_closed_error(self: _FakeAgent, request: object, *, session: object) -> object:
        if not self.invocations:
            self.invocations.append((request, session))
            query = request.get("query") if isinstance(request, dict) else ""
            self.context_history.extend(
                [UserMessage(content=str(query)), AssistantMessage(content="closed model turn")]
            )
            raise RuntimeError("model failed with secret-token")
        return await original_invoke(self, request, session=session)

    monkeypatch.setattr(_FakeAgent, "invoke", invoke_with_closed_error)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    messages = [UserMessage(content="summarize logical-1")]

    with pytest.raises(BaseError, match="agent invocation failed") as captured:
        await agent_support.run_personal_context_agent(
            model_client=cast(Any, object()),
            model_request=cast(Any, object()),
            sandbox_path=sandbox,
            messages=messages,
            validate_result=lambda _text, _path: pytest.fail("incomplete request cannot be validated"),
        )

    assert captured.value.details["fallback_allowed"] is False
    assert "secret-token" not in str(captured.value)
    assert isinstance(captured.value.__cause__, RuntimeError)
    assert len(created["agents"]) == 1
    assert len(created["agents"][0].invocations) == 1
    assert messages == [UserMessage(content="summarize logical-1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        StatusCode.CONTEXT_PROACTIVE_PIPELINE_EXECUTION_ERROR,
        StatusCode.MODEL_CALL_FAILED,
        StatusCode.COMPONENT_LLM_INVOKE_CALL_FAILED,
        StatusCode.COMPONENT_LLM_EXECUTION_PROCESS_ERROR,
        StatusCode.COMPONENT_TOOL_EXECUTION_ERROR,
        StatusCode.AGENT_TOOL_EXECUTION_ERROR,
        StatusCode.TOOL_EXECUTION_ERROR,
        StatusCode.AGENT_CONTROLLER_INVOKE_CALL_FAILED,
        StatusCode.AGENT_CONTROLLER_EXECUTION_CALL_FAILED,
        StatusCode.AGENT_CONTROLLER_TOOL_EXECUTION_PROCESS_ERROR,
    ],
)
async def test_run_personal_context_agent_rejects_runtime_status_with_closed_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: StatusCode
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[AssistantMessage(content="fixed")]],
        events=events,
    )
    original_invoke = _FakeAgent.invoke

    async def invoke_with_status_error(self: _FakeAgent, request: object, *, session: object) -> object:
        if not self.invocations:
            self.invocations.append((request, session))
            query = request.get("query") if isinstance(request, dict) else ""
            self.context_history.extend([UserMessage(content=str(query)), AssistantMessage(content="closed tool turn")])
            raise BaseError(status, msg="execution failed")
        return await original_invoke(self, request, session=session)

    monkeypatch.setattr(_FakeAgent, "invoke", invoke_with_status_error)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    with pytest.raises(BaseError, match="execution failed") as captured:
        await agent_support.run_personal_context_agent(
            model_client=cast(Any, object()),
            model_request=cast(Any, object()),
            sandbox_path=sandbox,
            messages=[UserMessage(content="summarize logical-1")],
            validate_result=lambda _text, _path: pytest.fail("incomplete request cannot be validated"),
        )

    assert captured.value.status == status
    assert captured.value.details["fallback_allowed"] is False
    assert isinstance(captured.value.__cause__, BaseError)
    assert len(created["agents"]) == 1
    assert len(created["agents"][0].invocations) == 1


@pytest.mark.asyncio
async def test_run_personal_context_agent_does_not_redo_invoke_error_without_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[RuntimeError("model failed")], [AssistantMessage(content="clean")]],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    messages = [UserMessage(content="summarize logical-1")]

    with pytest.raises(BaseError, match="agent invocation failed") as captured:
        await agent_support.run_personal_context_agent(
            model_client=cast(Any, object()),
            model_request=cast(Any, object()),
            sandbox_path=sandbox,
            messages=messages,
            validate_result=lambda _text, _path: pytest.fail("incomplete request cannot be validated"),
        )

    assert captured.value.details["fallback_allowed"] is False
    assert len(created["agents"]) == 1
    assert len(created["agents"][0].invocations) == 1
    assert created["agents"][0].invocations[0][1] is created["sessions"][0]
    assert messages == [UserMessage(content="summarize logical-1")]


@pytest.mark.asyncio
async def test_run_personal_context_agent_seeds_closed_history_and_uses_only_current_user_query(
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
    messages = [
        UserMessage(content="old request"),
        AssistantMessage(content="old answer"),
        UserMessage(content="current logical-2"),
    ]
    validation_errors = iter([["invalid"], []])

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=messages,
        validate_result=lambda _text, _path: next(validation_errors),
    )

    assert output == "fixed"
    agent = created["agents"][0]
    assert agent.seeded_context == messages[:2]
    first_query = cast(dict[str, str], agent.invocations[0][0])["query"]
    assert first_query == "current logical-2"
    second_query = cast(dict[str, str], agent.invocations[1][0])["query"]
    assert "old request" not in second_query
    assert "current logical-2" not in second_query
    assert "修正" in second_query
    assert [event[0] for event in events].count("get_context") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_output",
    ["", AssistantMessage(content="x" * (agent_support._MAX_AGENT_OUTPUT_CHARS + 1))],
)
async def test_run_personal_context_agent_accepts_valid_sandbox_when_confirmation_is_empty_or_oversize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_output: object,
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[first_output]],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    validation_calls: list[str] = []

    def validate(text: str, _path: Path) -> list[str]:
        validation_calls.append(text)
        return []

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=[UserMessage(content="summarize")],
        validate_result=validate,
    )

    assert output == ""
    assert len(created["agents"][0].invocations) == 1
    assert validation_calls == [""]


@pytest.mark.asyncio
async def test_run_personal_context_agent_repairs_incomplete_sandbox_after_empty_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, Any]] = []
    created = _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[["", AssistantMessage(content="fixed")]],
        events=events,
    )
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    validation_errors = iter([["candidate incomplete"], []])

    output = await agent_support.run_personal_context_agent(
        model_client=cast(Any, object()),
        model_request=cast(Any, object()),
        sandbox_path=sandbox,
        messages=[
            UserMessage(content="old request"),
            AssistantMessage(content="old answer"),
            UserMessage(content="summarize"),
        ],
        validate_result=lambda _text, _path: next(validation_errors),
    )

    assert output == "fixed"
    assert len(created["agents"][0].invocations) == 2


@pytest.mark.asyncio
async def test_clean_redo_restore_failure_is_non_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, Any]] = []
    _patch_agent_runtime(
        monkeypatch,
        outputs_by_agent=[[AssistantMessage(content="bad"), AssistantMessage(content="bad")]],
        events=events,
    )
    monkeypatch.setattr(agent_support, "_restore_sandbox", lambda *_args: (_ for _ in ()).throw(OSError("denied")))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    errors = iter([["first"], ["second"]])

    with pytest.raises(BaseError) as raised:
        await agent_support.run_personal_context_agent(
            model_client=cast(Any, object()),
            model_request=cast(Any, object()),
            sandbox_path=sandbox,
            messages=[UserMessage(content="summarize")],
            validate_result=lambda _text, _path: next(errors),
        )

    assert raised.value.details == {"fallback_allowed": False}
