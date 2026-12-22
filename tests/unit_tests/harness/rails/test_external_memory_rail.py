# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""单元测试：ExternalMemoryRail"""

from __future__ import annotations

import asyncio

import pytest

from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    InvokeInputs,
    ModelCallInputs,
    RunContext,
    RunKind,
)
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.rails.memory.external_memory_rail import ExternalMemoryRail
from openjiuwen.core.memory.external.provider import MemoryProvider
from openjiuwen.harness.prompts.prompt_attachment_manager import PromptAttachmentManager


class MockInputs:
    """测试用 Mock Inputs"""

    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class MockCallbackContext:
    """测试用 Mock AgentCallbackContext"""

    def __init__(self, inputs):
        self.inputs = inputs
        self.extra = {}
        self.agent = None
        self.session = None


class MockSession:
    def get_session_id(self) -> str:
        return "sess1"


class MockAgent:
    def __init__(self) -> None:
        self.prompt_attachment_manager = PromptAttachmentManager()


class MockPromptBuilder:
    language = "cn"

    def __init__(self) -> None:
        self.added_sections = []
        self.removed_sections = []

    def add_section(self, section):
        self.added_sections.append(section)

    def remove_section(self, section_name):
        self.removed_sections.append(section_name)


class MockMemoryProvider(MemoryProvider):
    """测试用 Mock Provider"""

    def __init__(self):
        self._initialized = False
        self.prefetch_calls = []
        self.sync_turn_calls = []

    @property
    def name(self) -> str:
        return "mock_provider"

    def is_available(self) -> bool:
        return self._initialized

    async def initialize(self, **kwargs) -> None:
        self._initialized = True

    def get_tool_schemas(self) -> list[dict]:
        return [
            {
                "name": "memory_search",
                "description": "Search memory",
                "parameters": {"type": "object", "properties": {}}
            },
        ]

    async def handle_tool_call(self, tool_name: str, args: dict) -> str:
        return '{"result": "success"}'

    async def prefetch(self, query: str, **kwargs) -> str:
        self.prefetch_calls.append({"query": query, "kwargs": kwargs})
        return f"Memory context for: {query}"

    async def sync_turn(self, user_msg: str, assistant_msg: str, **kwargs) -> None:
        self.sync_turn_calls.append({
            "user_msg": user_msg,
            "assistant_msg": assistant_msg,
            "kwargs": kwargs
        })

    def system_prompt_block(self) -> str:
        return "Use memory_search tool."

    @property
    def is_initialized(self) -> bool:
        return self._initialized


class TestResolveUserTextForMemory:
    """Test _resolve_user_text_for_memory method."""

    def test_only_query(self):
        """Scenario 1: Only query field."""
        inputs = MockInputs(query="test query")
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "test query"

    def test_only_messages(self):
        """Scenario 2: Only messages user messages."""      
        inputs = MockInputs(messages=[
            {"role": "assistant", "content": "response"},
            {"role": "user", "content": "test message"}
        ])
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "test message"

    def test_both_query_and_messages(self):
        """Scenario 3: Both query and messages, priority query."""
        inputs = MockInputs(
            query="query value",
            messages=[
                {"role": "user", "content": "message value"}
            ]
        )
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "query value"

    def test_both_empty(self):
        """Scenario 4: Both query and messages are empty."""
        inputs = MockInputs()
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == ""

    def test_messages_with_list_content(self):
        """Scenario 5: messages content is a list."""
        inputs = MockInputs(messages=[
            {"role": "user", "content": [
                {"type": "text", "text": "hello world"}
            ]}
        ])
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "hello world"

    def test_messages_with_multiple_user_take_last(self):
        """Scenario 6: Multiple user messages, take last one."""
        inputs = MockInputs(messages=[
            {"role": "user", "content": "first"},
            {"role": "user", "content": "last"}
        ])
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "last"


class TestResolveUserTextWithRunContext:
    """Test _resolve_user_text_for_memory with RunContext.extra["raw_query"]."""

    def test_after_invoke_path_ctx_inputs_run_context(self):
        """ctx.inputs.run_context.extra["raw_query"] is returned (after_invoke callback).

        At after_invoke, ctx.inputs is InvokeInputs which has a run_context field,
        so getattr(ctx.inputs, "run_context") returns it directly.
        """
        run_ctx = RunContext(extra={"raw_query": "question"})
        inputs = MockInputs(run_context=run_ctx)
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "question"

    def test_before_model_call_path_ctx_extra(self):
        """ctx.extra["run_context"].extra["raw_query"] is returned (before_model_call callback).

        At before_model_call, ReActAgent replaces ctx.inputs with ModelCallInputs
        (which has no run_context attr). ReActAgent._inner_invoke bridges run_context
        into ctx.extra["run_context"] instead. Without this fallback, prefetch()
        would lose access to raw_query.
        """
        run_ctx = RunContext(extra={"raw_query": "hello from extra"})
        inputs = MockInputs()
        ctx = MockCallbackContext(inputs)
        ctx.extra = {"run_context": run_ctx}

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "hello from extra"

    def test_raw_query_priority_over_query_and_messages(self):
        """raw_query wins when BOTH query and messages are also present.

        This is the single priority test: raw_query > query > messages.
        No need for separate "over query" and "over messages" tests.
        """
        run_ctx = RunContext(extra={"raw_query": "clean query"})
        inputs = MockInputs(
            query='你收到一条消息：\n{"content": "wrapped"}',
            messages=[{"role": "user", "content": "message content"}],
            run_context=run_ctx,
        )
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "clean query"

    def test_ctx_inputs_preferred_over_ctx_extra(self):
        """When both ctx.inputs.run_context and ctx.extra["run_context"] exist,
        ctx.inputs.run_context takes priority (after_invoke over before_model_call)."""
        run_ctx_inputs = RunContext(extra={"raw_query": "from inputs"})
        run_ctx_extra = RunContext(extra={"raw_query": "from extra"})
        inputs = MockInputs(run_context=run_ctx_inputs)
        ctx = MockCallbackContext(inputs)
        ctx.extra = {"run_context": run_ctx_extra}

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "from inputs"

    @pytest.mark.parametrize(
        ("raw_query_value", "extra_without_key", "description"),
        [
            # Sub-case A: raw_query is empty string → stripped to "" → skipped
            ("", False, "empty_string"),
            # Sub-case B: raw_query key absent from extra → .get returns "" → skipped
            ("__missing__", True, "missing_key"),
        ],
        ids=["empty_string", "missing_key"],
    )
    def test_absent_raw_query_falls_back_to_query(self, raw_query_value, extra_without_key, description):
        """When raw_query is absent or empty, resolution falls back to query field."""
        if extra_without_key:
            run_ctx = RunContext(extra={"unrelated": "data"})
        else:
            run_ctx = RunContext(extra={"raw_query": raw_query_value})

        inputs = MockInputs(
            query="wrapped query",
            run_context=run_ctx,
        )
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._resolve_user_text_for_memory(ctx)
        assert result == "wrapped query"


class TestRunContextTransformationChain:
    """Integration test: verify RunContext survives the REAL ReActAgent pipeline.

    Unlike the unit tests above which mock ctx state directly, these tests
    create a real ReActAgent, pass inputs through the actual _inner_invoke
    code path, and verify that run_context lands in ctx.extra at
    before_model_call time.

    Chain exercised:
        inputs dict with "run_context"
          → ReActAgent._inner_invoke()   → ctx.extra["run_context"]
            → ReActAgent._call_model()   → ctx.inputs = ModelCallInputs
              → before_model_call rail captures ctx state
    """

    @staticmethod
    def _make_agent():
        """Create a minimal ReActAgent with mock model config."""
        import os
        from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig
        from openjiuwen.core.foundation.llm import ModelRequestConfig, ModelClientConfig

        os.environ.setdefault("LLM_SSL_VERIFY", "false")
        card = AgentCard(description="test agent")
        config = ReActAgentConfig(
            model_config_obj=ModelRequestConfig(model="gpt-3.5-turbo"),
            model_client_config=ModelClientConfig(
                client_provider="OpenAI",
                api_key="test-key",
                api_base="http://test-base",
                verify_ssl=False,
            ),
            prompt_template=[{"role": "system", "content": "You are a test assistant."}],
        )
        return ReActAgent(card=card).configure(config)

    @pytest.mark.asyncio
    async def test_run_context_lands_in_ctx_extra_at_before_model_call(self):
        """run_context passed via invoke dict arrives in ctx.extra at before_model_call.

        This exercises the REAL code path in ReActAgent._inner_invoke (line 1292):
            ctx.extra["run_context"] = inputs.get("run_context", "")
        """
        from unittest.mock import patch
        from openjiuwen.core.single_agent.rail.base import AgentRail
        from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response

        agent = self._make_agent()

        captured = []

        class CaptureRail(AgentRail):
            async def before_model_call(self, ctx):
                captured.append({
                    "inputs_type": type(ctx.inputs).__name__,
                    "has_run_context_attr": hasattr(ctx.inputs, "run_context"),
                    "extra_run_context": ctx.extra.get("run_context"),
                })

        await agent.register_rail(CaptureRail())

        run_ctx = RunContext(extra={"raw_query": "question"})
        mock_llm = MockLLMModel()
        mock_llm.set_responses([create_text_response("done")])

        with patch.object(agent, "_get_llm", return_value=mock_llm):
            await agent.invoke({"query": "test query", "run_context": run_ctx})

        assert len(captured) == 1
        state = captured[0]
        # ctx.inputs is ModelCallInputs at before_model_call (no run_context attr)
        assert state["inputs_type"] == "ModelCallInputs"
        assert state["has_run_context_attr"] is False
        # run_context arrived in ctx.extra through the real _inner_invoke path
        assert state["extra_run_context"] is run_ctx
        assert state["extra_run_context"].extra["raw_query"] == "question"

    @pytest.mark.asyncio
    async def test_resolve_user_text_reads_run_context_from_ctx_extra(self):
        """_resolve_user_text_for_memory reads raw_query from ctx.extra after real pipeline.

        End-to-end: invoke dict → _inner_invoke → ctx.extra → _resolve_user_text_for_memory.
        """
        from unittest.mock import patch
        from openjiuwen.core.single_agent.rail.base import AgentRail
        from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response

        agent = self._make_agent()

        resolved = []

        class ResolveRail(AgentRail):
            async def before_model_call(self, ctx):
                resolved.append(
                    ExternalMemoryRail._resolve_user_text_for_memory(ctx)
                )

        await agent.register_rail(ResolveRail())

        run_ctx = RunContext(extra={"raw_query": "raw query"})
        mock_llm = MockLLMModel()
        mock_llm.set_responses([create_text_response("done")])

        with patch.object(agent, "_get_llm", return_value=mock_llm):
            await agent.invoke({"query": "test", "run_context": run_ctx})

        assert len(resolved) == 1
        assert resolved[0] == "raw query"

    @pytest.mark.asyncio
    async def test_no_run_context_falls_back_to_messages(self):
        """Without run_context, _resolve_user_text_for_memory falls back to messages.

        At before_model_call, ctx.inputs is ModelCallInputs which has messages
        (containing the user query) but no query attr. The method falls through
        to the messages path and returns the user message content.
        """
        from unittest.mock import patch
        from openjiuwen.core.single_agent.rail.base import AgentRail
        from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response

        agent = self._make_agent()

        resolved = []

        class ResolveRail(AgentRail):
            async def before_model_call(self, ctx):
                resolved.append(
                    ExternalMemoryRail._resolve_user_text_for_memory(ctx)
                )

        await agent.register_rail(ResolveRail())

        mock_llm = MockLLMModel()
        mock_llm.set_responses([create_text_response("done")])

        with patch.object(agent, "_get_llm", return_value=mock_llm):
            await agent.invoke({"query": "test"})

        # No run_context → falls through to messages in ModelCallInputs → "test"
        assert resolved == ["test"]


class TestExtractAssistantOutput:
    """_extract_assistant_output 方法测试"""

    def test_result_with_output_key(self):
        """Scenario 1: result.output format."""
        inputs = MockInputs(result={"output": "assistant response"})
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._extract_assistant_output(ctx)
        assert result == "assistant response"

    def test_result_with_message_content(self):
        """Scenario 2: result.message.content format."""
        inputs = MockInputs(result={
            "message": {"content": "assistant response"}
        })
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._extract_assistant_output(ctx)
        assert result == "assistant response"

    def test_result_with_content_key(self):
        """Scenario 3: result.content format."""
        inputs = MockInputs(result={"content": "assistant response"})
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._extract_assistant_output(ctx)
        assert result == "assistant response"

    def test_result_missing(self):
        """Scenario 4: result is missing."""
        inputs = MockInputs()
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._extract_assistant_output(ctx)
        assert result == ""

    def test_result_with_unknown_keys(self):
        """Scenario 5: result has unknown keys."""
        inputs = MockInputs(result={"unknown": "value", "other": 123})
        ctx = MockCallbackContext(inputs)

        result = ExternalMemoryRail._extract_assistant_output(ctx)
        assert result == ""


class TestBuildMemoryContextBlock:
    """Test _build_memory_context_block method."""

    def test_build_memory_context(self):
        """Scenario 1: Build memory context block."""
        raw = "Previous conversation context"
        result = ExternalMemoryRail._build_memory_context_block(raw)

        assert "<memory-context>" in result
        assert "Previous conversation context" in result
        assert "</memory-context>" in result
        assert "NOT new user input" in result


@pytest.mark.asyncio
async def test_after_invoke_skips_heartbeat_runs():
    provider = MockMemoryProvider()
    rail = ExternalMemoryRail(provider)
    rail._initialized = True
    inputs = MockInputs(
        query="health check",
        result={"output": "healthy", "result_type": "answer"},
        run_kind=RunKind.HEARTBEAT,
    )

    await rail.after_invoke(MockCallbackContext(inputs))
    if rail._sync_task is not None:
        await rail._sync_task

    assert provider.sync_turn_calls == []


@pytest.mark.asyncio
async def test_after_invoke_skips_cron_runs():
    provider = MockMemoryProvider()
    rail = ExternalMemoryRail(provider)
    rail._initialized = True
    inputs = MockInputs(
        query="scheduled check",
        result={"output": "ok", "result_type": "answer"},
        run_kind=RunKind.CRON,
    )

    await rail.after_invoke(MockCallbackContext(inputs))
    if rail._sync_task is not None:
        await rail._sync_task

    assert provider.sync_turn_calls == []


@pytest.mark.asyncio
async def test_after_invoke_skips_empty_assistant_output():
    provider = MockMemoryProvider()
    rail = ExternalMemoryRail(provider)
    rail._initialized = True
    inputs = MockInputs(
        query="remember this",
        result={"unknown": "value"},
        run_kind=RunKind.NORMAL,
    )

    await rail.after_invoke(MockCallbackContext(inputs))
    if rail._sync_task is not None:
        await rail._sync_task

    assert provider.sync_turn_calls == []


@pytest.mark.asyncio
async def test_external_memory_prefetch_goes_to_prompt_attachment_not_system_section():
    provider = MockMemoryProvider()
    rail = ExternalMemoryRail(provider)
    agent = MockAgent()
    prompt_builder = MockPromptBuilder()
    ctx = MockCallbackContext(MockInputs(query="what did we decide?"))
    ctx.agent = agent
    ctx.session = MockSession()

    rail._initialized = True
    rail.system_prompt_builder = prompt_builder
    rail.attachment_manager = agent.prompt_attachment_manager

    await rail.before_model_call(ctx)

    assert "external_memory_prefetch" in prompt_builder.removed_sections
    assert prompt_builder.added_sections == []
    items = await agent.prompt_attachment_manager.collect_for_session("sess1")
    assert [item.id for item in items] == [
        "session.sess1.external_memory_prefetch"
    ]
    assert items[0].kind.value == "memory"
    assert items[0].source == "agent_core.external_memory_rail"
    assert "Memory context for: what did we decide?" in (items[0].content or "")


def _wired_rail(provider):
    rail = ExternalMemoryRail(provider)
    agent = MockAgent()
    rail._initialized = True
    rail.system_prompt_builder = MockPromptBuilder()
    rail.attachment_manager = agent.prompt_attachment_manager
    return rail, agent


@pytest.mark.asyncio
@pytest.mark.parametrize("rid,raw", [("r1", "hello"), ("r1", "changed"), ("r2", "hello")])
async def test_cold_recall_matches_request_and_query(rid, raw):
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    rail._initialized = False
    rail.prepare_recall("r1", "hello")
    entry = rail._prepared["r1"]
    prepared = entry.state
    await entry.init
    await prepared.task
    assert provider.prefetch_calls[0]["query"] == "hello"
    ctx = _invoke_ctx(agent, "wrapped", raw)
    ctx.inputs.run_context.extra["request_id"] = rid
    await rail.before_invoke(ctx)
    for _ in range(2):
        assert await rail._get_prefetched_context(_model_ctx(agent, "wrapped", raw)) == f"Memory context for: {raw}"
    assert len(provider.prefetch_calls) == (1 if (rid, raw) == ("r1", "hello") else 2)
    if rid != "r1":
        # Only the original request's scope may discard its unused search.
        assert rail._prepared["r1"].state is prepared
        await rail.discard_prepared_recall("r1")
    assert not rail._prepared
    rail._finish_prefetch(ctx)
    assert not rail._active_recalls


@pytest.mark.asyncio
@pytest.mark.parametrize("abandon", ["cancel", "rewrite", "expire"])
async def test_unused_preparation_released_without_host_discard(abandon, monkeypatch):
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    started, stopped = asyncio.Event(), asyncio.Event()
    search = provider.prefetch

    async def prefetch(query, **kwargs):
        if query != "old":
            return await search(query, **kwargs)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def prepare():
        rail.prepare_recall("r1", "old")
        await asyncio.Event().wait()

    if abandon == "expire":
        monkeypatch.setattr(rail, "PREPARE_TIMEOUT", 0.1)
    provider.prefetch = prefetch
    owner = asyncio.create_task(prepare())
    try:
        await asyncio.wait_for(started.wait(), 3)
        if abandon == "cancel":
            owner.cancel()
        elif abandon == "rewrite":
            ctx = _invoke_ctx(agent, "wrapped", "changed")
            ctx.inputs.run_context.extra["request_id"] = "r1"
            await rail.before_invoke(ctx)
            await rail._prefetch_state.get().task
            rail._finish_prefetch(ctx)
        await asyncio.wait_for(stopped.wait(), 3)
        assert not rail._prepared
        rail.prepare_recall("r2", "new")
        ctx = _invoke_ctx(agent, "wrapped", "new")
        ctx.inputs.run_context.extra["request_id"] = "r2"
        await rail.before_invoke(ctx)
        assert await rail._prefetch_state.get().task == "Memory context for: new"
        rail._finish_prefetch(ctx)
        assert not rail._prepared
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        await rail.discard_prepared_recall("r1")
        await rail.discard_prepared_recall("r2")


@pytest.mark.asyncio
async def test_parallel_preparations_survive_unrelated_invoke():
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    rail.prepare_recall("first", "one")
    rail.prepare_recall("second", "two")
    await asyncio.gather(*(entry.init for entry in rail._prepared.values()))
    await asyncio.gather(*(entry.state.task for entry in rail._prepared.values()))
    assert sorted(call["query"] for call in provider.prefetch_calls) == ["one", "two"]
    for rid, query in (("second", "two"), ("first", "one")):
        ctx = _invoke_ctx(agent, "wrapped", query)
        ctx.inputs.run_context.extra["request_id"] = rid
        await rail.before_invoke(ctx)
        assert await rail._prefetch_state.get().task == f"Memory context for: {query}"
        rail._finish_prefetch(ctx)
    assert len(provider.prefetch_calls) == 2 and not rail._prepared


@pytest.mark.asyncio
async def test_discard_during_init_cannot_resurrect_an_abandoned_search():
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail = ExternalMemoryRail(provider)
    initializing = asyncio.Event()

    async def initialize(**kwargs):
        initializing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Some providers finish their own teardown and return normally.
            return

    provider.initialize = initialize
    rail.prepare_recall("aborted", "old")
    await asyncio.wait_for(initializing.wait(), 3)
    await rail.discard_prepared_recall("aborted")
    assert not rail._pending_prefetch_tasks and not provider.prefetch_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["owner", "other"])
@pytest.mark.parametrize("cancel", [None, "owner", "other"])
async def test_cold_recall_is_owned_during_concurrent_initialization(first, cancel):
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    rail._initialized = False
    started, release = asyncio.Event(), asyncio.Event()
    entered = {rid: asyncio.Event() for rid in ("owner", "other")}
    initializations = []

    async def initialize(**kwargs):
        initializations.append(kwargs)
        started.set()
        await asyncio.wait_for(release.wait(), 5)

    async def invoke(rid):
        ctx = _invoke_ctx(agent, "wrapped", rid)
        ctx.inputs.run_context.extra["request_id"] = rid
        entered[rid].set()
        await rail.before_invoke(ctx)
        try:
            model = _model_ctx(agent, "wrapped", rid)
            model.extra["run_context"] = ctx.inputs.run_context
            return await rail._get_prefetched_context(model)
        finally:
            rail._finish_prefetch(ctx)

    provider.initialize = initialize
    rail.prepare_recall("owner", "owner")
    await asyncio.wait_for(started.wait(), 5)
    tasks = {}
    for rid in (first, "other" if first == "owner" else "owner"):
        tasks[rid] = asyncio.create_task(invoke(rid))
        await asyncio.wait_for(entered[rid].wait(), 5)
    if cancel:
        tasks[cancel].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[cancel]
    release.set()
    for rid, task in tasks.items():
        if rid != cancel:
            assert await task == f"Memory context for: {rid}"
    # Only cancellation of the owning task requires a fresh initialization.
    assert len(initializations) == (2 if cancel == "owner" else 1)
    queries = sorted(call["query"] for call in provider.prefetch_calls)
    assert queries == sorted(set(tasks) - {cancel})
    assert not rail._prepared and not rail._active_recalls and not rail._pending_prefetch_tasks


@pytest.mark.asyncio
async def test_completed_recall_is_consumed_without_waiting_on_a_timer(monkeypatch):
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    ctx = _invoke_ctx(agent, "wrapped", "hello")
    await rail.before_invoke(ctx)
    await rail._prefetch_state.get().task

    async def unexpected_wait(*args, **kwargs):
        pytest.fail("a completed lookup must not reschedule the model task")

    monkeypatch.setattr(asyncio, "wait", unexpected_wait)
    assert await rail._get_prefetched_context(_model_ctx(agent, "wrapped", "hello")) == "Memory context for: hello"
    rail._finish_prefetch(ctx)


@pytest.mark.asyncio
async def test_separate_model_task_shares_only_the_matching_recall():
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    ready = asyncio.Event()

    async def model(rid):
        await ready.wait()
        ctx = _model_ctx(agent, "wrapped", "same")
        ctx.extra["run_context"].extra["request_id"] = rid
        result = await rail._get_prefetched_context(ctx)
        assert await rail._get_prefetched_context(ctx) == result
        return result

    tasks = [asyncio.create_task(model(rid)) for rid in ("current", "other")]
    ctx = _invoke_ctx(agent, "wrapped", "same")
    ctx.inputs.run_context.extra["request_id"] = "current"
    await rail.before_invoke(ctx)
    ready.set()
    assert await asyncio.gather(*tasks) == ["Memory context for: same"] * 2
    assert len(provider.prefetch_calls) == 2
    rail._finish_prefetch(ctx)
    assert not rail._active_recalls


@pytest.mark.asyncio
async def test_overlapping_invokes_with_same_request_id_keep_their_own_recall():
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    ready, release = asyncio.Event(), asyncio.Event()

    async def invoke(query):
        ctx = _invoke_ctx(agent, "wrapped", query)
        ctx.inputs.run_context.extra["request_id"] = "parent"
        await rail.before_invoke(ctx)
        model = _model_ctx(agent, "wrapped", query)
        model.extra["run_context"] = ctx.inputs.run_context
        try:
            if query == "first":
                await asyncio.wait_for(ready.wait(), 3)
            result = await rail._get_prefetched_context(model)
            if query == "second":
                ready.set()
                await asyncio.wait_for(release.wait(), 3)
            return result
        finally:
            rail._finish_prefetch(ctx)
            if query == "first":
                release.set()

    results = await asyncio.gather(invoke("first"), invoke("second"))
    assert results == ["Memory context for: first", "Memory context for: second"]
    assert len(provider.prefetch_calls) == 2
    assert not rail._active_recalls


@pytest.mark.asyncio
async def test_ambiguous_recall_in_an_independent_task_is_never_borrowed():
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    ready = asyncio.Event()

    async def model():
        await ready.wait()
        ctx = _model_ctx(agent, "wrapped", "same")
        ctx.extra["run_context"].extra["request_id"] = "same"
        return await rail._get_prefetched_context(ctx)

    other = asyncio.create_task(model())
    first, second = (_invoke_ctx(agent, "wrapped", "same") for _ in range(2))
    for ctx in (first, second):
        ctx.inputs.run_context.extra["request_id"] = "same"
        await rail.before_invoke(ctx)
    ready.set()
    assert await other == "Memory context for: same"
    assert len(provider.prefetch_calls) == 3
    rail._finish_prefetch(second)
    rail._finish_prefetch(first)
    assert not rail._active_recalls


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_aborted_before_invoke_cleans_up_in_the_calling_task(cancel):
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def block(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def execute(event, ctx):
        assert event == AgentCallbackEvent.BEFORE_INVOKE
        await rail.before_invoke(ctx)
        await asyncio.wait_for(started.wait(), 3)
        if cancel:
            raise asyncio.CancelledError()
        raise RuntimeError("later hook failed")

    provider.prefetch = block
    agent.agent_callback_manager = MockInputs(execute=execute)
    ctx = AgentCallbackContext(agent=agent, inputs=_invoke_ctx(agent, "wrapped", "hello").inputs)
    ctx.inputs.run_context.extra["request_id"] = "aborted"
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        async with ctx.lifecycle(AgentCallbackEvent.BEFORE_INVOKE, AgentCallbackEvent.AFTER_INVOKE):
            pytest.fail("invoke body must not run")
    assert not rail._active_recalls
    assert rail._prefetch_state.get() is None
    pending = tuple(rail._pending_prefetch_tasks)
    await asyncio.gather(*pending, return_exceptions=True)
    await asyncio.wait_for(stopped.wait(), 3)
    assert not rail._pending_prefetch_tasks


@pytest.mark.asyncio
async def test_cancel_unused_cold_recall_and_skip_approval():
    provider = MockMemoryProvider()
    provider.prefetch_on_invoke = True
    rail, agent = _wired_rail(provider)
    started = asyncio.Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    provider.prefetch = block
    rail.prepare_recall("r1", "hello")
    await asyncio.wait_for(started.wait(), 5)
    await rail.discard_prepared_recall("r1")
    assert not rail._prepared and not rail._pending_prefetch_tasks
    ctx = _invoke_ctx(agent, InteractiveInput(), "approval")
    await rail.before_invoke(ctx)
    assert rail._prefetch_state.get().task is None
    rail._finish_prefetch(ctx)


_WRAPPED = '你收到一条消息：\n{"timestamp": "2026-12-02 15:57:07", "content": "what did we decide?"}'


def _invoke_ctx(agent, query, raw_query=""):
    run_context = RunContext(extra={"raw_query": raw_query}) if raw_query else None
    ctx = MockCallbackContext(InvokeInputs(query=query, run_context=run_context))
    ctx.agent = agent
    ctx.session = MockSession()
    return ctx


def _model_ctx(agent, last_user_text, raw_query=""):
    ctx = MockCallbackContext(ModelCallInputs(messages=[{"role": "user", "content": last_user_text}]))
    ctx.extra = {"run_context": RunContext(extra={"raw_query": raw_query})} if raw_query else {}
    ctx.agent = agent
    ctx.session = MockSession()
    return ctx


@pytest.mark.asyncio
async def test_permission_resume_reuses_first_search(monkeypatch):
    """点确认卡恢复：输入是 InteractiveInput，没有 raw_query，历史里只有包装后的用户消息。"""
    from openjiuwen.harness.rails.memory import external_memory_rail as module

    now = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)
    raw = "what did we decide?"

    async def run(query, raw_query=""):
        ctx = _invoke_ctx(agent, query, raw_query)
        await rail.before_invoke(ctx)
        await rail.before_model_call(_model_ctx(agent, _WRAPPED, raw_query))
        items = await agent.prompt_attachment_manager.collect_for_session("sess1")
        assert len(items) == 1 and raw in items[0].content
        await _finish(rail, ctx, dict(_INTERRUPTED))

    await run(_WRAPPED, raw)
    for _ in range(3):
        now[0] += 90
        await run(InteractiveInput())
    assert [call["query"] for call in provider.prefetch_calls] == [raw]

    now[0] += 90  # 距首次检索超过 5 分钟：用原问题重新检索
    await run(InteractiveInput())
    assert [call["query"] for call in provider.prefetch_calls] == [raw, raw]


@pytest.mark.asyncio
async def test_resume_searches_original_query_when_first_search_was_cut_off():
    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)

    ctx = _invoke_ctx(agent, _WRAPPED, "what did we decide?")
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, dict(_INTERRUPTED))
    await rail.before_invoke(_invoke_ctx(agent, InteractiveInput()))
    await rail.before_model_call(_model_ctx(agent, _WRAPPED))

    assert [call["query"] for call in provider.prefetch_calls] == ["what did we decide?"]


@pytest.mark.asyncio
async def test_new_message_instead_of_resume_is_searched_and_synced_as_itself():
    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)

    for query, result in (("first", dict(_INTERRUPTED)), ("second", {"output": "done"})):
        ctx = _invoke_ctx(agent, query, query)
        await rail.before_invoke(ctx)
        await rail.before_model_call(_model_ctx(agent, query, query))
        await _finish(rail, ctx, result)

    assert [call["query"] for call in provider.prefetch_calls] == ["first", "second"]
    assert [c["user_msg"] for c in provider.sync_turn_calls] == ["second"]


async def _finish(rail, ctx, result):
    ctx.inputs.result = result
    await rail.after_invoke(ctx)
    if rail._sync_task is not None:
        await rail._sync_task


_INTERRUPTED = {"result_type": "interrupt", "interrupt_ids": ["call_1"]}


@pytest.mark.asyncio
async def test_turn_finished_after_resume_is_synced_once():
    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)

    ctx = _invoke_ctx(agent, _WRAPPED, "what did we decide?")
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, dict(_INTERRUPTED))
    for result in (dict(_INTERRUPTED), {"output": "done"}, {"output": "late click"}):
        ctx = _invoke_ctx(agent, InteractiveInput())
        await rail.before_invoke(ctx)
        await _finish(rail, ctx, result)

    assert [(c["user_msg"], c["assistant_msg"]) for c in provider.sync_turn_calls] == [("what did we decide?", "done")]


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_raw_query", ["", "what did we decide?"])
async def test_resume_after_completed_turn_is_not_synced_again(resume_raw_query):
    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)

    ctx = _invoke_ctx(agent, _WRAPPED, "what did we decide?")
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, {"output": "done"})
    ctx = _invoke_ctx(agent, InteractiveInput(), resume_raw_query)
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, {"output": "late click"})

    assert len(provider.sync_turn_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("run_kind", [RunKind.CRON, RunKind.HEARTBEAT])
async def test_resumed_background_run_is_not_synced(run_kind):
    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)

    ctx = _invoke_ctx(agent, "scheduled job", "scheduled job")
    ctx.inputs.run_kind = run_kind
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, dict(_INTERRUPTED))
    ctx = _invoke_ctx(agent, InteractiveInput())
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, {"output": "done"})

    assert provider.sync_turn_calls == []


@pytest.mark.asyncio
async def test_resume_does_not_use_another_sessions_query():
    class _OtherSession:
        def get_session_id(self) -> str:
            return "sess2"

    provider = MockMemoryProvider()
    rail, agent = _wired_rail(provider)

    ctx = _invoke_ctx(agent, _WRAPPED, "what did we decide?")
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, dict(_INTERRUPTED))
    ctx = _invoke_ctx(agent, InteractiveInput())
    ctx.session = _OtherSession()
    await rail.before_invoke(ctx)
    await _finish(rail, ctx, {"output": "done"})

    assert provider.sync_turn_calls == []
