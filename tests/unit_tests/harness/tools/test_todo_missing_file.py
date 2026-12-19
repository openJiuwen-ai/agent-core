# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests: a never-created local todo.json must not hit the fs layer.

The local FS backend logs an ERROR sys_operation event for every failed
read_file/list_files. A session's todo.json is only created lazily on the
first write, so probing it through fs floods logs with ERROR entries for the
normal "no todos yet" state. These tests pin the host-side pre-check
(``TodoWriteTool._host_path_missing``) that skips fs entirely for the local
backend, while sandbox backends keep probing fs with virtual paths.
"""
import asyncio
import os
from types import SimpleNamespace

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.sys_operation import OperationMode
from openjiuwen.harness.rails.task_planning_rail import TaskPlanningRail
from openjiuwen.harness.tools import TodoWriteTool


class _CountingFs:
    supports_conditional_write = True

    def __init__(self):
        self.read_file_calls = 0
        self.list_files_calls = 0

    async def read_file(self, path, mode="text", **kwargs):
        self.read_file_calls += 1
        if os.path.exists(path):
            with open(path, "rb") as fh:
                raw = fh.read()
            content = raw if mode == "bytes" else raw.decode("utf-8")
            return SimpleNamespace(
                code=StatusCode.SUCCESS.code, message="success",
                data=SimpleNamespace(content=content),
            )
        return SimpleNamespace(
            code=StatusCode.ERROR.code, message=f"File not found: {path}", data=None,
        )

    async def list_files(self, path, **kwargs):
        self.list_files_calls += 1
        if not os.path.isdir(path):
            return SimpleNamespace(
                code=StatusCode.ERROR.code, message=f"Path is not a directory: {path}", data=None,
            )
        return SimpleNamespace(code=StatusCode.SUCCESS.code, message="success", data=None)


def _make_tool(mode, tmp_path):
    fs = _CountingFs()
    operation = SimpleNamespace(mode=mode, fs=lambda: fs)
    return TodoWriteTool(tmp_path, operation=operation), fs


class TestHostPathMissing:
    def test_local_missing_file_skips_fs(self, tmp_path):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        missing = str(tmp_path / "todo" / "sess1" / "todo.json")
        todos, revision = asyncio.run(tool._read(missing))
        assert todos == []
        assert revision is None
        assert fs.read_file_calls == 0

    def test_local_existing_file_still_uses_fs(self, tmp_path):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        existing = tmp_path / "todo.json"
        existing.write_text("[]")
        todos, revision = asyncio.run(tool._read(str(existing)))
        assert fs.read_file_calls == 1
        assert todos == []
        assert revision is not None

    def test_sandbox_missing_file_keeps_fs_probe(self, tmp_path):
        tool, fs = _make_tool(OperationMode.SANDBOX, tmp_path)
        todos, revision = asyncio.run(tool._read("/virtual/todo/sess1/todo.json"))
        assert fs.read_file_calls == 1
        assert todos == []
        assert revision is None

    def test_relative_path_never_short_circuits(self, tmp_path):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        assert tool._host_path_missing("some/relative/todo.json") is False


class TestRailReadTodoFile:
    def test_local_missing_file_returns_empty_without_fs(self, tmp_path):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        missing = str(tmp_path / "todo" / "sess1" / "todo.json")
        result = asyncio.run(TaskPlanningRail._read_todo_file(tool, missing))
        assert result == (False, "")
        assert fs.read_file_calls == 0
        assert fs.list_files_calls == 0

    def test_local_existing_file_is_read_through_fs(self, tmp_path):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        existing = tmp_path / "todo.json"
        existing.write_text("[]")
        exists, content = asyncio.run(TaskPlanningRail._read_todo_file(tool, str(existing)))
        assert (exists, content) == (True, "[]")
        assert fs.read_file_calls == 1

    def test_sandbox_file_still_probes_fs(self, tmp_path):
        tool, fs = _make_tool(OperationMode.SANDBOX, tmp_path)
        result = asyncio.run(TaskPlanningRail._read_todo_file(tool, "/virtual/todo/sess1/todo.json"))
        assert fs.read_file_calls == 1
        assert fs.list_files_calls == 1
        assert result == (False, "")

    def test_tool_without_host_check_falls_back_to_fs(self, tmp_path):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        legacy_tool = SimpleNamespace(fs=fs)
        existing = tmp_path / "todo.json"
        existing.write_text("[]")
        exists, content = asyncio.run(TaskPlanningRail._read_todo_file(legacy_tool, str(existing)))
        assert (exists, content) == (True, "[]")
        assert fs.read_file_calls == 1

class TestHostPathMissingStatErrors:
    """Review follow-up (#4290): only a proven absence short-circuits fs."""

    @staticmethod
    def _stat_raiser(monkeypatch, target, error_factory):
        """Patch ``os.stat`` only for ``target`` so pytest's own IO keeps working."""
        real_stat = os.stat

        def _scoped(path, *args, **kwargs):
            if str(path) == str(target):
                raise error_factory()
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", _scoped)

    def test_unreadable_path_is_not_missing(self, tmp_path, monkeypatch):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        blocked = str(tmp_path / "blocked" / "todo.json")
        self._stat_raiser(monkeypatch, blocked, lambda: PermissionError(13, "Permission denied", blocked))

        assert tool._host_path_missing(blocked) is False

    def test_absent_path_is_missing(self, tmp_path, monkeypatch):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        target = str(tmp_path / "todo.json")
        self._stat_raiser(monkeypatch, target, lambda: FileNotFoundError(2, "No such file or directory", target))

        assert tool._host_path_missing(target) is True

    def test_unreadable_path_still_probes_fs(self, tmp_path, monkeypatch):
        tool, fs = _make_tool(OperationMode.LOCAL, tmp_path)
        blocked = str(tmp_path / "blocked" / "todo.json")
        self._stat_raiser(monkeypatch, blocked, lambda: PermissionError(13, "Permission denied", blocked))

        asyncio.run(tool._read(blocked))

        assert fs.read_file_calls == 1
