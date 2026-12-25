# coding: utf-8
"""Tests for role policy markdown (leader_policy / teammate_policy templates)."""

from __future__ import annotations

import pytest

from openjiuwen.agent_teams.prompts import load_template
from openjiuwen.agent_teams.agent.agent_configurator import (
    _TEAM_WORKTREE_BASH_DENY_PATTERNS,
    _apply_team_worktree_shell_guard,
    _has_team_worktree_shell_guard,
)
from openjiuwen.agent_teams.rails.builtin_elements import SYS_OPERATION
from openjiuwen.agent_teams.schema.deep_agent_spec import RailSpec


def _leader_policy(language: str = "cn") -> str:
    return load_template("leader_policy", language).content


def _teammate_policy(language: str = "cn") -> str:
    return load_template("teammate_policy", language).content


@pytest.mark.level0
def test_leader_policy_mentions_key_responsibilities():
    policy = _leader_policy()
    assert "DAG" in policy
    assert "create_task" in policy


@pytest.mark.level1
def test_leader_policy_forbids_manual_worktree_creation():
    policy = _leader_policy("en")
    assert "do not run `git worktree add`" in policy
    assert "do not create `.worktrees/` under the project" in policy


@pytest.mark.level1
def test_teammate_policy_mentions_task_workflow():
    policy = _teammate_policy()
    assert "view_task" in policy


@pytest.mark.level1
def test_teammate_policy_forbids_manual_worktree_creation():
    policy = _teammate_policy("en")
    assert "Do not run `git worktree add`" in policy
    assert "do not create an extra review worktree" in policy


@pytest.mark.level1
def test_team_worktree_shell_guard_is_added_when_sys_operation_absent():
    rails = _apply_team_worktree_shell_guard([], enabled=True)

    assert _has_team_worktree_shell_guard(rails)
    sys_operation_rails = [rail for rail in rails if rail.type == SYS_OPERATION]
    assert len(sys_operation_rails) == 1
    assert sys_operation_rails[0].params["bash_deny_patterns"] == _TEAM_WORKTREE_BASH_DENY_PATTERNS


@pytest.mark.level1
def test_team_worktree_shell_guard_merges_existing_sys_operation():
    rails = _apply_team_worktree_shell_guard(
        [RailSpec(type=SYS_OPERATION, params={"bash_deny_patterns": ["existing"]})],
        enabled=True,
    )

    assert _has_team_worktree_shell_guard(rails)
    assert rails[0].params["bash_deny_patterns"][0] == "existing"


@pytest.mark.level1
@pytest.mark.parametrize("language", ["cn", "en"])
def test_leader_policy_omits_capability_gated_swarmflow_guidance(language):
    policy = _leader_policy(language)

    # Swarmflow guidance belongs exclusively to the gated tool description.
    # Keeping it in this always-present policy would advertise an unavailable
    # capability whenever the resolver/tool is disabled.
    assert "swarmflow" not in policy.lower()


@pytest.mark.level1
def test_teammate_policy_omits_leader_collaboration_boundary():
    policy = _teammate_policy("cn")

    # The routing boundary is a leader-only concern; it must not leak to teammates.
    assert "协作机制选择" not in policy
    assert "涌现式" not in policy
    assert "顺序接力" not in policy


@pytest.mark.level1
@pytest.mark.parametrize("language", ["cn", "en"])
def test_leader_policy_requires_blocking_user_decision_gate(language):
    policy = _leader_policy(language)

    # An unanswered question that changes scope / rows / schema / contract
    # must stop the leader: no "default X and proceed" dispatch.
    if language == "cn":
        assert "用户裁决闸" in policy
        assert "ask_user" in policy
        assert "默认 X" in policy
        assert "用户未回答时，相关实现任务一律不创建、不派发" in policy
        assert 'update_task(status="cancelled")' in policy
        assert "任务内容对齐用户原话" in policy
        assert "用户没规定时不要补成通过条件" in policy
        assert "USER_REQUEST.md" not in policy
        assert "验收规格路径" in policy
        assert "用户原话" in policy
        assert "验收标准" in policy
    else:
        assert "User-decision gate" in policy
        assert "ask_user" in policy
        assert "default to X" in policy
        assert "If the user does not answer, do not create or dispatch" in policy
        assert 'update_task(status="cancelled")' in policy
        assert "Align task content with the user's request" in policy
        assert "do not invent them as pass criteria" in policy
        assert "USER_REQUEST.md" not in policy
        assert "acceptance criteria" in policy
