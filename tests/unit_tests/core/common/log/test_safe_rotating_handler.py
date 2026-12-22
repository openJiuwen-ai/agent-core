# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""SafeRotatingFileHandler rollover safety tests.

The copy+truncate rollover must never truncate the active log when the
backup copy failed: truncating anyway destroys the only remaining copy of
that segment (e.g. ENOSPC while copying).

The handler is also shared by processes that append to the same file:
rotation is serialized with a lock file, and what other processes appended
while the backup was copied is kept in the backup.
"""

import logging
import os
import shutil
import threading
import time
from unittest.mock import patch

import portalocker
import pytest
from portalocker.exceptions import LockException

from openjiuwen.core.common.logging.default import default_impl
from openjiuwen.core.common.logging.default.default_impl import SafeRotatingFileHandler, _RotationLock

_SHORT_LOCK_TIMEOUT = 0.1
_SHORT_RETRY_PAUSE = 0.3


@pytest.fixture
def log_file(tmp_path):
    path = tmp_path / "app.log"
    path.write_text("", encoding="utf-8")
    return str(path)


def _make_handler(log_file: str, backup_count: int = 1, **kwargs) -> SafeRotatingFileHandler:
    handler = SafeRotatingFileHandler(
        log_file,
        mode="a",
        maxBytes=1024,
        backupCount=backup_count,
        encoding="utf-8",
        **kwargs,
    )
    return handler


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class TestRolloverKeepsActiveLogWhenBackupCopyFails:
    def test_truncation_skipped_when_copy_fails(self, log_file):
        """A failed backup copy must leave the active file intact."""
        handler = _make_handler(log_file)
        try:
            payload = "x" * 100
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(payload)

            with patch("shutil.copy2", side_effect=OSError(28, "No space left on device")):
                handler.doRollover()

            with open(log_file, "r", encoding="utf-8") as f:
                content_after = f.read()
            assert content_after == payload, (
                "active log must not be truncated when the backup copy failed"
            )
        finally:
            handler.close()

    def test_truncation_runs_when_copy_succeeds(self, log_file):
        """A successful backup copy is followed by truncation as before."""
        handler = _make_handler(log_file)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("y" * 50)

            handler.doRollover()

            with open(log_file, "r", encoding="utf-8") as f:
                assert f.read() == "", "active log is truncated after a successful copy"
            backup = log_file + ".1"
            assert os.path.exists(backup)
            with open(backup, "r", encoding="utf-8") as f:
                assert f.read() == "y" * 50
        finally:
            handler.close()

    def test_handler_remains_usable_after_failed_rollover(self, log_file):
        """Logging continues into the intact active file after a failed copy."""
        handler = _make_handler(log_file)
        logger = logging.getLogger("rollover_test")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            with patch("shutil.copy2", side_effect=OSError(28, "No space left on device")):
                handler.doRollover()

            logger.info("after failed rollover")
            handler.flush()

            with open(log_file, "r", encoding="utf-8") as f:
                content = f.read()
            assert "after failed rollover" in content
        finally:
            logger.removeHandler(handler)
            handler.close()


class TestRolloverRetryThrottle:
    """While the backup copy keeps failing, rollover attempts are throttled.

    stdlib RotatingFileHandler.emit re-triggers doRollover on every record
    once the active file stays over maxBytes (it is no longer truncated on
    copy failure). Without a throttle each log line would retry a full
    copy of the active file.
    """

    def test_consecutive_failures_are_throttled(self, log_file):
        handler = _make_handler(log_file)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)

            with patch("shutil.copy2", side_effect=OSError(28, "No space left on device")) as mock_copy:
                handler.doRollover()
                first_calls = mock_copy.call_count
                # File has not grown: the next rollover attempt must be skipped.
                handler.doRollover()
                assert mock_copy.call_count == first_calls, (
                    "unchanged file size must not trigger another copy attempt"
                )
                # Growing past the recorded failure size re-arms the attempt.
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write("y" * 500)
                handler.doRollover()
                assert mock_copy.call_count == first_calls + 1
        finally:
            handler.close()

    def test_successful_rollover_resets_throttle(self, log_file):
        handler = _make_handler(log_file)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)

            with patch("shutil.copy2", side_effect=OSError(28, "No space left on device")):
                handler.doRollover()
            assert handler._rollover_failed_size is not None

            # Growing past 2x the failed size re-arms the attempt; the copy
            # now succeeds and the throttle state must reset.
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("y" * 300)
            handler.doRollover()
            assert handler._rollover_failed_size is None

            with open(log_file, "r", encoding="utf-8") as f:
                assert f.read() == ""
        finally:
            handler.close()


class TestRotationSharedWithOtherProcesses:
    def test_lines_appended_during_copy_stay_in_backup(self, log_file):
        """Lines another process appended while the backup was copied are not lost."""
        handler = _make_handler(log_file)
        real_copy2 = shutil.copy2

        def copy_then_other_process_appends(source, target):
            real_copy2(source, target)
            with open(log_file, "ab") as other_process:
                other_process.write(b"appended during the copy\n")

        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("line written before the copy\n")
            with patch("shutil.copy2", side_effect=copy_then_other_process_appends):
                handler.doRollover()

            assert _read(log_file) == ""
            assert _read(log_file + ".1") == "line written before the copy\nappended during the copy\n"
        finally:
            handler.close()

    def test_lock_file_is_placed_beside_the_log_by_default(self, log_file):
        handler = _make_handler(log_file)
        try:
            assert handler.lock_file == log_file + ".lock"
        finally:
            handler.close()

    def test_lock_file_moves_to_the_configured_directory(self, log_file, tmp_path):
        lock_dir = tmp_path / "run"
        handler = _make_handler(log_file, lock_path=str(lock_dir))
        try:
            assert handler.lock_file == str(lock_dir / "app.log.lock")
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            handler.doRollover()

            assert (lock_dir / "app.log.lock").is_file()
            assert not os.path.exists(log_file + ".lock")
        finally:
            handler.close()

    def test_rotation_waits_for_a_file_another_process_is_rotating(self, log_file, monkeypatch):
        """A rotation that cannot get the lock in time is postponed, not lost.

        Lines written right after that wait do not wait for the lock again: the next
        attempt is made after a pause.
        """
        monkeypatch.setattr(default_impl, "_ROTATION_LOCK_TIMEOUT_SECONDS", _SHORT_LOCK_TIMEOUT)
        monkeypatch.setattr(default_impl, "_ROTATION_RETRY_SECONDS", _SHORT_RETRY_PAUSE)
        handler = _make_handler(log_file)
        other_process = open(handler.lock_file, "a")
        portalocker.lock(other_process, portalocker.LOCK_EX | portalocker.LOCK_NB)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            began = time.monotonic()
            handler.doRollover()
            waited = time.monotonic() - began

            assert waited >= _SHORT_LOCK_TIMEOUT
            assert _read(log_file) == "x" * 100, "the active file is left alone while another process rotates it"
            assert not os.path.exists(log_file + ".1")

            # Right after the wait ran out, no time is spent on the lock again.
            began = time.monotonic()
            handler.doRollover()
            assert time.monotonic() - began < _SHORT_LOCK_TIMEOUT
            assert _read(log_file) == "x" * 100

            # The lock is free again: once the pause is over, the next attempt rotates as usual.
            portalocker.unlock(other_process)
            while time.monotonic() < handler._rotation_retry_at:
                time.sleep(0.01)
            handler.doRollover()
            assert _read(log_file) == ""
            assert _read(log_file + ".1") == "x" * 100
        finally:
            other_process.close()
            handler.close()

    def test_file_emptied_by_another_process_before_the_lock_is_not_rotated_again(self, log_file):
        """A process that found the file full does not rotate it again when another

        process rotated it before the first one got to the rotation lock. The file is
        nearly empty by then, and copying it would make an archive that is not a full file.
        """
        handler = _make_handler(log_file)
        record = logging.LogRecord("app", logging.INFO, __file__, 1, "one more line", (), None)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 1200)
            assert handler.shouldRollover(record) == 1

            # Another process rotates the file before this process gets to the rotation lock.
            with open(log_file, "r+b") as f:
                f.seek(0)
                f.truncate(0)
            handler.doRollover()

            assert not os.path.exists(log_file + ".1"), "the nearly empty file was archived"
            assert _read(log_file) == "", "the file was left as the other process left it"
        finally:
            handler.close()

    def test_rotation_is_skipped_when_another_process_already_rotated(self, log_file, monkeypatch):
        """Waiting for the lock and finding a smaller file means it was rotated just now."""
        monkeypatch.setattr(default_impl, "_ROTATION_LOCK_TIMEOUT_SECONDS", 5)
        handler = _make_handler(log_file)
        other_process = open(handler.lock_file, "a")
        portalocker.lock(other_process, portalocker.LOCK_EX | portalocker.LOCK_NB)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("x" * 100)

        def rotate_elsewhere():
            time.sleep(0.05)
            with open(log_file, "r+b") as f:
                f.truncate(0)
            portalocker.unlock(other_process)

        try:
            threading.Thread(target=rotate_elsewhere).start()
            handler.doRollover()

            assert not os.path.exists(log_file + ".1"), "the log was not copied twice"
            assert _read(log_file) == ""
        finally:
            other_process.close()
            handler.close()

    def test_rotation_still_happens_when_locking_is_unavailable(self, log_file):
        """A file system that cannot lock must not stop the log from rotating."""
        handler = _make_handler(log_file)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            with patch("portalocker.lock", side_effect=OSError("locking not supported")):
                handler.doRollover()

            assert _read(log_file) == ""
            assert _read(log_file + ".1") == "x" * 100
        finally:
            handler.close()

    def test_lock_file_is_closed_when_the_wait_runs_out(self, log_file, monkeypatch):
        """The lock file a rotation opened is closed when it gives up waiting."""
        monkeypatch.setattr(default_impl, "_ROTATION_LOCK_TIMEOUT_SECONDS", _SHORT_LOCK_TIMEOUT)
        handler = _make_handler(log_file)
        other_process = open(handler.lock_file, "a")
        portalocker.lock(other_process, portalocker.LOCK_EX | portalocker.LOCK_NB)
        lock = _RotationLock(handler.lock_file)
        try:
            assert lock.acquire() is False
            assert lock._stream is None, "the lock file stays open after the wait ran out"
        finally:
            lock.release()
            other_process.close()
            handler.close()

    def test_busy_lock_reported_as_a_plain_lock_error_is_waited_for(self, log_file, monkeypatch):
        """A busy lock the library reports as a plain LockException is waited for as well."""
        monkeypatch.setattr(default_impl, "_ROTATION_LOCK_TIMEOUT_SECONDS", _SHORT_LOCK_TIMEOUT)
        handler = _make_handler(log_file)
        busy = LockException(LockException.LOCK_FAILED, "[Errno 11] Resource temporarily unavailable")
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            began = time.monotonic()
            with patch("portalocker.lock", side_effect=busy):
                handler.doRollover()
            waited = time.monotonic() - began

            assert waited >= _SHORT_LOCK_TIMEOUT, "a busy lock is waited for until the timeout"
            assert _read(log_file) == "x" * 100, "the file is not rotated while another process holds the lock"
            assert not os.path.exists(log_file + ".1")
        finally:
            handler.close()

    def test_unsupported_lock_reported_as_lock_exception_still_rotates(self, log_file):
        """Only a busy lock is waited for; a lock the file system cannot do is gone without."""
        handler = _make_handler(log_file)
        unsupported = LockException(LockException.LOCK_FAILED, "[Errno 38] Function not implemented")
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            with patch("portalocker.lock", side_effect=unsupported):
                handler.doRollover()

            assert _read(log_file) == ""
            assert _read(log_file + ".1") == "x" * 100
        finally:
            handler.close()

    def test_rotation_reopens_the_stream_and_sets_permissions_once(self, log_file):
        """Between the copy of the tail and emptying the file nothing else is done,

        Other processes keep appending meanwhile, and what they append in that time is
        lost when the file is emptied.
        """
        handler = _make_handler(log_file)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            with patch.object(handler, "_open", wraps=handler._open) as opened, \
                    patch("os.chmod", wraps=os.chmod) as chmod:
                handler.doRollover()

            assert opened.call_count == 1
            # The permissions of the backup and of the active file are set once.
            # (Copying the file sets the permissions of the copy as well.)
            backup = handler.backup_file_pattern.format(baseFilename=handler.baseFilename, index=1)
            permissions = [(call.args[0], call.args[1]) for call in chmod.call_args_list]
            assert permissions.count((backup, 0o440)) == 1
            assert permissions.count((handler.baseFilename, 0o640)) == 1
            assert _read(log_file + ".1") == "x" * 100
        finally:
            handler.close()

    def test_windows_append_only_open_is_used_for_append_mode_only(self, log_file, monkeypatch):
        """On Windows the append-only open replaces the standard open for appending only."""
        handler = _make_handler(log_file)
        calls = []
        monkeypatch.setattr(default_impl.os, "name", "nt")
        monkeypatch.setattr(default_impl, "_open_append_only", lambda *args: calls.append(args))
        try:
            handler._open()
            assert len(calls) == 1

            handler.mode = "w"
            stream = handler._open()
            try:
                assert len(calls) == 1, "another mode is left to the standard library"
            finally:
                stream.close()
        finally:
            handler.mode = "a"
            handler.close()

    def test_lock_file_directory_is_created_when_missing(self, log_file, tmp_path):
        lock_dir = tmp_path / "not-created-yet"
        handler = _make_handler(log_file, lock_path=str(lock_dir))
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            handler.doRollover()

            assert (lock_dir / "app.log.lock").is_file()
            assert _read(log_file + ".1") == "x" * 100
        finally:
            handler.close()
