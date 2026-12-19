# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Failure paths during workspace scans and file restoration."""
from __future__ import annotations

import errno
import os

import pytest

from openjiuwen.core.sys_operation.anchored_directory import open_windows_file
from openjiuwen.harness.revert.objects import ObjectStore
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot


def test_missing_git_keeps_build_outputs_in_snapshot(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    build = root / "build"
    build.mkdir(parents=True)
    (build / "report.txt").write_text("report")
    monkeypatch.setenv("PATH", str(tmp_path / "no-executables"))
    store = ObjectStore(tmp_path / "objects", size_cap=None, use_clones=False)

    manifest = WorkspaceSnapshot(root, store).scan(None)

    assert store.has(manifest.entries["build/report.txt"].digest)


def test_materialize_closes_descriptor_when_stream_creation_fails(tmp_path, monkeypatch):
    store = ObjectStore(tmp_path / "objects", size_cap=None, use_clones=False)
    destination = tmp_path / "report.txt"
    destination.write_bytes(b"original")
    digest = store.put(destination, len(b"original"))
    destination.write_bytes(b"current")
    opened = []

    def fail_fdopen(fd, *args, **kwargs):
        opened.append(fd)
        raise OSError(errno.EMFILE, "cannot open stream")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", fail_fdopen)
        with pytest.raises(OSError, match="cannot open stream"):
            store.materialize(digest, destination, 0o600)
    assert len(opened) == 1
    with pytest.raises(OSError) as error:
        os.fstat(opened[0])
    assert error.value.errno == errno.EBADF
    assert destination.read_bytes() == b"current"
    assert list(tmp_path.glob(".revert-*")) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_restore_can_replace_a_file_after_its_read_handle_closes(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    report = workspace / "report.txt"
    report.write_bytes(b"original")
    store = ObjectStore(tmp_path / "objects", size_cap=None, use_clones=False)
    snapshot = WorkspaceSnapshot(workspace, store)
    original = snapshot.scan(None).entries["report.txt"]
    report.write_bytes(b"current")

    # FILE_SHARE_READ permits readers but denies replacement while this handle is open.
    with open_windows_file(report, access=0x80000000, sharing=0x00000001, flags=0):
        blocked = snapshot.apply({"report.txt": original})
        assert blocked.failed == ["report.txt"]
        assert report.read_bytes() == b"current"
        assert list(workspace.glob(".revert-*")) == []

    restored = snapshot.apply({"report.txt": original})
    assert restored.failed == []
    assert restored.written == ["report.txt"]
    assert report.read_bytes() == b"original"
    assert list(workspace.glob(".revert-*")) == []
