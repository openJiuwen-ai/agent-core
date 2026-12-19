# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-Session checkpointer injection keeps the default path unchanged."""

import pytest

from openjiuwen.core.session.agent import Session, create_agent_session
from openjiuwen.core.session.checkpointer import CheckpointerFactory, NoopCheckpointer
from openjiuwen.core.session.checkpointer.inmemory import InMemoryCheckpointer
from openjiuwen.core.session.checkpointer.step_storage import StepResume
from openjiuwen.core.single_agent import AgentCard


class StepSpyCheckpointer(NoopCheckpointer):
    """Records agent-step API calls made through a delegating wrapper."""

    def __init__(self):
        super().__init__()
        self.calls = []

    async def save_agent_step(self, session, iteration, query="", final=False):
        self.calls.append(("save", iteration, query, final))

    def begin_agent_steps(self, session):
        self.calls.append("begin")
        return StepResume(iteration=2, query="q")

    def peek_agent_step_resume(self, session):
        self.calls.append("peek")
        return StepResume(iteration=2, query="q")

    async def end_agent_steps(self, session, interrupted):
        self.calls.append(("end", interrupted))

    def settle_agent_steps(self, session):
        self.calls.append("settle")


class DelegatingWrapper(NoopCheckpointer):
    """Wrapper that only exposes the real checkpointer via ``delegate``.

    This mirrors hosts that add context snapshots around the persistence
    checkpointer and rely on ``__getattr__`` for passthrough. It deliberately
    does not override the agent-step methods.
    """

    def __init__(self, delegate):
        super().__init__()
        self.delegate = delegate


class SpyCheckpointer(NoopCheckpointer):
    def __init__(self, name):
        super().__init__()
        self.name = name
        self.calls = []

    async def pre_agent_execute(self, session, inputs):
        self.calls.append("pre")

    async def post_agent_execute(self, session):
        self.calls.append("post")


@pytest.fixture
def global_default(monkeypatch):
    """Swap the process default checkpointer and restore it afterwards."""
    monkeypatch.setattr(CheckpointerFactory, "_default_checkpointer", None)

    def install(checkpointer):
        CheckpointerFactory.set_default_checkpointer(checkpointer)
        return checkpointer

    return install


@pytest.mark.asyncio
async def test_injected_checkpointer_handles_pre_run_and_commit(global_default):
    global_spy = global_default(SpyCheckpointer("global"))
    injected = SpyCheckpointer("injected")
    session = Session(session_id="s-injected", checkpointer=injected)

    assert session.checkpointer() is injected
    await session.pre_run(inputs={"query": "x"})
    await session.commit()

    assert injected.calls == ["pre", "post"]
    assert global_spy.calls == []


@pytest.mark.asyncio
async def test_default_session_keeps_checkpointer_selection_timing(global_default):
    at_construction = global_default(SpyCheckpointer("construction"))
    session = Session(session_id="s-default")
    at_run_time = global_default(SpyCheckpointer("run-time"))

    assert session.checkpointer() is at_construction
    await session.pre_run(inputs={"query": "x"})
    await session.commit()

    # pre_run still looks the global default up when it runs; commit uses the one bound at construction.
    assert at_run_time.calls == ["pre"]
    assert at_construction.calls == ["post"]


@pytest.mark.asyncio
async def test_create_agent_session_passes_the_checkpointer():
    injected = NoopCheckpointer()
    assert create_agent_session(session_id="s-factory", checkpointer=injected).checkpointer() is injected
    assert not isinstance(create_agent_session(session_id="s-factory-default").checkpointer(), NoopCheckpointer)


@pytest.mark.asyncio
async def test_noop_session_neither_restores_nor_saves_global_state(global_default):
    global_default(InMemoryCheckpointer())
    session_id = "s-shared-id"
    card = AgentCard(id="agent", name="agent")

    earlier = Session(session_id=session_id, card=card)
    await earlier.pre_run()
    earlier.update_state({"marker": "earlier"})
    await earlier.commit()

    isolated = Session(session_id=session_id, card=card, checkpointer=NoopCheckpointer())
    await isolated.pre_run()
    assert isolated.get_state("marker") is None, "old checkpointer state must not overwrite the isolated Session"
    isolated.update_state({"marker": "isolated"})
    assert isolated.get_state("marker") == "isolated"
    await isolated.commit()

    later = Session(session_id=session_id, card=card)
    await later.pre_run()
    assert later.get_state("marker") == "earlier", "the isolated Session must not have saved its state"


@pytest.mark.asyncio
async def test_noop_checkpointer_does_no_storage_io():
    first, second = NoopCheckpointer(), NoopCheckpointer()
    session = Session(session_id="s-noop", checkpointer=first)
    inner = session._inner

    assert await first.pre_agent_execute(inner, {"query": "x"}) is None
    assert await first.post_agent_execute(inner) is None
    assert await first.interrupt_agent_execute(inner) is None
    assert await first.pre_agent_team_execute(inner, None) is None
    assert await first.post_agent_team_execute(inner) is None
    assert await first.pre_workflow_execute(inner, None) is None
    assert await first.post_workflow_execute(inner, None, None) is None
    assert await first.release("s-noop") is None
    assert await first.session_exists("s-noop") is False
    assert first.graph_store() is first.graph_store()
    assert first.graph_store() is not second.graph_store()


@pytest.mark.asyncio
async def test_agent_step_api_follows_a_delegating_wrapper():
    """A host wrapper must not silently turn step calls into no-ops."""
    delegate = StepSpyCheckpointer()
    session = Session(session_id="s-wrapped", checkpointer=DelegatingWrapper(delegate))

    await session.save_agent_step(1, "q", final=True)
    assert session.begin_agent_steps() == StepResume(iteration=2, query="q")
    assert session.peek_agent_step_resume() == StepResume(iteration=2, query="q")
    await session.end_agent_steps(interrupted=True)
    session.settle_agent_steps()

    assert delegate.calls == [
        ("save", 1, "q", True),
        "begin",
        "peek",
        ("end", True),
        "settle",
    ]


@pytest.mark.asyncio
async def test_agent_step_api_follows_nested_delegating_wrappers():
    """The delegate chain must be followed to its end, not one level only.

    Regression for hosts stacking two wrappers (e.g. metrics around context
    snapshots): the second layer left the step calls on the outer wrapper's
    inherited no-ops, silently dropping crash-resume checkpoints again.
    """
    delegate = StepSpyCheckpointer()
    session = Session(
        session_id="s-wrapped-2",
        checkpointer=DelegatingWrapper(DelegatingWrapper(delegate)),
    )

    await session.save_agent_step(1, "q", final=True)
    assert session.begin_agent_steps() == StepResume(iteration=2, query="q")
    await session.end_agent_steps(interrupted=False)
    session.settle_agent_steps()

    assert delegate.calls == [
        ("save", 1, "q", True),
        "begin",
        ("end", False),
        "settle",
    ]


class DuckTypedStepCheckpointer:
    """A real step-checkpointer that does NOT subclass Checkpointer."""

    def __init__(self):
        self.calls = []

    async def save_agent_step(self, session, iteration, query="", final=False):
        self.calls.append(("save", iteration, query, final))

    def begin_agent_steps(self, session):
        self.calls.append("begin")
        return StepResume(iteration=2, query="q")


@pytest.mark.asyncio
async def test_agent_step_api_follows_duck_typed_delegate():
    """Delegates are followed by attribute, not by isinstance: hosts may
    plug a duck-typed checkpointer that does not subclass Checkpointer
    (regression: the isinstance guard stopped the walk and the calls fell
    back to the outer wrapper's inherited no-ops)."""
    delegate = DuckTypedStepCheckpointer()
    session = Session(session_id="s-duck", checkpointer=DelegatingWrapper(delegate))

    await session.save_agent_step(1, "q", final=True)
    assert session.begin_agent_steps() == StepResume(iteration=2, query="q")
    assert delegate.calls == [("save", 1, "q", True), "begin"]


@pytest.mark.asyncio
async def test_agent_step_api_survives_self_referencing_delegate():
    """A delegate cycle must terminate instead of hanging the walk."""
    wrapper = DelegatingWrapper(None)
    wrapper.delegate = wrapper
    session = Session(session_id="s-cycle", checkpointer=wrapper)

    session.begin_agent_steps()
    session.settle_agent_steps()
