# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Integration tests for the enhanced BashTool."""

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from openjiuwen.core.runner import Runner
from openjiuwen.core.sys_operation import SysOperationCard, OperationMode, LocalWorkConfig
from openjiuwen.core.sys_operation.cwd import set_workspace
from openjiuwen.harness.tools import BashTool


# ── fixtures ──────────────────────────────────────────────────



@pytest_asyncio.fixture(name="sys_op")
async def sys_op_fixture():
    await Runner.start()
    card_id = "test_bash_tool_op"
    card = SysOperationCard(
        id=card_id, mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(shell_allowlist=[]),
    )
    Runner.resource_mgr.add_sys_operation(card)
    op = Runner.resource_mgr.get_sys_operation(card_id)
    yield op
    Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    await Runner.stop()


@pytest_asyncio.fixture(name="sys_op_sandboxed")
async def sys_op_sandboxed_fixture():
    await Runner.start()
    workspace = tempfile.mkdtemp()
    card_id = "test_bash_tool_sandboxed_op"
    card = SysOperationCard(
        id=card_id, mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(),
    )
    Runner.resource_mgr.add_sys_operation(card)
    op = Runner.resource_mgr.get_sys_operation(card_id)
    yield op, workspace
    Runner.resource_mgr.remove_sys_operation(sys_operation_id=card_id)
    shutil.rmtree(workspace, ignore_errors=True)
    await Runner.stop()


# ── basic execution ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_echo(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo hello"})
    assert res.success is True
    assert "hello" in res.data["content"]
    assert res.error is None


def test_default_timeout_is_five_minutes() -> None:
    parsed = BashTool._parse_inputs({"command": "echo hello"})

    assert parsed.timeout == 300


def test_timeout_is_clamped_to_one_hour(monkeypatch) -> None:
    monkeypatch.delenv("BASH_TOOL_MAX_TIMEOUT_SECONDS", raising=False)

    assert BashTool._resolve_timeout(None) == 300
    assert BashTool._resolve_timeout(9999) == 3600


@pytest.mark.asyncio
async def test_exit_1_is_error(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo fail && exit 1"})
    assert res.success is False
    assert "Exit Code: 1" in res.data["content"]


# ── semantic exit codes ───────────────────────────────────────

@pytest.mark.asyncio
async def test_grep_no_match_is_not_error(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo hello | grep nonexistent_pattern_xyz"})
    # grep exits 1 on no match: treated as success, with an explicit rendered
    # command/result envelope and an empty stdout section.
    assert res.success is True
    assert "Stdout: (empty)" in res.data["content"]
    assert "Exit Code: 1" in res.data["content"]


@pytest.mark.asyncio
async def test_grep_match_success(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo hello | grep hello"})
    assert res.success is True
    assert "hello" in res.data["content"]


# ── silent command produces empty content ─────────────────────

@pytest.mark.asyncio
async def test_silent_command_empty_content(sys_op) -> None:
    tool = BashTool(sys_op)
    workspace = tempfile.mkdtemp()
    try:
        res = await tool.invoke({"command": f"mkdir -p {workspace}/sub"})
        assert res.success is True
        assert "Stdout: (empty)" in res.data["content"]
        assert "Exit Code: 0" in res.data["content"]
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


# ── destructive warning ──────────────────────────────────────

@pytest.mark.asyncio
async def test_destructive_warning_present(sys_op) -> None:
    tool = BashTool(sys_op)
    # Run the amend inside a throwaway repo via workdir so it can never rewrite
    # the real repository HEAD; we only assert the destructive warning surfaces.
    repo = tempfile.mkdtemp()
    try:
        for setup in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "t@e2e.local"],
            ["git", "config", "user.name", "t"],
            ["git", "commit", "--allow-empty", "-q", "-m", "init"],
        ):
            subprocess.run(
                setup, cwd=repo, check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        # git commit --amend triggers a destructive warning, now prepended to content.
        res = await tool.invoke({"command": "git commit --amend -m test", "workdir": repo})
        assert "rewrite" in res.data["content"].lower()
    finally:
        shutil.rmtree(repo, ignore_errors=True)


# ── injection blocked ────────────────────────────────────────

@pytest.mark.asyncio
async def test_injection_backtick_blocked(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo `whoami`"})
    assert res.success is False
    assert "injection" in res.error.lower()


@pytest.mark.asyncio
async def test_injection_dollar_paren_blocked(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo $(id)"})
    assert res.success is False


# ── workspace sandbox ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_workdir_nonexistent_dir_fails(sys_op_sandboxed) -> None:
    """BashTool no longer enforces sandbox; non-existent workdir simply fails at shell level."""
    op, workspace = sys_op_sandboxed
    tool = BashTool(op)
    missing = os.path.join(workspace, "definitely_does_not_exist_xyz")
    res = await tool.invoke({"command": "echo hi", "workdir": missing})
    assert res.success is False
    assert res.error is not None


# ── background execution ─────────────────────────────────────

@pytest.mark.asyncio
async def test_background_pid(sys_op) -> None:
    tool = BashTool(sys_op)
    cmd = "ping -n 5 127.0.0.1 > nul" if os.name == "nt" else "sleep 5"
    res = await tool.invoke({"command": cmd, "run_in_background": True})
    assert res.success is True
    assert isinstance(res.data["pid"], int)
    assert res.data["pid"] > 0


# ── description parameter ────────────────────────────────────

@pytest.mark.asyncio
async def test_description_accepted(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo ok", "description": "Check connectivity"})
    assert res.success is True


# ── permission modes ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_read_only_mode_allows_read(sys_op) -> None:
    tool = BashTool(sys_op, permission_mode="read_only")
    res = await tool.invoke({"command": "ls -la"})
    assert res.success is True


@pytest.mark.asyncio
async def test_read_only_mode_blocks_write(sys_op) -> None:
    tool = BashTool(sys_op, permission_mode="read_only")
    res = await tool.invoke({"command": "touch /tmp/test_file"})
    assert res.success is False
    assert "Read-only" in res.error


@pytest.mark.asyncio
async def test_accept_edits_mode_allows_file_ops(sys_op) -> None:
    tool = BashTool(sys_op, permission_mode="accept_edits")
    workspace = tempfile.mkdtemp()
    try:
        res = await tool.invoke({"command": f"mkdir -p {workspace}/sub"})
        assert res.success is True
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


@pytest.mark.asyncio
async def test_deny_patterns(sys_op) -> None:
    tool = BashTool(sys_op, deny_patterns=[r"\bsudo\b"])
    res = await tool.invoke({"command": "sudo echo hi"})
    assert res.success is False
    assert "denied" in res.error.lower()


@pytest.mark.asyncio
async def test_allow_patterns_override(sys_op) -> None:
    tool = BashTool(sys_op, permission_mode="read_only", allow_patterns=[r"^echo\s.*&&\s*mkdir"])
    # mkdir is not read-only, but allow_pattern overrides read_only mode
    res = await tool.invoke({"command": "echo ok && mkdir -p /tmp/_test_perm_override"})
    assert res.success is True
    assert res.data is not None
    assert "Read-only" not in (res.error or "")


# ── large output persistence ──────────────────────────────────

@pytest.mark.asyncio
async def test_large_output_persisted(sys_op) -> None:
    tool = BashTool(sys_op)
    py = "python" if os.name == "nt" else "python3"
    res = await tool.invoke({
        "command": f'{py} -c "print(\'x\' * 50000)"',
        "max_output_chars": 1000,
    })
    assert res.success is True
    # large output is persisted and surfaced as a <persisted-output> preview.
    assert "<persisted-output>" in res.data["content"]
    assert "Output too large" in res.data["content"]


@pytest.mark.asyncio
async def test_small_output_not_persisted(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": "echo hello"})
    assert res.success is True
    assert "<persisted-output>" not in res.data["content"]
    assert "hello" in res.data["content"]


# ── timeout surfaces collected output ─────────────────────────

@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Local Windows PowerShell dispatch")
async def test_elevated_launch_checks_original_command_and_observes_child(sys_op, monkeypatch):
    shell = sys_op.shell()
    command = "Start-Process -Verb RunAs -FilePath 'cmd.exe' -ArgumentList '/d /c exit 5'"
    create_process = shell._create_subprocess
    calls = []

    async def non_elevated_launch(script, *args, **kwargs):
        calls.append(script)
        # Exercise a real exit code without ever asking for elevation in CI.
        script = script.replace("$info.UseShellExecute = $true", "$info.UseShellExecute = $false")
        script = script.replace("$info.Verb = 'RunAs'", "$info.CreateNoWindow = $true")
        assert "RunAs" not in script and "$info.UseShellExecute = $false" in script
        return await create_process(script, *args, **kwargs)

    monkeypatch.setattr(shell, "_create_subprocess", non_elevated_launch)
    monkeypatch.setattr(shell, "_check_allowlist", lambda raw, kind: False)
    denied = await BashTool(sys_op).invoke({"command": command})
    assert not denied.success and not calls
    monkeypatch.setattr(shell, "_check_allowlist", lambda raw, kind: raw == command)
    result = await BashTool(sys_op).invoke({"command": command})
    assert not result.success
    assert result.data["windows_elevation"]["child_exit_code"] == 5
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_timeout_detaches_and_returns_partial_output(sys_op) -> None:
    tool = BashTool(sys_op)
    # echo runs first, then sleep exceeds the 1s deadline: the command must
    # continue in the background instead of being killed, and partial output
    # collected before the timeout must be returned.
    res = await tool.invoke(
        {"command": "echo partial; sleep 5", "timeout": 1, "shell_type": "bash"}
    )
    assert res.success is True
    assert res.data["timed_out"] is True
    assert res.data["detach_reason"] == "timeout"
    assert res.data["status"] == "running"
    assert "partial" in res.data["partial_stdout"]
    assert res.data["task_id"]
    assert res.data["pid"] > 0

    # Best-effort teardown of the detached process tree. psutil is a declared
    # dependency now, so the group-identity and taskkill fallback tricks from
    # earlier revisions are unnecessary: children(recursive=True) + kill
    # works on both POSIX and Windows and never touches pytest's own group.
    try:
        import psutil

        proc_obj = psutil.Process(res.data["pid"])
        for child in reversed(proc_obj.children(recursive=True)):
            child.kill()
        proc_obj.kill()
    except psutil.Error:
        pass


@pytest.mark.asyncio
async def test_self_backgrounding_command_is_reported_as_detached(sys_op) -> None:
    """`daemon &` exits the shell while the daemon keeps running: the
    fallback must report detached (pid + output files kept) instead of a
    completed success that orphans the daemon and deletes its output."""
    tool = BashTool(sys_op)
    res = await tool.invoke(
        {
            "command": 'python -c "import time; time.sleep(30)" & sleep 1; echo spawned',
            "timeout": 10,
            "shell_type": "bash",
        }
    )
    try:
        assert res.success is True
        data = res.data
        # the fallback reports the shell-exited-but-descendants-alive case
        # with the same detached contract as a timeout: pid points at a live
        # descendant, output files are kept for later reading
        assert data.get("status") == "running"
        assert data.get("timed_out") is False
        assert data.get("detached") is True
        assert data.get("detach_reason") == "shell_exited"
        assert data.get("shell_exit_code") == 0
        assert data.get("pid") > 0
        assert data.get("stdout_path")
        assert "spawned" in (data.get("partial_stdout") or "")
    finally:
        try:
            import psutil

            proc_obj = psutil.Process(res.data["pid"])
            for child in reversed(proc_obj.children(recursive=True)):
                child.kill()
            proc_obj.kill()
        except psutil.Error:
            pass


# ── empty command ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_empty_command(sys_op) -> None:
    tool = BashTool(sys_op)
    res = await tool.invoke({"command": ""})
    assert res.success is False
    assert "empty" in res.error


# ── history path construction ─────────────────────────────────

class TestBashToolHistoryPath(unittest.TestCase):
    """Unit tests for _build_history_path — no Runner required."""

    def _make_session(self, session_id: str, agent_id: str | None = None) -> MagicMock:
        mock = MagicMock()
        mock.get_session_id.return_value = session_id
        mock.agent_id.return_value = agent_id
        return mock

    def test_path_contains_agent_id_and_session_id(self):
        """History path embeds both agent_id and session_id."""
        session = self._make_session("sess_abc", agent_id="agent_xyz")
        tool = BashTool(MagicMock())
        path = tool._build_history_path(session)
        assert "agent_xyz" in path
        assert "sess_abc" in path
        session.get_session_id.assert_called_once()

    def test_default_agent_id_used_when_none(self):
        """session.agent_id() returning None falls back to 'default'."""
        session = self._make_session("s1", agent_id=None)
        tool = BashTool(MagicMock())
        path = tool._build_history_path(session)
        assert "default" in path

    def test_jiuwenswarm_data_dir_is_base_dir(self):
        """JIUWENSWARM_DATA_DIR is used as the base directory, not the project workspace."""
        session = self._make_session("s1", agent_id="a")
        workspace = tempfile.mkdtemp()
        data_dir = tempfile.mkdtemp()
        try:
            set_workspace(workspace)
            os.environ["JIUWENSWARM_DATA_DIR"] = data_dir
            tool = BashTool(MagicMock())
            path = tool._build_history_path(session)
            assert path.startswith(os.path.realpath(data_dir))
            assert not path.startswith(os.path.realpath(workspace))
            assert ".agent_history" in path
        finally:
            os.environ.pop("JIUWENSWARM_DATA_DIR", None)
            shutil.rmtree(workspace, ignore_errors=True)
            shutil.rmtree(data_dir, ignore_errors=True)

    def test_filename_pattern(self):
        """Filename follows file_ops_{agent_id}_{session_id}.json pattern."""
        session = self._make_session("sess123", agent_id="myagent")
        tool = BashTool(MagicMock())
        path = tool._build_history_path(session)
        filename = os.path.basename(path)
        assert filename == "file_ops_myagent_sess123.json"
