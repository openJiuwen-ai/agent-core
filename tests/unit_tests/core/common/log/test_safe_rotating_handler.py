# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""SafeRotatingFileHandler rollover safety tests.

The copy+truncate rollover must never truncate the active log when the
backup copy failed: truncating anyway destroys the only remaining copy of
that segment (e.g. ENOSPC while copying).

Appends are serialized with the snapshot and truncate so the next writer
appends to the fresh file.
"""

import logging
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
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


def _archives(log_file: str) -> list[Path]:
    active = Path(log_file)
    return sorted(active.parent.glob(f"{active.stem}_*{active.suffix}"))


def _only_archive(log_file: str) -> Path:
    archive, = _archives(log_file)
    return archive


def test_centralized_locks_are_created_on_first_write_and_distinguish_same_named_files(tmp_path):
    lock_dir = tmp_path / "log-locks"
    file = tmp_path / "server" / "runtime.log"
    first = _make_handler(str(file), log_lock_dir=lock_dir)
    same_file = _make_handler(str(file.parent / ".." / "server" / "runtime.log"), log_lock_dir=lock_dir)
    second = _make_handler(str(tmp_path / "worker" / file.name), log_lock_dir=lock_dir)
    try:
        assert not lock_dir.exists()
        assert first.lock_file == same_file.lock_file
        assert first.lock_file != second.lock_file

        record = logging.LogRecord("runtime", logging.WARNING, __file__, 1, "first line", (), None)
        first.handle(record)
        first.doRollover()
        assert _read(_only_archive(str(file))) == "first line\n"
        assert list(lock_dir.glob("*.lock")) == [Path(first.lock_file)]

        second.handle(record)
        assert _read(second.baseFilename) == "first line\n"
        assert set(lock_dir.glob("*.lock")) == {Path(first.lock_file), Path(second.lock_file)}
        assert not list(tmp_path.glob("*/runtime.log*.write.lock"))
    finally:
        first.close()
        same_file.close()
        second.close()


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
            backup = _only_archive(log_file)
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
    def test_appender_waits_until_snapshot_is_truncated(self, log_file):
        handler = _make_handler(log_file)
        peer = _make_handler(log_file)
        real_copy2 = shutil.copy2
        entered = threading.Event()
        finished = threading.Event()

        def append():
            entered.set()
            peer.emit(logging.LogRecord("peer", logging.INFO, __file__, 1, "after copy", (), None))
            finished.set()

        appender = threading.Thread(target=append)

        def copy_and_start_appender(source, target):
            real_copy2(source, target)
            appender.start()
            assert entered.wait(2)
            assert not finished.wait(0.05)

        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("line written before the copy\n")
            with patch("shutil.copy2", side_effect=copy_and_start_appender):
                handler.doRollover()

            appender.join(2)
            assert finished.is_set()
            assert _read(log_file) == "after copy\n"
            assert _read(_only_archive(log_file)) == "line written before the copy\n"
        finally:
            handler.close()
            peer.close()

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
            assert not _archives(log_file)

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
            assert _read(_only_archive(log_file)) == "x" * 100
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

            assert not _archives(log_file), "the nearly empty file was archived"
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

            assert not _archives(log_file), "the log was not copied twice"
            assert _read(log_file) == ""
        finally:
            other_process.close()
            handler.close()

    def test_appends_continue_when_locking_is_unavailable(self, log_file):
        """Without the write lock there can be no safe truncate."""
        handler = _make_handler(log_file)
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            with patch.object(handler, "_lock_write_file", side_effect=OSError("locking not supported")):
                handler.doRollover()
                handler.emit(logging.LogRecord("app", logging.INFO, __file__, 1, "still logging", (), None))

            assert _read(log_file) == "x" * 100 + "still logging\n"
            assert not _archives(log_file)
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
            assert not _archives(log_file)
        finally:
            handler.close()

    def test_unavailable_rotation_lock_can_use_the_write_lock(self, log_file):
        """The write lock alone is enough to coordinate a snapshot."""
        handler = _make_handler(log_file)
        unsupported = LockException(LockException.LOCK_FAILED, "[Errno 38] Function not implemented")
        lock = portalocker.lock

        def lock_writes_only(descriptor, flags):
            if not isinstance(descriptor, int):
                raise unsupported
            return lock(descriptor, flags)

        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            with patch("portalocker.lock", side_effect=lock_writes_only):
                handler.doRollover()

            assert _read(log_file) == ""
            assert _read(_only_archive(log_file)) == "x" * 100
        finally:
            handler.close()

    def test_rotation_keeps_the_active_stream_and_read_only_backups(self, log_file):
        handler = _make_handler(log_file)
        try:
            stream = handler.stream
            with open(log_file, "a", encoding="utf-8") as f:
                f.write("x" * 100)
            handler.doRollover()

            assert handler.stream is stream
            assert not _only_archive(log_file).stat().st_mode & 0o200
            assert Path(log_file).stat().st_mode & 0o200
            assert _read(_only_archive(log_file)) == "x" * 100
        finally:
            handler.close()

    def test_windows_append_only_open_is_used_for_append_mode_only(self, log_file, monkeypatch):
        """On Windows the append-only open replaces the standard open for appending only."""
        handler = _make_handler(log_file)
        calls = []
        monkeypatch.setattr(default_impl.os, "name", "nt")
        def open_append_only(*args):
            calls.append(args)
            return open(log_file, "a", encoding="utf-8")

        monkeypatch.setattr(default_impl, "_open_append_only", open_append_only)
        try:
            handler._open().close()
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
            assert _read(_only_archive(log_file)) == "x" * 100
        finally:
            handler.close()


@pytest.mark.parametrize("fault", ["copy", "truncate", "publish"])
@pytest.mark.parametrize("lock_on_log_file", [False, True])
def test_failed_rotation_preserves_preexisting_backups_and_retries(log_file, monkeypatch, fault, lock_on_log_file):
    active = Path(log_file)
    first = active.with_name("app_20000102_000000.log")
    second = active.with_name("app_20000101_000000.log")
    first.write_text("newer archive\n", encoding="utf-8")
    second.write_text("older archive\n", encoding="utf-8")
    old_mtime = time.time() - 60
    os.utime(second, (old_mtime, old_mtime))
    handler = _make_handler(log_file, backup_count=2, lock_on_log_file=lock_on_log_file)
    real_open = open
    real_replace = os.replace
    try:
        handler.handle(logging.LogRecord("app", logging.INFO, __file__, 1, "active log", (), None))
        with monkeypatch.context() as patcher:
            if fault == "copy":
                def failed_copy(source, target):
                    Path(target).write_bytes(b"partial copy")
                    raise OSError("copy failed")

                patcher.setattr(shutil, "copy2", failed_copy)
            elif fault == "truncate":
                class TruncateFailure:
                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return None

                    def truncate(self, size):
                        raise OSError("truncate failed")

                def open_file(path, mode, **kwargs):
                    if path == log_file and mode == "r+b":
                        return TruncateFailure()
                    return real_open(path, mode, **kwargs)

                patcher.setattr(default_impl, "open", open_file, raising=False)
            else:
                def failed_publish(source, target):
                    if Path(source).name.startswith(".app_"):
                        raise OSError("publish failed")
                    return real_replace(source, target)

                patcher.setattr(os, "replace", failed_publish)
            handler.doRollover()
        assert active.read_text(encoding="utf-8") == "active log\n"
        assert first.read_text(encoding="utf-8") == "newer archive\n"
        assert second.read_text(encoding="utf-8") == "older archive\n"
        assert _archives(log_file) == [second, first]
        assert not list(active.parent.glob(".*"))
        with active.open("a", encoding="utf-8") as stream:
            stream.write("retry\n" * 30)
        handler.doRollover()
        assert active.read_bytes() == b""
        remaining, newest = _archives(log_file)
        assert remaining == first
        assert remaining.read_text(encoding="utf-8") == "newer archive\n"
        assert newest.read_text(encoding="utf-8") == "active log\n" + "retry\n" * 30
        assert not second.exists()
    finally:
        handler.close()


def test_expired_backup_deletion_is_retried_without_delaying_next_rotation(log_file, monkeypatch):
    rotation_second = 0

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 22, 9, 0, rotation_second).astimezone(tz)

    monkeypatch.setattr(default_impl, "datetime", FixedTime)
    active = Path(log_file)
    expired = active.with_name("app_20000101_000000.log")
    expired.write_text("old archive\n", encoding="utf-8")
    os.utime(expired, (946684800, 946684800))
    handler = _make_handler(log_file)
    try:
        payload = "x" * (handler.maxBytes - 1)
        first = logging.LogRecord("app", logging.INFO, __file__, 1, payload, (), None)
        next_line = logging.LogRecord("app", logging.INFO, __file__, 1, "next line", (), None)
        handler.handle(first)
        with patch.object(handler, "_remove_backup", side_effect=PermissionError("archive is in use")) as remove:
            handler.handle(next_line)
        remove.assert_called_once_with(str(expired))

        first_archive = active.with_name("app_20261222_090000.log")
        assert first_archive.read_text(encoding="utf-8") == payload + "\n"
        assert active.read_text(encoding="utf-8") == "next line\n"
        assert expired.exists()

        rotation_second += 1
        handler.handle(first)
        remaining = _only_archive(log_file)
        assert remaining.name == "app_20261222_090001.log"
        assert remaining.read_text(encoding="utf-8") == "next line\n"
        assert active.read_text(encoding="utf-8") == payload + "\n"
    finally:
        handler.close()


def test_rotation_counts_utf8_bytes_and_line_endings(log_file):
    handler = _make_handler(log_file)
    try:
        with open(log_file, "ab") as file:
            file.write(b"x" * 800 + b"\n")
        handler.emit(logging.LogRecord("app", logging.INFO, __file__, 1, "日志" * 50, (), None))
        assert _read(_only_archive(log_file)) == "x" * 800 + "\n"
        assert Path(log_file).read_bytes() == ("日志" * 50 + os.linesep).encode()
    finally:
        handler.close()


def test_timestamped_rotation_keeps_newest_archives_without_touching_numbered_files(log_file, monkeypatch):
    rotation_second = 0
    monotonic_now = 10.0

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 22, 9, 0, rotation_second).astimezone(tz)

    monkeypatch.setattr(default_impl, "datetime", FixedTime)
    monkeypatch.setattr(default_impl.time, "monotonic", lambda: monotonic_now)
    active = Path(log_file)
    numbered = [active.with_name(f"{active.name}.{index}") for index in (1, 2)]
    other = active.with_name("app_manual.log")
    for old in [*numbered, other]:
        old.write_text(old.name, encoding="utf-8")

    handler = _make_handler(log_file, backup_count=2)
    try:
        for index in range(4):
            rotation_second = index
            active.write_text(f"archive {index}\n", encoding="utf-8")
            handler.doRollover()
        active.write_text("waiting for the next rotation\n", encoding="utf-8")
        handler.doRollover()
        archives = [archive for archive in _archives(log_file) if archive != other]
        assert [archive.name for archive in archives] == ["app_20261222_090002.log", "app_20261222_090003.log"]
        assert [archive.read_text(encoding="utf-8") for archive in archives] == ["archive 2\n", "archive 3\n"]
        assert active.read_text(encoding="utf-8") == "waiting for the next rotation\n"
        for old in [*numbered, other]:
            assert old.read_text(encoding="utf-8") == old.name

        with patch.object(handler, "_lock_writes", wraps=handler._lock_writes) as lock_writes:
            handler.doRollover()
            lock_writes.assert_not_called()
        rotation_second += 1
        monotonic_now += 1
        handler.doRollover()
        assert active.read_bytes() == b""
        assert _read(active.with_name("app_20261222_090004.log")) == "waiting for the next rotation\n"
    finally:
        handler.close()


def test_explicit_numbered_backup_pattern_remains_supported(log_file):
    handler = _make_handler(log_file, backup_file_pattern="{baseFilename}.backup{index}")
    try:
        for payload in ("before\n", "after\n"):
            Path(log_file).write_text(payload, encoding="utf-8")
            handler.doRollover()
        assert _read(log_file + ".backup1") == "after\n"
        assert not _archives(log_file)
    finally:
        handler.close()
