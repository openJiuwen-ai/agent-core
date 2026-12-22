# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for shared file handoffs from the project directory."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.team_workspace import TeamWorkspaceConfig, TeamWorkspaceManager, WorkspaceMetaTool, access
from openjiuwen.agent_teams.team_workspace.models import WorkspaceMode
from openjiuwen.agent_teams.team_workspace.rails import TeamWorkspaceRail
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ToolCallInputs, tool_call_skipped
from openjiuwen.core.sys_operation import OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation.cwd import init_cwd
from openjiuwen.harness.tools.filesystem import ReadFileTool, WriteFileTool


def _context(tool_name, **arguments):
    call = ToolCall(id="call", name=tool_name, type="function", arguments=json.dumps(arguments))
    inputs = ToolCallInputs(tool_call=call, tool_name=tool_name, tool_args=call.arguments)
    return AgentCallbackContext(agent=None, inputs=inputs)


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "handoff_path",
    [
        "absolute",
        "native-alias",
        ".team/alpha/report.md",
        r".team\report.md",
    ],
)
async def test_shared_handoff_from_project_cwd(tmp_path, handoff_path, monkeypatch):
    project = tmp_path / "project"
    shared = tmp_path / "physical shared data" / "team-workspace"
    project.mkdir()
    shared.mkdir(parents=True)
    init_cwd(str(project))
    publish_event = AsyncMock()
    workspace = TeamWorkspaceManager(
        config=TeamWorkspaceConfig(),
        workspace_path=str(shared),
        team_name="alpha",
        publish_event=publish_event,
    )
    auto_commit = AsyncMock()
    monkeypatch.setattr(workspace, "auto_commit", auto_commit)
    author = TeamWorkspaceRail(workspace, "author")
    reader = TeamWorkspaceRail(workspace, "reader")
    operation = SysOperation(SysOperationCard(id="shared-path-test", mode=OperationMode.LOCAL))
    file_path = shared / "report.md"

    write = _context("write_file", file_path=str(file_path), content="handoff contract")
    await author.before_tool_call(write)
    write.inputs.tool_result = await WriteFileTool(operation).invoke(json.loads(write.inputs.tool_args))
    assert write.inputs.tool_result.success, write.inputs.tool_result.error
    await author.after_tool_call(write)

    if handoff_path == "native-alias":
        monkeypatch.setattr(access, "_alias_root", lambda: tmp_path / "a")
        alias = access.team_workspace_access_path(str(shared))
        assert alias != str(shared)
        handoff_path = str(Path(alias) / "report.md")
    elif handoff_path == "absolute":
        handoff_path = str(file_path)
    read = _context("read_file", file_path=handoff_path)
    await reader.before_tool_call(read)
    result = await ReadFileTool(operation).invoke(json.loads(read.inputs.tool_args))

    assert result.success, result.error
    assert "handoff contract" in result.data["content"]
    assert not (project / ".team").exists()
    auto_commit.assert_awaited_once_with("report.md", "author")
    publish_event.assert_awaited_once()
    event_name, event = publish_event.await_args.args
    assert event_name == TeamEvent.WORKSPACE_ARTIFACT_UPDATED
    assert event.artifact_path == "report.md"


@pytest.mark.asyncio
async def test_legacy_hub_path_uses_flat_member_mount(tmp_path):
    member = tmp_path / "member"
    shared = tmp_path / "team-workspace"
    shared.mkdir()
    manager = TeamWorkspaceManager(config=TeamWorkspaceConfig(), workspace_path=str(shared), team_name="alpha")
    manager.mount_into_workspace(str(member))
    init_cwd(str(member))
    rail = TeamWorkspaceRail(manager, "reader")
    call = _context("read_file", file_path=".team/alpha/report.md")

    await rail.before_tool_call(call)

    assert json.loads(call.inputs.tool_args)["file_path"] == str(shared.resolve() / "report.md")


@pytest.mark.asyncio
async def test_relative_project_team_directory_keeps_its_own_files(tmp_path):
    project = tmp_path / "project"
    (project / ".team").mkdir(parents=True)
    init_cwd(str(project))
    shared = tmp_path / "team-workspace"
    shared.mkdir()
    manager = TeamWorkspaceManager(config=TeamWorkspaceConfig(), workspace_path=str(shared), team_name="alpha")
    rail = TeamWorkspaceRail(manager, "reader")
    call = _context("read_file", file_path="./.team/report.md")
    await rail.before_tool_call(call)
    assert json.loads(call.inputs.tool_args)["file_path"] == "./.team/report.md"


@pytest.mark.asyncio
@pytest.mark.level0
async def test_workspace_policy_uses_correct_arguments_and_file_key(tmp_path, monkeypatch):
    shared = tmp_path / "team"
    other = tmp_path / "team-other"
    workspace = TeamWorkspaceManager(
        config=TeamWorkspaceConfig(),
        workspace_path=str(shared),
        team_name="alpha",
    )
    rail = TeamWorkspaceRail(workspace, "reader")

    assert await workspace.acquire_lock("report.md", "author", "Author")
    output_path = shared / "report.md"
    write = _context("write_file", file_path=str(output_path), content="blocked")
    operation = SysOperation(SysOperationCard(id="shared-lock-test", mode=OperationMode.LOCAL))
    tool = WriteFileTool(operation)
    abilities = AbilityManager(owner_id="shared-lock-test")
    abilities.add(tool.card)
    monkeypatch.setattr(Runner.resource_mgr, "get_tool", lambda **_: tool)
    auto_commit = AsyncMock()
    monkeypatch.setattr(workspace, "auto_commit", auto_commit)
    callbacks = AgentCallbackManager("shared-lock-test")
    agent = SimpleNamespace(agent_callback_manager=callbacks)
    await callbacks.register_rail(rail, agent)
    try:
        [(result, message)] = await abilities.execute(AgentCallbackContext(agent=agent), [write.inputs.tool_call], None)
    finally:
        await callbacks.unregister_rail(rail, agent)
    assert not result.success
    assert "locked by Author" in message.content
    assert not output_path.exists()
    auto_commit.assert_not_awaited()

    unrelated = _context("write_file", file_path=str(other / "report.md"))
    await rail.before_tool_call(unrelated)
    assert not tool_call_skipped(unrelated)

    pull = AsyncMock()
    monkeypatch.setattr(workspace, "pull", pull)
    workspace.mode = WorkspaceMode.DISTRIBUTED
    await rail.before_tool_call(_context("list_files", path=str(other)))
    pull.assert_not_awaited()
    await rail.before_tool_call(_context("list_files", path=str(shared)))
    pull.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize("lock_form", ["relative", "physical", "alias", "legacy"])
async def test_workspace_metadata_and_write_share_file_key(tmp_path, monkeypatch, lock_form):
    shared = tmp_path / "long storage directory" / "per-member data" / "team-workspace"
    shared.mkdir(parents=True)
    init_cwd(str(tmp_path))
    workspace = TeamWorkspaceManager(config=TeamWorkspaceConfig(), workspace_path=str(shared), team_name="alpha")
    monkeypatch.setattr(access, "_alias_root", lambda: tmp_path / "links")
    alias = Path(access.team_workspace_access_path(str(shared)))
    assert alias != shared
    rail = TeamWorkspaceRail(workspace, "reviewer")
    metadata = WorkspaceMetaTool(workspace, make_translator("en"))
    paths = {
        "relative": "./design/./report.md",
        "physical": str(shared / "design" / "report.md"),
        "alias": str(alias / "design" / "report.md"),
        "legacy": ".team/alpha/design/report.md",
    }

    lock = await metadata.invoke({"action": "lock", "path": paths[lock_form]}, member_name="author")
    assert lock.success
    locks = await metadata.invoke({"action": "locks"})
    assert [entry["file_path"] for entry in locks.data["locks"]] == ["design/report.md"]
    conflict = await metadata.invoke({"action": "lock", "path": paths["alias"]}, member_name="reviewer")
    assert not conflict.success
    write = _context("write_file", file_path=paths["alias" if lock_form == "physical" else "physical"])
    await rail.before_tool_call(write)
    assert tool_call_skipped(write)
    assert not write.inputs.tool_result.success
    assert "locked by author" in write.inputs.tool_msg.content

    get_history = AsyncMock(return_value=[{"commit": "abc"}])
    monkeypatch.setattr(workspace, "get_history", get_history)
    history = await metadata.invoke({"action": "history", "path": paths["alias"]})
    assert history.data["history"] == [{"commit": "abc"}]
    get_history.assert_awaited_once_with("design/report.md")

    release = await metadata.invoke({"action": "unlock", "path": "design/report.md"}, member_name="author")
    assert release.data["released"] is True
    assert await workspace.list_locks() == []
    unlocked_write = _context("write_file", file_path=paths["alias"])
    await rail.before_tool_call(unlocked_write)
    assert not tool_call_skipped(unlocked_write)


@pytest.mark.asyncio
@pytest.mark.level0
@pytest.mark.parametrize(
    "action, method", [("lock", "acquire_lock"), ("unlock", "release_lock"), ("history", "get_history")]
)
async def test_workspace_metadata_rejects_paths_outside_workspace(tmp_path, monkeypatch, action, method):
    shared = tmp_path / "team-workspace"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_workspace = TeamWorkspaceManager(
        config=TeamWorkspaceConfig(), workspace_path=str(outside), team_name="other"
    )
    outside_workspace.mount_into_workspace(str(shared))
    workspace = TeamWorkspaceManager(config=TeamWorkspaceConfig(), workspace_path=str(shared), team_name="alpha")
    metadata = WorkspaceMetaTool(workspace, make_translator("en"))
    manager_action = AsyncMock()
    monkeypatch.setattr(workspace, method, manager_action)

    for path in ("../outside/report.md", str(outside / "report.md"), str(shared / ".team" / "report.md")):
        result = await metadata.invoke({"action": action, "path": path}, member_name="author")
        assert not result.success
        assert "inside the team workspace" in result.error
    manager_action.assert_not_awaited()
