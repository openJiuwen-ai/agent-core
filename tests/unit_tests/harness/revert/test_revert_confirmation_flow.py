# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Confirmation contracts through DeepAgent, local Bash, operation records and the model rail."""

import asyncio
import json
import os
import stat

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import EffectOutcome, RevertApproval, RevertConfirmPayload, RevertStatus
from tests.unit_tests.fixtures.deep_agent_interrupts import by_call_id, pending, run, scripted, tool_results_seen
from tests.unit_tests.fixtures.mock_llm import create_tool_call_response
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, revert, runner, script

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name != "posix", reason="uses local POSIX shell")]


@pytest.mark.parametrize("language", ["cn", "en"])
async def test_started_bash_timeout_is_not_sent_again(tmp_path, runner, monkeypatch, language):
    ws = tmp_path / "work"
    ws.mkdir()
    trace = tmp_path / "invocations"
    script(tmp_path / "reverse", f"#!/bin/sh\necho sent >> '{trace}'\nsleep 5\n")
    um = manager(tmp_path)
    with scripted(model(bash("printf created", "create", side_effect="reversible",
                             reverse=str(tmp_path / "reverse"), workdir=str(ws)))):
        await run(agent(ws, um, language=language), "create", "s1")
    monkeypatch.setenv("BASH_TOOL_MAX_TIMEOUT_SECONDS", "1")
    first, result = await revert(um, [1])
    assert result.operations[0].actions[0].outcome == EffectOutcome.UNKNOWN
    assert ("执行结果未知，需人工核实：" if language == "cn" else "outcome unknown, verify manually:") in result.note
    plan, retry = await revert(um, [1])
    assert plan.operations[0].actions[0].requires_verification
    assert retry.status == RevertStatus.PARTIAL
    _, verified = await revert(um, [1], verified_actions=[first.operations[0].actions[0].action_id])
    assert verified.status == RevertStatus.COMPLETED and trace.read_text().splitlines() == ["sent"]


async def test_unobservable_contents_are_reported_to_human_and_model(tmp_path, runner):
    ws = tmp_path / "work"
    archive = ws / "archive"
    archive.mkdir(parents=True, mode=0o700)
    receipt = archive / "receipt"
    receipt.write_text("original")
    um = manager(tmp_path)
    try:
        with scripted(model(bash("printf changed > archive/receipt && chmod 000 archive", "write", workdir=str(ws)))):
            await run(agent(ws, um), "update archive", "s1")
        if os.access(archive, os.R_OK):
            pytest.skip("this user can read mode-000 directories")
        plan, result = await revert(um, [1])
        assert any("archive" in reason for reason in plan.operations[0].blockers)
        assert result.status == RevertStatus.PARTIAL and result.operations[0].partial
        assert "archive" in result.note
        assert stat.S_IMODE(archive.stat().st_mode) == 0o700 and receipt.read_text() == "changed"
    finally:
        archive.chmod(0o700)


async def test_workspace_binding_stays_fixed_until_confirmation_finishes(tmp_path, runner, monkeypatch):
    ws, other = tmp_path / "first", tmp_path / "second"
    ws.mkdir()
    other.mkdir()
    (ws / "receipt").write_text("original")
    (other / "receipt").write_text("unrelated")
    um = manager(tmp_path)
    with scripted(model(bash("printf changed > receipt", "write", side_effect="reversible",
                             reverse="printf reverted", workdir=str(ws)))):
        await run(agent(ws, um), "update", "s1")
    entered, resume = asyncio.Event(), asyncio.Event()
    invoke = um._invoke_tool

    async def paused(*args):
        entered.set()
        await resume.wait()
        return await invoke(*args)

    monkeypatch.setattr(um, "_invoke_tool", paused)
    plan = await um.plan_revert("s1", [1])
    execution = asyncio.create_task(um.apply_revert(RevertApproval(plan_id=plan.plan_id)))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        for sandboxed in (False, True):
            with pytest.raises(BaseError, match="during a revert"):
                um.bind_workspace(other, sandboxed=sandboxed)
        assert not um.release_session("s1")
    finally:
        resume.set()
        result = await execution
    assert result.status == RevertStatus.COMPLETED
    assert (ws / "receipt").read_text() == "original" and (other / "receipt").read_text() == "unrelated"


async def test_typed_interrupt_cancels_command_but_restores_file(tmp_path, runner):
    ws = tmp_path / "work"
    ws.mkdir()
    receipt = ws / "receipt"
    receipt.write_text("original")
    trace = tmp_path / "command-ran"
    um = manager(tmp_path)
    ag = agent(ws, um)
    ask = create_tool_call_response("revert_operations", json.dumps({"op_ids": [1], "reason": "undo update"}),
                                    tool_call_id="undo")
    llm = model(bash("printf changed > receipt", "write", side_effect="reversible",
                     reverse=f"touch '{trace}'", workdir=str(ws)), ask)
    with scripted(llm):
        paused = await run(ag, "update and revert", "s1")
        [(call_id, request)] = pending(paused)
        assert "cancelled_actions" in request.payload_schema["properties"]
        actions = request.metadata["revert_plan"]["operations"][0]["actions"]
        command = next(a for a in actions if a["kind"] == "command")
        answer = RevertConfirmPayload(approved=True, cancelled_actions=[command["action_id"]])
        await run(ag, by_call_id(call_id, answer), "s1")
    assert receipt.read_text() == "original" and not trace.exists()
    [feedback] = [str(value) for key, value in tool_results_seen(llm, -1) if key == call_id]
    assert "cancelled" in feedback


async def test_confirmed_external_restore_recovers_contents_behind_restricted_directory(tmp_path, runner):
    ws = tmp_path / "work"
    ws.mkdir()
    tree = tmp_path / "records"
    folder = tree / "private"
    folder.mkdir(parents=True, mode=0o700)
    receipt = folder / "receipt"
    receipt.write_text("original")
    um = manager(tmp_path)
    try:
        with scripted(model(bash(f"printf changed > '{receipt}' && chmod 000 '{folder}'", "write",
                                 external=[str(tree)], workdir=str(ws)))):
            await run(agent(ws, um), "edit external record", "s1")
        plan = await um.plan_revert("s1", [1])
        assert stat.S_IMODE(folder.stat().st_mode) == 0
        result = await um.apply_revert(RevertApproval(plan_id=plan.plan_id))
        assert result.status == RevertStatus.COMPLETED
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and receipt.read_text() == "original"
    finally:
        folder.chmod(0o700)


async def test_retry_after_partial_file_restore_only_rewrites_remaining_files(tmp_path, runner, monkeypatch):
    ws = tmp_path / "work"
    ws.mkdir()
    for name in ("one", "two", "three"):
        (ws / name).write_text("original")
    um = manager(tmp_path)
    change = 'for file in one two three; do printf changed > "$file"; done'
    with scripted(model(bash(change, "edit", workdir=str(ws)))):
        await run(agent(ws, um), "edit three files", "s1")

    store = um._workspace.objects
    restore = store.materialize

    def temporarily_locked(digest, path, mode, **kwargs):
        if path.name == "two":
            raise PermissionError("busy")
        return restore(digest, path, mode, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(store, "materialize", temporarily_locked)
        _, result = await revert(um, [1])
    assert result.status == RevertStatus.PARTIAL
    assert {a.target: a.outcome for a in result.operations[0].actions} == {
        "one": EffectOutcome.REVERTED, "two": EffectOutcome.FAILED, "three": EffectOutcome.REVERTED,
    }
    assert (ws / "one").read_text() == (ws / "three").read_text() == "original"
    assert (ws / "two").read_text() == "changed"

    (ws / "one").write_text("edited after partial revert")
    plan, retried = await revert(um, [1])
    assert [a.target for a in plan.operations[0].actions] == ["two"]
    assert retried.status == RevertStatus.COMPLETED and (ws / "two").read_text() == "original"
    assert (ws / "one").read_text() == "edited after partial revert"
