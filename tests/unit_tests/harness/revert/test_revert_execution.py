# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Confirmed revert effects, durable retries, admission and filesystem boundaries."""

import asyncio
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import EffectOutcome, RevertApproval, RevertManager, RevertStatus
from openjiuwen.core.sys_operation.shell_process_registry import ShellProcessRegistry
from openjiuwen.harness.revert.manifest import Entry, EntryKind
from openjiuwen.harness.revert.models import Change, ChangeKind, OperationRecord, OpStatus
from openjiuwen.harness.revert.objects import ObjectStore
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot
from tests.unit_tests.harness.revert.support import revert


@pytest.fixture
def snapshot(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    return WorkspaceSnapshot(root, ObjectStore(tmp_path / "backup", size_cap=None))


@pytest.mark.parametrize("action", ["write", "delete", "chmod", "environment"])
def test_restore_requires_real_parent_directories(snapshot, action):
    (snapshot.root / "reports").symlink_to("unavailable", target_is_directory=True)
    path = "reports/item"
    if action == "environment":
        assert snapshot.remove_environment(path)
    elif action == "chmod":
        assert snapshot.set_mode(path, 0o700)
    else:
        wanted = Entry(EntryKind.DIR, mode=0o700) if action == "write" else None
        assert snapshot.apply({path: wanted}).failed == [path]
    assert (snapshot.root / "reports").is_symlink()
    assert not (snapshot.root / "unavailable").exists()


@pytest.mark.parametrize("replacement", ["file", "link"])
@pytest.mark.parametrize("children", [False, True])
@pytest.mark.asyncio
async def test_restore_replaced_directory_and_its_final_mode(tmp_path, replacement, children):
    ws = tmp_path / "workspace"
    parent = ws / "reports"
    parent.mkdir(parents=True)
    manager = RevertManager(storage_dir=tmp_path / "backups")
    manager.bind_workspace(ws, sandboxed=False)
    manager._select_snapshot("s1")
    if children:
        (parent / "a.csv").write_text("original")
    parent.chmod(0o500)
    before = manager._workspace.scan(None)
    parent.chmod(0o700)
    if children:
        (parent / "a.csv").unlink()
    parent.rmdir()
    if replacement == "file":
        parent.write_text("replacement")
    else:
        parent.symlink_to("unavailable", target_is_directory=True)
    after = manager._workspace.scan(None)
    changes = [Change(kind=ChangeKind.PATH, key=key, before=entry.to_list(),
                      after=after.entries[key].to_list() if key in after.entries else None)
               for key, entry in before.entries.items()]
    store = manager._revert_store()
    await store.put_op(OperationRecord(session_id="s1", workspace_key=manager._workspace_key, op_id=await store.next_op_id("s1"), round=1,
                                       tool_name="bash", status=OpStatus.SUCCEEDED, changes=changes))
    try:
        plan, result = await revert(manager, [1])
        assert any(a.target == "reports" and a.kind.value == "write" for a in plan.operations[0].actions)
        assert result.status == RevertStatus.COMPLETED
        assert parent.is_dir() and not parent.is_symlink()
        assert stat.S_IMODE(parent.stat().st_mode) == 0o500
        if children:
            assert (parent / "a.csv").read_text() == "original"
    finally:
        if parent.is_dir() and not parent.is_symlink():
            parent.chmod(0o700)


def test_environment_removal_verifies_absence_and_preserves_link_target(snapshot, monkeypatch):
    target = snapshot.root / "project-data"
    target.mkdir()
    link = snapshot.root / ".venv"
    link.symlink_to(target, target_is_directory=True)
    assert snapshot.remove_environment(".venv") is None
    assert target.is_dir() and not os.path.lexists(link)
    link.mkdir()
    monkeypatch.setattr(snapshot, "_remove", lambda _: None)
    assert "still exists" in snapshot.remove_environment(".venv")
    monkeypatch.setattr(snapshot, "_remove", Mock(side_effect=PermissionError("locked")))
    assert "locked" in snapshot.remove_environment(".venv")


async def command_record(manager, commands):
    store = manager._revert_store()
    await store.put_op(OperationRecord(session_id="s1", workspace_key=manager._workspace_key, op_id=await store.next_op_id("s1"), round=1,
                                       tool_name="bash", status=OpStatus.SUCCEEDED, generated_revert=commands))


@pytest.mark.asyncio
async def test_retry_after_restart_only_dispatches_the_unfinished_command(tmp_path, monkeypatch):
    store = tmp_path / "backups"
    manager = RevertManager(storage_dir=store)
    await command_record(manager, ["first", "second"])
    dispatch = AsyncMock(side_effect=[(EffectOutcome.REVERTED, "ok"), (EffectOutcome.FAILED, "busy")])
    monkeypatch.setattr(manager, "_run_command", dispatch)
    _, result = await revert(manager, [1])
    assert result.status == RevertStatus.PARTIAL and dispatch.await_count == 2
    restarted = RevertManager(storage_dir=store)
    dispatch = AsyncMock(return_value=(EffectOutcome.REVERTED, "ok"))
    monkeypatch.setattr(restarted, "_run_command", dispatch)
    plan, result = await revert(restarted, [1])
    assert [(a.action_id, a.target) for a in plan.operations[0].actions] == [("1:2", "second")]
    assert result.status == RevertStatus.COMPLETED and dispatch.await_count == 1


@pytest.mark.asyncio
async def test_interrupted_command_with_unknown_result_is_not_replayed(tmp_path, monkeypatch):
    manager = RevertManager(storage_dir=tmp_path)
    await command_record(manager, ["first"])
    monkeypatch.setattr(manager, "_run_command", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await revert(manager, [1])
    restarted = RevertManager(storage_dir=tmp_path)
    dispatch = AsyncMock()
    monkeypatch.setattr(restarted, "_run_command", dispatch)
    _, result = await revert(restarted, [1])
    assert result.status == RevertStatus.PARTIAL and "unknown" in result.operations[0].actions[0].message
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_round_waits_for_confirmed_human_revert(tmp_path, monkeypatch):
    manager = RevertManager(storage_dir=tmp_path)
    await command_record(manager, ["first"])
    entered, resume = asyncio.Event(), asyncio.Event()

    async def paused_command(*_args):
        entered.set()
        await resume.wait()
        return EffectOutcome.REVERTED, ""

    monkeypatch.setattr(manager, "_run_command", paused_command)
    plan = await manager.plan_revert("s1", [1])
    applying = asyncio.create_task(manager.apply_revert(RevertApproval(plan_id=plan.plan_id)))
    await asyncio.wait_for(entered.wait(), timeout=5)
    session = SimpleNamespace(get_session_id=lambda: "s1")
    starting = asyncio.create_task(manager.begin_round(session, None))
    try:
        await asyncio.sleep(0)
        assert not starting.done() and "s1" not in manager._running
    finally:
        resume.set()
        await asyncio.gather(applying, starting)
    assert await manager._revert_store().current_round("s1") == 1


def test_stop_uses_only_the_original_ownership_handle():
    registry = ShellProcessRegistry()
    process, owner = Mock(pid=42), Mock()
    registry.adopt(registry.reserve("s1"), process, owner)
    receipt = registry.background_receipt(process)
    try:
        assert receipt and registry.background_receipt(Mock(pid=42)) is None
        assert not ShellProcessRegistry().stop_background(receipt)[0]
        owner.close_verified.side_effect = PermissionError("denied")
        assert not registry.stop_background(receipt)[0]
        owner.close_verified.side_effect = None
        assert registry.stop_background(receipt)[0]
        assert registry.stop_background(receipt) == (True, "already exited")
        assert owner.close_verified.call_count == 2
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_successful_reverse_command_is_not_repeated_after_file_failure(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "receipt").write_text("recorded")
    manager = RevertManager(storage_dir=tmp_path / "backup")
    manager.bind_workspace(ws, sandboxed=False)
    manager._select_snapshot("s1")
    entry = manager._workspace.scan(None).entries["receipt"]
    store = manager._revert_store()
    await store.put_op(OperationRecord(session_id="s1", workspace_key=manager._workspace_key, op_id=await store.next_op_id("s1"), round=1,
                                       tool_name="bash", status=OpStatus.SUCCEEDED, generated_revert=["reverse"],
                                       changes=[Change(kind=ChangeKind.PATH, key="receipt", after=entry.to_list())]))
    dispatch = AsyncMock(return_value=(EffectOutcome.REVERTED, "ok"))
    monkeypatch.setattr(manager, "_run_command", dispatch)
    with monkeypatch.context() as fault:
        fault.setattr(manager._workspace, "_remove", Mock(side_effect=PermissionError("file busy")))
        _, result = await revert(manager, [1])
        assert result.status == RevertStatus.PARTIAL and (ws / "receipt").is_file()
        assert result.operations[0].actions[1].message == "file busy"
    plan, result = await revert(manager, [1])
    assert [a.target for a in plan.operations[0].actions] == ["receipt"]
    assert result.status == RevertStatus.COMPLETED and not (ws / "receipt").exists()
    dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_aborting_cannot_revive_an_owner_after_purge(tmp_path):
    manager = RevertManager(storage_dir=tmp_path, storage_owner="chat")
    await manager.delete_session("chat")
    manager.unblock_session("chat")
    session = SimpleNamespace(get_session_id=lambda: "inner")
    with pytest.raises(BaseError, match="deleted"):
        await manager.begin_round(session, None)


@pytest.mark.asyncio
async def test_confirmation_only_claims_its_original_workspace(tmp_path):
    roots = [tmp_path / name for name in ("original", "other")]
    for directory in roots:
        directory.mkdir()
        (directory / "receipt").write_text("same content")

    def bound(directory):
        manager = RevertManager(storage_dir=tmp_path / "records", storage_owner="owner")
        manager.bind_workspace(directory, sandboxed=False)
        return manager

    original = bound(roots[0])
    entry = original._workspace.scan(None).entries["receipt"]
    store = original._revert_store()
    await store.put_op(OperationRecord(session_id="s1", workspace_key=original._workspace_key,
                                       op_id=await store.next_op_id("s1"), round=1, tool_name="write_file",
                                       status=OpStatus.SUCCEEDED,
                                       changes=[Change(kind=ChangeKind.PATH, key="receipt", after=entry.to_list())]))
    plan = await original.plan_revert("s1", [1])
    changed_root = bound(roots[1])
    with pytest.raises(BaseError, match="different workspace"):
        await changed_root.apply_revert(RevertApproval(plan_id=plan.plan_id))
    with pytest.raises(BaseError, match="no operation"):
        await changed_root.plan_revert("s1", [1])
    assert (roots[1] / "receipt").read_text() == "same content"

    holder = bound(roots[0])
    assert holder._workspace_lock.claim("s2") is None
    with pytest.raises(BaseError, match="already has revert"):
        await original.apply_revert(RevertApproval(plan_id=plan.plan_id))
    assert (roots[0] / "receipt").exists()
    assert holder.release_session("s2")
    with pytest.raises(BaseError, match="invalid command"):
        await original.apply_revert(RevertApproval(plan_id=plan.plan_id, cancelled_actions=["1:1"]))
    # An invalid approval drops a newly acquired lock, but preserves a pre-existing claim.
    assert holder._workspace_lock.claim("s2") is None
    assert holder.release_session("s2")
    assert original._workspace_lock.claim("s1") is None
    with pytest.raises(BaseError, match="invalid command"):
        await original.apply_revert(RevertApproval(plan_id=plan.plan_id, cancelled_actions=["1:1"]))
    assert holder._workspace_lock.claim("s2") is not None
    result = await original.apply_revert(RevertApproval(plan_id=plan.plan_id))
    assert result.status == RevertStatus.COMPLETED and not (roots[0] / "receipt").exists()
    assert original.release_session("s1")


@pytest.mark.asyncio
async def test_missing_command_receipt_requires_explicit_verification(tmp_path, monkeypatch):
    manager = RevertManager(storage_dir=tmp_path)
    await command_record(manager, ["change version"])
    invoke = AsyncMock(side_effect=TimeoutError("receipt lost"))
    monkeypatch.setattr(manager, "_invoke_tool", invoke)
    _, result = await revert(manager, [1])
    assert result.operations[0].actions[0].outcome == EffectOutcome.UNKNOWN
    restarted = RevertManager(storage_dir=tmp_path)
    monkeypatch.setattr(restarted, "_invoke_tool", invoke)
    plan, retry = await revert(restarted, [1])
    assert plan.operations[0].actions[0].requires_verification
    assert retry.status == RevertStatus.PARTIAL
    _, resolved = await revert(restarted, [1], verified_actions=["1:1"])
    assert resolved.status == RevertStatus.COMPLETED
    assert "人工已核实" in resolved.note
    invoke.assert_awaited_once()


def test_unreadable_directory_preserves_children_and_can_be_reopened(snapshot):
    from openjiuwen.harness.revert.workspace import changed_paths

    directory = snapshot.root / "archive"
    directory.mkdir(mode=0o700)
    note = directory / "receipt"
    note.write_text("before")
    before = snapshot.scan(None)
    try:
        note.write_text("after")
        directory.chmod(0)
        after = snapshot.scan(None)
        if "archive" not in after.unreadable_dirs:
            pytest.skip("this account can read a mode-0000 directory")
        assert set(changed_paths(before, after)) == {"archive"}
        assert set(changed_paths(after, before)) == {"archive"}
        report = snapshot.apply({"archive/receipt": before.entries["archive/receipt"]}, modes={"archive": 0o500})
        assert not report.failed and note.read_text() == "before"
        assert stat.S_IMODE(directory.stat().st_mode) == 0o500
    finally:
        directory.chmod(0o700)


@pytest.mark.asyncio
async def test_skipped_operation_propagates_its_other_objects(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    manager = RevertManager(storage_dir=tmp_path / "db", storage_owner="s1")
    manager.bind_workspace(root, sandboxed=False)
    store = manager._revert_store()
    for keys in (["a"], ["a", "b"], ["b"]):
        op_id = await store.next_op_id("s1")
        before = manager._workspace.scan(None)
        for key in keys:
            (root / key).write_text(str(op_id))
        after = manager._workspace.scan(None)
        changes = [Change(kind=ChangeKind.PATH, key=k, before=before.entries[k].to_list() if k in before.entries else None,
                          after=after.entries[k].to_list()) for k in keys]
        await store.put_op(OperationRecord(session_id="s1", workspace_key=manager._workspace_key,
                                           op_id=op_id, round=1, tool_name="bash", status=OpStatus.SUCCEEDED,
                                           changes=changes))
    with monkeypatch.context() as fault:
        fault.setattr(manager._workspace.objects, "materialize", Mock(side_effect=PermissionError("busy")))
        _, result = await revert(manager, [1])
    outcomes = [[a.outcome for a in op.actions] for op in result.operations]
    assert outcomes == [[EffectOutcome.FAILED], [EffectOutcome.SKIPPED] * 2, [EffectOutcome.SKIPPED]]
    assert (root / "a").read_text() == "2"
    _, result = await revert(manager, [1])
    assert result.status == RevertStatus.COMPLETED and not (root / "a").exists()


@pytest.mark.asyncio
async def test_node_manager_change_invalidates_confirmation(tmp_path):
    root = tmp_path / "project"
    (root / "node_modules").mkdir(parents=True)
    (root / "package.json").write_text("{}")
    manager = RevertManager(storage_dir=tmp_path / "records", storage_owner="s1")
    manager.bind_workspace(root, sandboxed=False)
    store = manager._revert_store()
    await store.put_op(OperationRecord(session_id="s1", workspace_key=manager._workspace_key,
        op_id=await store.next_op_id("s1"), round=1, tool_name="bash", status=OpStatus.SUCCEEDED,
        changes=[Change(kind=ChangeKind.PACKAGE, key="node_modules::sample", before="1", after="2")],
        packages_before={"node_modules": {"sample": "1"}}, packages_after={"node_modules": {"sample": "2"}}))
    plan = await manager.plan_revert("s1", [1])
    assert plan.operations[0].actions[0].environment_manager == "npm"
    (root / "pnpm-lock.yaml").touch()
    with pytest.raises(BaseError, match="changed since"):
        await manager.apply_revert(RevertApproval(plan_id=plan.plan_id))


def test_touching_an_external_file_does_not_schedule_restoration(snapshot, tmp_path):
    from openjiuwen.harness.revert.external import back_up_paths, backup_changed, record_after

    path = tmp_path / "note"
    path.write_text("unchanged")
    backup, = back_up_paths([str(path)], snapshot.root, snapshot.root, snapshot.objects.root,
                            snapshot.objects, None)
    mtime = path.stat().st_mtime_ns + 3_000_000_000
    os.utime(path, ns=(mtime, mtime))
    assert not backup_changed(record_after(backup, None))


def test_materialize_clones_when_available_and_copies_on_fallback(snapshot, monkeypatch):
    import sys
    from openjiuwen.harness.revert import objects

    source = snapshot.root / "original"
    source.write_bytes(b"snapshot content")
    digest = snapshot.objects.put(source, source.stat().st_size)
    entry = snapshot.scan(None).entries["original"]
    if sys.platform == "darwin" and snapshot.objects._clones:
        with monkeypatch.context() as fault:
            fault.setattr(objects.shutil, "copyfileobj", Mock(side_effect=AssertionError("clone unexpectedly copied")))
            assert not snapshot.apply({"cloned": entry}).failed
        assert (snapshot.root / "cloned").read_bytes() == source.read_bytes()
    store = ObjectStore(snapshot.objects.root, size_cap=None, use_clones=False)
    store.materialize(digest, snapshot.root / "copied", 0o600)
    assert (snapshot.root / "copied").read_bytes() == source.read_bytes()


@pytest.mark.asyncio
async def test_another_process_owning_the_workspace_refuses_confirmation(tmp_path):
    import sys

    pytest.importorskip("fcntl")
    workspace = tmp_path / "work"
    workspace.mkdir()
    manager = RevertManager(storage_dir=tmp_path / "db", storage_owner="s1")
    manager.bind_workspace(workspace, sandboxed=False)
    await command_record(manager, ["example"])
    plan = await manager.plan_revert("s1", [1])
    lock_path = manager._workspace_lock.path
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import fcntl, sys\nwith open(sys.argv[1], 'a') as f:\n"
        "    fcntl.flock(f, fcntl.LOCK_EX)\n    print('ready', flush=True)\n    sys.stdin.read(1)",
        str(lock_path), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert (await asyncio.wait_for(child.stdout.readline(), 5)).strip() == b"ready"
        with pytest.raises(BaseError, match="another process"):
            await manager.apply_revert(RevertApproval(plan_id=plan.plan_id))
        assert len(await manager._revert_store().ops("s1")) == 1
    finally:
        child.stdin.close()
        await asyncio.wait_for(child.wait(), 5)


@pytest.mark.asyncio
async def test_old_process_receipt_cannot_be_confirmed_after_restart(tmp_path):
    manager = RevertManager(storage_dir=tmp_path)
    await manager._revert_store().put_op(OperationRecord(
        session_id="s1", workspace_key=manager._workspace_key, round=1, op_id=1, tool_name="bash",
        status=OpStatus.SUCCEEDED, pid=42, ownership_receipt="previous-worker/handle",
    ))
    with pytest.raises(BaseError, match="ownership handle"):
        await manager.plan_revert("s1", [1])


@pytest.mark.asyncio
async def test_expired_process_receipt_still_allows_independent_file_restore(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "receipt").write_text("created")
    manager = RevertManager(storage_dir=tmp_path / "records", storage_owner="s1")
    manager.bind_workspace(root, sandboxed=False)
    after = manager._workspace.scan(None).entries["receipt"]
    store = manager._revert_store()
    await store.put_op(OperationRecord(
        session_id="s1", workspace_key=manager._workspace_key, round=1, op_id=await store.next_op_id("s1"),
        tool_name="bash", status=OpStatus.SUCCEEDED, pid=42, ownership_receipt="retired/first",
        changes=[Change(kind=ChangeKind.PROCESS, key="42"),
                 Change(kind=ChangeKind.PATH, key="receipt", after=after.to_list())],
    ))
    await store.put_op(OperationRecord(
        session_id="s1", workspace_key=manager._workspace_key, round=2, op_id=await store.next_op_id("s1"),
        tool_name="bash", status=OpStatus.SUCCEEDED, pid=42, ownership_receipt="retired/second",
        changes=[Change(kind=ChangeKind.PROCESS, key="42")],
    ))
    plan, result = await revert(manager, [1])
    [operation] = plan.operations
    assert operation.op_id == 1 and operation.blockers
    assert [(a.kind.value, a.action_id) for a in operation.actions] == [("delete", "1:2")]
    assert result.status == RevertStatus.PARTIAL and not (root / "receipt").exists()


@pytest.mark.skipif(os.name != "posix", reason="directory file descriptors are POSIX specific")
def test_external_capture_reads_nested_file_from_its_open_parent(snapshot, tmp_path, monkeypatch):
    from openjiuwen.harness.revert import external

    tree = tmp_path / "external"
    folder = tree / "nested"
    folder.mkdir(parents=True)
    (folder / "sample").write_bytes(b"original")
    read = external._read_regular
    opened = []

    def checked(name, fd, expected, objects):
        assert name == "sample" and os.path.samestat(os.fstat(fd), folder.stat())
        opened.append(name)
        return read(name, fd, expected, objects)

    monkeypatch.setattr(external, "_read_regular", checked)
    entries, error = external.capture(tree, snapshot.objects, None)
    assert error is None and opened == ["sample"]
    assert snapshot.objects.has(entries["external/nested/sample"].digest)
