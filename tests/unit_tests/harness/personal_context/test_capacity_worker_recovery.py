# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A stalled auxiliary process must release its resources and allow a new worker."""

import asyncio
import gc
import os
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from filelock import FileLock

from openjiuwen.harness.personal_context import context_capacity as capacity
from openjiuwen.harness.personal_context import context_retirement as retirement
from openjiuwen.harness.personal_context import context_usage as usage
from tests.unit_tests.harness.personal_context.capacity_worker_helpers import inject_worker, ready_worker, until


def _tree(home):
    root = home / "workspace/context"
    root.mkdir(parents=True)
    (root / "description.md").write_text("# Context\n[Old](old.md)\n[Hot](hot.md)\n", encoding="utf-8")
    (root / "old.md").write_text("# Old\n" + "a" * 4000, encoding="utf-8")
    (root / "hot.md").write_text("# Hot\n" + "b" * 3000, encoding="utf-8")
    return root


async def _recovered_worker_pid(home):
    worker = await ready_worker(home)
    try:
        result = usage.read_with_usage(home, "hot.md", allowed=lambda: True)
        assert result["markdown"].startswith("# Hot")
        assert usage._load_usage(home)["pages"]["hot.md"]["last_read_at"] is not None
        return worker["process"].pid
    finally:
        await capacity._close_capacity_worker(home)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_kind", ["deadline", "coarse_clock", "cancel", "stop"])
async def test_stuck_preparation_is_terminated_and_next_worker_can_start(tmp_path, monkeypatch, stop_kind):
    root = _tree(tmp_path)
    started = tmp_path / "copying"
    with monkeypatch.context() as patcher:
        inject_worker(patcher, tmp_path,
                      "original = capacity._prepare_capacity_candidate\n"
                      "def slow(*args):\n"
                      "    prepared = original(*args)\n"
                      f"    Path({str(started)!r}).touch()\n"
                      "    threading.Event().wait()\n"
                      "    return prepared\n"
                      "capacity._prepare_capacity_candidate = slow")
        worker = await ready_worker(tmp_path)
        stop, expire = threading.Event(), threading.Event()
        began = time.monotonic()
        budget = 60
        expiration = began + budget - 0.04 if stop_kind == "coarse_clock" else float("inf")
        patcher.setattr(capacity, "time", SimpleNamespace(
            monotonic=lambda: expiration if expire.is_set() else began,
            sleep=time.sleep,
        ))
        early_polls = []
        if stop_kind == "coarse_clock":
            async def poll(futures, *, timeout):
                if expire.is_set() and timeout < 0.05:
                    # Model an early wakeup without advancing the wall clock.
                    early_polls.append(timeout)
                    await asyncio.sleep(0)
                    return set(), futures
                return await asyncio.wait(futures, timeout=timeout)

            async_api = SimpleNamespace(**vars(asyncio))
            async_api.wait = poll
            patcher.setattr(capacity, "asyncio", async_api)
        task = asyncio.create_task(capacity.run_capacity_maintenance(
            tmp_path, limit_bytes=6000, timeout=budget, cancelled=stop.is_set,
        ))
        try:
            await until(started.exists)
            process = worker["process"]
            # Background copying owns neither publication nor usage locks.
            for name in ("context_update.lock", "context_usage.lock"):
                with FileLock(tmp_path / "state" / name, timeout=0):
                    pass
            if stop_kind == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                (stop if stop_kind == "stop" else expire).set()
                assert (await asyncio.wait_for(task, 30))["reason"] == "time_budget"
                if stop_kind == "coarse_clock":
                    assert len(early_polls) == 1
            # The caller can return before the background reaper finishes.
            await until(lambda: process.poll() is not None and tmp_path not in capacity._CAPACITY_WORKERS
                        and process.stdin.closed and process.stdout.closed)
            # The dead task cannot overwrite this subsequent normal publication.
            candidate = tmp_path / "new-publication"
            shutil.copytree(root, candidate)
            (candidate / "hot.md").write_text("# Hot\nNew publication survives\n" + "b" * 3000, encoding="utf-8")
            usage.publish_with_usage(tmp_path, candidate, {})
            assert "New publication" in (root / "hot.md").read_text(encoding="utf-8")
        finally:
            await capacity._close_capacity_worker(tmp_path)
    new_pid = await _recovered_worker_pid(tmp_path)
    assert new_pid != process.pid
    assert "New publication" in (root / "hot.md").read_text(encoding="utf-8")
    capacity._cleanup_capacity_temporary(tmp_path)
    assert not list((tmp_path / "state").glob("context-capacity-*"))


@pytest.mark.asyncio
async def test_consecutive_worker_crashes_do_not_leave_permanent_busy(tmp_path, monkeypatch):
    _tree(tmp_path)
    with monkeypatch.context() as patcher:
        inject_worker(patcher, tmp_path, "def fail(*args):\n    os._exit(9)\n"
                      "capacity._prepare_capacity_candidate = fail")
        for _ in range(3):
            worker = await ready_worker(tmp_path)
            result = await asyncio.wait_for(capacity.run_capacity_maintenance(
                tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
            ), timeout=30)
            assert result == {"status": "failed", "reason": "worker_exited"}
            await until(lambda: worker["process"].poll() is not None and tmp_path not in capacity._CAPACITY_WORKERS)
    await _recovered_worker_pid(tmp_path)


@pytest.mark.asyncio
async def test_start_failure_isolated_and_next_launch_succeeds(tmp_path, monkeypatch):
    _tree(tmp_path)
    def fail(*_args, **_kwargs):
        raise OSError("temporary launch failure")
    with monkeypatch.context() as patcher:
        patcher.setattr(capacity.subprocess, "Popen", fail)
        worker = capacity._warm_capacity_worker(tmp_path)
        result = await capacity.run_capacity_maintenance(
            tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
        )
        assert result["status"] == "failed" and result["reason"] in {"time_budget", "OSError"}
        assert await asyncio.wait_for(worker["ready"], 30) == {"ready": False, "reason": "OSError"}
        await until(lambda: tmp_path not in capacity._CAPACITY_WORKERS)
    await _recovered_worker_pid(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_kind", ["cancel", "close"])
async def test_startup_can_be_cancelled_or_closed_and_retried(tmp_path, monkeypatch, stop_kind):
    _tree(tmp_path)
    entered = tmp_path / "startup-entered"
    real_launch = subprocess.Popen
    script = tmp_path / "slow_start.py"
    script.write_text(
        "from pathlib import Path\nimport os, threading\n"
        f"entered = Path({str(entered)!r})\n"
        "pending = entered.with_suffix('.tmp')\n"
        "pending.write_text(str(os.getpid()))\n"
        "pending.replace(entered)\n"
        "threading.Event().wait()\n",
        encoding="utf-8",
    )
    def launch(args, **kwargs):
        return real_launch([args[0], "-X", "utf8", str(script)], **kwargs)
    with monkeypatch.context() as patcher:
        patcher.setattr(capacity.subprocess, "Popen", launch)
        patcher.setattr(capacity, "_WORKER_STARTUP_SECONDS", float("inf"))
        worker = capacity._warm_capacity_worker(tmp_path)
        await until(entered.exists)
        process = worker["process"]
        assert int(entered.read_text()) == process.pid
        if stop_kind == "cancel":
            worker["startup"].cancel()
            await worker["startup"]
            assert await worker["ready"] == {"ready": False, "reason": "CancelledError"}
        else:
            await capacity._close_capacity_worker(tmp_path)
        await until(lambda: process.returncode is not None and tmp_path not in capacity._CAPACITY_WORKERS)
    await _recovered_worker_pid(tmp_path)


@pytest.mark.asyncio
async def test_late_process_creation_after_close_is_killed_before_next_writer(tmp_path, monkeypatch):
    _tree(tmp_path)
    launched = threading.Event()
    release = threading.Event()
    actual = subprocess.Popen
    def slow_launch(*args, **kwargs):
        launched.set()
        assert release.wait(30)
        return actual(*args, **kwargs)
    with monkeypatch.context() as patcher:
        patcher.setattr(capacity.subprocess, "Popen", slow_launch)
        worker = capacity._warm_capacity_worker(tmp_path)
        await until(launched.is_set)
        await capacity._close_capacity_worker(tmp_path)
        assert capacity._CAPACITY_WORKERS[tmp_path] is worker
        assert capacity._warm_capacity_worker(tmp_path) is worker
        release.set()
        await until(lambda: tmp_path not in capacity._CAPACITY_WORKERS)
        assert worker["process"].returncode is not None
    await _recovered_worker_pid(tmp_path)


@pytest.mark.asyncio
async def test_warming_maintenance_does_not_spend_the_foreground_budget(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    actual = subprocess.Popen

    def slow_creation(*args, **kwargs):
        entered.set()
        if not release.wait(30):
            raise RuntimeError("test did not release capacity creation")
        return actual(*args, **kwargs)

    monkeypatch.setattr(capacity.subprocess, "Popen", slow_creation)
    monkeypatch.setattr(capacity, "_WORKER_STARTUP_SECONDS", float("inf"))
    worker = capacity._warm_capacity_worker(tmp_path)
    try:
        await until(entered.is_set)
        result = await capacity.run_capacity_maintenance(
            tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
        )
        assert result == {"status": "failed", "reason": "time_budget"}
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "normal tool result"), 30) == "normal tool result"
        assert not release.is_set()
    finally:
        release.set()
        await capacity._close_capacity_worker(tmp_path)
        await until(lambda: tmp_path not in capacity._CAPACITY_WORKERS)
    assert worker["process"].poll() is not None


@pytest.mark.asyncio
async def test_late_handle_is_reaped_even_after_its_original_loop_closes(tmp_path, monkeypatch):
    _tree(tmp_path)
    entered, release = threading.Event(), threading.Event()
    actual = subprocess.Popen
    def delayed_launch(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return actual(*args, **kwargs)
    monkeypatch.setattr(capacity.subprocess, "Popen", delayed_launch)

    def temporary_loop():
        loop = asyncio.new_event_loop()
        async def start_then_close():
            worker = capacity._warm_capacity_worker(tmp_path)
            await until(entered.is_set)
            await capacity._close_capacity_worker(tmp_path)
            await worker["startup"]
            return worker
        try:
            return loop.run_until_complete(start_then_close())
        finally:
            loop.close()

    worker = await asyncio.to_thread(temporary_loop)
    assert worker["loop"].is_closed() and not worker["launch"].done()
    release.set()
    await until(lambda: tmp_path not in capacity._CAPACITY_WORKERS)
    assert worker["process"].poll() is not None


@pytest.mark.asyncio
async def test_reused_idle_worker_does_not_hold_locks_and_restarts_after_exit(tmp_path):
    _tree(tmp_path)
    worker = await ready_worker(tmp_path)
    try:
        for _ in range(2):
            result = await asyncio.wait_for(capacity.run_capacity_maintenance(
                tmp_path, limit_bytes=100_000, timeout=float("inf"), cancelled=lambda: False,
            ), timeout=30)
            assert result["status"] == "succeeded"
            assert capacity._CAPACITY_WORKERS[tmp_path] is worker
        for name in ("context_update.lock", "context_usage.lock"):
            with FileLock(tmp_path / "state" / name, timeout=0):
                pass
        # EOF means parent lifetime ended, with no idle timeout/repeated imports.
        worker["process"].stdin.close()
        await asyncio.to_thread(worker["process"].wait, timeout=30)
        pid = worker["process"].pid
        new_pid = await _recovered_worker_pid(tmp_path)
        assert new_pid != pid
    finally:
        await capacity._close_capacity_worker(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["publication", "read"])
async def test_real_preparer_keeps_new_publications_and_recent_reads(tmp_path, monkeypatch, change):
    root = _tree(tmp_path)
    entered, release = tmp_path / "prepared", tmp_path / "release"
    inject_worker(monkeypatch, tmp_path,
                  "original = capacity._prepare_capacity_candidate\n"
                  "def pause(*args):\n"
                  "    prepared = original(*args)\n"
                  f"    Path({str(entered)!r}).touch()\n"
                  f"    while not Path({str(release)!r}).exists():\n"
                  "        time.sleep(0.005)\n"
                  "    return prepared\n"
                  "capacity._prepare_capacity_candidate = pause")
    await ready_worker(tmp_path)
    task = asyncio.create_task(capacity.run_capacity_maintenance(
        tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
    ))
    try:
        await until(entered.exists)
        if change == "publication":
            candidate = tmp_path / "new-publication"
            shutil.copytree(root, candidate)
            (candidate / "old.md").write_text("# New version\n" + "a" * 4000, encoding="utf-8")
            async with usage.context_update_lock(tmp_path):
                usage.publish_with_usage(tmp_path, candidate, {})
                await asyncio.wait_for(asyncio.shield(task), 30)
        else:
            assert "Old" in usage.read_with_usage(tmp_path, "old.md", allowed=lambda: True)["markdown"]
        release.touch()
        result = await asyncio.wait_for(task, 30)
        assert result["reason"] == ("worker_exited" if change == "publication" else "usage_changed"), result
        assert result.get("removed_count", 0) == 0 and (root / "old.md").exists()
    finally:
        release.touch()
        await capacity._close_capacity_worker(tmp_path)


@pytest.mark.asyncio
async def test_foreign_publication_priority_stops_blocked_cleanup_and_next_worker_can_start(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    (root / "discard.md").write_text("Retired before maintenance", encoding="utf-8")
    receipt = retirement.retire_page(tmp_path, "discard.md")
    entered = tmp_path / "cleanup-held-update"
    with monkeypatch.context() as patcher:
        inject_worker(patcher, tmp_path,
                      f"retired = Path({receipt['record_path']!r}).parent\n"
                      "original_scandir = os.scandir\n"
                      "def scan(path='.'):\n"
                      "    if path == retired:\n"
                      f"        Path({str(entered)!r}).touch()\n"
                      "        threading.Event().wait()\n"
                      "    return original_scandir(path)\n"
                      "os.scandir = scan")
        worker = await ready_worker(tmp_path)
        task = asyncio.create_task(capacity.run_capacity_maintenance(
            tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
        ))
        try:
            await until(entered.exists)
            # A publisher in another process cannot see this process's worker
            # registry. Disable only local cancellation to test the file signal.
            patcher.setattr(capacity, "_cancel_capacity_worker", lambda *_args, **_kwargs: None)
            async with asyncio.timeout(30):
                async with usage.context_update_lock(tmp_path, timeout=float("inf")):
                    text = "# Hot\nNew publication survives\n" + "b" * 3000
                    (root / "hot.md").write_text(text, encoding="utf-8")
                    result = await task
            assert result["reason"] == "worker_exited", result
            await until(lambda: worker["process"].poll() is not None)
            assert (root / "old.md").exists()
            assert os.path.exists(receipt["body_path"])
            old_pid = worker["process"].pid
        finally:
            await capacity._stop_worker(tmp_path, worker)
    new_pid = await _recovered_worker_pid(tmp_path)
    assert new_pid != old_pid
    assert retirement.cleanup_retired(tmp_path, seconds=float("inf")) == 1
    assert not os.path.exists(receipt["record_path"])
    assert not os.path.exists(receipt["body_path"])
    assert "New publication survives" in (root / "hot.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_publication_priority_preserves_idle_prewarmed_worker(tmp_path):
    _tree(tmp_path)
    worker = await ready_worker(tmp_path)
    try:
        async with usage.context_update_lock(tmp_path):
            assert worker["process"].poll() is None
            assert capacity._CAPACITY_WORKERS[tmp_path] is worker
        assert await _recovered_worker_pid(tmp_path) == worker["process"].pid
    finally:
        await capacity._close_capacity_worker(tmp_path)


@pytest.mark.asyncio
async def test_registration_proceeds_during_blocked_foreign_owner_cleanup(tmp_path, monkeypatch):
    _tree(tmp_path)
    stale = retirement._lease_path(tmp_path, "stale-sandbox").with_suffix(".owner")
    stale.parent.mkdir(parents=True)
    stale.write_text("8193527", encoding="ascii")
    entered = tmp_path / "registry-cleanup-held"
    inject_worker(monkeypatch, tmp_path,
                  "from openjiuwen.harness.personal_context import context_retirement as retirement\n"
                  "def blocked(*args):\n"
                  f"    Path({str(entered)!r}).touch()\n"
                  "    threading.Event().wait()\n"
                  "retirement._pid_is_alive = blocked")
    worker = await ready_worker(tmp_path)
    task = asyncio.create_task(capacity.run_capacity_maintenance(
        tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
    ))
    lease = None
    try:
        await until(entered.exists)
        lease = retirement.register_sandbox(tmp_path)
        assert retirement.is_sandbox_active(tmp_path, lease[0])
        assert not task.done()
        async with usage.context_update_lock(tmp_path):
            assert (await asyncio.wait_for(task, 30))["reason"] == "worker_exited"
        await until(lambda: worker["process"].poll() is not None)
    finally:
        if lease is not None:
            retirement.release_sandbox(lease)
        await capacity._close_capacity_worker(tmp_path)


@pytest.mark.asyncio
async def test_child_watchdog_releases_write_lock_without_parent_cancellation(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    entered, expired = tmp_path / "commit-lock-held", tmp_path / "expire-child-clock"
    with monkeypatch.context() as patcher:
        inject_worker(patcher, tmp_path,
                      "from filelock import FileLock\n"
                      "from types import SimpleNamespace\n"
                      "from openjiuwen.harness.personal_context import _capacity_commit as commits\n"
                      f"expired = Path({str(expired)!r})\n"
                      "serve.__globals__['time'] = SimpleNamespace(sleep=time.sleep, "
                      "monotonic=lambda: 2 if expired.exists() else 0)\n"
                      "capacity.COMMIT_LOCK_SECONDS = 1.0\n"
                      "def stuck(plan, *, seconds, deadline=None, on_commit=None):\n"
                      "    on_commit()\n"
                      "    with FileLock(plan['lock'], timeout=0):\n"
                      f"        Path({str(entered)!r}).touch()\n"
                      "        threading.Event().wait()\n"
                      "commits.commit = stuck")
        patcher.setattr(capacity, "COMMIT_LOCK_SECONDS", float("inf"))
        worker = await ready_worker(tmp_path)
        task = asyncio.create_task(capacity.run_capacity_maintenance(
            tmp_path, limit_bytes=6000, timeout=float("inf"), cancelled=lambda: False,
        ))
        try:
            await until(entered.exists)
            expired.touch()
            result = await asyncio.wait_for(task, 30)
            assert result == {"status": "failed", "reason": "worker_exited"}
            await until(lambda: worker["process"].poll() is not None)
            with FileLock(tmp_path / "state/context_update.lock", timeout=0):
                assert (root / "old.md").exists()
        finally:
            await capacity._close_capacity_worker(tmp_path)
    await _recovered_worker_pid(tmp_path)


def test_cleanup_preserves_live_and_unmarked_directories(tmp_path):
    root = _tree(tmp_path)
    state = usage._state_path(tmp_path, "context_usage.json").parent
    abandoned = state / "context-capacity-abandoned"
    active = state / "context-capacity-active"
    unmarked = state / "context-capacity-unmarked"
    unrelated = state / "unrelated"
    for directory in (abandoned, active, unmarked, unrelated):
        directory.mkdir()
        (directory / "keep.md").write_text("candidate data", encoding="utf-8")
    (abandoned / ".owner.lock").touch()
    (unrelated / ".owner.lock").touch()
    with FileLock(active / ".owner.lock", timeout=0):
        capacity._cleanup_capacity_temporary(tmp_path)
        assert active.exists()
    assert not abandoned.exists() and unmarked.exists() and unrelated.exists()
    assert (root / "old.md").exists()


@pytest.mark.asyncio
async def test_tiny_budget_keeps_ready_worker_without_sending_work(tmp_path, monkeypatch):
    _tree(tmp_path)
    worker = await ready_worker(tmp_path)

    def unexpected_write(*args):
        pytest.fail("a zero-budget round must not send an optional job")

    monkeypatch.setattr(worker["process"].stdin, "write", unexpected_write)
    try:
        result = await capacity.run_capacity_maintenance(
            tmp_path, limit_bytes=6000, timeout=0, cancelled=lambda: False,
        )
        assert result == {"status": "failed", "reason": "time_budget"}
        assert worker["process"].poll() is None
        assert capacity._CAPACITY_WORKERS[tmp_path] is worker
        assert not worker["busy"]
    finally:
        await capacity._close_capacity_worker(tmp_path)


@pytest.mark.asyncio
async def test_dead_worker_identity_is_cleared_even_when_handle_cleanup_is_delayed(tmp_path, monkeypatch):
    _tree(tmp_path)
    worker = await ready_worker(tmp_path)
    process = worker["process"]
    original_wait = process.wait
    entered, release = threading.Event(), threading.Event()

    def slow_cleanup(*args, **kwargs):
        result = original_wait(*args, **kwargs)
        entered.set()
        assert release.wait(30)
        return result

    monkeypatch.setattr(process, "wait", slow_cleanup)
    try:
        process.kill()
        await until(lambda: process.poll() is not None)
        await asyncio.wait_for(capacity._close_capacity_worker(tmp_path), 30)
        await until(entered.is_set)
        assert not release.is_set()
        assert process.poll() is not None
        assert tmp_path not in capacity._CAPACITY_WORKERS
        new_pid = await _recovered_worker_pid(tmp_path)
        assert new_pid != process.pid
    finally:
        release.set()
        await until(lambda: process.stdin.closed and process.stdout.closed)
        await capacity._close_capacity_worker(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed_loop", [False, True])
async def test_sync_shutdown_reaps_ready_worker_and_closes_pipes(tmp_path, closed_loop):
    from openjiuwen.harness.personal_context import PersonalContext

    core = PersonalContext(home=tmp_path)
    home = core._home
    if closed_loop:
        def prepare():
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(ready_worker(home))
            finally:
                loop.close()
        worker = await asyncio.to_thread(prepare)
    else:
        worker = await ready_worker(home)
    process = worker["process"]
    try:
        core.shutdown()
        core.shutdown()  # Terminal cleanup is idempotent.
        await until(lambda: home not in capacity._CAPACITY_WORKERS)
        assert process.returncode is not None
        assert process.stdin.closed and process.stdout.closed
    finally:
        core.shutdown()
        await capacity._close_capacity_worker(home)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wait_timeout", "registry_busy", "kill_retry"])
async def test_sync_shutdown_finishes_after_transient_cleanup_failure(tmp_path, monkeypatch, failure):
    from openjiuwen.harness.personal_context import PersonalContext

    core = PersonalContext(home=tmp_path)
    home = core._home
    worker = await ready_worker(home)
    process = worker["process"]
    waited = threading.Event()
    actual_wait = process.wait
    actual_kill = process.kill

    def first_wait_times_out(*args, **kwargs):
        if not waited.is_set():
            waited.set()
            raise subprocess.TimeoutExpired(process.args, kwargs["timeout"])
        return actual_wait(*args, **kwargs)

    def first_kill_fails():
        if not waited.is_set():
            waited.set()
            raise OSError("transient process termination failure")
        return actual_kill()

    held = False
    if failure == "wait_timeout":
        monkeypatch.setattr(process, "wait", first_wait_times_out)
    elif failure == "kill_retry":
        monkeypatch.setattr(process, "kill", first_kill_fails)
    else:
        assert capacity._CAPACITY_WORKERS_LOCK.acquire(blocking=False)
        held = True
    try:
        core.shutdown()
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "normal tool result"), 30) == "normal tool result"
        if held:
            await until(lambda: process.stdout.closed)
            assert capacity._CAPACITY_WORKERS.get(home) is worker
            capacity._CAPACITY_WORKERS_LOCK.release()
            held = False
        await until(lambda: home not in capacity._CAPACITY_WORKERS)
        assert process.returncode is not None
        assert process.stdin.closed and process.stdout.closed
    finally:
        if held:
            capacity._CAPACITY_WORKERS_LOCK.release()
        core.shutdown()
        await capacity._close_capacity_worker(home)


def test_capacity_worker_can_import_core_from_outside_repository(tmp_path):
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    program = """
import asyncio
from pathlib import Path
from openjiuwen.harness.personal_context import context_capacity as capacity
async def main():
    home = Path.cwd() / 'isolated-home'
    capacity._WORKER_STARTUP_SECONDS = float('inf')
    worker = capacity._warm_capacity_worker(home)
    try:
        ready = await asyncio.wait_for(asyncio.shield(worker['ready']), 30)
        assert ready == {'ready': True}, ready
    finally:
        await capacity._close_capacity_worker(home)
asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", program], cwd=tmp_path, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
    )
    assert result.returncode == 0, (result.stdout + result.stderr).decode("utf-8", errors="replace")


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_thread", [False, True])
async def test_immediate_sync_shutdown_does_not_miss_a_late_process(tmp_path, monkeypatch, foreign_thread):
    from openjiuwen.harness.personal_context import PersonalContext

    loop = asyncio.get_running_loop()
    errors = []
    original_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context.get("message")))
    entered, release = threading.Event(), threading.Event()
    actual_thread = threading.Thread

    def delayed_start(*args, **kwargs):
        if kwargs.get("name") == "pcs-capacity-start":
            target = kwargs["target"]
            def paused():
                entered.set()
                assert release.wait(30)
                target()
            kwargs["target"] = paused
        return actual_thread(*args, **kwargs)

    monkeypatch.setattr(capacity.threading, "Thread", delayed_start)

    async def close_before_spawn():
        core = PersonalContext(home=tmp_path)
        home = core._home
        worker = capacity._warm_capacity_worker(home)
        try:
            await until(entered.is_set)
            if foreign_thread:
                caller = threading.Thread(target=core.shutdown)
                caller.start()
                caller.join(timeout=30)
                assert not caller.is_alive()
            else:
                core.shutdown()
            await until(lambda: worker["startup"].done())
            release.set()
            await until(lambda: worker["launch"].done())
            process = worker.get("process")
            if process is not None:
                await until(lambda: process.returncode is not None and process.stdin.closed and process.stdout.closed)
            await until(lambda: home not in capacity._CAPACITY_WORKERS)
            await asyncio.sleep(0)
        finally:
            release.set()
            core.shutdown()
            await capacity._close_capacity_worker(home)
            process = worker.get("process")
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=30)
                process.stdin.close()
                process.stdout.close()

    try:
        await close_before_spawn()
        gc.collect()
        await asyncio.sleep(0)
        assert not errors, errors
    finally:
        release.set()
        loop.set_exception_handler(original_handler)
