# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prefetch must not put remote latency back on every model round."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openjiuwen.core.single_agent import AgentCard
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, AgentCallbackEvent, InvokeInputs
from openjiuwen.harness.deep_agent import DeepAgent
from openjiuwen.harness.prompts.sections import SectionName
from openjiuwen.harness.rails.memory.external_memory_rail import ExternalMemoryRail, _PrefetchState
from tests.unit_tests.harness.rails.test_external_memory_rail import (
    MockAgent,
    MockCallbackContext,
    MockInputs,
    MockMemoryProvider,
    MockPromptBuilder,
    MockSession,
)
from tests.unit_tests.harness.rails.test_external_memory_rail import (
    TestRunContextTransformationChain as AgentFactory,
)


def make_context(query="remember the project"):
    ctx = MockCallbackContext(MockInputs(query=query, result={"output": ""}))
    ctx.agent = MockAgent()
    ctx.session = MockSession()
    return ctx


def make_rail():
    provider = MockMemoryProvider()
    rail = ExternalMemoryRail(provider)
    rail._initialized = True
    return rail, provider


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["recalled context", ""])
async def test_success_and_empty_results_are_cached_across_model_contexts(result):
    rail, provider = make_rail()
    provider.prefetch = AsyncMock(return_value=result)
    outer = make_context()
    await rail.before_invoke(outer)
    for _ in range(10):
        assert await rail._get_prefetched_context(make_context()) == result
    provider.prefetch.assert_awaited_once()
    await rail.after_invoke(outer)


@pytest.mark.asyncio
async def test_slow_prefetch_pays_one_budget_and_late_result_is_attached():
    rail, provider = make_rail()
    release = asyncio.Event()

    async def prefetch(*args, **kwargs):
        await release.wait()
        return "late memory"

    provider.prefetch = AsyncMock(side_effect=prefetch)
    rail.PREFETCH_WAIT_BUDGET = 0
    ctx = make_context()
    rail.attachment_manager = ctx.agent.prompt_attachment_manager
    await rail.before_invoke(ctx)
    with patch("asyncio.wait", wraps=asyncio.wait) as wait:
        for _ in range(21):
            await rail.before_model_call(ctx)
        wait.assert_awaited_once()
        assert wait.call_args.kwargs["timeout"] == 0
    provider.prefetch.assert_awaited_once()
    assert await rail.attachment_manager.collect_for_session("sess1") == []

    release.set()
    await rail._prefetch_state.get().task
    await rail.before_model_call(ctx)
    items = await rail.attachment_manager.collect_for_session("sess1")
    assert len(items) == 1
    assert "late memory" in items[0].content
    await rail.after_invoke(ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("temporary failure")])
async def test_background_retry_can_recover_after_foreground_budget(failure):
    rail, provider = make_rail()
    provider.prefetch = AsyncMock(side_effect=[failure, failure, "recovered"])
    rail.PREFETCH_WAIT_BUDGET = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
        await rail.before_model_call(ctx)
        await rail._prefetch_state.get().task
    assert [call.args[0] for call in sleep.await_args_list] == [1.0, 2.0]
    assert provider.prefetch.await_count == 3
    assert await rail._get_prefetched_context(ctx) == "recovered"
    await rail.after_invoke(ctx)


@pytest.mark.asyncio
async def test_real_request_timeout_has_bounded_attempts_and_new_invoke_retries():
    rail, provider = make_rail()
    cancelled = []

    async def never_returns(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    provider.prefetch = AsyncMock(side_effect=never_returns)
    rail.PREFETCH_TIMEOUT = 0.001
    rail.PREFETCH_WAIT_BUDGET = 0
    rail.PREFETCH_RETRY_DELAY = 0
    ctx = make_context()
    await rail.before_invoke(ctx)
    await rail.before_model_call(ctx)
    await asyncio.wait_for(rail._prefetch_state.get().task, timeout=1)
    for _ in range(21):
        await rail.before_model_call(ctx)
    assert provider.prefetch.await_count == rail.PREFETCH_MAX_ATTEMPTS == 3
    assert len(cancelled) == 3
    await rail.after_invoke(ctx)

    provider.prefetch = AsyncMock(return_value="service restored")
    rail.PREFETCH_WAIT_BUDGET = 0.3
    await rail.before_invoke(ctx)
    assert await rail._get_prefetched_context(ctx) == "service restored"
    provider.prefetch.assert_awaited_once()
    await rail.after_invoke(ctx)


@pytest.mark.asyncio
async def test_nested_and_concurrent_invokes_do_not_share_results():
    rail, provider = make_rail()
    provider.prefetch = AsyncMock(side_effect=lambda query, **kwargs: query)

    async def invoke(query):
        ctx = make_context(query)
        await rail.before_invoke(ctx)
        assert await rail._get_prefetched_context(ctx) == query
        await rail.after_invoke(ctx)

    parent = make_context("parent query")
    await rail.before_invoke(parent)
    assert await rail._get_prefetched_context(parent) == "parent query"
    parent_task = rail._prefetch_state.get().task
    await invoke("nested query")
    assert rail._prefetch_state.get().task is parent_task
    await asyncio.gather(invoke("query A"), invoke("query B"))
    assert rail._prefetch_state.get().task is parent_task
    assert await rail._get_prefetched_context(parent) == "parent query"
    assert provider.prefetch.await_count == 4
    await rail.after_invoke(parent)
    assert rail._prefetch_state.get() is None


@pytest.mark.asyncio
async def test_cancelling_foreground_also_cancels_remote_request():
    rail, provider = make_rail()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def prefetch(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    provider.prefetch = AsyncMock(side_effect=prefetch)

    async def invoke():
        ctx = make_context()
        await rail.before_invoke(ctx)
        try:
            await rail.before_model_call(ctx)
        finally:
            await rail.after_invoke(ctx)

    task = asyncio.create_task(invoke())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    assert provider.prefetch.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["normal", "exception", "cancel"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_deepagent_outer_lifecycle_cleans_up_inner_prefetch(ending, streaming):
    """Use actual selective callback routing: outer invoke and inner model ctx differ."""
    rail, provider = make_rail()
    rail.PREFETCH_WAIT_BUDGET = 0

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    provider.prefetch = AsyncMock(side_effect=blocked)
    outer_agent = DeepAgent(AgentCard(description="prefetch lifecycle test"))
    inner_agent = AgentFactory._make_agent()
    outer_agent._react_agent = inner_agent
    await outer_agent._register_rail_selective(rail)
    outer = AgentCallbackContext(agent=outer_agent, inputs=InvokeInputs(query="query"))
    inner = AgentCallbackContext(agent=inner_agent, inputs=InvokeInputs(query="query"))

    async def run():
        async with outer.lifecycle(AgentCallbackEvent.BEFORE_INVOKE, AgentCallbackEvent.AFTER_INVOKE):
            if streaming:
                await asyncio.create_task(inner.fire(AgentCallbackEvent.BEFORE_MODEL_CALL))
            else:
                await inner.fire(AgentCallbackEvent.BEFORE_MODEL_CALL)
            task = rail._prefetch_state.get().task
            assert task is not None and not task.done()
            if ending == "exception":
                raise RuntimeError("model failure")
            if ending == "cancel":
                raise asyncio.CancelledError()

    try:
        if ending == "normal":
            await run()
        else:
            with pytest.raises(RuntimeError if ending == "exception" else asyncio.CancelledError):
                await run()
        assert rail._prefetch_state.get() is None
        pending = tuple(rail._pending_prefetch_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        assert all(task.cancelled() for task in pending)
        assert not rail._pending_prefetch_tasks
    finally:
        await outer_agent.agent_callback_manager.unregister_rail(rail, outer_agent)
        await inner_agent.agent_callback_manager.unregister_rail(rail, inner_agent)


@pytest.mark.parametrize("closed_loop", [False, True])
def test_uninit_cleans_all_resources_even_if_prefetch_loop_is_closed(closed_loop):
    """Real Task.cancel() can raise after its owning loop has been closed."""
    rail, provider = make_rail()
    provider.shutdown = AsyncMock()
    agent = MockAgent()
    agent.ability_manager = MagicMock()
    card = object()
    agent.ability_manager.get.return_value = card
    rail._owned_tool_cards["memory_search"] = card
    builder = MockPromptBuilder()
    rail.system_prompt_builder = builder
    rail.attachment_manager = agent.prompt_attachment_manager

    loops = [asyncio.new_event_loop(), asyncio.new_event_loop()]
    tasks = []
    closed_loop_diagnostics = []
    try:
        for loop in loops:
            task = loop.create_task(asyncio.sleep(3600))
            task.add_done_callback(rail._pending_prefetch_tasks.discard)
            loop.run_until_complete(asyncio.sleep(0))
            tasks.append(task)
            rail._pending_prefetch_tasks.add(task)
        rail._prefetch_state.set(_PrefetchState(task=tasks[0]))
        if closed_loop:
            # A closed loop cannot drain its task. Capture the expected pending
            # task diagnostic from this intentionally broken teardown fixture.
            loops[0].set_exception_handler(lambda loop, context: closed_loop_diagnostics.append(context["message"]))
            loops[0].close()

        with patch("openjiuwen.harness.rails.memory.external_memory_rail.logger.warning") as warning:
            rail.uninit(agent)

        assert not rail._pending_prefetch_tasks
        assert rail._prefetch_state.get() is None
        assert rail._owned_tool_cards == {}
        agent.ability_manager.remove_ability.assert_called_once_with("memory_search")
        assert builder.removed_sections == [SectionName.EXTERNAL_MEMORY, "external_memory_prefetch"]
        assert rail.system_prompt_builder is None
        assert rail.attachment_manager is None
        provider.shutdown.assert_awaited_once()
        assert rail._initialized is False
        if closed_loop:
            warning.assert_called_once()
            assert isinstance(warning.call_args.args[1], RuntimeError)
            assert "Event loop is closed" in str(warning.call_args.args[1])
        else:
            warning.assert_not_called()
        for loop, task in zip(loops, tasks):
            if not loop.is_closed():
                loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
                assert task.cancelled()
    finally:
        rail._pending_prefetch_tasks.clear()
        rail._prefetch_state.set(None)
        for loop, task in zip(loops, tasks):
            if loop.is_closed():
                task.get_coro().close()
            else:
                task.cancel()
                loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
                loop.close()


@pytest.mark.asyncio
async def test_uninit_schedules_one_shutdown_without_blocking_the_loop():
    rail, provider = make_rail()
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_shutdown():
        started.set()
        await release.wait()

    provider.shutdown = AsyncMock(side_effect=slow_shutdown)
    agent = MockAgent()
    loop = asyncio.get_running_loop()
    start = loop.time()
    with patch("concurrent.futures.Future.result") as blocking_wait:
        rail.uninit(agent)
    blocking_wait.assert_not_called()
    assert loop.time() - start < 0.1
    await asyncio.wait_for(started.wait(), timeout=2)
    rail.uninit(agent)
    assert not rail._shutdown_task.done()
    release.set()
    await asyncio.wait_for(rail._shutdown_task, timeout=2)
    provider.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_reinitialization_waits_for_shutdown_even_if_first_waiter_is_cancelled():
    rail, provider = make_rail()
    release = asyncio.Event()
    provider.shutdown = AsyncMock(side_effect=release.wait)
    provider.initialize = AsyncMock()

    rail.uninit(MockAgent())
    first = asyncio.create_task(rail._initialize())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    retry = asyncio.create_task(rail._initialize())
    await asyncio.sleep(0)
    provider.initialize.assert_not_awaited()
    release.set()
    await asyncio.wait_for(retry, timeout=2)
    provider.initialize.assert_awaited_once()
    assert rail._initialized


@pytest.mark.asyncio
async def test_uninit_during_initialize_does_not_republish_ready_and_reuse_works():
    rail, provider = make_rail()
    rail._initialized = False
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_initialize(**kwargs):
        entered.set()
        await release.wait()

    provider.initialize = AsyncMock(side_effect=slow_initialize)
    provider.shutdown = AsyncMock()

    init = asyncio.create_task(rail._initialize())
    await asyncio.wait_for(entered.wait(), timeout=2)
    queued = asyncio.create_task(rail._initialize())
    await asyncio.sleep(0)
    rail.uninit(MockAgent())
    await asyncio.sleep(0)
    provider.shutdown.assert_not_awaited()
    release.set()
    await asyncio.wait_for(asyncio.gather(init, queued, rail._shutdown_task), timeout=2)
    assert not rail._initialized
    provider.initialize.assert_awaited_once()
    provider.shutdown.assert_awaited_once()

    await rail._initialize()
    assert rail._initialized and provider.initialize.await_count == 2


@pytest.mark.asyncio
async def test_cross_loop_reuse_waits_for_owner_or_recovers_after_close():
    rail, provider = make_rail()
    rail._initialized = False
    provider.initialize = AsyncMock()
    owner = asyncio.new_event_loop()
    try:
        rail._shutdown_task = owner.create_future()
        await rail._initialize()
        provider.initialize.assert_not_awaited()
    finally:
        owner.close()

    # The closed loop cannot finish its shutdown or release its lock.
    await rail._init_lock.acquire()
    await asyncio.wait_for(rail._initialize(), timeout=2)
    provider.initialize.assert_awaited_once()
    assert rail._initialized
