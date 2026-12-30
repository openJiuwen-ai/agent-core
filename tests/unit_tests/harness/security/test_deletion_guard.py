# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DeletionGuard（Pipeline D）判定单元测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult, InterruptResult
from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
from openjiuwen.harness.security.permission_engine.approve.operation_grants import build_operation_grant
from openjiuwen.harness.security.permission_engine.core import PermissionEngine
from openjiuwen.harness.security.permission_engine.delguard.deletion_guard import (
    UNRESOLVED_DELETE_METADATA,
    DeletionGuard,
    build_deletion_guard,
)
from openjiuwen.harness.security.permission_engine.host import ToolPermissionHost
from openjiuwen.harness.security.permission_engine.models import PermissionLevel


def _cfg(soft_on: bool, threshold: int) -> dict:
    return {
        "permissions": {
            "soft_delete": {
                "enabled": soft_on,
                "batch_delete_threshold": threshold,
            },
        },
    }


def test_soft_delete_off_returns_none(tmp_path) -> None:
    guard = build_deletion_guard(_cfg(False, 2))
    assert guard is None
    # 即便直接构造，关闭也应返回 None
    g = DeletionGuard(permission_config=_cfg(False, 2))
    assert g.evaluate("bash", {"command": "rm -rf ."}) is None


def test_below_threshold_returns_none(tmp_path) -> None:
    a = tmp_path / "a"
    a.write_bytes(b"x")
    guard = build_deletion_guard(_cfg(True, 10))
    assert guard is not None
    res = guard.evaluate("bash", {"command": f"rm {a}", "workdir": str(tmp_path)})
    assert res is None


def test_at_threshold_asks(tmp_path) -> None:
    files = []
    for i in range(5):
        p = tmp_path / f"f{i}"
        p.write_bytes(b"x")
        files.append(str(p))
    guard = build_deletion_guard(_cfg(True, 5))
    res = guard.evaluate(
        "bash",
        {"command": f"rm {' '.join(files)}", "workdir": str(tmp_path)},
    )
    assert res is not None
    assert res.permission == PermissionLevel.ASK
    assert res.matched_rule == "del_guard:batch_delete"
    assert res.reason == "本次操作将删除 5 个文件，达到阈值 5，需要确认"


def test_powershell_quoted_comma_list_asks(tmp_path) -> None:
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_bytes(b"x")
    b.write_bytes(b"x")
    guard = build_deletion_guard(_cfg(True, 2))
    assert guard is not None
    res = guard.evaluate(
        "powershell",
        {
            "command": f"Remove-Item '{a.as_posix()}','{b.as_posix()}'",
            "workdir": str(tmp_path),
        },
    )
    assert res is not None
    assert res.permission == PermissionLevel.ASK
    assert res.reason == "本次操作将删除 2 个文件，达到阈值 2，需要确认"
    assert len(res.external_paths or []) == 2


def test_unresolved_targets_ask() -> None:
    # 目标放在变量里或来自管道时数量无法统计，不能按计数 0 放行。
    guard = build_deletion_guard(_cfg(True, 1))
    assert guard is not None
    for tool, command in (
        (
            "powershell",
            "$d = 'C:/work'; $targets = @('59QXYG');\n"
            "foreach($t in $targets){\n"
            "$rd = Join-Path $d ('$R'+$t);\n"
            "if(Test-Path $rd){ Remove-Item $rd -Recurse -Force }\n"
            "}\n",
        ),
        ("powershell", "Get-ChildItem 'C:/work' | Remove-Item -Recurse -Force"),
        # 代码块的花括号前后不留空格时，块尾的 ``}`` 不能被当成删除目标。
        ("powershell", "if(Test-Path 'C:/work'){Get-ChildItem 'C:/work' | Remove-Item -Recurse -Force}"),
        # 注释行的下一行仍是真实执行的命令。
        ("powershell", "# example { Remove-Item $p }\nRemove-Item $p -Recurse -Force"),
        # PowerShell 用反引号转义引号，转义后的引号不结束字符串，后面的删除仍要识别。
        ("powershell", 'Write-Output "a`"b"; Remove-Item $p -Force'),
    ):
        res = guard.evaluate(tool, {"command": command})
        assert res is not None, command
        assert res.permission == PermissionLevel.ASK
        assert res.matched_rule == "del_guard:batch_delete"
        assert res.reason == "删除目标无法预先确定，无法确认删除数量是否达到阈值 1，需要确认"
        assert res.metadata == {UNRESOLVED_DELETE_METADATA: True}


def test_text_and_missing_target_do_not_ask() -> None:
    # 引号里的文字、注释，以及 bash 里不带路径的 rm 都不会删除文件，不能误报。
    guard = build_deletion_guard(_cfg(True, 1))
    assert guard is not None
    for tool, command in (
        ("powershell", "Write-Output 'example { Remove-Item $p }'"),
        ("powershell", 'Write-Output "example { Remove-Item $p }"'),
        ("powershell", "# example { Remove-Item $p }"),
        ("powershell", "<# block { Remove-Item $p } #>"),
        ("bash", "rm -f"),
        ("bash", "ls | rm"),
    ):
        assert guard.evaluate(tool, {"command": command}) is None, command


@pytest.mark.asyncio
async def test_unresolved_targets_ask_every_time_despite_remembered_approval(tmp_path) -> None:
    # 同一条命令、已有精确授权：变量指向的文件集合会变，所以每次执行都要确认。
    command = "foreach($t in $names){ Remove-Item (Join-Path $base $t) -Recurse -Force }"
    args = {"command": command, "workdir": str(tmp_path), "shell_type": "powershell"}
    config = {
        "enabled": True,
        "package_builtin_rules": False,
        "tools": {"powershell": "allow"},
        "file_guard": {"enabled": False},
        "net_guard": {"enabled": False},
        "soft_delete": {"enabled": True, "batch_delete_threshold": 2},
    }
    config["approval_overrides"] = [build_operation_grant("powershell", args, config, tmp_path)]
    persist = Mock()
    rail = PermissionInterruptRail(
        config=config,
        engine=PermissionEngine(config, workspace_root=tmp_path, soft_delete_enabled=True),
        host=ToolPermissionHost(persist_allow_rule=persist, persist_session_allow_rule=persist),
    )
    state = {}
    ctx = SimpleNamespace(session=SimpleNamespace(session_id="s", get_state=state.get, update_state=state.update))
    call = ToolCall(id="delete", type="function", name="powershell", arguments=json.dumps(args))

    first = await rail.resolve_interrupt(ctx, call, None)
    assert isinstance(first, InterruptResult)
    assert first.request.metadata["can_remember"] is False
    assert [option["value"] for option in first.request.ui_options] == ["approve", "reject"]
    # 用户尝试记住授权：可以允许这一次，但授权不会被保存。
    remember = {"approved": True, "auto_confirm": True, "persist_allow": True}
    assert isinstance(await rail.resolve_interrupt(ctx, call, remember), ApproveResult)
    persist.assert_not_called()
    # 变量背后多了一个目录，同一条命令再次执行时仍需确认。
    (tmp_path / "new").mkdir()
    assert isinstance(await rail.resolve_interrupt(ctx, call, None), InterruptResult)

    # 对照：目标写完整路径的批量删除可以复用记住的授权。
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_bytes(b"x")
    literal = {"command": "Remove-Item a.txt, b.txt", "workdir": str(tmp_path), "shell_type": "powershell"}
    config["approval_overrides"].append(build_operation_grant("powershell", literal, config, tmp_path))
    rail.update_config(config)
    literal_call = ToolCall(id="literal", type="function", name="powershell", arguments=json.dumps(literal))
    assert isinstance(await rail.resolve_interrupt(ctx, literal_call, None), ApproveResult)


def test_non_shell_tool_returns_none(tmp_path) -> None:
    guard = build_deletion_guard(_cfg(True, 1))
    res = guard.evaluate("read_file", {"file_path": "a", "command": "rm -rf /"})
    assert res is None


def test_threshold_zero_disables(tmp_path) -> None:
    guard = build_deletion_guard(_cfg(True, 0))
    assert guard is None


def test_missing_threshold_defaults_to_100() -> None:
    cfg = {"soft_delete": {"enabled": True}}
    guard = build_deletion_guard(cfg)
    assert guard is not None
    assert guard.threshold() == 100


def test_non_delete_command_returns_none(tmp_path) -> None:
    guard = build_deletion_guard(_cfg(True, 1))
    res = guard.evaluate("bash", {"command": "echo hello", "workdir": str(tmp_path)})
    assert res is None


def test_bool_provider_overrides_config(tmp_path) -> None:
    a = tmp_path / "a"
    a.write_bytes(b"x")
    # 配置里关闭，但外部 provider 强制开启
    g = DeletionGuard(soft_delete_enabled=True, permission_config=_cfg(False, 1))
    assert g.enabled() is True
    res = g.evaluate("bash", {"command": f"rm {a}", "workdir": str(tmp_path)})
    assert res is not None
    assert res.permission == PermissionLevel.ASK