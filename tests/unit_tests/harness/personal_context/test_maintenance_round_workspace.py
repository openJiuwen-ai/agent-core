from __future__ import annotations

import asyncio
import errno
import json
import os
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from openjiuwen.core.foundation.llm import AssistantMessage, UserMessage
from openjiuwen.harness.personal_context import agent_support, context_levels
from openjiuwen.harness.personal_context import knowledge_maintenance as maintenance
from openjiuwen.harness.personal_context.agent_support import _agent_error
from openjiuwen.harness.personal_context.context_retirement import active_sandbox_ids, run_may_be_active
from openjiuwen.harness.personal_context.path_safety import extended_path
from tests.unit_tests.harness.personal_context.agent_runtime_helpers import _patch_agent_runtime
from tests.unit_tests.harness.personal_context.test_knowledge_maintenance import _config, _library


@pytest.mark.asyncio
async def test_round_copies_library_once_resets_failed_draft_and_rescans_collection(tmp_path, monkeypatch):
    # Verify the production bound, then use five instead of twelve pages
    # for three real batches (failed, then two successful) and cache reuse.
    assert maintenance.INDEPENDENT_BATCH == 5
    monkeypatch.setattr(maintenance, "INDEPENDENT_BATCH", 2)
    root = _library(tmp_path, 5)
    source_root = tmp_path / "workspace/source-meta"
    source_name = next(source_root.glob("*.md")).name
    source_text = (source_root / source_name).read_bytes()
    library_before = maintenance.workspace.snapshot(root)
    source_before = maintenance.workspace.snapshot(source_root)
    copies, increments, calls, releases = [], [], [], []
    preexisting = "研发/资料0.md"
    latest = "研发/资料4.md"
    source_copy_name = source_name
    expected_latest = (root / latest).read_bytes() + b"\nCollection revision.\n"
    other_source = source_root / source_name
    workers = threading.get_ident()
    original_copy, original_copy2 = maintenance.workspace.copy, maintenance.shutil.copy2
    release = maintenance.release_sandbox

    def whole_copy(source, target):
        assert threading.get_ident() != workers
        copies.append((Path(source), Path(target)))
        return original_copy(source, target)

    def file_copy(source, target, *args, **kwargs):
        if "knowledge-maintenance" in str(target):
            increments.append(Path(target).name)
        return original_copy2(source, target, *args, **kwargs)

    def checked_release(lease):
        releases.append(lease)
        return release(lease)

    async def writer(**kwargs):
        sandbox = kwargs["sandbox_path"]
        records = json.loads(extended_path(sandbox / "inputs/briefing.md").read_text(encoding="utf-8"))
        selected = [doc["path"] for doc in records["documents"]]
        calls.append((sandbox, selected))
        if len(calls) == 1:
            maintenance.workspace.write(sandbox / "context" / preexisting, b"failed draft")
            maintenance.workspace.write(sandbox / "context" / "rogue.md", b"discarded")
            maintenance.workspace.write(sandbox / "materialized-source" / source_copy_name, b"corrupted draft")
            maintenance.workspace.write(sandbox / "tmp" / "old.md", b"stale instructions")
            maintenance.workspace.write(sandbox / "extra.md", b"stale scratch")
            # Another writer committed a new version while this failed batch ran.
            maintenance.workspace.write(root / latest, expected_latest)
            raise _agent_error("synthetic rejected work", repair_exhausted=True, fallback_allowed=False)
        assert not extended_path(sandbox / "context/rogue.md").exists()
        assert not extended_path(sandbox / "tmp/old.md").exists()
        assert not extended_path(sandbox / "extra.md").exists()
        assert extended_path(sandbox / "context" / preexisting).read_bytes() == (root / preexisting).read_bytes()
        assert extended_path(sandbox / "context" / latest).read_bytes() == expected_latest
        assert extended_path(sandbox / "materialized-source" / source_copy_name).read_bytes() == source_text
        assert other_source.read_bytes() == source_text
        output = json.dumps({"completed": True, "reviewed": selected})
        assert await kwargs["validate_result"](output, sandbox) == []
        return output

    monkeypatch.setattr(maintenance.workspace, "copy", whole_copy)
    monkeypatch.setattr(maintenance.shutil, "copy2", file_copy)
    monkeypatch.setattr(maintenance, "run_personal_context_agent", writer)
    monkeypatch.setattr(maintenance, "release_sandbox", checked_release)
    report = await maintenance.run_round(home=tmp_path, config=_config(maintenance_max_documents=5),
        pipeline=None, request={"kind": "manual", "id": "cached-round"}, should_stop=lambda: False,
        report={}, progress=lambda _: None)
    assert report["status"] == "partial"
    assert [len(selected) for _, selected in calls] == [2, 2, 1]
    assert len({sandbox for sandbox, _ in calls}) == 1 and len(releases) == 1
    assert len(copies) == 3
    assert sorted(increments) == sorted([Path(latest).name, Path(latest).name, Path(preexisting).name, source_name])
    assert not list((tmp_path / "workspace/sandboxes/knowledge-maintenance").glob("*"))
    assert maintenance.workspace.snapshot(source_root) == source_before
    after = maintenance.workspace.snapshot(root)
    assert {path for path in after if after[path] != library_before[path]} == {latest}
    assert report["document_count"] == 3
    assert list(context_levels.read_levels(tmp_path).values()).count("agent") == 3


def test_private_sync_replaces_file_directory_and_discards_residual_empty_directory(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    maintenance.workspace.write(source / "swap" / "inside.md", b"new directory")
    maintenance.workspace.write(source / "reverse", b"now file")
    maintenance.workspace.write(target / "swap", b"old file")
    maintenance.workspace.write(target / "reverse" / "inside.md", b"obsolete directory")
    (target / "empty").mkdir()
    expected = maintenance.workspace.snapshot(source)
    maintenance._sync_private_tree(source, target, expected)
    assert maintenance.workspace.snapshot(target) == expected
    assert (target / "swap").is_dir() and (target / "reverse").is_file()
    assert not (target / "empty").exists()


def test_private_cache_rejects_hardlinks_before_reuse(tmp_path):
    root = _library(tmp_path)
    sources = tmp_path / "workspace/source-meta"
    cache = maintenance._maintenance_round_workspace(tmp_path)
    cache.acquire()
    try:
        initial = maintenance.workspace.snapshot(root)
        initial_source = maintenance.workspace.snapshot(sources)
        cache.prepare(root, sources, initial, initial_source)
        original = root / "研发/资料0.md"
        link = cache.sandbox / "context/rogue.md"
        try:
            os.link(extended_path(original), extended_path(link))
        except OSError as exc:
            if exc.errno in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EPERM} or (
                    getattr(exc, "winerror", None) in {1, 50, 1314}):
                pytest.skip("test filesystem cannot create hard links")
            raise
        with pytest.raises(ValueError, match="non-owned file"):
            cache.prepare(root, sources, initial, initial_source)
        assert maintenance.workspace.snapshot(root) == initial
    finally:
        cache.close()
    assert original.exists() and original.stat().st_nlink == 1


@pytest.mark.asyncio
async def test_round_workspace_cancellation_releases_after_thread_io_settles(tmp_path, monkeypatch):
    _library(tmp_path)
    entered, finished = threading.Event(), threading.Event()
    owner = threading.get_ident()
    loop = asyncio.get_running_loop()
    releases = []
    original = maintenance._sync_private_tree
    release = maintenance.release_sandbox
    task = None

    def cancel():
        try:
            task.cancel()
        finally:
            entered.set()

    def blocked(*args):
        assert threading.get_ident() != owner
        if not finished.is_set():
            loop.call_soon_threadsafe(cancel)
            assert entered.wait(timeout=10), "cancellation handshake not delivered"
        original(*args)
        finished.set()

    def checked_release(lease):
        assert finished.is_set()
        releases.append(lease)
        release(lease)

    monkeypatch.setattr(maintenance, "_sync_private_tree", blocked)
    monkeypatch.setattr(maintenance, "release_sandbox", checked_release)
    monkeypatch.setattr(maintenance, "run_personal_context_agent",
                        lambda **_kwargs: pytest.fail("cancelled batch cannot invoke model"))
    task = asyncio.create_task(maintenance.run_round(home=tmp_path, config=_config(), pipeline=None,
        request={"kind": "manual"}, should_stop=lambda: False, report={}, progress=lambda _: None))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(releases) == 1
    assert not list((tmp_path / "workspace/sandboxes/knowledge-maintenance").glob("*"))
    assert maintenance.read_state(tmp_path).get("last_committed_result") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_redo,expected", [(False, 0), (True, 1)])
async def test_agent_snapshot_is_only_required_for_clean_redo_or_collection_audit(
        tmp_path, monkeypatch, allow_redo, expected):
    events, snapshots = [], []
    _patch_agent_runtime(monkeypatch, outputs_by_agent=[[AssistantMessage(content="approved")]], events=events)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    original = agent_support._snapshot_sandbox

    def record_snapshot(path):
        snapshots.append(path)
        return original(path)

    monkeypatch.setattr(agent_support, "_snapshot_sandbox", record_snapshot)
    result = await agent_support.run_personal_context_agent(model_client=cast(Any, object()),
        model_request=cast(Any, object()), sandbox_path=sandbox, messages=[UserMessage(content="review")],
        validate_result=lambda _text, _path: [], allow_clean_redo=allow_redo)
    assert result == "approved" and len(snapshots) == expected
    assert [event[0] for event in events].count("clear_session") == 1
    assert not list(tmp_path.glob("agent-baseline-*"))


def test_round_lease_uses_exact_path_expected_by_startup_retirement(tmp_path):
    cache = maintenance._maintenance_round_workspace(tmp_path)
    cache.acquire()
    try:
        assert run_may_be_active(tmp_path, cache.parent, set(active_sandbox_ids(tmp_path)))
    finally:
        cache.close()
    assert not run_may_be_active(tmp_path, cache.parent, set(active_sandbox_ids(tmp_path)))
