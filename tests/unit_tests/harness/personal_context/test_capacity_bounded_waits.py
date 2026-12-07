# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional capacity work must yield to normal publication and cancellation."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from filelock import FileLock

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.personal_context import _capacity_commit as commit_worker
from openjiuwen.harness.personal_context import context_capacity as capacity
from openjiuwen.harness.personal_context import context_pipeline as pipeline
from openjiuwen.harness.personal_context import context_retirement as retirement
from openjiuwen.harness.personal_context import context_usage as usage
from openjiuwen.harness.personal_context.config import PersonalContextConfig
from openjiuwen.harness.personal_context.models import FetchBatch, RawChangeItem
from tests.unit_tests.harness.personal_context.capacity_worker_helpers import maintain_without_deadline, until


def _tree(home):
    root = home / "workspace/context"
    root.mkdir(parents=True)
    (root / "description.md").write_text("# Context\n[Old](old.md)\n", encoding="utf-8")
    (root / "old.md").write_text("# Old\n" + "x" * 4000, encoding="utf-8")
    (home / "state").mkdir()
    return root


def _plan(home):
    root = _tree(home)
    candidate = home / "candidate"
    shutil.copytree(root, candidate)
    (candidate / "description.md").write_text("# Context\n", encoding="utf-8")
    (candidate / "old.md").unlink()
    manifest = {
        "root": str(root), "candidate": str(candidate),
        "lock": str(home / "state/context_update.lock"),
        "baseline": {path.name: capacity._file_signature(path) for path in root.iterdir()},
        "replace": ["description.md"], "remove": ["old.md"],
    }
    plan = home / "plan.json"
    plan.write_text(json.dumps(manifest), encoding="utf-8")
    return root, plan, manifest


def test_commit_applies_only_prepared_changes_with_unicode_and_spaces(tmp_path):
    root, _plan_path, plan = _plan(tmp_path / "带空格 home")
    (root / "untouched.txt").write_text("keep", encoding="utf-8")
    result = commit_worker.commit(plan, seconds=float("inf"))
    assert result == {"status": "succeeded", "removed": ["old.md"]}
    assert not (root / "old.md").exists()
    assert (root / "description.md").read_text(encoding="utf-8") == "# Context\n"
    assert (root / "untouched.txt").read_text(encoding="utf-8") == "keep"
    with FileLock(plan["lock"], timeout=0):
        pass


def test_busy_publication_lock_skips_commit_without_waiting(tmp_path):
    root, _plan_path, plan = _plan(tmp_path)
    with FileLock(plan["lock"], timeout=0):
        result = commit_worker.commit(plan, seconds=float("inf"))
    assert result["reason"] == "publication_busy"
    assert (root / "old.md").exists()
    assert "[Old]" in (root / "description.md").read_text(encoding="utf-8")


def test_stale_candidate_cannot_replace_new_publication(tmp_path):
    root, _plan_path, plan = _plan(tmp_path)
    replacement = tmp_path / "new-candidate"
    shutil.copytree(root, replacement)
    (replacement / "old.md").write_text("# Newly published content", encoding="utf-8")
    usage.publish_with_usage(tmp_path, replacement, {})
    result = commit_worker.commit(plan, seconds=float("inf"))
    assert result["reason"] == "context_changed"
    assert result["removed"] == []
    assert (root / "old.md").read_text(encoding="utf-8") == "# Newly published content"


@pytest.mark.parametrize("relative", ["../outside.md", "C:/outside.md"])
def test_commit_rejects_escaping_relative_path(tmp_path, relative):
    root, _plan_path, plan = _plan(tmp_path)
    plan["remove"] = [relative]
    with pytest.raises(ValueError, match="path"):
        commit_worker.commit(plan, seconds=float("inf"))
    assert (root / "old.md").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows rooted paths have a distinct anchor form")
def test_commit_rejects_windows_rooted_path(tmp_path):
    with pytest.raises(ValueError, match="path"):
        commit_worker._safe_path(tmp_path, "\\outside.md")


def test_commit_rejects_symlink_candidate(tmp_path):
    root, _plan_path, plan = _plan(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "candidate-link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this machine cannot create directory symlinks")
    plan["candidate"] = str(link)
    with pytest.raises(ValueError, match="link"):
        commit_worker.commit(plan, seconds=float("inf"))
    assert (root / "old.md").exists()


def test_successful_capacity_removal_preserves_description_coverage(tmp_path):
    root = _tree(tmp_path)
    topic = root / "topic"
    topic.mkdir()
    (root / "old.md").rename(topic / "old.md")
    (root / "description.md").write_text("# Context\n[Topic](topic/description.md)\n", encoding="utf-8")
    (topic / "description.md").write_text("# Topic\n[Old](old.md)\n", encoding="utf-8")
    leases = [retirement.register_sandbox(tmp_path) for _ in range(2)]
    try:
        result = maintain_without_deadline(tmp_path, limit_bytes=1000)
        assert result["removed_count"] == 1
        pipeline._validate_description_coverage(root)
        records = [json.loads(path.read_text(encoding="utf-8"))
                   for path in (tmp_path / "state/context-retired").glob("*.json")]
        assert {record["kind"] for record in records} == {"page", "topic"}
        assert all(set(record["sandbox_ids"]) == {lease[0] for lease in leases} for record in records)
    finally:
        for lease in leases:
            retirement.release_sandbox(lease)
    retirement.cleanup_retired(tmp_path, seconds=float("inf"))
    assert not list((tmp_path / "state/context-retired").iterdir())


# Whole-job start failure, preparation timeout/cancellation, and subsequent
# real reclamation are covered by test_capacity_worker_recovery.py.


@pytest.mark.asyncio
async def test_stuck_commit_child_is_killed_and_releases_its_real_lock(tmp_path, monkeypatch):
    root, plan_path, plan = _plan(tmp_path)
    started = tmp_path / "child-started"
    script = tmp_path / "slow_commit.py"
    script.write_text(
        "import sys, threading\nfrom pathlib import Path\nfrom filelock import FileLock\n"
        "with FileLock(sys.argv[1], timeout=0):\n"
        "    Path(sys.argv[2]).touch()\n"
        "    threading.Event().wait()\n",
        encoding="utf-8",
    )
    processes = []
    real_popen = subprocess.Popen
    interpreter = str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable

    def slow_worker(_args, **kwargs):
        child = real_popen(
            [interpreter, str(script), plan["lock"], str(started)],
            **kwargs,
        )
        processes.append(child)
        return child

    monkeypatch.setattr(capacity.subprocess, "Popen", slow_worker)
    monkeypatch.setattr(capacity, "_COMMIT_TIMEOUT_SECONDS", float("inf"))
    stop = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(
        capacity._commit_candidate, plan_path, deadline=float("inf"), cancelled=stop.is_set,
    ))
    try:
        await until(started.exists)
        stop.set()
        result = await asyncio.wait_for(task, 30)
        assert result["reason"] == "commit_time_budget"
        assert started.exists(), "the child must actually acquire the lock before this test can prove release"
        assert len(processes) == 1
        await until(lambda: processes[0].poll() is not None)
        with FileLock(plan["lock"], timeout=0):
            pass
        assert (root / "old.md").exists()
    finally:
        stop.set()
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_kind", ["task", "callback"])
async def test_cancelled_update_wait_releases_priority_lock(tmp_path, cancel_kind):
    (tmp_path / "state").mkdir()
    cancelled = False

    async def publish():
        async with usage.context_update_lock(tmp_path, cancelled=lambda: cancelled):
            pytest.fail("the occupied update lock must not be acquired")

    with FileLock(tmp_path / "state/context_update.lock", timeout=0):
        task = asyncio.create_task(publish())
        await until(lambda: commit_worker._publication_waiting(tmp_path / "state"))
        if cancel_kind == "task":
            task.cancel()
        else:
            cancelled = True
        with pytest.raises(asyncio.CancelledError):
            await task
        with FileLock(tmp_path / "state/context_priority.lock", timeout=0):
            pass
    async with usage.context_update_lock(tmp_path):
        pass


def test_commit_child_uses_manifest_lock_instead_of_manifest_parent(tmp_path, monkeypatch):
    root, plan_path, plan = _plan(tmp_path)
    unrelated = tmp_path / "elsewhere/deep"
    unrelated.mkdir(parents=True)
    moved_plan = unrelated / plan_path.name
    plan_path.replace(moved_plan)

    def unexpected_launch(*_args, **_kwargs):
        pytest.fail("publication intent must prevent launching an optional writer")

    monkeypatch.setattr(capacity.subprocess, "Popen", unexpected_launch)
    with FileLock(tmp_path / "state/context_priority.lock", timeout=0):
        result = capacity._commit_candidate(moved_plan, deadline=float("inf"), cancelled=lambda: False)
    assert result["status"] != "succeeded"
    assert (root / "old.md").exists()
    assert "[Old]" in (root / "description.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_kind", ["task", "callback"])
async def test_cancelled_update_wait_releases_priority_lock(tmp_path, cancel_kind):
    (tmp_path / "state").mkdir()
    cancelled = False

    async def publish():
        async with usage.context_update_lock(tmp_path, cancelled=lambda: cancelled):
            pytest.fail("the occupied update lock must not be acquired")

    with FileLock(tmp_path / "state/context_update.lock", timeout=0):
        task = asyncio.create_task(publish())
        await until(lambda: commit_worker._publication_waiting(tmp_path / "state"))
        if cancel_kind == "task":
            task.cancel()
        else:
            cancelled = True
        with pytest.raises(asyncio.CancelledError):
            await task
        with FileLock(tmp_path / "state/context_priority.lock", timeout=0):
            pass
    async with usage.context_update_lock(tmp_path):
        pass


def test_commit_child_uses_manifest_lock_instead_of_manifest_parent(tmp_path, monkeypatch):
    root, plan_path, plan = _plan(tmp_path)
    unrelated = tmp_path / "elsewhere/deep"
    unrelated.mkdir(parents=True)
    moved_plan = unrelated / plan_path.name
    plan_path.replace(moved_plan)

    def unexpected_launch(*_args, **_kwargs):
        pytest.fail("publication intent must prevent launching an optional writer")

    monkeypatch.setattr(capacity.subprocess, "Popen", unexpected_launch)
    with FileLock(tmp_path / "state/context_priority.lock", timeout=0):
        result = capacity._commit_candidate(moved_plan, deadline=time.monotonic() + 2, cancelled=lambda: False)
    assert result["status"] != "succeeded"
    assert (root / "old.md").exists()
    assert "[Old]" in (root / "description.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["finish", "retain"])
async def test_busy_pipeline_update_lock_reports_domain_error_and_queue_recovers(tmp_path, event):
    queue = asyncio.Queue()
    config = PersonalContextConfig.from_dict({"strategy_profile": "rules", "fetch_services": []})
    service = pipeline.ContextPipelineService(home=tmp_path, config=config, input_queue=queue)
    await service.start()
    try:
        batch_completion = asyncio.get_running_loop().create_future()
        batch = FetchBatch(batch_id="seed", items=[RawChangeItem(
            logical_id="note", revision_id="v1", operation="upsert", title="Ready",
            content="Recovered after contention", original_ref="file:///notes/ready",
            metadata={"kind": "note"}, raw_snapshot="Recovered after contention",
        )])
        await queue.put(("batch", "local", "busy", batch, batch_completion))
        await asyncio.wait_for(asyncio.shield(batch_completion), timeout=30)
        completion = asyncio.get_running_loop().create_future()
        with FileLock(usage._state_path(tmp_path, "context_update.lock"), timeout=0):
            await queue.put((event, "local", "busy", None, completion))
            with pytest.raises(BaseError, match="publication is busy") as caught:
                await asyncio.wait_for(asyncio.shield(completion), timeout=30)
        assert caught.value.status == pipeline.StatusCode.CONTEXT_PROACTIVE_PUBLISH_EXECUTION_ERROR
        next_completion = asyncio.get_running_loop().create_future()
        await queue.put((event, "local", "busy", None, next_completion))
        await asyncio.wait_for(asyncio.shield(next_completion), timeout=30)
        assert service.is_running()
        root = tmp_path / "workspace/context"
        assert any("Recovered after contention" in page.read_text(encoding="utf-8") for page in root.rglob("*.md"))
        pipeline._validate_description_coverage(root)
    finally:
        await service.stop(timeout_seconds=float("inf"))


def _commit_with_process_guard(manifest, monkeypatch, launch):
    guards = []
    expired = threading.Event()

    def guarded_launch(*args, **kwargs):
        process = launch(*args, **kwargs)

        def kill_stalled_child():
            if process.poll() is None:
                expired.set()
                process.kill()

        guard = threading.Timer(30, kill_stalled_child)
        guard.daemon = True
        guard.start()
        guards.append(guard)
        return process

    monkeypatch.setattr(capacity, "_COMMIT_TIMEOUT_SECONDS", float("inf"))
    monkeypatch.setattr(capacity, "COMMIT_LOCK_SECONDS", float("inf"))
    monkeypatch.setattr(capacity.subprocess, "Popen", guarded_launch)
    try:
        result = capacity._commit_candidate(manifest, deadline=float("inf"), cancelled=lambda: False)
    finally:
        for guard in guards:
            guard.cancel()
    assert not expired.is_set(), "the commit child did not exit within the test watchdog"
    return result


@pytest.mark.parametrize("invalid", [False, True])
def test_real_commit_child_writes_parseable_json_protocol(tmp_path, monkeypatch, invalid):
    root, plan_path, plan = _plan(tmp_path)
    if invalid:
        plan_path.write_text("{", encoding="utf-8")
    result = _commit_with_process_guard(plan_path, monkeypatch, subprocess.Popen)
    if invalid:
        assert result == {"status": "failed", "reason": "JSONDecodeError", "removed": []}
        assert (root / "old.md").exists()
    else:
        assert result == {"status": "succeeded", "removed": ["old.md"]}
        assert not (root / "old.md").exists()
    with FileLock(plan["lock"], timeout=0):
        pass


def test_commit_result_larger_than_pipe_buffer_does_not_deadlock(tmp_path, monkeypatch):
    _root, plan_path, _plan_value = _plan(tmp_path)
    script = tmp_path / "large_result.py"
    script.write_text(
        "import sys,json\nfrom pathlib import Path\n"
        "Path(sys.argv[1]).touch()\n"
        "print(json.dumps({'status': 'succeeded', 'removed': ['x' * 512] * 256}))\n",
        encoding="utf-8",
    )
    real_popen = subprocess.Popen
    interpreter = str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable

    def large_result(_args, **kwargs):
        return real_popen([interpreter, str(script), str(plan_path.with_suffix(".ready"))], **kwargs)

    result = _commit_with_process_guard(plan_path, monkeypatch, large_result)
    assert result["status"] == "succeeded"
    assert len(result["removed"]) == 256


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["finish", "retain"])
@pytest.mark.parametrize("read_phase", ["copy", "snapshot"])
async def test_queued_publication_protects_its_reads_from_capacity_deletion(
    tmp_path, monkeypatch, event, read_phase,
):
    queue = asyncio.Queue()
    config = PersonalContextConfig.from_dict({
        "collection_enabled": True, "agent_use_enabled": True,
        "strategy_profile": "rules", "fetch_services": [],
    })
    service = pipeline.ContextPipelineService(home=tmp_path, config=config, input_queue=queue)

    async def send(tag, run_id, title=None):
        payload = None if title is None else FetchBatch(batch_id="batch", items=[RawChangeItem(
            logical_id=run_id, revision_id="v1", operation="upsert", title=title,
            content=title, original_ref=f"file:///notes/{run_id}",
            metadata={"kind": "note"}, raw_snapshot=title,
        )])
        completion = asyncio.get_running_loop().create_future()
        await queue.put((tag, "local", run_id, payload, completion))
        await asyncio.wait_for(asyncio.shield(completion), timeout=30)

    await service.start()
    try:
        await send("batch", "seed", "Existing baseline content")
        await send("finish", "seed")
        root = tmp_path / "workspace/context"
        victim = next(path for path in root.rglob("*.md") if path.name != "description.md")
        relative = victim.relative_to(root).as_posix()
        candidate = tmp_path / "gc-candidate"
        replacements, removed = capacity._prepare_capacity_candidate(
            root, candidate, {relative}, capacity._markdown_sizes(root),
        )
        before = {path.relative_to(root).as_posix(): path for path in root.rglob("*.md")}
        manifest = {
            "root": str(root), "candidate": str(candidate),
            "lock": str(tmp_path / "state/context_update.lock"),
            "baseline": {name: capacity._file_signature(path) for name, path in before.items()},
            "replace": list(replacements),
            "remove": sorted(removed),
        }
        attempts = []
        original_copytree = pipeline.shutil.copytree
        original_snapshot = pipeline._snapshot_managed_files

        def attempt_during_copy(source, destination, *args, **kwargs):
            if Path(source).samefile(root):
                def copy_file(source_file, target_file):
                    if not attempts and Path(source_file).samefile(victim):
                        attempts.append(commit_worker.commit(manifest, seconds=float("inf")))
                    return shutil.copy2(source_file, target_file)
                kwargs["copy_function"] = copy_file
            return original_copytree(source, destination, *args, **kwargs)

        def attempt_after_enumeration(path):
            snapshot = original_snapshot(path)
            if not attempts and Path(path) == root:
                assert relative in snapshot
                attempts.append(commit_worker.commit(manifest, seconds=float("inf")))
            return snapshot

        if read_phase == "copy":
            monkeypatch.setattr(pipeline.shutil, "copytree", attempt_during_copy)
        else:
            monkeypatch.setattr(pipeline, "_snapshot_managed_files", attempt_after_enumeration)
        await send("batch", "new", "New publish content")
        await send(event, "new")
        assert len(attempts) == 1
        assert attempts[0]["reason"] == "publication_busy"
        assert attempts[0]["removed"] == []
        published = "\n".join(path.read_text(encoding="utf-8") for path in root.rglob("*.md"))
        assert "Existing baseline content" in published
        assert "New publish content" in published
        pipeline._validate_description_coverage(root)
    finally:
        await service.stop(timeout_seconds=float("inf"))
