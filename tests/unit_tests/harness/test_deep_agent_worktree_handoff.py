# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A managed worktree can be offered across multiple nested agent calls."""

from pathlib import Path

import pytest

from openjiuwen.core.sys_operation import cwd
from openjiuwen.harness.tools.worktree.models import WorktreeSession
from openjiuwen.harness.tools.worktree.session import get_current_session, set_current_session
from tests.unit_tests.harness.test_deep_agent import _agent_with_workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned_leaf", [False, True], ids=["shared-project", "pinned-leaf"])
async def test_nested_worktree_handoff_across_three_agents(tmp_path: Path, monkeypatch, pinned_leaf: bool) -> None:
    root = tmp_path.resolve()
    project = root / "project"
    tree = project / "topic"
    active_dir = str(tree / "src")
    leaf_dir = project / "release" if pinned_leaf else project
    caller, _ = _agent_with_workspace(root / "caller", working_dir=project, project=project)
    middle, _ = _agent_with_workspace(root / "middle", working_dir=project, project=project)
    leaf, _ = _agent_with_workspace(root / "leaf", working_dir=leaf_dir, project=project)
    await leaf.ensure_initialized()
    await middle.ensure_initialized()
    await caller.ensure_initialized()
    session = WorktreeSession(original_cwd=str(project), worktree_path=str(tree), worktree_name="topic")

    async def call_middle(*args, **kwargs):
        set_current_session(session)
        cwd.set_original_cwd(str(tree))
        cwd.set_cwd(active_dir)
        observed = await middle.invoke("forward")
        assert get_current_session() is session
        assert cwd.get_cwd() == active_dir
        return observed

    async def call_leaf(*args, **kwargs):
        assert get_current_session() is None
        assert cwd.get_cwd() == active_dir
        observed = await leaf.invoke("observe")
        assert get_current_session() is None
        assert cwd.get_workspace() == str(root / "middle")
        return observed

    async def observe(*args, **kwargs):
        assert get_current_session() is None
        return {"workspace": cwd.get_workspace(), "cwd": cwd.get_cwd(), "original_cwd": cwd.get_original_cwd()}

    monkeypatch.setattr(caller, "_run_single_round_invoke", call_middle)
    monkeypatch.setattr(middle, "_run_single_round_invoke", call_leaf)
    monkeypatch.setattr(leaf, "_run_single_round_invoke", observe)
    assert await caller.invoke("start") == {
        "workspace": str(root / "leaf"),
        "cwd": str(leaf_dir) if pinned_leaf else active_dir,
        "original_cwd": str(leaf_dir) if pinned_leaf else str(tree),
    }
