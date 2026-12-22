# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import subprocess
import sys
import textwrap
import time

import pytest

from openjiuwen.core.session.checkpointer.jsonl.lock import (
    SessionFileLock,
    SessionLockConflictError,
)


class TestSessionFileLock:
    def test_second_acquire_is_rejected(self, tmp_path):
        path = tmp_path / "s1.lock"
        first = SessionFileLock(path, "s1")
        second = SessionFileLock(path, "s1")
        first.acquire()
        try:
            with pytest.raises(SessionLockConflictError) as info:
                second.acquire()
            assert info.value.session_id == "s1"
            assert info.value.lock_path == path
            assert not second.held
        finally:
            first.release()

    def test_conflict_error_is_runtime_error(self):
        assert issubclass(SessionLockConflictError, RuntimeError)

    def test_reacquire_after_release(self, tmp_path):
        path = tmp_path / "s1.lock"
        first = SessionFileLock(path, "s1")
        first.acquire()
        first.release()
        second = SessionFileLock(path, "s1")
        second.acquire()
        second.release()

    def test_release_is_idempotent(self, tmp_path):
        lock = SessionFileLock(tmp_path / "s1.lock", "s1")
        lock.release()
        lock.acquire()
        lock.release()
        lock.release()
        assert not lock.held

    def test_orphan_lock_file_does_not_block(self, tmp_path):
        path = tmp_path / "s1.lock"
        path.write_bytes(b"stale content from a crashed process")
        with SessionFileLock(path, "s1") as lock:
            assert lock.held

    def test_lock_file_is_kept_after_release(self, tmp_path):
        path = tmp_path / "s1.lock"
        with SessionFileLock(path, "s1"):
            pass
        assert path.exists()

    def test_context_manager_releases_on_exception(self, tmp_path):
        path = tmp_path / "s1.lock"
        with pytest.raises(KeyError), SessionFileLock(path, "s1"):
            raise KeyError("boom")
        with SessionFileLock(path, "s1"):
            pass

    def test_same_object_double_acquire_is_rejected(self, tmp_path):
        lock = SessionFileLock(tmp_path / "s1.lock", "s1")
        lock.acquire()
        try:
            with pytest.raises(SessionLockConflictError):
                lock.acquire()
            assert lock.held
        finally:
            lock.release()

    def test_distinct_sessions_do_not_conflict(self, tmp_path):
        with SessionFileLock(tmp_path / "a.lock", "a"), SessionFileLock(tmp_path / "b.lock", "b"):
            pass

    def test_lock_does_not_touch_data_file(self, tmp_path):
        data = tmp_path / "s1.jsonl"
        data.write_bytes(b"data")
        with SessionFileLock(tmp_path / "s1.lock", "s1"):
            data.rename(tmp_path / "s1.archive.jsonl")  # must not be blocked by the lock
        assert (tmp_path / "s1.archive.jsonl").read_bytes() == b"data"


_HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from openjiuwen.core.session.checkpointer.jsonl.lock import SessionFileLock
    lock = SessionFileLock(Path(sys.argv[1]), "s1")
    lock.acquire()
    print("LOCKED", flush=True)
    time.sleep(60)
    """
)


class TestCrossProcess:
    def test_lock_held_by_child_is_rejected_and_freed_when_child_dies(self, tmp_path):
        path = tmp_path / "s1.lock"
        child = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            # The package import may log to stdout first; wait for the marker line.
            for line in iter(child.stdout.readline, ""):
                if line.strip() == "LOCKED":
                    break
            else:
                pytest.fail("child exited before acquiring the lock")
            with pytest.raises(SessionLockConflictError):
                SessionFileLock(path, "s1").acquire()
        finally:
            child.kill()
            child.wait(timeout=10)
            child.stdout.close()

        # OS releases the lock when the owning process is gone.
        deadline = time.time() + 5
        while True:
            lock = SessionFileLock(path, "s1")
            try:
                lock.acquire()
                lock.release()
                break
            except SessionLockConflictError:
                if time.time() > deadline:
                    raise
                time.sleep(0.1)
