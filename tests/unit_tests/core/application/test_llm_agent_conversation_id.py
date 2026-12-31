# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the default conversation id used when the caller passes none."""

import asyncio

import pytest

from openjiuwen.core.application.llm_agent.llm_agent import LLMAgent, create_llm_agent_config, ensure_conversation_id
from openjiuwen.core.common.constants import constant as const
from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.foundation.llm import BaseModelInfo, ModelConfig
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.legacy import ControllerAgent


def _make_agent() -> LLMAgent:
    config = create_llm_agent_config(
        agent_id="agent",
        agent_version="1.0",
        description="test agent",
        workflows=[],
        plugins=[],
        model=ModelConfig(
            model_provider="OpenAI",
            model_info=BaseModelInfo(model="mock-model", api_base="https://mock.api", api_key="mock-key"),
        ),
        prompt_template=[{"role": "system", "content": "hi"}],
    )
    return LLMAgent(config)


def _record_release(monkeypatch, agent, released=None):
    """Capture what the ephemeral-conversation cleanup releases."""
    if released is None:
        released = []

    async def fake_cleanup(conversation_id):
        released.append(("subscription", conversation_id))

    async def fake_clear_context(session_id=None, context_id=None):
        released.append(("context", session_id))

    async def fake_release(conversation_id, force=False):
        released.append(("checkpoint", conversation_id))

    async def fake_unregister_event(event):
        released.append(("callbacks", event.removesuffix("write_stream")))

    monkeypatch.setattr(agent.controller, "cleanup_conversation", fake_cleanup)
    monkeypatch.setattr(agent.context_engine, "clear_context", fake_clear_context)
    monkeypatch.setattr(Runner, "release", fake_release)
    monkeypatch.setattr(Runner.callback_framework, "unregister_event", fake_unregister_event)
    return released


class TestEnsureConversationId:
    def test_generates_a_distinct_id_per_call(self):
        first = ensure_conversation_id({"query": "a"})
        second = ensure_conversation_id({"query": "b"})

        assert first["conversation_id"] != second["conversation_id"]
        assert first["conversation_id"].startswith("session_")

    def test_keeps_the_callers_conversation_id(self):
        inputs = {"query": "a", "conversation_id": "conv-1"}

        assert ensure_conversation_id(inputs) is inputs

    def test_does_not_mutate_the_caller_inputs(self):
        inputs = {"query": "a"}

        ensure_conversation_id(inputs)

        assert "conversation_id" not in inputs


class TestInvokeConversationId:
    @pytest.mark.asyncio
    async def test_each_invoke_without_a_conversation_id_gets_its_own(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_invoke(self, inputs, session=None):
            seen.append(inputs)
            return {"output": "ok"}

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)

        await agent.invoke({"query": "a"})
        await agent.invoke({"query": "b"})

        first, second = (item["conversation_id"] for item in seen)
        assert first != second
        assert first.startswith("session_")
        for kind in ("subscription", "context", "checkpoint", "callbacks"):
            assert (kind, first) in released
            assert (kind, second) in released

    @pytest.mark.asyncio
    async def test_explicit_conversation_id_is_not_released(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_invoke(self, inputs, session=None):
            seen.append(inputs)
            return {"output": "ok"}

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)

        await agent.invoke({"query": "a", "conversation_id": "conv-1"})

        assert seen[0]["conversation_id"] == "conv-1"
        assert released == []

    @pytest.mark.asyncio
    async def test_failed_invoke_releases_the_generated_conversation(self, monkeypatch):
        agent = _make_agent()

        async def failing_invoke(self, inputs, session=None):
            raise RuntimeError("model down")

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", failing_invoke)

        with pytest.raises(RuntimeError):
            await agent.invoke({"query": "a"})

        assert {kind for kind, _ in released} == {"subscription", "context", "checkpoint", "callbacks"}

    @pytest.mark.asyncio
    async def test_invoke_with_an_external_session_keeps_the_inputs_untouched(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_invoke(self, inputs, session=None):
            seen.append(inputs)
            return {"output": "ok"}

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)

        await agent.invoke({"query": "a"}, session=object())

        assert "conversation_id" not in seen[0]
        assert released == []


class TestStreamConversationId:
    @pytest.mark.asyncio
    async def test_stream_releases_the_generated_conversation(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
            seen.append(inputs)
            return
            yield

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(LLMAgent, "_inner_stream", fake_inner_stream)

        [chunk async for chunk in agent.stream({"query": "a"})]

        conversation_id = seen[0]["conversation_id"]
        assert conversation_id.startswith("session_")
        assert {kind for kind, _ in released} == {"subscription", "context", "checkpoint", "callbacks"}
        assert {value for _, value in released} == {conversation_id}

    @pytest.mark.asyncio
    async def test_stream_failure_releases_and_reraises(self, monkeypatch):
        agent = _make_agent()

        async def failing_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
            raise RuntimeError("model down")
            yield

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(LLMAgent, "_inner_stream", failing_inner_stream)

        with pytest.raises(RuntimeError):
            [chunk async for chunk in agent.stream({"query": "a"})]

        assert {kind for kind, _ in released} == {"subscription", "context", "checkpoint", "callbacks"}

    @pytest.mark.asyncio
    async def test_stream_aborted_by_the_caller_releases(self, monkeypatch):
        agent = _make_agent()

        async def endless_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
            yield {"output": "chunk"}
            yield {"output": "chunk"}

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(LLMAgent, "_inner_stream", endless_inner_stream)

        chunks = agent.stream({"query": "a"})
        async for _ in chunks:
            break
        await chunks.aclose()

        assert {kind for kind, _ in released} == {"subscription", "context", "checkpoint", "callbacks"}

    @pytest.mark.asyncio
    async def test_stream_keeps_an_explicit_conversation_id(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
            seen.append(inputs)
            return
            yield

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(LLMAgent, "_inner_stream", fake_inner_stream)

        [chunk async for chunk in agent.stream({"query": "a", "conversation_id": "conv-1"})]

        assert seen[0]["conversation_id"] == "conv-1"
        assert released == []

    @pytest.mark.asyncio
    async def test_stream_with_an_external_session_keeps_the_inputs_untouched(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def fake_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
            seen.append(inputs)
            return
            yield

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(LLMAgent, "_inner_stream", fake_inner_stream)

        [chunk async for chunk in agent.stream({"query": "a"}, session=object())]

        assert "conversation_id" not in seen[0]
        assert released == []


class TestTemporaryConversationSideEffects:
    @pytest.mark.asyncio
    async def test_invoke_does_not_write_memory_for_a_temporary_conversation(self, monkeypatch):
        agent = _make_agent()
        agent._enable_memory = True
        written = []

        async def fake_invoke(self, inputs, session=None):
            return {"output": "ok"}

        async def fake_write(self, inputs, result=None, session=None):
            written.append(inputs.get("conversation_id"))

        _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)
        monkeypatch.setattr(LLMAgent, "_write_messages_to_memory", fake_write)

        await agent.invoke({"query": "a"})
        await asyncio.sleep(0)

        assert written == []

    @pytest.mark.asyncio
    async def test_invoke_writes_memory_when_the_caller_owns_the_conversation(self, monkeypatch):
        agent = _make_agent()
        agent._enable_memory = True
        written = []

        async def fake_invoke(self, inputs, session=None):
            return {"output": "ok"}

        async def fake_write(self, inputs, result=None, session=None):
            written.append(inputs.get("conversation_id"))

        _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)
        monkeypatch.setattr(LLMAgent, "_write_messages_to_memory", fake_write)

        await agent.invoke({"query": "a", "conversation_id": "conv-1"})
        await asyncio.sleep(0)

        assert written == ["conv-1"]

    @pytest.mark.asyncio
    async def test_release_failure_does_not_mask_the_call_error(self, monkeypatch):
        agent = _make_agent()
        attempted = []

        async def failing_invoke(self, inputs, session=None):
            raise RuntimeError("model down")

        async def failing_cleanup(conversation_id):
            attempted.append("subscription")
            raise RuntimeError("broker gone")

        async def fake_clear_context(session_id=None, context_id=None):
            attempted.append("context")

        async def fake_release(conversation_id, force=False):
            attempted.append("checkpoint")

        monkeypatch.setattr(ControllerAgent, "invoke", failing_invoke)
        monkeypatch.setattr(agent.controller, "cleanup_conversation", failing_cleanup)
        monkeypatch.setattr(agent.context_engine, "clear_context", fake_clear_context)
        monkeypatch.setattr(Runner, "release", fake_release)

        with pytest.raises(RuntimeError, match="model down"):
            await agent.invoke({"query": "a"})

        assert attempted == ["subscription", "context", "checkpoint"]


class _FakeSession:
    """Only the id is needed when the controller and memory writer are faked."""

    def __init__(self, session_id):
        self._session_id = session_id

    def get_session_id(self):
        return self._session_id


def _stub_inner_stream_dependencies(agent, monkeypatch, written, registered):
    async def fake_create_context(session=None, **kwargs):
        return None

    async def fake_invoke(inputs, session):
        return {"output": "ok"}

    async def fake_write_memory(self, inputs, result_for_memory_list, session):
        written.append(inputs.get("conversation_id"))

    def fake_on(event):
        def decorator(handler):
            registered.append(event)
            return handler

        return decorator

    monkeypatch.setattr(agent.context_engine, "create_context", fake_create_context)
    monkeypatch.setattr(agent.controller, "invoke", fake_invoke)
    monkeypatch.setattr(LLMAgent, "_write_memory", fake_write_memory)
    monkeypatch.setattr(Runner.callback_framework, "on", fake_on)


@pytest.mark.asyncio
async def test_stream_tells_the_inner_generator_whether_the_conversation_is_temporary(monkeypatch):
    agent = _make_agent()
    flags = []

    async def recording_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
        flags.append(ephemeral)
        return
        yield

    _record_release(monkeypatch, agent)
    monkeypatch.setattr(LLMAgent, "_inner_stream", recording_inner_stream)

    [chunk async for chunk in agent.stream({"query": "a"})]
    [chunk async for chunk in agent.stream({"query": "a", "conversation_id": "conv-1"})]

    assert flags == [True, False]


@pytest.mark.asyncio
async def test_stream_waits_for_the_background_task_before_release(monkeypatch):
    agent = _make_agent()
    events = []

    async def slow_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
        async def work():
            await asyncio.sleep(0.05)
            events.append("work-done")

        task = asyncio.create_task(work())
        try:
            yield {"output": "chunk"}
        finally:
            await task

    _record_release(monkeypatch, agent, events)
    monkeypatch.setattr(LLMAgent, "_inner_stream", slow_inner_stream)

    chunks = agent.stream({"query": "a"})
    async for _ in chunks:
        break
    await chunks.aclose()

    released = [item for item in events if isinstance(item, tuple)]
    first_release = events.index(released[0])
    assert events.index("work-done") < first_release
    assert {kind for kind, _ in released} == {"subscription", "context", "checkpoint", "callbacks"}


@pytest.mark.asyncio
async def test_stream_does_not_write_memory_for_a_temporary_conversation(monkeypatch):
    agent = _make_agent()
    agent._enable_memory = True
    written = []
    registered = []
    _stub_inner_stream_dependencies(agent, monkeypatch, written, registered)

    inputs = {"query": "a", "conversation_id": "session_tmp"}
    chunks = [
        chunk
        async for chunk in agent._inner_stream(
            inputs=inputs,
            session=_FakeSession("session_tmp"),
            need_cleanup=False,
            own_stream=False,
            ephemeral=True,
        )
    ]

    assert chunks == [{"output": "ok"}]
    assert written == []
    assert registered == []


@pytest.mark.asyncio
async def test_stream_writes_memory_when_the_caller_owns_the_conversation(monkeypatch):
    agent = _make_agent()
    agent._enable_memory = True
    written = []
    registered = []
    _stub_inner_stream_dependencies(agent, monkeypatch, written, registered)

    inputs = {"query": "a", "conversation_id": "conv-1"}
    chunks = [
        chunk
        async for chunk in agent._inner_stream(
            inputs=inputs,
            session=_FakeSession("conv-1"),
            need_cleanup=False,
            own_stream=False,
            ephemeral=False,
        )
    ]

    assert chunks == [{"output": "ok"}]
    assert written == ["conv-1"]
    assert registered == ["conv-1write_stream"]


@pytest.mark.asyncio
async def test_release_failure_raised_before_the_await_does_not_skip_the_rest(monkeypatch):
    agent = _make_agent()
    attempted = []

    async def fake_invoke(self, inputs, session=None):
        return {"output": "ok"}

    def broken_cleanup(conversation_id):
        attempted.append("subscription")
        raise RuntimeError("broker gone")

    async def fake_clear_context(session_id=None, context_id=None):
        attempted.append("context")

    async def fake_release(conversation_id, force=False):
        attempted.append("checkpoint")

    async def fake_unregister_event(event):
        attempted.append("callbacks")

    monkeypatch.setattr(ControllerAgent, "invoke", fake_invoke)
    monkeypatch.setattr(agent.controller, "cleanup_conversation", broken_cleanup)
    monkeypatch.setattr(agent.context_engine, "clear_context", fake_clear_context)
    monkeypatch.setattr(Runner, "release", fake_release)
    monkeypatch.setattr(Runner.callback_framework, "unregister_event", fake_unregister_event)

    result = await agent.invoke({"query": "a"})

    assert result == {"output": "ok"}
    assert attempted == ["subscription", "context", "checkpoint", "callbacks"]

class TestInterruptedTemporaryConversation:
    @pytest.mark.asyncio
    async def test_invoke_interrupt_keeps_generated_conversation_and_exposes_its_id(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def interrupted_invoke(self, inputs, session=None):
            seen.append(inputs["conversation_id"])
            return [OutputSchema(type=const.INTERACTION, index=0, payload={"id": "questioner"})]

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(ControllerAgent, "invoke", interrupted_invoke)

        result = await agent.invoke({"query": "weather"})

        assert released == []
        assert seen[0].startswith("session_")
        assert result[0].payload["conversation_id"] == seen[0]

    @pytest.mark.asyncio
    async def test_stream_interrupt_keeps_generated_conversation_and_exposes_its_id(self, monkeypatch):
        agent = _make_agent()
        seen = []

        async def interrupted_inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
            seen.append(inputs["conversation_id"])
            yield OutputSchema(type=const.INTERACTION, index=0, payload={"id": "questioner"})

        released = _record_release(monkeypatch, agent)
        monkeypatch.setattr(LLMAgent, "_inner_stream", interrupted_inner_stream)

        chunks = [chunk async for chunk in agent.stream({"query": "weather"})]

        assert released == []
        assert seen[0].startswith("session_")
        assert chunks[0].payload["conversation_id"] == seen[0]


@pytest.mark.asyncio
async def test_cancelled_invoke_still_completes_every_release_step(monkeypatch):
    agent = _make_agent()
    attempted = []
    call_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    let_cleanup_continue = asyncio.Event()

    async def hanging_invoke(self, inputs, session=None):
        call_started.set()
        await asyncio.Event().wait()

    async def slow_cleanup(conversation_id):
        attempted.append("subscription")
        cleanup_started.set()
        await let_cleanup_continue.wait()

    async def fake_clear_context(session_id=None, context_id=None):
        attempted.append("context")

    async def fake_release(conversation_id, force=False):
        attempted.append("checkpoint")

    async def fake_unregister_event(event):
        attempted.append("callbacks")

    monkeypatch.setattr(ControllerAgent, "invoke", hanging_invoke)
    monkeypatch.setattr(agent.controller, "cleanup_conversation", slow_cleanup)
    monkeypatch.setattr(agent.context_engine, "clear_context", fake_clear_context)
    monkeypatch.setattr(Runner, "release", fake_release)
    monkeypatch.setattr(Runner.callback_framework, "unregister_event", fake_unregister_event)

    task = asyncio.create_task(agent.invoke({"query": "a"}))
    await call_started.wait()
    task.cancel()
    await cleanup_started.wait()
    # A second cancellation lands while cleanup is awaiting; the remaining
    # steps must still run.
    task.cancel()
    let_cleanup_continue.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(100):
        if len(attempted) == 4:
            break
        await asyncio.sleep(0.01)
    assert attempted == ["subscription", "context", "checkpoint", "callbacks"]
