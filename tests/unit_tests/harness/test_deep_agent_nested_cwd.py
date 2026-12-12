# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Directory ownership while one configured DeepAgent calls another."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.stream import BaseStreamMode, OutputSchema, TraceSchema
from openjiuwen.core.sys_operation import cwd
from openjiuwen.harness.schema.interaction import RoundWorkItem
from openjiuwen.harness.tools.worktree.models import WorktreeSession
from openjiuwen.harness.tools.worktree.rails import WorktreeRail
from openjiuwen.harness.tools.worktree.session import (
    get_current_session, get_default_worktree_name, set_current_session, set_default_worktree_name,
)
from tests.unit_tests.harness.test_deep_agent import _agent_with_workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["invoke", "run_one_round"])
async def test_nested_call_restores_caller_on_error(tmp_path: Path, monkeypatch, entry: str) -> None:
    root = tmp_path.resolve()
    child, _ = _agent_with_workspace(root / "child")
    caller, _ = _agent_with_workspace(root / "caller")
    await child.ensure_initialized()
    await caller.ensure_initialized()
    caller_session = WorktreeSession(original_cwd=str(root), worktree_path=str(root / "topic"), worktree_name="topic")
    set_current_session(caller_session)
    set_default_worktree_name("caller-name")

    async def fail(*args, **kwargs):
        assert cwd.get_workspace() == str(root / "child")
        assert get_current_session() is None
        assert get_default_worktree_name() is None
        set_default_worktree_name("child-name")
        raise ValueError("child failed")

    if entry == "invoke":
        monkeypatch.setattr(child, "_run_single_round_invoke", fail)
        with pytest.raises(ValueError, match="child failed"):
            await child.invoke("work")
    else:
        monkeypatch.setattr(child, "prepare_interaction_task_loop", fail)
        work = RoundWorkItem.user(request_id="request", inputs={"query": "work"})
        outcome = await child.run_one_round(work, "task", MagicMock(spec=Session))
        assert outcome.error_message == "child failed"

    assert cwd.get_workspace() == str(root / "caller")
    assert get_current_session() is caller_session
    assert get_default_worktree_name() == "caller-name"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_modes", [None, [BaseStreamMode.OUTPUT]], ids=["all-modes", "output-only"])
async def test_nested_stream_keeps_caller_and_producer_directories_across_yields(
    tmp_path: Path, monkeypatch, stream_modes: list[BaseStreamMode] | None,
) -> None:
    root = tmp_path.resolve()
    child, _ = _agent_with_workspace(root / "child")
    caller, _ = _agent_with_workspace(root / "caller")
    await child.ensure_initialized()
    await caller.ensure_initialized()
    child_directory = str(root / "child" / "active")
    caller_directory = str(root / "caller" / "active")
    caller_session = WorktreeSession(original_cwd=str(root), worktree_path=caller_directory, worktree_name="topic")
    set_current_session(caller_session)
    set_default_worktree_name("caller-name")
    cleanup = []
    first = OutputSchema(type="progress", index=0, payload="first")
    trace = TraceSchema(type="progress", payload="trace")
    second = OutputSchema(type="progress", index=1, payload="second")

    async def produce(ctx, *args, **kwargs):
        try:
            assert cwd.get_workspace() == str(root / "child")
            assert get_current_session() is None
            assert get_default_worktree_name() is None
            # A recipient without a stored worktree clears its own holder.
            await WorktreeRail().before_invoke(ctx)
            set_default_worktree_name("child-name")
            cwd.set_cwd(child_directory)
            yield first
            assert cwd.get_cwd() == child_directory
            assert get_default_worktree_name() == "child-name"
            yield trace
            assert cwd.get_cwd() == child_directory
            assert get_default_worktree_name() == "child-name"
            yield second
        finally:
            cleanup.append((cwd.get_workspace(), cwd.get_cwd(), get_default_worktree_name()))

    monkeypatch.setattr(child, "_run_single_round_stream", produce)
    stream = child.stream("work", stream_modes=stream_modes)
    try:
        assert await anext(stream) == first
        assert cwd.get_workspace() == str(root / "caller")
        assert get_current_session() is caller_session
        assert get_default_worktree_name() == "caller-name"
        cwd.set_cwd(caller_directory)
        if stream_modes is None:
            assert await anext(stream) == trace
            assert cwd.get_cwd() == caller_directory
        assert await anext(stream) == second
        assert cwd.get_cwd() == caller_directory
    finally:
        await stream.aclose()

    assert cleanup == [(str(root / "child"), child_directory, "child-name")]
    assert cwd.get_cwd() == caller_directory
    assert get_current_session() is caller_session
    assert get_default_worktree_name() == "caller-name"
