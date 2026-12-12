# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Memory tool path validation must never resolve outside the memory root.

Regression: ``validate_memory_path`` only guarded ``..`` and a leading ``/``.
A backslash-absolute path (``\\etc\\evil.md``) slipped past the guard on POSIX
hosts (``os.path.basename`` keeps backslashes there), then ``_posix_join``
normalised it to ``/etc/evil.md`` and ``posixpath.join`` discarded the memory
prefix entirely -- arbitrary absolute-path read/write via the memory tools.
"""

from types import SimpleNamespace

import posixpath
import pytest

from openjiuwen.core.memory.lite import memory_tool_ops


@pytest.fixture
def workspace():
    return SimpleNamespace(
        get_node_path=lambda name: "/ws/memory" if name == "memory" else f"/ws/{name}",
        get_directory=lambda name: name,
    )


def test_posix_join_never_discards_memory_prefix():
    """A segment that normalises to an absolute path must not escape the root."""
    joined = memory_tool_ops._posix_join("/ws/memory", "/etc/evil.md")
    assert joined == "/ws/memory/etc/evil.md"


def test_rejects_backslash_absolute_path(workspace, monkeypatch):
    """A backslash-absolute path must be rejected like /etc/evil.md on POSIX hosts."""
    monkeypatch.setattr(memory_tool_ops, "os", SimpleNamespace(path=posixpath))
    ok, resolved = memory_tool_ops.validate_memory_path("\\etc\\evil.md", workspace)
    assert not ok, resolved


def test_rejects_posix_absolute_path(workspace):
    ok, resolved = memory_tool_ops.validate_memory_path("/etc/evil.md", workspace)
    assert not ok, resolved


def test_windows_style_relative_path_resolves_inside_memory(workspace):
    """A model replaying a Windows-style relative path still resolves normally."""
    ok, resolved = memory_tool_ops.validate_memory_path("memory\\USER.md", workspace)
    assert ok, resolved
    assert resolved == "/ws/USER.md"


def test_flat_and_daily_paths_still_resolve(workspace):
    ok, resolved = memory_tool_ops.validate_memory_path("USER.md", workspace)
    assert ok and resolved == "/ws/USER.md"
    ok, resolved = memory_tool_ops.validate_memory_path("2026-12-08.md", workspace)
    assert ok and resolved == "/ws/memory/daily_memory/2026-12-08.md"
