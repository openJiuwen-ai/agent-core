# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""USER_REQUEST.md persistence for team execution quality (C0)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.prompts.messages import build_team_info_text
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.user_request import (
    USER_REQUEST_FILENAME,
    user_request_path,
    write_user_request,
)


def test_write_user_request_creates_file_with_front_matter(tmp_path: Path):
    path = write_user_request(tmp_path, "Deliver scores.csv under /root/out")
    assert path is not None
    text = Path(path).read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "source: pending_user_query" in text
    assert "role: acceptance-baseline" in text
    assert "Deliver scores.csv under /root/out" in text
    assert Path(path).name == USER_REQUEST_FILENAME


def test_write_user_request_idempotent_for_same_body(tmp_path: Path):
    first = write_user_request(tmp_path, "same request")
    second = write_user_request(tmp_path, "same request")
    assert first == second
    body_count = Path(first).read_text(encoding="utf-8").count("same request")
    assert body_count == 1


def test_write_user_request_appends_follow_up(tmp_path: Path):
    write_user_request(tmp_path, "original requirement")
    path = write_user_request(tmp_path, "also write report.md")
    text = Path(path).read_text(encoding="utf-8")
    assert "original requirement" in text
    assert "## Follow-up" in text
    assert "also write report.md" in text


def test_write_user_request_substring_confirmation_appends(tmp_path: Path):
    """Short confirmations that are substrings of the baseline must not be skipped."""
    write_user_request(tmp_path, "可以按上面的方案交付，输出面积平方米。")
    path = write_user_request(tmp_path, "可以")
    text = Path(path).read_text(encoding="utf-8")
    assert text.count("可以") >= 2
    assert "## Follow-up" in text
    assert text.rstrip().endswith("可以")


def test_write_user_request_skips_exact_prior_segment(tmp_path: Path):
    """Re-sending the original body after a Follow-up must not inflate the file."""
    write_user_request(tmp_path, "original requirement")
    write_user_request(tmp_path, "also write report.md")
    before = user_request_path(tmp_path).read_text(encoding="utf-8")
    write_user_request(tmp_path, "original requirement")
    after = user_request_path(tmp_path).read_text(encoding="utf-8")
    assert before == after
    assert after.count("original requirement") == 1


def test_write_user_request_strips_collaboration_sop(tmp_path: Path):
    """Swarm SOP markers are not the user's words, including later Follow-ups."""
    query = (
        "[Team collaboration SOP]\n"
        "立刻 update_task(reviewer=[contract-verifier])\n"
        "没有验收角色就拉 contract-verifier\n"
        "[/Team collaboration SOP]\n\n"
        "把结果写到 /data/out.csv\n"
    )
    path = write_user_request(tmp_path, query)
    assert path is not None
    text = Path(path).read_text(encoding="utf-8")
    assert "contract-verifier" not in text
    assert "update_task" not in text
    assert "/data/out.csv" in text

    follow = (
        "[Team collaboration SOP]\n"
        "update_task(reviewer=[contract-verifier])\n"
        "[/Team collaboration SOP]\n"
        "补一列金额\n"
    )
    write_user_request(tmp_path, follow)
    text = Path(path).read_text(encoding="utf-8")
    assert "contract-verifier" not in text
    assert "update_task" not in text
    assert "补一列金额" in text
    assert "Follow-up" in text


def test_write_user_request_skips_empty(tmp_path: Path):
    assert write_user_request(tmp_path, "  ") is None
    assert write_user_request(None, "hello") is None
    assert not user_request_path(tmp_path).exists()


def test_team_info_mentions_user_request_when_present(tmp_path: Path):
    write_user_request(tmp_path, "baseline text")
    body = build_team_info_text(
        team_info={"team_name": "t1", "display_name": "Team", "desc": "goal"},
        team_workspace_path=str(tmp_path),
        language="cn",
    )
    assert body is not None
    assert "不要 read_file" in body
    assert "送审消息带正文" in body
    assert str(user_request_path(tmp_path)) in body
    # No unlabeled redundant sub-bullet under the labeled path line.
    assert f"  - `{USER_REQUEST_FILENAME}`" not in body


@pytest.mark.asyncio
async def test_maybe_persist_user_request_locks_and_auto_commits(tmp_path: Path):
    """Leader persist path must go through workspace lock + auto_commit."""
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    ws = SimpleNamespace(
        workspace_path=str(tmp_path),
        acquire_lock=AsyncMock(return_value=True),
        release_lock=AsyncMock(return_value=True),
        auto_commit=AsyncMock(return_value="deadbeef"),
    )
    agent = TeamAgent(AgentCard(id="leader-1", name="leader", description="test"))
    agent._configurator.workspace_manager = ws
    # Unconfigured TeamAgent defaults role to LEADER and member_name to None
    # (persist path falls back to "leader").
    assert agent.role == TeamRole.LEADER

    await agent._maybe_persist_user_request("ship scores.csv")

    assert user_request_path(tmp_path).is_file()
    ws.acquire_lock.assert_awaited_once_with(USER_REQUEST_FILENAME, "leader", "leader")
    ws.auto_commit.assert_awaited_once_with(USER_REQUEST_FILENAME, "leader")
    ws.release_lock.assert_awaited_once_with(USER_REQUEST_FILENAME, "leader")


def _wire_fast_round(agent) -> None:
    """Stub coordination so invoke/stream exit right after USER_REQUEST persist."""
    import asyncio

    async def _end_round(*_a, **_k):
        await agent._stream_controller.stream_queue.put(None)

    agent._coordination.start = AsyncMock()
    agent._coordination.enqueue_user_input = AsyncMock()
    agent._coordination.enqueue_initial_mailbox_poll = AsyncMock()
    agent._coordination.enqueue_initial_task_poll = AsyncMock(side_effect=_end_round)
    agent._coordination.finalize_round = AsyncMock()
    agent._initial_leader_route_payloads = lambda _q: None  # type: ignore[method-assign]
    # Fresh queue each entry (invoke/stream also assign one).
    agent._stream_controller.stream_queue = asyncio.Queue()


@pytest.mark.asyncio
async def test_invoke_persists_user_request(tmp_path: Path):
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    ws = SimpleNamespace(
        workspace_path=str(tmp_path),
        acquire_lock=AsyncMock(return_value=True),
        release_lock=AsyncMock(return_value=True),
        auto_commit=AsyncMock(return_value="deadbeef"),
    )
    agent = TeamAgent(AgentCard(id="leader-1", name="leader", description="test"))
    agent._configurator.workspace_manager = ws
    _wire_fast_round(agent)

    await agent.invoke({"query": "Deliver scores.csv under /root/out"})

    path = user_request_path(tmp_path)
    assert path.is_file()
    assert "Deliver scores.csv under /root/out" in path.read_text(encoding="utf-8")
    ws.auto_commit.assert_awaited()


@pytest.mark.asyncio
async def test_stream_persists_user_request(tmp_path: Path):
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    ws = SimpleNamespace(
        workspace_path=str(tmp_path),
        acquire_lock=AsyncMock(return_value=True),
        release_lock=AsyncMock(return_value=True),
        auto_commit=AsyncMock(return_value="deadbeef"),
    )
    agent = TeamAgent(AgentCard(id="leader-1", name="leader", description="test"))
    agent._configurator.workspace_manager = ws
    _wire_fast_round(agent)

    chunks = [c async for c in agent.stream({"query": "also write report.md"})]
    assert chunks == []
    path = user_request_path(tmp_path)
    assert path.is_file()
    assert "also write report.md" in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_invoke_skips_user_request_when_query_empty(tmp_path: Path):
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    ws = SimpleNamespace(
        workspace_path=str(tmp_path),
        acquire_lock=AsyncMock(return_value=True),
        release_lock=AsyncMock(return_value=True),
        auto_commit=AsyncMock(return_value="deadbeef"),
    )
    agent = TeamAgent(AgentCard(id="leader-1", name="leader", description="test"))
    agent._configurator.workspace_manager = ws
    _wire_fast_round(agent)

    await agent.invoke({"query": "   "})

    assert not user_request_path(tmp_path).exists()
    ws.auto_commit.assert_not_awaited()
