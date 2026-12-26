# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for host-visible sandbox reads."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openjiuwen.core.sys_operation.base import OperationMode
from openjiuwen.harness.workspace.host_visible_read import (
    read_host_text,
    sandbox_host_file_is_readable,
)


def test_local_mode_is_not_host_readable(tmp_path: Path) -> None:
    path = tmp_path / "note.md"
    path.write_text("hello\n", encoding="utf-8")
    sys_op = SimpleNamespace(mode=OperationMode.LOCAL)
    assert sandbox_host_file_is_readable(sys_op, path) is False


def test_sandbox_mode_requires_host_file(tmp_path: Path) -> None:
    present = tmp_path / "present.md"
    present.write_text("hello\n", encoding="utf-8")
    sys_op = SimpleNamespace(mode=OperationMode.SANDBOX)
    assert sandbox_host_file_is_readable(sys_op, present) is True
    assert sandbox_host_file_is_readable(sys_op, tmp_path / "missing.md") is False


@pytest.mark.asyncio
async def test_read_host_text_honors_head(tmp_path: Path) -> None:
    path = tmp_path / "skill.md"
    path.write_text("a\nb\nc\n", encoding="utf-8")
    assert await read_host_text(path) == "a\nb\nc\n"
    assert await read_host_text(path, head=2) == "a\nb\n"
    assert await read_host_text(path, head=-1) == ""
