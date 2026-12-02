# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cross-platform Windows compatibility unit tests for agent_teams."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from openjiuwen.agent_teams.external.cli_agent.transport.local import LocalTransport
from openjiuwen.agent_teams.group_chat.conversation import GroupConversationLog
from openjiuwen.agent_teams.messager.pyzmq_backend import _validate_endpoint_for_platform
from openjiuwen.agent_teams.paths import reset_task_openjiuwen_home, set_task_openjiuwen_home

pytestmark = pytest.mark.level0


class TestGroupConversationHistoryPath:
    def test_normal_path_passes_even_with_case_difference(self, tmp_path, monkeypatch):
        home = set_task_openjiuwen_home(tmp_path)
        try:
            log = GroupConversationLog("alpha", "sess-1", workspace_path=tmp_path)
            log.path.mkdir(parents=True, exist_ok=True)
            assert log.history_path == log.path / "history.jsonl"

            # Simulate drive/path case difference between un-resolved and resolved path
            orig_resolve = Path.resolve

            def _case_variant_resolve(self: Path, strict: bool = False) -> Path:
                res = orig_resolve(self, strict=strict)
                return Path(str(res).swapcase()) if os.name == "nt" else res

            monkeypatch.setattr(Path, "resolve", _case_variant_resolve)
            assert log.history_path.name == "history.jsonl"
        finally:
            reset_task_openjiuwen_home(home)

    def test_rejects_symlink_history_file(self, tmp_path, monkeypatch):
        home = set_task_openjiuwen_home(tmp_path)
        try:
            log = GroupConversationLog("alpha", "sess-2", workspace_path=tmp_path)
            log.path.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(
                Path,
                "is_symlink",
                lambda self: self.name == "history.jsonl",
            )
            with pytest.raises(ValueError, match="symlinks or escape"):
                _ = log.history_path
        finally:
            reset_task_openjiuwen_home(home)

    def test_rejects_directory_escape(self, tmp_path, monkeypatch):
        home = set_task_openjiuwen_home(tmp_path)
        try:
            log = GroupConversationLog("alpha", "sess-3", workspace_path=tmp_path)
            log.path.mkdir(parents=True, exist_ok=True)
            outside = tmp_path / "escaped" / "history.jsonl"
            orig_resolve = Path.resolve

            def _escaped_resolve(self: Path, strict: bool = False) -> Path:
                if self.name == "history.jsonl":
                    return outside
                return orig_resolve(self, strict=strict)

            monkeypatch.setattr(Path, "resolve", _escaped_resolve)
            with pytest.raises(ValueError, match="symlinks or escape"):
                _ = log.history_path
        finally:
            reset_task_openjiuwen_home(home)


class TestLocalTransportWindowsCompat:
    def test_windows_resolves_cmd_shim_and_sets_process_group(self, monkeypatch):
        monkeypatch.setattr("openjiuwen.agent_teams.external.cli_agent.transport.local.os.name", "nt")
        fake_proc = SimpleNamespace(stdin=object(), stdout=object(), stderr=object())
        create_mock = AsyncMock(return_value=fake_proc)
        which_mock_calls: list[tuple[str, str | None]] = []

        def _fake_which(cmd: str, path: str | None = None) -> str | None:
            which_mock_calls.append((cmd, path))
            return r"C:\npm\codex.cmd"

        with (
            patch(
                "openjiuwen.agent_teams.external.cli_agent.transport.local.shutil.which",
                side_effect=_fake_which,
            ),
            patch(
                "openjiuwen.agent_teams.external.cli_agent.transport.local.asyncio.create_subprocess_exec",
                create_mock,
            ),
        ):
            proc = asyncio.run(
                LocalTransport().run(
                    ("codex", "--version"),
                    env={"PATH": r"C:\npm"},
                    cwd=r"C:\work",
                )
            )

        assert proc is fake_proc
        assert which_mock_calls == [("codex", r"C:\npm")]
        called_args = create_mock.call_args.args
        called_kwargs = create_mock.call_args.kwargs
        assert called_args == (r"C:\npm\codex.cmd", "--version")
        expected_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        assert called_kwargs["creationflags"] == expected_flag

    def test_posix_leaves_argv_and_kwargs_unchanged(self, monkeypatch):
        monkeypatch.setattr("openjiuwen.agent_teams.external.cli_agent.transport.local.os.name", "posix")
        fake_proc = SimpleNamespace(stdin=object(), stdout=object(), stderr=object())
        create_mock = AsyncMock(return_value=fake_proc)

        with patch(
            "openjiuwen.agent_teams.external.cli_agent.transport.local.asyncio.create_subprocess_exec",
            create_mock,
        ):
            proc = asyncio.run(LocalTransport().run(("codex", "--version"), cwd="/tmp"))

        assert proc is fake_proc
        assert create_mock.call_args.args == ("codex", "--version")
        assert "creationflags" not in create_mock.call_args.kwargs


class TestPyZmqWindowsEndpointValidation:
    def test_win32_rejects_ipc_and_allows_tcp(self, monkeypatch):
        monkeypatch.setattr("openjiuwen.agent_teams.messager.pyzmq_backend.sys.platform", "win32")
        with pytest.raises(ValueError, match="not supported on Windows"):
            _validate_endpoint_for_platform("ipc:///tmp/openjiuwen.ipc")
        with pytest.raises(ValueError, match="not supported on Windows"):
            _validate_endpoint_for_platform("IPC:///tmp/UPPER.ipc")
        # tcp:// must succeed
        _validate_endpoint_for_platform("tcp://127.0.0.1:5555")

    def test_linux_allows_ipc_and_tcp(self, monkeypatch):
        monkeypatch.setattr("openjiuwen.agent_teams.messager.pyzmq_backend.sys.platform", "linux")
        _validate_endpoint_for_platform("ipc:///tmp/openjiuwen.ipc")
        _validate_endpoint_for_platform("tcp://127.0.0.1:5555")
