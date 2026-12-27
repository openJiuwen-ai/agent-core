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


def _sandbox_sys_op(*, sandbox_type: str, sharing: str | None = None) -> SimpleNamespace:
    extra = {}
    if sharing is not None:
        extra["preserve_file_sharing_mode"] = sharing
    return SimpleNamespace(
        mode=OperationMode.SANDBOX,
        sandbox_gateway_config=SimpleNamespace(
            launcher_config=SimpleNamespace(
                sandbox_type=sandbox_type,
                extra_params=extra,
            )
        ),
    )


def test_sandbox_mode_requires_host_file(tmp_path: Path) -> None:
    present = tmp_path / "present.md"
    present.write_text("hello\n", encoding="utf-8")
    sys_op = SimpleNamespace(mode=OperationMode.SANDBOX)
    assert sandbox_host_file_is_readable(sys_op, present) is True
    assert sandbox_host_file_is_readable(sys_op, tmp_path / "missing.md") is False


def test_non_mount_sandbox_stays_off_host_read(tmp_path: Path) -> None:
    present = tmp_path / "present.md"
    present.write_text("hello\n", encoding="utf-8")
    aio = _sandbox_sys_op(sandbox_type="aio")
    assert sandbox_host_file_is_readable(aio, present) is False
    mounted = _sandbox_sys_op(sandbox_type="jiuwenbox", sharing="mount")
    assert sandbox_host_file_is_readable(mounted, present) is True
    boxed = _sandbox_sys_op(sandbox_type="jiuwenbox")
    assert sandbox_host_file_is_readable(boxed, present) is True


@pytest.mark.asyncio
async def test_read_host_text_honors_head(tmp_path: Path) -> None:
    path = tmp_path / "skill.md"
    path.write_text("a\nb\nc\n", encoding="utf-8")
    assert await read_host_text(path) == "a\nb\nc\n"
    assert await read_host_text(path, head=2) == "a\nb\n"
    assert await read_host_text(path, head=-1) == ""
