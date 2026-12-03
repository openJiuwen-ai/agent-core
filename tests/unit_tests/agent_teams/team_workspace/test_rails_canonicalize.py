# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Regression tests for shared file handoffs from the project directory."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.schema.events import TeamEvent
from openjiuwen.agent_teams.team_workspace import TeamWorkspaceConfig, TeamWorkspaceManager
from openjiuwen.agent_teams.team_workspace.models import WorkspaceMode
from openjiuwen.agent_teams.team_workspace.rails import TeamWorkspaceRail
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.rail.base import ToolCallInputs
from openjiuwen.core.sys_operation import OperationMode, SysOperation, SysOperationCard
from openjiuwen.core.sys_operation.cwd import init_cwd
from openjiuwen.harness.tools.filesystem import ReadFileTool, WriteFileTool


def _context(tool_name, **arguments):
    call = ToolCall(id="call", name=tool_name, type="function", arguments=json.dumps(arguments))
    inputs = ToolCallInputs(tool_call=call, tool_name=tool_name, tool_args=call.arguments)
    return SimpleNamespace(inputs=inputs, extra={})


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
        from openjiuwen.agent_teams.team_workspace import access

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
    manager = TeamWorkspaceManager(
        config=TeamWorkspaceConfig(), workspace_path=str(shared), team_name="alpha"
    )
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
    manager = TeamWorkspaceManager(
        config=TeamWorkspaceConfig(), workspace_path=str(shared), team_name="alpha"
    )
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
    write = _context("write_file", file_path=str(shared / "report.md"))
    await rail.before_tool_call(write)
    assert "locked by Author" in write.extra["workspace_lock_rejected"]

    unrelated = _context("write_file", file_path=str(other / "report.md"))
    await rail.before_tool_call(unrelated)
    assert "workspace_lock_rejected" not in unrelated.extra

    pull = AsyncMock()
    monkeypatch.setattr(workspace, "pull", pull)
    workspace.mode = WorkspaceMode.DISTRIBUTED
    await rail.before_tool_call(_context("list_files", path=str(other)))
    pull.assert_not_awaited()
    await rail.before_tool_call(_context("list_files", path=str(shared)))
    pull.assert_awaited_once()
