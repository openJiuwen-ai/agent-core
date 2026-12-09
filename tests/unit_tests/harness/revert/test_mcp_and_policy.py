# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MCP tools follow their server's hints; revert commands pass the permission policy again."""
from __future__ import annotations

import json

import pytest

from openjiuwen.harness.revert import EffectCategory, EffectDeclaration, EffectOutcome, RevertApproval, RevertStatus
from tests.unit_tests.core.foundation.tool.mcp.test_tool_annotations import notes_server_config
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.fixtures.mock_llm import create_tool_call_response
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, ops, runner, revert  # noqa: F401


async def _take_notes(tmp_path, declarations=None):
    um = manager(tmp_path, declarations=declarations)
    ws = tmp_path / "ws"
    ws.mkdir()
    llm = model(
        create_tool_call_response("mcp_notes_lookup", json.dumps({"key": "a"}), tool_call_id="c1"),
        create_tool_call_response("mcp_notes_write", json.dumps({"key": "a", "value": "1"}), tool_call_id="c2"),
    )
    with scripted(llm):
        await run(agent(ws, um, mcps=[notes_server_config(tmp_path)]), "take notes", "s1")
    assert (tmp_path / "writes.log").read_text() == "a=1\n", "the MCP tool ran on the server"
    return await ops(um)


@pytest.mark.asyncio
async def test_an_mcp_tool_follows_its_servers_read_only_hint(tmp_path, runner):
    listed = await _take_notes(tmp_path)
    [(summary, view)] = listed.items()
    assert view.tool_name == "mcp_notes_write" and not view.revertible, "the read-only lookup is not listed"
    assert "does not mark read-only" in view.reason


@pytest.mark.asyncio
async def test_a_host_declaration_overrides_the_servers_hint(tmp_path, runner):
    listed = await _take_notes(tmp_path, {"mcp_notes_write": EffectDeclaration(category=EffectCategory.NONE)})
    assert listed == {}


@pytest.mark.asyncio
async def test_a_revert_command_the_permission_policy_denies_is_not_run(tmp_path, runner):
    ws, cache = tmp_path / "ws", tmp_path / "outside" / "cache"  # Outside: only the reverse command removes it.
    ws.mkdir()
    um = manager(tmp_path)
    permissions = {"enabled": True, "defaults": {"*": "allow"}, "tools": {},
                   "rules": [{"id": "no_rm", "tools": ["bash"], "pattern": "rm -r *", "action": "deny"}]}
    with scripted(model(bash(f"mkdir -p {cache}", "c1", side_effect="reversible", reverse=f"rm -r {cache}"))):
        await run(agent(ws, um, permissions=permissions), "make a cache", "s1")

    _, result = await revert(um, [1])
    [command] = [a for a in result.operations[0].actions if a.kind.value == "command"]
    assert command.outcome == EffectOutcome.FAILED and "permission policy" in command.message
    assert cache.is_dir() and result.status == RevertStatus.PARTIAL


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot_fails", [False, True])
async def test_confirmed_revert_rechecks_the_current_session_policy(tmp_path, runner, snapshot_fails):
    from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
    from openjiuwen.harness.security.permission_engine.host import ToolPermissionHost

    ws, cache = tmp_path / "ws", tmp_path / "outside" / "cache"
    ws.mkdir()
    um = manager(tmp_path)
    allow = {"enabled": True, "defaults": {"*": "allow"}, "tools": {}}
    updated = False
    checks = []

    def snapshot(session_id=None):
        if not updated:
            return allow
        checks.append(session_id)
        if snapshot_fails:
            raise RuntimeError("policy store offline")
        return {**allow, "rules": [{"id": "keep_cache", "tools": ["bash"], "pattern": "rm -r *", "action": "deny"}]}

    rail = PermissionInterruptRail(config=allow, host=ToolPermissionHost(get_permissions_snapshot=snapshot))
    with scripted(model(bash(f"mkdir -p {cache}", "c1", side_effect="reversible", reverse=f"rm -r {cache}"))):
        await run(agent(ws, um, rails=[rail]), "make a cache", "s1")
    plan = await um.plan_revert("s1", [1])
    updated = True
    result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
    [action] = [a for a in result.operations[0].actions if a.kind.value == "command"]
    assert checks == ["s1"]
    assert action.outcome == EffectOutcome.FAILED
    assert ("policy store offline" if snapshot_fails else "keep_cache") in action.message
    assert cache.is_dir() and result.status == RevertStatus.PARTIAL


def _refuse_rm(deep_agent, tool_name, command):
    return "the host keeps its caches" if deep_agent is not None and command.startswith("rm ") else None


async def _refuse_rm_async(deep_agent, tool_name, command):
    return _refuse_rm(deep_agent, tool_name, command)


def _broken(deep_agent, tool_name, command):
    raise RuntimeError("policy store offline")


@pytest.mark.asyncio
@pytest.mark.parametrize("check, reason", [
    (_refuse_rm, "the host keeps its caches"),
    (_refuse_rm_async, "the host keeps its caches"),
    (_broken, "the host's command check failed: RuntimeError: policy store offline"),
])
async def test_a_revert_command_the_hosts_check_refuses_is_not_run(tmp_path, runner, check, reason):
    ws, cache = tmp_path / "ws", tmp_path / "outside" / "cache"
    ws.mkdir()
    um = manager(tmp_path, command_check=check)
    with scripted(model(bash(f"mkdir -p {cache}", "c1", side_effect="reversible", reverse=f"rm -r {cache}"))):
        await run(agent(ws, um), "make a cache", "s1")

    _, result = await revert(um, [1])
    [command] = [a for a in result.operations[0].actions if a.kind.value == "command"]
    assert command.outcome == EffectOutcome.FAILED and command.message == reason
    assert cache.is_dir() and result.status == RevertStatus.PARTIAL
