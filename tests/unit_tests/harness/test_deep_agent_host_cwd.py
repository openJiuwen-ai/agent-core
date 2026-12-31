# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host directory bindings around DeepAgent calls and explicit delegation."""

import asyncio
from contextvars import Context
from dataclasses import replace
from pathlib import Path

import pytest

from openjiuwen.core.session.agent import Session
from openjiuwen.core.sys_operation import cwd
from openjiuwen.harness.tools.worktree.models import WorktreeSession
from openjiuwen.harness.tools.worktree.session import get_current_session, set_current_session
from tests.unit_tests.harness.test_deep_agent import FakeReactAgent, _agent_with_workspace


def _directories():
    return cwd.get_cwd(), cwd.get_original_cwd(), cwd.get_project_root(), cwd.get_workspace(), cwd.get_team_workspace()


@pytest.mark.asyncio
async def test_paused_task_loop_stream_restores_caller_on_handoff(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path.resolve()
    agent, _ = _agent_with_workspace(root / "agent")
    agent.configure(replace(agent.deep_config, enable_task_loop=True))
    caller, _ = _agent_with_workspace(root / "caller")
    await agent.ensure_initialized()
    await caller.ensure_initialized()
    caller_session = WorktreeSession(original_cwd=str(root), worktree_path=str(root / "topic"), worktree_name="topic")
    set_current_session(caller_session)
    caller_dirs = _directories()
    stream_dir = str(root / "stream")
    cleanup = []

    async def produce(ctx, session):
        cwd.set_cwd(stream_dir)
        try:
            yield {"chunk": 1}
        finally:
            cleanup.append((cwd.get_cwd(), get_current_session()))

    async def retry(ctx, session):
        assert cleanup == [(stream_dir, None)]
        assert cwd.get_cwd() == str(root / "agent" / "work")
        assert get_current_session() is None
        cwd.set_cwd(str(root / "retry"))
        return {"output": "done"}

    monkeypatch.setattr(agent, "_run_task_loop_stream", produce)
    monkeypatch.setattr(agent, "_run_task_loop_invoke", retry)
    stream = agent.stream("first", Session(session_id="first"))
    assert await anext(stream) == {"chunk": 1}
    assert _directories() == caller_dirs
    assert get_current_session() is caller_session
    assert await agent.invoke("retry", Session(session_id="retry")) == {"output": "done"}
    assert _directories() == caller_dirs
    assert get_current_session() is caller_session
    assert await anext(stream, None) is None
    assert not agent.is_invoke_active


@pytest.mark.asyncio
@pytest.mark.parametrize("child_exit", ["return", "error", "stream_close"])
async def test_host_bound_parent_recovers_after_delegation(tmp_path: Path, monkeypatch, child_exit: str):
    root = tmp_path.resolve()
    parent, _ = _agent_with_workspace(root / "parent")
    child, _ = _agent_with_workspace(root / "child")
    parent.configure(replace(parent.deep_config, subagents=[child]))
    await parent.ensure_initialized()

    topic = str(root / "topic")
    cwd.init_cwd(topic, str(root), workspace=str(root / "workspace"), team_workspace=str(root / "team"))
    host = _directories()
    session = WorktreeSession(original_cwd=str(root), worktree_path=topic, worktree_name="topic")
    set_current_session(session)
    child_contexts = []

    async def run_child(*args, **kwargs):
        child_contexts.append((_directories(), get_current_session()))
        if child_exit == "error":
            raise ValueError("child failed")
        return {"output": "done"}

    async def stream_child(*args, **kwargs):
        try:
            yield await run_child()
        finally:
            child_contexts.append((_directories(), get_current_session()))

    async def delegate(*args, **kwargs):
        assert _directories() == host
        assert get_current_session() is session
        delegated = parent.create_subagent("child", "nested-turn")
        if child_exit == "error":
            with pytest.raises(ValueError, match="child failed"):
                await delegated.invoke("child turn")
        elif child_exit == "stream_close":
            stream = delegated.stream("child turn")
            try:
                assert await anext(stream) == {"output": "done"}
                assert _directories() == host
                assert get_current_session() is session
            finally:
                await stream.aclose()
        else:
            await delegated.invoke("child turn")
        assert _directories() == host
        assert get_current_session() is session
        return {"output": "done"}

    monkeypatch.setattr(parent, "_run_single_round_invoke", delegate)
    monkeypatch.setattr(child, "_run_single_round_invoke", run_child)
    monkeypatch.setattr(child, "_run_single_round_stream", stream_child)
    await parent.invoke("host turn")

    child_dirs = (topic, topic, topic, str(root / "child"), str(root / "child" / "team"))
    assert child_contexts == [(child_dirs, None)] * (2 if child_exit == "stream_close" else 1)
    assert _directories() == host
    assert get_current_session() is session


@pytest.mark.asyncio
async def test_partial_host_binding_recovers_after_warm_turn(tmp_path: Path):
    root = tmp_path.resolve()
    agent, probe = _agent_with_workspace(root)
    await agent.ensure_initialized()
    host_workspace = str(root / "host")

    async def run_host_turn():
        cwd.set_workspace(host_workspace)
        host = _directories()
        await agent.invoke("use the host workspace")
        assert _directories() == host

    await asyncio.create_task(run_host_turn(), context=Context())
    assert probe.observed == [(host_workspace, str(root / "project"), str(root / "work"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_reading_workspace_before_a_turn_does_not_seed_it(tmp_path: Path, warm: bool) -> None:
    root = tmp_path.resolve()
    agent, _ = _agent_with_workspace(root)
    if warm:
        await agent.ensure_initialized()

    async def turn():
        assert cwd.get_workspace() is None
        await agent.invoke("run")
        assert cwd.get_workspace() == str(root)

    await asyncio.create_task(turn(), context=Context())


@pytest.mark.asyncio
async def test_injected_initialized_agent_restores_first_host_binding(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path.resolve()
    agent, _ = _agent_with_workspace(root)
    agent.set_react_agent(FakeReactAgent(), initialized=True)
    cwd.init_cwd(str(root), workspace=str(root / "host"))

    async def run(*args, **kwargs):
        assert cwd.get_workspace() == str(root / "host")
        cwd.set_workspace(str(root / "agent-turn"))
        return {"output": "done"}

    monkeypatch.setattr(agent, "_run_single_round_invoke", run)
    await agent.invoke("run")
    assert cwd.get_workspace() == str(root / "host")


@pytest.mark.asyncio
async def test_direct_nested_agent_cannot_change_parent_scoped_directories_or_session(tmp_path: Path, monkeypatch):
    root = tmp_path.resolve()
    parent, _ = _agent_with_workspace(root / "parent")
    other, _ = _agent_with_workspace(root / "other")
    await other.ensure_initialized()
    await parent.ensure_initialized()
    cwd.init_cwd(str(root), workspace=str(root / "host-workspace"))
    host_session = WorktreeSession(original_cwd=str(root), worktree_path=str(root / "topic"), worktree_name="topic")
    set_current_session(host_session)
    other_sessions = []

    async def run_other(*args, **kwargs):
        other_sessions.append((cwd.get_workspace(), get_current_session()))
        cwd.set_workspace(str(root / "other-turn"))
        set_current_session(None)
        return {"output": "done"}

    async def run_parent(ctx, *args, **kwargs):
        if ctx.inputs.query == "resume parent":
            assert cwd.get_cwd() == str(root / "temporary")
            assert get_current_session() is host_session
            return {"output": "resumed"}
        await other.invoke("use configured workspace")
        assert cwd.get_workspace() == str(root / "host-workspace")
        with cwd.scoped_cwd(root / "temporary", workspace=root / "temporary-workspace"):
            before = _directories()
            await parent.invoke("resume parent")
            await other.invoke("run other")
            assert _directories() == before
            assert get_current_session() is host_session
        return {"output": "done"}

    monkeypatch.setattr(parent, "_run_single_round_invoke", run_parent)
    monkeypatch.setattr(other, "_run_single_round_invoke", run_other)
    await parent.invoke("outer")
    assert other_sessions == [(str(root / "other"), None), (str(root / "temporary-workspace"), None)]
    assert cwd.get_workspace() == str(root / "host-workspace")
    assert get_current_session() is host_session
