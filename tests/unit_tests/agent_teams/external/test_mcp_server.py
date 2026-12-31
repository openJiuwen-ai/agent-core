# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Tests for the team-member MCP server, scoped by descriptor.scope.

``member`` scope exposes the real teammate ``TeamTool`` set (view_task /
claim_task / send_message) only, with empty server-level instructions —
inbound messages are pushed by the parent process's coordination layer, so
the operator-only read_inbox pull tool is absent. ``operator`` scope exposes
the broad external team-control set (read_inbox included) + workflow
instructions. The server is the low-level :class:`mcp.server.lowlevel.Server`,
so tools are driven through its registered request handlers.
"""

import subprocess
import sys
from pathlib import Path

import mcp.types as types
import pytest

from openjiuwen.agent_teams.external import ExternalTeamClient
from openjiuwen.agent_teams.mcp.server import build_server
from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.agent_teams.team_workspace.models import TeamWorkspaceConfig

# The descriptor leaves task verification off, so ``verify_task`` is not offered.
_MEMBER_TOOLS = {"view_task", "claim_task", "send_message"}
_OPERATOR_TOOLS = {
    "read_inbox",
    "send_message",
    "create_task",
    "update_task",
    "list_tasks",
    "claimable_tasks",
    "get_task",
    "claim_task",
    "complete_task",
    "list_members",
}


def _factory(make_descriptor, *, member="dev-1", role="teammate", scope="member"):
    async def _connect() -> ExternalTeamClient:
        client = ExternalTeamClient(make_descriptor(member=member, role=role, scope=scope))
        await client.connect()
        return client

    return _connect


def _workspace_factory(make_descriptor, workspace_path: str):
    async def _connect() -> ExternalTeamClient:
        client = ExternalTeamClient(
            make_descriptor(
                member="dev-1",
                scope="member",
                workspace_config=TeamWorkspaceConfig(enabled=True, root_path=workspace_path),
                workspace_path=workspace_path,
            ),
        )
        await client.connect()
        return client

    return _connect


async def _list_names(server) -> set[str]:
    handler = server.request_handlers[types.ListToolsRequest]
    result = await handler(types.ListToolsRequest(method="tools/list"))
    return {tool.name for tool in result.root.tools}


async def _call_text(server, name: str, arguments: dict) -> str:
    handler = server.request_handlers[types.CallToolRequest]
    req = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )
    result = await handler(req)
    return result.root.content[0].text


@pytest.mark.asyncio
@pytest.mark.level0
async def test_member_scope_exposes_real_teammate_tools(team_db, make_descriptor):
    server = build_server(_factory(make_descriptor, scope="member"), scope="member")
    assert await _list_names(server) == _MEMBER_TOOLS
    # Member instructions are empty — the team system prompt is injected into
    # the CLI directly at spawn time, so the protocol is not repeated here.
    assert not server.instructions


@pytest.mark.asyncio
@pytest.mark.level0
async def test_member_scope_exposes_workspace_meta_when_workspace_enabled(
    team_db,
    make_descriptor,
    tmp_path,
):
    server = build_server(_workspace_factory(make_descriptor, str(tmp_path)), scope="member")
    assert "workspace_meta" in await _list_names(server)

    await _call_text(server, "workspace_meta", {"action": "lock", "path": "report.md"})
    text = await _call_text(server, "workspace_meta", {"action": "locks"})
    assert "dev-1" in text


@pytest.mark.asyncio
@pytest.mark.level0
async def test_operator_scope_exposes_full_control_set(team_db, make_descriptor):
    server = build_server(_factory(make_descriptor, scope="operator"), scope="operator")
    assert await _list_names(server) == _OPERATOR_TOOLS
    assert server.instructions  # operator carries the control workflow


@pytest.mark.asyncio
@pytest.mark.level1
async def test_member_leader_role_still_member_toolset(team_db, make_descriptor):
    # scope is orthogonal to team role: a leader-role member descriptor still
    # gets the member tool set (operator is a separate, non-member scope).
    server = build_server(_factory(make_descriptor, member="leader", role="leader", scope="member"), scope="member")
    assert await _list_names(server) == _MEMBER_TOOLS


@pytest.mark.asyncio
@pytest.mark.level0
async def test_member_claim_then_complete_via_real_tool(team_db, make_descriptor):
    await team_db.task.create_task(
        task_id="t1",
        team_name="ext_team",
        title="Do X",
        content="details",
        status=TaskStatus.PENDING.value,
    )
    server = build_server(_factory(make_descriptor, scope="member"), scope="member")

    # claim_task carries the status — completion is the same tool, not a
    # separate complete_task (native-teammate parity).
    await _call_text(server, "claim_task", {"task_id": "t1", "status": "claimed"})
    task = await team_db.task.get_task("t1")
    assert task.assignee == "dev-1"
    assert task.status == TaskStatus.IN_PROGRESS.value

    text = await _call_text(server, "claim_task", {"task_id": "t1", "status": "completed"})
    task = await team_db.task.get_task("t1")
    assert task.status == TaskStatus.COMPLETED.value
    assert "t1" in text  # render_for_llm text mentions the task


@pytest.mark.asyncio
@pytest.mark.level0
async def test_member_send_message_delivers(team_db, make_descriptor):
    server = build_server(_factory(make_descriptor, scope="member"), scope="member")
    await _call_text(server, "send_message", {"to": "leader", "content": "hi via mcp"})

    async with ExternalTeamClient(make_descriptor(member="leader", role="leader")) as leader:
        inbox = await leader.fetch_inbox()
        assert any(m.content == "hi via mcp" for m in inbox.messages)


@pytest.mark.asyncio
@pytest.mark.level1
async def test_member_scope_drops_read_inbox(team_db, make_descriptor):
    # Messages reach an external member via the parent process's coordination
    # push (steer / follow-up), mirroring the Claude SDK in-process MCP tool
    # set — so the member must not be offered the operator-only pull tool.
    async with ExternalTeamClient(make_descriptor(member="leader", role="leader")) as leader:
        await leader.send_message("dev-1", "ping from leader")

    server = build_server(_factory(make_descriptor, scope="member"), scope="member")
    assert "read_inbox" not in await _list_names(server)
    text = await _call_text(server, "read_inbox", {})
    assert text == "Unknown tool: read_inbox"


@pytest.mark.asyncio
@pytest.mark.level1
async def test_operator_read_inbox_returns_text(team_db, make_descriptor):
    async with ExternalTeamClient(make_descriptor(member="leader", role="leader")) as leader:
        await leader.send_message("dev-1", "ping from leader")

    server = build_server(_factory(make_descriptor, scope="operator"), scope="operator")
    text = await _call_text(server, "read_inbox", {})
    assert "ping from leader" in text


@pytest.mark.asyncio
@pytest.mark.level1
async def test_operator_create_task_effect(team_db, make_descriptor):
    server = build_server(_factory(make_descriptor, member="op", role="leader", scope="operator"), scope="operator")
    await _call_text(server, "create_task", {"title": "Ship it", "content": "do the thing"})

    tasks = await team_db.task.get_team_tasks(team_name="ext_team")
    assert any(t.title == "Ship it" for t in tasks)


@pytest.mark.level0
def test_main_isolates_protocol_stdout_from_diagnostics(tmp_path: Path) -> None:
    """Ensure stdout/fd 1 diagnostics go to stderr while JSON-RPC keeps original stdout."""
    proto_file = tmp_path / "protocol.out"
    err_file = tmp_path / "stderr.out"
    script = (
        "import os, sys\n"
        "from openjiuwen.agent_teams.mcp import server as m\n"
        "sys.stdout.flush(); sys.stderr.flush()\n"
        f"p = open({str(proto_file)!r}, 'wb')\n"
        f"e = open({str(err_file)!r}, 'wb')\n"
        "os.dup2(p.fileno(), 1)\n"
        "os.dup2(e.fileno(), 2)\n"
        "def fake_run(coro_fn, output):\n"
        "    print('python-print-leak')\n"
        "    os.write(1, b'raw-fd1-leak\\n')\n"
        "    output.write('{\"jsonrpc\":\"2.0\"}\\n')\n"
        "    output.flush()\n"
        "m.anyio.run = fake_run\n"
        "m.main()\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True)
    assert proto_file.read_text(encoding="utf-8") == '{"jsonrpc":"2.0"}\n'
    err_text = err_file.read_text(encoding="utf-8")
    assert "python-print-leak" in err_text
    assert "raw-fd1-leak" in err_text
