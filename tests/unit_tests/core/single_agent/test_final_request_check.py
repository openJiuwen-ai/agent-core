# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ReActAgent final request check: an optional per-instance hook on each final model request."""

import asyncio
import os
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.context_engine.context.context import SessionModelContext
from openjiuwen.core.context_engine.processor.base import ContextEvent, ContextProcessor
from openjiuwen.core.context_engine.schema.config import ContextEngineConfig
from openjiuwen.core.foundation.llm import ModelClientConfig, ModelRequestConfig, SystemMessage, UserMessage
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentRail, ModelCallInputs
from openjiuwen.harness.prompts.prompt_attachment_manager import (
    PROMPT_ATTACHMENT_HISTORY_METADATA_KEY,
    PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY,
    PromptAttachmentKind,
    PromptAttachmentManager,
)
from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response

FINISH = {"result_type": "stopped_before_model", "output": ""}


def make_agent():
    os.environ.setdefault("LLM_SSL_VERIFY", "false")
    config = ReActAgentConfig(
        model_config_obj=ModelRequestConfig(model="gpt-3.5-turbo"),
        model_client_config=ModelClientConfig(
            client_provider="OpenAI", api_key="mock_key", api_base="mock_url", timeout=30, verify_ssl=False
        ),
        prompt_template=[{"role": "system", "content": "你是一个助手。"}],
    )
    return ReActAgent(card=AgentCard(description="final request check")).configure(config)


class Check:
    """Records the final request it sees and returns a fixed decision."""

    def __init__(self, result=None, error=None):
        self.seen = []
        self.result = result
        self.error = error

    async def __call__(self, ctx):
        self.seen.append((list(ctx.inputs.messages), ctx.inputs.tools))
        if self.error is not None:
            raise self.error
        return self.result


def model(*responses):
    llm = MockLLMModel()
    llm.set_responses(list(responses) or [create_text_response("ok")])
    return llm


async def invoke(agent, llm):
    with patch.object(agent, "_get_llm", return_value=llm):
        return await agent.invoke({"query": "hello"})


@pytest.mark.asyncio
async def test_without_a_check_the_model_is_called_as_before():
    agent = make_agent()
    assert agent._final_request_check is None
    llm = model()
    result = await invoke(agent, llm)
    assert result["result_type"] == "answer" and llm.call_count == 1


@pytest.mark.asyncio
async def test_a_passing_check_sees_the_final_request_then_the_model_is_called():
    agent = make_agent()
    check = Check()
    agent.set_final_request_check(check)
    llm = model()
    result = await invoke(agent, llm)
    assert result["result_type"] == "answer" and llm.call_count == 1
    ((messages, _tools),) = check.seen
    assert isinstance(messages[0], SystemMessage) and "你是一个助手" in messages[0].content, "the final system prompt"
    assert messages[-1].content == "hello"


@pytest.mark.asyncio
async def test_a_check_can_replace_context_and_rebuild_the_same_final_request_once():
    agent = make_agent()
    seen = []

    async def rebuild_once(ctx):
        seen.append(list(ctx.inputs.messages))
        if len(seen) == 1:
            ctx.context.set_messages([UserMessage(content="replacement request")])
            ctx.request_context_rebuild()
            assert ctx.has_context_rebuild_request is True
        return None

    agent.set_final_request_check(rebuild_once)
    llm = model()

    result = await invoke(agent, llm)

    assert result["result_type"] == "answer" and llm.call_count == 1
    assert len(seen) == 2
    assert seen[0][-1].content == "hello"
    assert seen[1][-1].content == "replacement request"


class KeepAttachmentsCompressor(ContextProcessor):
    def __init__(self, max_calls: int = 1):
        super().__init__(ContextEngineConfig())
        self.calls = 0
        self.max_calls = max_calls

    async def trigger_get_context_window(self, context, context_window):
        return self.calls < self.max_calls

    async def on_get_context_window(self, context, context_window, **kwargs):
        self.calls += 1
        before = context_window.context_messages
        summary = UserMessage(content=f"<memory_block_dialogue>summary {self.calls}</memory_block_dialogue>")
        after = [summary, *before[1:]]
        context.set_messages(after)
        return ContextEvent(event_type=self.processor_type()), context_window.model_copy(update={"context_messages": after})


@pytest.mark.asyncio
@pytest.mark.parametrize("compress_during_request", [False, True])
async def test_final_request_rebuilds_attachments_even_when_compression_retains_them(compress_during_request):
    agent = make_agent()
    manager = PromptAttachmentManager(group_after_user_message=True)
    agent.prompt_attachment_manager = manager
    compressor = KeepAttachmentsCompressor()
    ctx = AgentCallbackContext(
        agent=agent, session=Session(session_id="compact-test"), inputs=ModelCallInputs(),
        context=SessionModelContext(
            "ctx", "compact-test", ContextEngineConfig(),
            history_messages=[UserMessage(content="previous query"), UserMessage(content="query")],
            processors=[compressor],
        ),
    )
    await manager.add_section(
        session_id="compact-test", section="runtime.paths", kind=PromptAttachmentKind.RUNTIME,
        source="test", content="current cwd",
    )
    await manager.sync_to_context(ctx.context, "compact-test")
    await manager.add_section(
        session_id="compact-test", section="skills.catalog", kind=PromptAttachmentKind.SKILL,
        source="test", content="incremental skills only",
    )
    rebuilt = []

    async def rebuild_catalog():
        rebuilt.append(ctx.context.summary_compaction_id)
        await manager.add_section(
            session_id="compact-test", section="skills.catalog", kind=PromptAttachmentKind.SKILL,
            source="test", content="current skills",
        )

    ctx.extra[PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY] = {"skills.catalog": rebuild_catalog}
    if not compress_during_request:
        await ctx.context.compress_context()
        compacted_state = ctx.context.save_state()
        ctx.context = SessionModelContext(
            "ctx", "compact-test", ContextEngineConfig(), history_messages=[], processors=[compressor],
        )
        ctx.context.load_state({"ctx": compacted_state})
        before_preview = ctx.context.get_messages()
        await agent.build_context_usage_snapshot(ctx.context, session=ctx.session, tools=[])
        assert ctx.context.get_messages() == before_preview

    check = Check(result=FINISH)
    agent.set_final_request_check(check)
    with patch.object(agent, "_get_llm", return_value=model()):
        await agent._railed_model_call(ctx)
        await agent._railed_model_call(ctx)

    assert len(check.seen) == 2
    messages, _tools = check.seen[0]
    assert [message.content for message in messages] == [message.content for message in check.seen[1][0]]
    attachments = [message for message in messages if message.metadata.get(PROMPT_ATTACHMENT_HISTORY_METADATA_KEY)]
    assert len(attachments) == 2
    assert all("currently active" in message.content for message in attachments)
    assert sum("current cwd" in message.content for message in attachments) == 1
    assert sum("current skills" in message.content for message in attachments) == 1
    assert rebuilt == [ctx.context.summary_compaction_id]
    assert rebuilt[0] is not None
    assert compressor.calls == 1
    assert PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY not in ctx.extra


@pytest.mark.asyncio
async def test_attachment_recovery_does_not_recompress_the_same_model_request():
    agent = make_agent()
    manager = PromptAttachmentManager(group_after_user_message=True)
    agent.prompt_attachment_manager = manager
    session_id = "repeat-compaction"
    compressor = KeepAttachmentsCompressor(max_calls=2)
    context = SessionModelContext(
        "ctx", session_id, ContextEngineConfig(),
        history_messages=[UserMessage(content="previous query"), UserMessage(content="query")],
        processors=[compressor],
    )
    ctx = AgentCallbackContext(
        agent=agent, session=Session(session_id=session_id), inputs=ModelCallInputs(), context=context,
    )
    await manager.add_section(
        session_id=session_id, section="runtime.paths", kind=PromptAttachmentKind.RUNTIME,
        source="test", content="current cwd",
    )
    await manager.add_section(
        session_id=session_id, section="skills.catalog", kind=PromptAttachmentKind.SKILL,
        source="test", content="current skills",
    )
    llm = model(create_text_response("first"), create_text_response("second"))
    check = Check()
    agent.set_final_request_check(check)

    with patch.object(agent, "_get_llm", return_value=llm):
        await agent._railed_model_call(ctx)
        assert compressor.calls == 1
        first_compaction = context.summary_compaction_id
        await agent._railed_model_call(ctx)

    assert compressor.calls == llm.call_count == 2
    assert context.summary_compaction_id != first_compaction
    assert len(check.seen) == 2
    for (messages, _), compaction_id in zip(check.seen, (first_compaction, context.summary_compaction_id)):
        attachments = [message for message in messages if message.metadata.get(PROMPT_ATTACHMENT_HISTORY_METADATA_KEY)]
        assert len(attachments) == 2
        assert any("current cwd" in message.content for message in attachments)
        assert any("current skills" in message.content for message in attachments)
        assert {message.metadata.get("summary_compaction_id") for message in attachments} == {compaction_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("registry", [[], {"skills.catalog": None}])
async def test_invalid_attachment_rebuild_callbacks_abort_before_provider_call(registry):
    agent = make_agent()
    manager = PromptAttachmentManager(group_after_user_message=True)
    agent.prompt_attachment_manager = manager
    session_id = "invalid-rebuild"
    context = SessionModelContext(
        "ctx", session_id, ContextEngineConfig(),
        history_messages=[UserMessage(content="previous query"), UserMessage(content="query")],
        processors=[KeepAttachmentsCompressor()],
    )
    await manager.add_section(
        session_id=session_id, section="skills.catalog", kind=PromptAttachmentKind.SKILL,
        source="test", content="current skills",
    )
    await context.compress_context()
    ctx = AgentCallbackContext(agent=agent, session=Session(session_id=session_id), inputs=ModelCallInputs(),
                               context=context)
    ctx.extra[PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY] = registry
    llm = model()

    with patch.object(agent, "_get_llm", return_value=llm):
        with pytest.raises(RuntimeError, match="rebuild callback") as error:
            await agent._railed_model_call(ctx)

    assert isinstance(error.value.__cause__, TypeError)
    assert llm.call_count == 0
    assert PROMPT_ATTACHMENT_REBUILD_CALLBACKS_KEY not in ctx.extra


@pytest.mark.asyncio
@pytest.mark.parametrize("transient", [False, True])
async def test_snapshot_write_failure_uses_only_the_attachment_recovery_retry(monkeypatch, transient):
    agent = make_agent()
    manager = PromptAttachmentManager(group_after_user_message=True)
    agent.prompt_attachment_manager = manager
    session_id = "write-failure"
    context = SessionModelContext(
        "ctx", session_id, ContextEngineConfig(),
        history_messages=[UserMessage(content="previous query"), UserMessage(content="query")],
        processors=[KeepAttachmentsCompressor()],
    )
    await manager.add_section(
        session_id=session_id, section="runtime.paths", kind=PromptAttachmentKind.RUNTIME,
        source="test", content="current cwd",
    )
    await context.compress_context()
    ctx = AgentCallbackContext(agent=agent, session=Session(session_id=session_id), inputs=ModelCallInputs(),
                               context=context)
    add_messages = context.add_messages
    writes = 0

    async def write_snapshot(messages):
        nonlocal writes
        writes += 1
        if writes <= (1 if transient else 2):
            raise OSError("attachment history unavailable")
        return await add_messages(messages)

    class ProviderRetry(AgentRail):
        async def on_model_exception(self, ctx):
            if ctx.retry_attempt == 0:
                ctx.request_retry()

    await agent.register_rail(ProviderRetry())
    monkeypatch.setattr(context, "add_messages", write_snapshot)
    llm = model()
    with patch.object(agent, "_get_llm", return_value=llm):
        if transient:
            await agent._execute_model_step(ctx, context, [])
        else:
            with pytest.raises(RuntimeError, match="write prompt attachment snapshot") as error:
                await agent._execute_model_step(ctx, context, [])
            assert isinstance(error.value.__cause__, OSError)
            assert str(error.value.__cause__) == "attachment history unavailable"

    assert writes == 2
    assert llm.call_count == int(transient)
    if transient:
        assert any("current cwd" in message.content for message in ctx.inputs.messages)


@pytest.mark.asyncio
async def test_a_finishing_check_ends_the_round_without_the_model_retry_or_recovery():
    agent = make_agent()
    agent.set_final_request_check(Check(result=FINISH))
    recover = AsyncMock(return_value=True)
    agent._recover_from_model_exception = recover
    exceptions = []

    class Watch(AgentRail):
        async def on_model_exception(self, ctx):
            exceptions.append(ctx.exception)

    await agent.register_rail(Watch())
    llm = model()
    result = await invoke(agent, llm)
    assert result["result_type"] == "stopped_before_model"
    assert llm.call_count == 0, "the provider is never called"
    assert exceptions == [] and recover.await_count == 0, "an expected finish is not an exception"


@pytest.mark.asyncio
async def test_every_rail_retry_builds_and_checks_the_request_again():
    agent = make_agent()
    check = Check()
    agent.set_final_request_check(check)

    class RetryOnce(AgentRail):
        async def on_model_exception(self, ctx):
            if ctx.retry_attempt < 1:
                ctx.request_retry()

    await agent.register_rail(RetryOnce())
    llm = model(create_text_response("ok"))
    calls = {"count": 0}
    original = llm.invoke

    async def flaky(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise build_error(StatusCode.AGENT_CONTROLLER_INVOKE_CALL_FAILED, error_msg="failed once")
        return await original(*args, **kwargs)

    llm.invoke = flaky
    result = await invoke(agent, llm)
    assert result["result_type"] == "answer" and calls["count"] == 2
    assert len(check.seen) == 2, "the retried attempt is checked too"


@pytest.mark.asyncio
async def test_a_recovery_retry_is_checked_again_and_can_be_finished():
    agent = make_agent()
    decisions = [None, FINISH]
    seen = []

    async def check(ctx):
        seen.append(ctx.inputs.messages)
        return decisions[len(seen) - 1]

    agent.set_final_request_check(check)
    agent._recover_from_model_exception = AsyncMock(return_value=True)
    llm = model()

    async def failing(*args, **kwargs):
        raise build_error(StatusCode.AGENT_CONTROLLER_INVOKE_CALL_FAILED, error_msg="context too long")

    llm.invoke = failing
    result = await invoke(agent, llm)
    assert len(seen) == 2 and result["result_type"] == "stopped_before_model"


@pytest.mark.asyncio
async def test_cancellation_in_the_check_propagates_and_the_model_is_not_called():
    agent = make_agent()
    agent.set_final_request_check(Check(error=asyncio.CancelledError()))
    llm = model()
    with pytest.raises(asyncio.CancelledError):
        await invoke(agent, llm)
    assert llm.call_count == 0


@pytest.mark.asyncio
async def test_a_streamed_call_is_checked_before_the_provider_stream():
    agent = make_agent()
    agent.set_final_request_check(Check(result=FINISH))
    llm = model()
    with patch.object(agent, "_get_llm", return_value=llm):
        chunks = [chunk async for chunk in agent.stream({"query": "hello"})]
    assert llm.call_count == 0
    answers = [chunk.payload for chunk in chunks if getattr(chunk, "type", None) == "answer"]
    # The terminal frame carries an additive termination_reason; a rail
    # result outside the answer/interrupt categories takes the model-leg fallback
    # (Java parity: terminationReasonForResult(..., MODEL_ERROR)).
    assert [{k: v for k, v in a.items() if k != "termination_reason"} for a in answers] == [FINISH], (
        "the stream ends with the check's result"
    )
    assert answers[0]["termination_reason"] == "model_error"


@pytest.mark.asyncio
async def test_removing_the_check_restores_the_plain_call():
    agent = make_agent()
    agent.set_final_request_check(Check(result=FINISH))
    agent.set_final_request_check(None)
    llm = model()
    result = await invoke(agent, llm)
    assert result["result_type"] == "answer" and llm.call_count == 1
