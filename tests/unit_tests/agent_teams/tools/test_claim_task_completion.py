# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the autonomous claim_task completion text and upstream view (F_120).

Also covers the unblocked-dependents facts carried on the completion result:
the completer's own TASK_UNBLOCKED events are dropped by the kernel
self-filter, so the tool text is the only channel that reaches it."""

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from openjiuwen.agent_teams.context import reset_session_id, set_session_id
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.schema.status import MemberMode, TaskStatus
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.tools.database import DatabaseConfig, DatabaseType, TeamDatabase
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.agent_teams.tools.tool_task import ClaimTaskTool, ViewTaskToolV2
from openjiuwen.core.single_agent import AgentCard

TEAM_NAME = "claim_team"
MEMBER = "dev-1"
UPSTREAM_MEMBER = "dev-2"


@pytest_asyncio.fixture
async def db():
    token = set_session_id("claim_session")
    database = TeamDatabase(DatabaseConfig(db_type=DatabaseType.SQLITE, connection_string=":memory:"))
    try:
        await database.initialize()
        await database.team.create_team(team_name=TEAM_NAME, display_name="Claim Team", leader_member_name="leader1")
        for name in (MEMBER, UPSTREAM_MEMBER):
            await database.member.create_member(
                member_name=name,
                team_name=TEAM_NAME,
                display_name=name,
                agent_card=AgentCard().model_dump_json(),
                status="READY",
                mode=MemberMode.BUILD_MODE.value,
            )
        yield database
    finally:
        reset_session_id(token)
        await database.close()


def _manager(db, member_name: str) -> TeamTaskManager:
    return TeamTaskManager(team_name=TEAM_NAME, member_name=member_name, db=db, messager=AsyncMock(spec=Messager))


@pytest.mark.asyncio
@pytest.mark.level0
async def test_complete_writes_summary_and_note(db):
    manager = _manager(db, MEMBER)
    task = await manager.add(title="T", content="c")
    tool = ClaimTaskTool(manager, make_translator("en"))
    assert (await tool.invoke({"task_id": task.task_id, "status": "claimed"})).success

    result = await tool.invoke(
        {"task_id": task.task_id, "status": "completed", "summary": "report at out/r.md", "note": "detail"},
    )

    assert result.success
    row = await manager.get(task.task_id)
    assert row.status == TaskStatus.COMPLETED.value
    assert (row.summary, row.note) == ("report at out/r.md", "detail")


@pytest.mark.asyncio
@pytest.mark.level1
async def test_claim_ignores_completion_fields_with_a_hint(db):
    manager = _manager(db, MEMBER)
    task = await manager.add(title="T", content="c")
    tool = ClaimTaskTool(manager, make_translator("en"))

    result = await tool.invoke({"task_id": task.task_id, "status": "claimed", "summary": "too early"})

    assert result.success
    assert (await manager.get(task.task_id)).summary is None
    assert "only take effect with status=completed" in tool.render_for_llm(result)


@pytest.mark.asyncio
@pytest.mark.level0
async def test_claim_lists_direct_upstream_summaries(db):
    leader = _manager(db, MEMBER)
    assert (
        await leader.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root"),
                TaskGraphSpec(title="draft", content="c", task_id="up", depends_on=("root",)),
                TaskGraphSpec(title="collect", content="c", task_id="down", depends_on=("up",)),
            ]
        )
    ).ok
    upstream_dev = _manager(db, UPSTREAM_MEMBER)
    for task_id, summary in (("root", "root summary"), ("up", "draft at /abs/up.md")):
        assert await upstream_dev.claim(task_id)
        assert (await upstream_dev.complete(task_id, summary=summary, note="long detail")).ok
    tool = ClaimTaskTool(_manager(db, MEMBER), make_translator("en"))

    result = await tool.invoke({"task_id": "down", "status": "claimed"})
    text = tool.render_for_llm(result)

    assert result.success
    assert "Upstream deliveries (this task's direct dependencies):" in text
    assert f"- up · draft · {UPSTREAM_MEMBER} · draft at /abs/up.md" in text
    # Only the direct dependency, never the upstream's own upstream.
    assert "root summary" not in text
    assert "long detail" not in text
    assert "view_task(action='note', task_id=...)" in text


@pytest.mark.asyncio
@pytest.mark.level1
async def test_claim_without_upstream_adds_no_section(db):
    manager = _manager(db, MEMBER)
    task = await manager.add(title="T", content="c")
    tool = ClaimTaskTool(manager, make_translator("en"))

    text = tool.render_for_llm(await tool.invoke({"task_id": task.task_id, "status": "claimed"}))

    assert "Upstream deliveries" not in text


@pytest.mark.level1
def test_claim_schema_declares_summary_and_note(db):
    tool = ClaimTaskTool(_manager(db, MEMBER), make_translator("cn"))

    properties = tool.card.input_params["properties"]

    assert {"summary", "note"} <= set(properties)
    assert tool.card.input_params["required"] == ["task_id", "status"]


@pytest.mark.asyncio
@pytest.mark.level0
async def test_complete_lists_unblocked_dependents(db):
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root", assignee=MEMBER),
                TaskGraphSpec(title="collect", content="c", task_id="down", depends_on=("root",)),
            ]
        )
    ).ok
    tool = ClaimTaskTool(manager, make_translator("en"))
    assert (await tool.invoke({"task_id": "root", "status": "claimed"})).success

    result = await tool.invoke({"task_id": "root", "status": "completed", "summary": "root done"})
    text = tool.render_for_llm(result)

    assert result.success
    assert "This completion unblocked the following tasks (ready to start or claim):" in text
    assert "- down · collect · unassigned (claimable)" in text
    assert "Task completed. Call view_task now to find your next available task." in text


@pytest.mark.asyncio
@pytest.mark.level1
async def test_complete_lists_unblocked_dependents_assigned_to_self(db):
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root", assignee=MEMBER),
                TaskGraphSpec(title="collect", content="c", task_id="down", depends_on=("root",), assignee=MEMBER),
            ]
        )
    ).ok
    tool = ClaimTaskTool(manager, make_translator("cn"))
    assert (await tool.invoke({"task_id": "root", "status": "claimed"})).success

    result = await tool.invoke({"task_id": "root", "status": "completed", "summary": "root done"})
    text = tool.render_for_llm(result)

    assert result.success
    assert "本次完成解锁了以下任务" in text
    assert f"- down · collect · {MEMBER}" in text


@pytest.mark.asyncio
@pytest.mark.level1
async def test_complete_without_unblocked_keeps_plain_guidance(db):
    manager = _manager(db, MEMBER)
    task = await manager.add(title="T", content="c")
    tool = ClaimTaskTool(manager, make_translator("en"))
    assert (await tool.invoke({"task_id": task.task_id, "status": "claimed"})).success

    result = await tool.invoke({"task_id": task.task_id, "status": "completed", "summary": "s"})
    text = tool.render_for_llm(result)

    assert result.success
    assert "unblocked" not in text
    assert "Task completed. Call view_task now to find your next available task." in text


@pytest.mark.asyncio
@pytest.mark.level1
async def test_view_task_get_lists_upstream_deliveries(db):
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="draft", content="c", task_id="up"),
                TaskGraphSpec(title="collect", content="c", task_id="down", depends_on=("up",)),
            ]
        )
    ).ok
    upstream_dev = _manager(db, UPSTREAM_MEMBER)
    assert await upstream_dev.claim("up")
    assert (await upstream_dev.complete("up", summary="draft at /abs/up.md")).ok
    view = ViewTaskToolV2(manager, make_translator("en"))

    text = view.render_for_llm(await view.invoke({"action": "get", "task_id": "down"}))

    assert "Upstream deliveries:" in text
    assert f"- up · draft · {UPSTREAM_MEMBER} · draft at /abs/up.md" in text


@pytest.mark.asyncio
@pytest.mark.level0
async def test_complete_notifies_self_unblocked_listener(db):
    """A completion that unblocks a task assigned to the completer fires the direct notice."""
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root", assignee=MEMBER),
                TaskGraphSpec(title="collect", content="c", task_id="down", depends_on=("root",), assignee=MEMBER),
            ]
        )
    ).ok
    noticed: list[list] = []

    async def listener(tasks: list) -> None:
        noticed.append(tasks)

    manager.set_self_unblocked_listener(listener)
    assert await manager.claim("root")

    assert (await manager.complete("root", summary="root done")).ok

    assert len(noticed) == 1
    assert [row.task_id for row in noticed[0]] == ["down"]
    assert noticed[0][0].status == TaskStatus.PENDING.value


@pytest.mark.asyncio
@pytest.mark.level1
async def test_complete_skips_listener_for_foreign_or_unassigned_unblocked(db):
    """Tasks unblocked for someone else (or nobody) never fire the self notice."""
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root", assignee=MEMBER),
                TaskGraphSpec(title="peer", content="c", task_id="peer", depends_on=("root",), assignee=UPSTREAM_MEMBER),
                TaskGraphSpec(title="pool", content="c", task_id="pool", depends_on=("root",)),
            ]
        )
    ).ok
    noticed: list[list] = []

    async def listener(tasks: list) -> None:
        noticed.append(tasks)

    manager.set_self_unblocked_listener(listener)
    assert await manager.claim("root")

    assert (await manager.complete("root", summary="root done")).ok

    assert noticed == []


@pytest.mark.asyncio
@pytest.mark.level1
async def test_complete_survives_self_unblocked_listener_error(db):
    """A failing listener is logged, never propagated: completion still succeeds."""
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root", assignee=MEMBER),
                TaskGraphSpec(title="collect", content="c", task_id="down", depends_on=("root",), assignee=MEMBER),
            ]
        )
    ).ok

    async def listener(tasks: list) -> None:
        raise RuntimeError("listener boom")

    manager.set_self_unblocked_listener(listener)
    assert await manager.claim("root")

    result = await manager.complete("root", summary="root done")

    assert result.ok
    assert (await manager.get("root")).status == TaskStatus.COMPLETED.value
    assert (await manager.get("down")).status == TaskStatus.PENDING.value


@pytest.mark.level1
def test_self_unblocked_notice_i18n_and_render():
    """The direct-notice body names the task and tells the member to claim it.

    The wording is source-neutral on purpose: the notice also fires on the
    verify-pass path, where the receiver is the reviewer, not the completer,
    so an attribution like "a task you just completed" would be false.
    """
    from openjiuwen.agent_teams.i18n import t
    from openjiuwen.agent_teams.inbound_render import render_event

    lines = "- down · collect"
    body_cn = t("dispatcher.task_unblocked_to_self", language="cn", tasks=lines)
    assert "[任务解锁]" in body_cn
    assert "已解除全部依赖" in body_cn
    assert "- down · collect" in body_cn
    assert "claim_task" in body_cn
    assert "你刚完成" not in body_cn

    body_en = t("dispatcher.task_unblocked_to_self", language="en", tasks=lines)
    assert "[Task Unblocked]" in body_en
    assert "dependencies" in body_en
    assert "claim_task" in body_en
    assert "you just completed" not in body_en

    event_xml = render_event(kind="task-unblocked", body=body_en)
    assert '<team-event kind="task-unblocked">' in event_xml


@pytest.mark.asyncio
@pytest.mark.level1
async def test_self_unblocked_notice_skips_tasks_that_moved_on(db):
    """A task cancelled between unblock and notice is dropped.

    The snapshot list is re-fetched before rendering: a task that is no
    longer PENDING-and-mine would deliver a stale "go claim" instruction
    and cost the member a wasted confirmation round. Cancellation is the
    reproducible variant of "moved on" — a blocked dependent can be
    cancelled while its blocker is still in flight.
    """
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(title="root", content="c", task_id="root", assignee=MEMBER),
                TaskGraphSpec(title="gone", content="c", task_id="gone", depends_on=("root",), assignee=MEMBER),
                TaskGraphSpec(title="kept", content="c", task_id="kept", depends_on=("root",), assignee=MEMBER),
            ]
        )
    ).ok
    noticed: list[list] = []

    async def listener(tasks: list) -> None:
        noticed.append(tasks)

    manager.set_self_unblocked_listener(listener)
    assert await manager.claim("root")
    # Cancel one dependent while it is still blocked: on unlock the
    # snapshot list contains it, but the re-fetch must drop it — only the
    # surviving task reaches the listener.
    cancelled = await manager.cancel("gone")
    assert cancelled is not None

    assert (await manager.complete("root", summary="root done")).ok

    assert len(noticed) == 1
    assert [row.task_id for row in noticed[0]] == ["kept"]


@pytest.mark.asyncio
@pytest.mark.level1
async def test_claim_is_idempotent_for_own_completed_and_in_review_tasks(db):
    """Re-claiming a task I already finished succeeds silently, stating the fact.

    Late "go claim" instructions can arrive after the task is done; a
    success result carrying the task's real status lets the model learn the
    request was a duplicate instead of inferring it started work again.
    IN_REVIEW behaves the same (my submission is pending a verdict, not
    claimable again).
    """
    manager = _manager(db, MEMBER)
    task = await manager.add(title="T", content="c")
    assert await manager.claim(task.task_id)
    assert (await manager.complete(task.task_id, summary="done")).ok

    result = await manager.claim(task.task_id)

    assert result.ok
    assert (result.data or {}).get("already") is True
    assert (result.data or {}).get("assignee") == MEMBER
    assert (result.data or {}).get("status") == TaskStatus.COMPLETED.value
    assert (await manager.get(task.task_id)).status == TaskStatus.COMPLETED.value

    tool = ClaimTaskTool(manager, make_translator("en"))
    rendered = tool.render_for_llm(await tool.invoke({"task_id": task.task_id, "status": "claimed"}))

    assert f"already completed (assignee: {MEMBER})" in rendered
    assert "no action needed" in rendered
    assert "pending → in_progress" not in rendered


@pytest.mark.asyncio
@pytest.mark.level1
async def test_claim_is_idempotent_for_own_in_review_task(db):
    """A reviewer-carrying task behaves the same: my submission is pending a
    verdict, not claimable again — the idempotent success states it."""
    manager = _manager(db, MEMBER)
    assert (
        await manager.add_graph(
            [
                TaskGraphSpec(
                    title="gated",
                    content="c",
                    task_id="gated",
                    assignee=MEMBER,
                    reviewer=({"type": "verifier", "reviewer_id": "v1", "instruction": ""},),
                ),
            ]
        )
    ).ok
    assert await manager.claim("gated")

    assert (await manager.complete("gated", summary="done")).ok
    assert (await manager.get("gated")).status == TaskStatus.IN_REVIEW.value

    result = await manager.claim("gated")

    assert result.ok
    assert (result.data or {}).get("already") is True
    assert (result.data or {}).get("status") == TaskStatus.IN_REVIEW.value

    tool = ClaimTaskTool(manager, make_translator("en"))
    rendered = tool.render_for_llm(await tool.invoke({"task_id": "gated", "status": "claimed"}))

    assert "already submitted for review" in rendered
    assert "waiting for the verdict" in rendered
