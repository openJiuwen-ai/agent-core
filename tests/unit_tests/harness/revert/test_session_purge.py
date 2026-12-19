# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Permanently deleting one host chat removes only the backup data it owns."""
import asyncio
import hashlib
import threading
from types import SimpleNamespace

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import RevertApproval, RevertManager, RevertStatus
from openjiuwen.harness.revert.workspace import WorkspaceSnapshot
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import agent, bash, model, runner  # noqa: F401


@pytest.mark.asyncio
async def test_offline_owner_purge_removes_metadata_and_private_copies(tmp_path, runner):
    storage = tmp_path / "backups"
    entries = []
    # Reuse a Core id under different hosts, including characters with SQL LIKE semantics.
    for owner in ("chat_a", "chatXa"):
        workspace = tmp_path / owner
        workspace.mkdir()
        source = workspace / "order.txt"
        outside = tmp_path / f"external-{owner}.txt"
        source.write_bytes(b"identical")
        outside.write_bytes(b"private outside")
        manager = RevertManager(storage_dir=storage, storage_owner=owner)
        command = f"printf changed > order.txt && printf external > {outside}"
        with scripted(model(bash(command, "c1", external=[str(outside)]))):
            await run(agent(workspace, manager), "edit both files", "core-id")
        store = manager._revert_store()
        await store.add_note("core-id", "queued for next round")
        plan = await manager.plan_revert("core-id", [1])
        objects = storage / "objects" / hashlib.sha256(owner.encode()).hexdigest()
        assert {b"identical", b"private outside"} <= {p.read_bytes() for p in objects.rglob("*") if p.is_file()}
        assert await manager.stored_session_id(owner) == "core-id"
        entries.append((manager, source, outside, plan, objects))

    old, a_file, a_external, a_plan, a_objects = entries[0]
    b, b_file, b_external, b_plan, b_objects = entries[1]
    assert old.release_session("core-id")  # Simulate worker shutdown.
    fresh = RevertManager(storage_dir=storage, storage_owner="chat_a")
    await fresh.delete_session("chat_a")
    await fresh.delete_session("chat_a")  # Repeat after a lost completion acknowledgement.
    assert not a_objects.exists() and b_objects.exists()
    assert a_file.read_bytes() == b"changed" and a_external.read_bytes() == b"external"
    assert not await fresh.list_rounds("core-id")
    assert not await fresh._revert_store().ops("core-id")
    assert not await fresh._revert_store().pending_notes("core-id")
    assert await fresh.stored_session_id("chat_a") is None
    prefix = f"revert:{hashlib.sha256(b'chat_a').hexdigest()}:"
    assert not await fresh._kv_store.get_by_prefix(prefix)  # Includes baseline and plan.
    assert await fresh._kv_store.get_by_prefix(f"revert:{hashlib.sha256(b'chatXa').hexdigest()}:")
    for manager in (fresh, b):
        with pytest.raises(BaseError, match="not waiting"):
            await manager.apply_revert(RevertApproval(plan_id=a_plan.plan_id))
    assert (await b.apply_revert(RevertApproval(plan_id=b_plan.plan_id))).status == RevertStatus.COMPLETED
    assert b_file.read_bytes() == b"identical" and b_external.read_bytes() == b"private outside"


@pytest.mark.asyncio
async def test_delete_drains_a_cancelled_background_copy_and_releases_the_workspace(tmp_path):
    owner = "host"
    manager = RevertManager(storage_dir=tmp_path / "backups", storage_owner=owner)
    manager.bind_workspace(tmp_path / "project", sandboxed=False)
    assert manager._workspace_lock.claim("inner") is None
    directory = manager._workspace.objects.root
    started, finish = threading.Event(), threading.Event()

    def late_write():
        started.set()
        assert finish.wait(5)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "copy").write_bytes(b"backup")

    copying = asyncio.create_task(manager._save_files(late_write))
    assert await asyncio.to_thread(started.wait, 3)
    copying.cancel()
    with pytest.raises(asyncio.CancelledError):
        await copying
    deleting = asyncio.create_task(manager.delete_session(owner))
    await asyncio.sleep(0)
    assert not deleting.done()
    finish.set()
    await deleting
    assert not directory.exists() and manager._workspace_lock.holder is None


@pytest.mark.asyncio
async def test_deletion_drains_an_accepted_confirmation_then_invalidates_other_plans(tmp_path, runner, monkeypatch):
    owner = "host"
    workspace = tmp_path / "orders"
    workspace.mkdir()
    manager = RevertManager(storage_dir=tmp_path / "backups", storage_owner=owner)
    with scripted(model(bash("printf edited > order.txt", "c1"))):
        await run(agent(workspace, manager), "create file", "inner")
    first = await manager.plan_revert("inner", [1])
    other = await manager.plan_revert("inner", [1])
    entered, resume = asyncio.Event(), asyncio.Event()
    apply_operation = manager._revert_operation

    async def apply_when_resumed(*args):
        entered.set()
        await resume.wait()
        return await apply_operation(*args)

    monkeypatch.setattr(manager, "_revert_operation", apply_when_resumed)
    applying = asyncio.create_task(manager.apply_revert(RevertApproval(plan_id=first.plan_id)))
    await asyncio.wait_for(entered.wait(), 5)
    draining = asyncio.create_task(manager.drain_reverts(owner))
    await asyncio.sleep(0)
    assert not draining.done()
    resume.set()
    assert (await applying).status == RevertStatus.COMPLETED
    await draining
    for action in (lambda: manager.apply_revert(RevertApproval(plan_id=other.plan_id)),
                   lambda: manager.decline_revert(other.plan_id),
                   lambda: manager.plan_revert("inner", [1])):
        with pytest.raises(BaseError, match="deleted"):
            await action()
    with pytest.raises(BaseError, match="expected the storage owner host, got inner"):
        await manager.delete_session("inner")  # The Core id is not the owner to delete.
    await manager.delete_session(owner)
    assert not await manager._revert_store().pending_notes("inner")


@pytest.mark.asyncio
async def test_a_round_ends_before_its_first_scan_and_deleting_still_waits_for_it(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "order.txt").write_text("5 boxes")
    started, finish = threading.Event(), threading.Event()
    scan = WorkspaceSnapshot.scan

    def slow_scan(snapshot, cache):  # A large workspace: the first scan outlives a short round.
        started.set()
        assert finish.wait(5)
        return scan(snapshot, cache)

    monkeypatch.setattr(WorkspaceSnapshot, "scan", slow_scan)
    manager = RevertManager(storage_dir=tmp_path / "backups", storage_owner="chat")
    manager.bind_workspace(project, sandboxed=False)
    inner = SimpleNamespace(get_session_id=lambda: "core-id")
    await manager.begin_round(inner, None, "hello")
    assert await asyncio.to_thread(started.wait, 3)
    await asyncio.wait_for(manager.end_round(inner), 2)  # A round without tool calls does not wait.

    deleting = asyncio.create_task(manager.delete_session("chat"))
    await asyncio.sleep(0.05)
    assert not deleting.done(), "the scan still copies into the chat's directory"
    finish.set()
    await deleting
    assert not (tmp_path / "backups" / "objects" / hashlib.sha256(b"chat").hexdigest()).exists()
