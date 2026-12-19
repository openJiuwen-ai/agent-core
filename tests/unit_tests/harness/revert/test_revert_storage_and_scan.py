# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Where revert keeps its copies, and what a scan does with paths it cannot read (B_20261209_0222).

The copies are readable by their owner only. A directory the scan cannot read is
recorded as unreadable instead of failing every call after it; so is one holding a
name that is not UTF-8. A path removed while the scan runs is left out.
"""
from __future__ import annotations

import errno
import os
import stat
import time
from pathlib import Path

import pytest

import openjiuwen.harness.revert.manager as manager_module
import openjiuwen.harness.revert.objects as objects_module
import openjiuwen.harness.revert.workspace as workspace_module
from openjiuwen.harness.revert import RevertStatus
from openjiuwen.harness.revert.external import resolve_paths
from openjiuwen.harness.revert.lock import WorkspaceLock
from openjiuwen.harness.revert.manager import RevertManager
from openjiuwen.harness.revert.manifest import Entry, EntryKind
from openjiuwen.harness.revert.models import ActionKind
from openjiuwen.harness.revert.objects import ObjectStore, _writable_again
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import agent, bash, manager, model, ops, revert, runner  # noqa: F401

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
not_root = pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root reads every directory")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix
@pytest.mark.asyncio
async def test_the_copies_of_backed_up_files_are_for_their_owner_only(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("TOKEN=secret")
    um = manager(tmp_path, kv_store=None)
    with scripted(model(bash("printf x > .env", "c1"))):
        await run(agent(ws, um), "rewrite the env file", "s1")

    storage = um.storage_dir
    assert _mode(storage) == 0o700 and _mode(storage / "objects") == 0o700 and _mode(storage / "locks") == 0o700
    assert _mode(storage / "revert.db") == 0o600
    stored = [p for p in (storage / "objects").rglob("*") if p.is_file()]
    assert stored and {_mode(p) for p in stored} == {0o400}


@posix
def test_storage_made_readable_by_an_earlier_version_is_made_private(tmp_path):
    storage = tmp_path / "revert"
    (storage / "objects").mkdir(parents=True)
    (storage / "locks").mkdir()
    (storage / "objects").chmod(0o755)
    um = RevertManager(storage_dir=storage)
    um._revert_store()
    assert _mode(storage / "objects") == 0o700 and _mode(storage / "locks") == 0o700
    assert _mode(storage / "revert.db") == 0o600


def test_the_default_storage_is_resolved_like_the_workspace(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "home").symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(manager_module, "DEFAULT_STORAGE_DIR", tmp_path / "home" / ".openjiuwen" / "revert")
    assert RevertManager().storage_dir == real / ".openjiuwen" / "revert"


@posix
@not_root
@pytest.mark.asyncio
async def test_a_directory_without_search_permission_does_not_stop_the_calls_after_it(tmp_path, runner):
    ws = tmp_path / "ws"
    (ws / "private").mkdir(parents=True)
    (ws / "private" / "key.txt").write_text("k")
    original = _mode(ws / "private")
    um = manager(tmp_path)
    try:
        with scripted(model(
            bash("chmod 600 private", "c1"),
            bash("printf x > other.txt", "c2"),
            bash("chmod 700 private", "c3"),
        )):
            await run(agent(ws, um), "lock it, write, unlock it", "s1")
        assert (ws / "other.txt").read_text() == "x", "the call after it ran"
        listed = await ops(um)
        assert all(not view.interrupted for view in listed.values()), "every call has its result"
        assert listed["printf x > other.txt"].files == ["other.txt"]

        plan, result = await revert(um, [2])
        assert not (ws / "other.txt").exists() and result.status == RevertStatus.COMPLETED
        plan, result = await revert(um, [1])
        assert [a.kind for op in plan.operations for a in op.actions].count(ActionKind.MODE) == 2
        assert _mode(ws / "private") == original
    finally:
        (ws / "private").chmod(0o700)


def _walk_with(monkeypatch, steps):
    monkeypatch.setattr(workspace_module.os, "walk", lambda *args, **kwargs: iter(steps))


def test_paths_removed_while_the_scan_runs_are_left_out(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "kept.txt").write_text("k")
    snapshot = WorkspaceSnapshot(ws, ObjectStore(tmp_path / "objects", size_cap=None))
    _walk_with(monkeypatch, [(str(ws), ["gone-dir", "gone-link"], ["gone-file", "kept.txt"])])
    manifest = snapshot.scan(None)
    assert set(manifest.entries) == {"kept.txt"} and not manifest.unreadable_dirs


def test_a_directory_holding_a_name_that_is_not_utf8_is_not_read(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "ok.txt").write_text("ok")
    snapshot = WorkspaceSnapshot(ws, ObjectStore(tmp_path / "objects", size_cap=None))
    _walk_with(monkeypatch, [(str(ws), ["sub"], []), (str(ws / "sub"), [], ["ok.txt", "bad-\udcff.txt"])])
    manifest = snapshot.scan(None)
    assert "sub" in manifest.entries and "sub/ok.txt" not in manifest.entries
    assert manifest.unreadable_dirs == {"sub"} and not manifest.observes("sub/ok.txt")


def test_a_rewrite_that_set_the_old_mtime_back_is_seen(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "notes.txt"
    target.write_text("aaaa")
    old = time.time_ns() - 3_600_000_000_000
    os.utime(target, ns=(old, old))
    snapshot = WorkspaceSnapshot(ws, ObjectStore(tmp_path / "objects", size_cap=None))
    first = snapshot.scan(None)
    time.sleep(0.01)
    with target.open("r+") as handle:  # Same inode, same size.
        handle.write("bbbb")
    os.utime(target, ns=(old, old))
    second = snapshot.scan(first)
    assert second.entries["notes.txt"].digest != first.entries["notes.txt"].digest


def test_a_link_reads_the_same_whatever_its_permissions():
    made_by_agent = Entry(EntryKind.LINK, mode=stat.S_IFLNK | 0o700, link="target")
    put_back = Entry(EntryKind.LINK, mode=stat.S_IFLNK | 0o755, link="target")
    assert made_by_agent.same_content(put_back)
    assert not made_by_agent.same_content(Entry(EntryKind.LINK, mode=stat.S_IFLNK | 0o700, link="other"))


def test_entries_recorded_before_ctime_was_kept_still_load():
    entry = Entry.from_list(["f", "d" * 64, 4, 1, 2, 0o100644, None])
    assert entry.ctime_ns == 0 and Entry.from_list(entry.to_list()) == entry


def test_a_file_on_another_volume_does_not_stop_cloning_the_rest(tmp_path, monkeypatch):
    source = tmp_path / "big.bin"
    source.write_bytes(b"x" * 10)
    store = ObjectStore(tmp_path / "objects", size_cap=1)
    monkeypatch.setattr(objects_module, "clone_file", lambda *_: errno.EXDEV)
    assert store.put(source, 10) is None, "copied, so the cap applies"
    assert store._clones, "the next file may clone"
    monkeypatch.setattr(objects_module, "clone_file", lambda *_: errno.ENOTSUP)
    store.put(source, 10)
    assert not store._clones, "this file system cannot clone"


def test_a_read_only_copy_is_deleted_after_its_flag_is_cleared(tmp_path):
    copy = tmp_path / "copy"
    copy.write_text("x")
    copy.chmod(0o400)
    _writable_again(os.unlink, str(copy), None)
    assert not copy.exists()


def test_a_lock_file_that_cannot_be_made_is_a_reason_not_an_error(tmp_path):
    (tmp_path / "locks").write_text("a file where the directory should be")
    refusal = WorkspaceLock(tmp_path / "locks" / "ws.lock").claim("s1")
    assert refusal and refusal.startswith("the workspace lock file") and "could not be opened" in refusal


@posix
@not_root
def test_a_declared_path_under_a_directory_without_search_permission_is_reported_not_raised(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o600)
    try:
        assert resolve_paths([str(locked / "config")], tmp_path) == [locked / "config"]
    finally:
        locked.chmod(0o700)


def test_a_directory_replaced_by_a_link_keeps_the_target_permissions(tmp_path):
    root, target = tmp_path / "project", tmp_path / "elsewhere"
    root.mkdir()
    target.mkdir(mode=0o755)
    (root / "private").symlink_to(target, target_is_directory=True)  # Was a directory when the call ran.
    snapshot = WorkspaceSnapshot(root, ObjectStore(tmp_path / "objects", size_cap=None))
    assert snapshot.set_mode("private", 0o700) == "it is no longer a directory"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
