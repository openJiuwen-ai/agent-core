# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""What a revert action says reads in the person's language (B_20261209_0946_revert-action-text-in-chinese).

Plans and results keep the English text. A Chinese page reads an action's detail with
``detail_text`` and its message with ``reason_text``; commands, paths, names and versions
stay as they are, and so does a program's own output.
"""
from __future__ import annotations

import os

import pytest

from openjiuwen.harness.revert import ActionKind, RevertStatus
from openjiuwen.harness.revert.models import RevertAction
from openjiuwen.harness.revert.presentation import action_text, detail_text, plan_action
from openjiuwen.harness.revert.reasons import COMMAND_FAILED, FINAL_REVERT, reason_text
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    ops,
    revert,
    runner,
)


def _action(kind: ActionKind, detail: str, target: str = "t") -> RevertAction:
    return RevertAction(action_id="1:1", op_id=1, kind=kind, target=target, detail=detail)


@pytest.mark.parametrize("kind, detail, chinese", [
    (ActionKind.COMMAND, "given by the model; runs in /work/盘点 dir", "模型给出；在 /work/盘点 dir 执行"),
    (ActionKind.COMMAND, "given by the model; the directory it ran in was not recorded",
     "模型给出；原执行目录没有记录，不会执行"),
    (ActionKind.COMMAND, "built from the package lists", "按包清单生成"),
    (ActionKind.COMMAND, '{"job_id": "j-1"}', '{"job_id": "j-1"}'),
    (ActionKind.RESTORE_ENV, "foo 1.1 → 1.0, uninstall bar 2.0, reinstall baz 1.0",
     "foo 1.1 → 1.0，卸载 bar 2.0，重新安装 baz 1.0"),
    (ActionKind.RESTORE_ENV, "the whole environment, as before the call: uninstall left-pad 1.3.0",
     "整个环境回到调用前：卸载 left-pad 1.3.0"),
    (ActionKind.RESTORE_ENV, "the whole environment, as before the call", "整个环境回到调用前"),
    (ActionKind.MODE, "0700 → 0755", "0700 → 0755"),
    (ActionKind.WRITE, "", ""),
])
def test_an_action_detail_reads_in_chinese_with_its_values_as_they_are(kind, detail, chinese):
    action = _action(kind, detail)
    assert detail_text(action, cn=True) == chinese
    assert detail_text(action, cn=False) == detail


def test_confirmations_and_notes_read_the_same_package_text():
    action = _action(ActionKind.RESTORE_ENV, "the whole environment, as before the call: foo 1.1 → 1.0", ".venv")
    assert plan_action(action, cn=True) == "恢复 .venv 的依赖（整个环境回到调用前：foo 1.1 → 1.0）"
    assert action_text(action, cn=True) == "已恢复依赖 .venv（整个环境回到调用前：foo 1.1 → 1.0）"


def test_a_failed_command_reads_in_chinese_and_keeps_its_command_and_output():
    message = COMMAND_FAILED.format(command="/w/.venv/bin/python -m pip install foo==1.0",
                                    output="ERROR: Could not find a version that satisfies the requirement foo==1.0")
    assert reason_text(message, cn=True) == (
        "`/w/.venv/bin/python -m pip install foo==1.0` 执行失败："
        "ERROR: Could not find a version that satisfies the requirement foo==1.0")


@pytest.mark.skipif(os.name != "posix", reason="the shell commands are POSIX")
@pytest.mark.asyncio
async def test_a_reverse_command_result_reads_in_chinese(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    (ws / "gone").mkdir(parents=True)
    um = manager(tmp_path)
    llm = model(bash(f"mkdir -p {outside}/cache", "c1", side_effect="reversible", reverse=f"rm -r {outside}/cache"),
                bash(f"mkdir -p {outside}/tmp", "c2", side_effect="reversible", reverse=f"rm -r {outside}/tmp",
                     workdir=str(ws / "gone")))
    with scripted(llm):
        await run(agent(ws, um), "make a cache", "s1")
    (ws / "gone").rmdir()

    plan, result = await revert(um, [2, 1])
    by_op = {op.op_id: op.actions[0] for op in result.operations}
    cwd = (await um._revert_store().ops("s1"))[0].cwd
    assert detail_text(by_op[1], cn=True) == f"模型给出；在 {cwd} 执行"
    assert result.status == RevertStatus.PARTIAL
    assert reason_text(by_op[2].message, cn=True) == f"原调用的执行目录 {ws / 'gone'} 已不存在，反向命令未执行"


@pytest.mark.asyncio
async def test_the_list_gives_each_reason_whole_for_the_page_to_translate(tmp_path, runner):
    """A reason may hold "; " itself, so a page reads ``reasons`` rather than split ``reason`` (B_20261209_1029_revert-reason-list)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("printf 1 > one.txt", "c1"))):
        await run(agent(ws, um), "write one", "s1")
    await revert(um, [1])
    [view] = [v for v in (await ops(um)).values() if v.revert_of == [1]]
    assert "; " in FINAL_REVERT and view.reasons == [FINAL_REVERT] and view.reason == FINAL_REVERT
    assert [reason_text(r, cn=True) for r in view.reasons] == ["撤销不能再撤"]
