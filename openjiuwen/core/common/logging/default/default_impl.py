# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

"""
Default Logging Implementation Module

Provides default logging implementations, including:
- DefaultLogger: Default logger implementation
- SafeRotatingFileHandler: Secure log file rotation handler
- ContextFilter: Context filter (adapted for async environments)
"""


import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import (
    IO,
    Any,
    Dict,
    Iterator,
    Optional,
)

import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging.base_impl import (
    StructuredLoggerMixin,
    format_log_filename,
    resolve_log_type_label,
)
from openjiuwen.core.common.logging.browser_context import is_browser_agent_log_context
from openjiuwen.core.common.logging.events import (
    LogLevel,
)
from openjiuwen.core.common.logging.protocol import LoggerProtocol
from openjiuwen.core.common.logging.utils import (
    get_log_lock_file,
    get_log_max_bytes,
    get_session_id,
    normalize_and_validate_log_path,
)

# Trace id reported when no trace is bound to the current context; it is a
# placeholder and is not written to log files.
_DEFAULT_TRACE_ID = "default_trace_id"
# How long a process waits for the rotation lock of a log file shared with others.
_ROTATION_LOCK_TIMEOUT_SECONDS = 1.0
_ROTATION_LOCK_RETRY_SECONDS = 0.001
# How long a process waits before it tries again for a rotation lock that another
# process kept holding until the previous wait ran out.
_ROTATION_RETRY_SECONDS = 1.0
# The system errors with which a lock held by another process is reported when the
# lock library does not raise ``AlreadyLocked`` for them.
_BUSY_LOCK_ERROR = re.compile(r"\[(?:Errno|WinError) (?:11|13|16|33|35|36)\]")
# Windows access right and creation flags used to open a log file for appending.
_FILE_APPEND_DATA = 0x0004
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x0080
_INVALID_HANDLE_VALUE = -1


def format_correlation_keys(trace_id: Optional[str]) -> str:
    """
    Render the correlation column of a log line.

    Args:
        trace_id: Trace id bound to the current context, if any.

    Returns:
        ``session_id=<trace id>``, or an empty string when no trace is bound.
    """
    if not trace_id or trace_id == _DEFAULT_TRACE_ID:
        return ""
    return f"session_id={trace_id}"


def _open_append_only(filename: str, encoding: Optional[str], errors: Optional[str]) -> IO[Any]:
    """
    Open a log file for appending on Windows without letting writers overwrite each other.

    Append mode seeks to the end of the file and then writes, so two processes
    writing at the same moment can land on the same offset. ``FILE_APPEND_DATA``
    makes the operating system append every write to the end of the file.
    Line endings and encoding follow text mode ``open()``.

    Args:
        filename: Log file path.
        encoding: Text encoding, ``None`` for the platform default.
        errors: Encoding error handling, ``None`` for the default.

    Returns:
        A text stream that appends to the file.

    Raises:
        OSError: The file cannot be opened.
    """
    import ctypes
    import ctypes.wintypes as wintypes
    import io
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    handle = create_file(
        filename,
        _FILE_APPEND_DATA,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_ALWAYS,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == wintypes.HANDLE(_INVALID_HANDLE_VALUE).value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = msvcrt.open_osfhandle(handle, os.O_BINARY)
    try:
        stream = io.open(descriptor, "wb")
    except Exception:
        os.close(descriptor)
        raise
    try:
        return io.TextIOWrapper(stream, encoding=encoding, errors=errors, newline=None)
    except Exception:
        stream.close()
        raise


def _is_busy_lock_error(error: LockException) -> bool:
    """Whether a locking error says that another process holds the lock.

    The lock library raises ``AlreadyLocked`` when it recognises the error of a
    busy lock. Some systems report that error as a plain ``LockException``; the
    text of the system error in it still names the error number of a busy lock.
    """
    return _BUSY_LOCK_ERROR.search(f"{error.strerror} {error}") is not None


class _RotationLock:
    """
    Cross-process lock taken only while a log file is being rotated.

    This lock elects a rotator without holding up appends. A separate lock
    protects writes while the rotator takes the snapshot and truncates it.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._stream: Optional[IO[Any]] = None
        self.held = False

    def acquire(self) -> bool:
        """
        Take the lock.

        Returns:
            False when another process keeps holding the lock, so the caller
            must not rotate now. True otherwise; :attr:`held` tells whether this
            process owns the lock. If this lock is unavailable, the write lock
            still protects the file during rotation.
        """
        deadline = time.monotonic() + _ROTATION_LOCK_TIMEOUT_SECONDS
        try:
            os.makedirs(os.path.dirname(self._path), mode=0o750, exist_ok=True)
            self._stream = open(self._path, "a")
            while True:
                try:
                    portalocker.lock(self._stream, portalocker.LOCK_EX | portalocker.LOCK_NB)
                except AlreadyLocked:
                    pass  # Another process holds the lock: wait and try again.
                except LockException as error:
                    if not _is_busy_lock_error(error):
                        raise
                else:
                    self.held = True
                    return True
                if time.monotonic() >= deadline:
                    self._close()
                    return False
                time.sleep(_ROTATION_LOCK_RETRY_SECONDS)
        except (LockException, OSError):
            self._close()
            return True

    def release(self) -> None:
        """Give the lock back and close the lock file."""
        if self.held:
            self.held = False
            try:
                portalocker.unlock(self._stream)
            except (LockException, OSError):
                pass
        self._close()

    def _close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
            self._stream = None


class _WindowsLogFileLocker:
    """Lock a byte beyond the log contents so Windows readers can still read them."""

    def __init__(self) -> None:
        import pywintypes

        self._region = pywintypes.OVERLAPPED()
        self._region.OffsetHigh = 0x40000000  # Byte 2**62, beyond any log file.

    def lock(self, descriptor: int, flags: portalocker.LockFlags) -> None:
        import msvcrt
        import pywintypes
        import win32con
        import win32file

        mode = win32con.LOCKFILE_EXCLUSIVE_LOCK if flags & portalocker.LOCK_EX else 0
        try:
            win32file.LockFileEx(msvcrt.get_osfhandle(descriptor), mode, 0, 1, self._region)
        except pywintypes.error as error:
            raise LockException(str(error)) from error

    def unlock(self, descriptor: int) -> None:
        import msvcrt
        import win32file

        win32file.UnlockFileEx(msvcrt.get_osfhandle(descriptor), 0, 1, self._region)


class SafeRotatingFileHandler(RotatingFileHandler):
    """
    Secure log file rotation handler

    Extends standard RotatingFileHandler, providing:
    - Secure file permission settings
    - Support for log file name patterns
    - Automatic log directory creation
    - Backup file permission management
    - Safe use by several processes writing the same file

    Copy/truncate keeps the active file open for Windows readers. Writes and
    rotation share a lock so no record can be appended to the copied segment
    after the snapshot was taken.
    """

    def __init__(
        self,
        filename: str | os.PathLike[str],
        *args: Any,
        log_file_pattern: Optional[str] = None,
        backup_file_pattern: Optional[str] = None,
        lock_path: str | os.PathLike[str] | None = None,
        log_lock_dir: str | os.PathLike[str] | None = None,
        lock_on_log_file: bool = False,
        owner_only: bool = False,
        **kwargs: Any,
    ) -> None:
        """
        Initialize secure log file rotation handler

        Args:
            filename: Log file path
            *args: Other positional arguments for RotatingFileHandler
            log_file_pattern: Log file name pattern (supports {name}, {ext}, {pid}, {timestamp}, etc.)
            backup_file_pattern: Explicit numbered pattern. By default, archives use the local rotation time.
            lock_path: Directory for the rotation lock file. The lock file is
                named ``<log file name>.lock``; without a directory it is placed
                next to the log file.
            log_lock_dir: Directory for a single lock per canonical log file.
                In this mode the same lock coordinates appends and rotations.
            lock_on_log_file: Take the lock on the active file itself. Writers
                using this mode must keep that file in place during rollover.
            owner_only: Restrict existing and new files to the owner on Linux.
            **kwargs: Other keyword arguments for RotatingFileHandler
        """
        filename = os.path.abspath(os.path.expanduser(filename))
        if log_file_pattern:
            filename = self._format_filename(filename, log_file_pattern)
        normalize_and_validate_log_path(filename)
        unified_lock_file = None
        if log_lock_dir is not None and not lock_on_log_file:
            unified_lock_file = get_log_lock_file(filename, log_lock_dir)
        if lock_path:
            lock_path = normalize_and_validate_log_path(os.path.expanduser(lock_path))
        self._owner_only = owner_only and sys.platform.startswith("linux")

        # Ensure log file directory exists
        log_dir = os.path.dirname(filename)
        if log_dir:
            try:
                abs_log_dir = os.path.abspath(os.path.expanduser(log_dir))
                os.makedirs(abs_log_dir, mode=0o750, exist_ok=True)
            except OSError:
                pass

        super().__init__(filename, *args, **kwargs)
        self.backup_file_pattern = backup_file_pattern
        self._lock_on_log_file = lock_on_log_file
        if lock_on_log_file:
            self.lock_file = self._write_lock_file = self.baseFilename
        elif unified_lock_file is not None:
            self.lock_file = unified_lock_file
            self._write_lock_file = self.lock_file
        else:
            self.lock_file = (
                os.path.join(lock_path, os.path.basename(self.baseFilename) + ".lock")
                if lock_path
                else self.baseFilename + ".lock"
            )
            self._write_lock_file = self.lock_file.removesuffix(".lock") + ".write.lock"
        self._write_lock_stream: Optional[IO[Any]] = None
        self._write_lock_pid = os.getpid()
        self._lock_write_file = portalocker.lock
        self._unlock_write_file = portalocker.unlock
        if os.name == "nt":
            from portalocker.portalocker import Win32Locker

            # The default msvcrt locker polls for an exclusive lock on Windows.
            # LockFileEx lets the OS wait and permits appenders to share the lock.
            locker = _WindowsLogFileLocker() if lock_on_log_file else Win32Locker()
            self._lock_write_file = locker.lock
            self._unlock_write_file = locker.unlock
        # Back off after a failed rotation to avoid copying a full file for every record.
        self._rollover_failed_size: Optional[int] = None
        # After a wait for the rotation lock ran out, the time of the next attempt.
        self._rotation_retry_at: Optional[float] = None
        # The size of the active file when it was found to be full, until it is rotated.
        self._size_when_found_full: Optional[int] = None
        if self._owner_only:
            if os.path.exists(self.baseFilename):
                self._restrict_permissions(self.baseFilename)
            try:
                for archive in self._timestamped_archives():
                    self._restrict_permissions(archive)
            except OSError:
                pass

    @staticmethod
    def _restrict_permissions(path: str) -> None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _format_filename(self, base_filename: str, pattern: str) -> str:
        """Format filename according to pattern."""
        return format_log_filename(base_filename, pattern)

    def _open(self) -> IO[Any]:
        """
        Open the current log file.

        On Windows a file opened for appending is opened with append access only;
        elsewhere the standard append mode already appends every write. Another
        mode is left to the standard library.
        """
        if os.name == "nt" and "a" in self.mode:
            stream = _open_append_only(self.baseFilename, self.encoding, self.errors)
        elif self._owner_only:
            fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.close(fd)
            stream = super()._open()
            self._restrict_permissions(self.baseFilename)
            return stream
        else:
            stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o640)
        except OSError as exc:
            stream.close()
            raise build_error(
                StatusCode.COMMON_LOG_EXECUTION_RUNTIME_ERROR,
                error_msg=f"failed to set file permissions: {exc}",
            ) from exc
        return stream

    @contextmanager
    def _lock_writes(self, *, exclusive: bool = False) -> Iterator[bool]:
        """Share the lock for atomic appends and take it exclusively for rotation."""
        # Take this lock even with rotation disabled, since another handler
        # on the same path may have rotation enabled.
        pid = os.getpid()
        if self._write_lock_pid != pid and self._write_lock_stream is not None:
            # On POSIX a lock on an inherited descriptor belongs to the same
            # open file description. Open a new one in the child.
            self._write_lock_stream.close()
            self._write_lock_stream = None
        try:
            if self._write_lock_stream is None:
                if self._lock_on_log_file:
                    self._write_lock_stream = open(self.baseFilename, "r+b", buffering=0)
                else:
                    os.makedirs(os.path.dirname(self._write_lock_file), mode=0o750, exist_ok=True)
                    self._write_lock_stream = open(self._write_lock_file, "a+b", buffering=0)
                self._write_lock_pid = pid
            descriptor = self._write_lock_stream.fileno()
            flags = portalocker.LOCK_EX if exclusive else portalocker.LOCK_SH
            self._lock_write_file(descriptor, flags)
        except (LockException, OSError):
            yield False
            return
        try:
            yield True
        finally:
            self._unlock_write_file(descriptor)

    def close(self) -> None:
        self.acquire()
        try:
            if self._write_lock_stream is not None:
                self._write_lock_stream.close()
                self._write_lock_stream = None
            super().close()
        finally:
            self.release()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.stream is None:
                self.stream = self._open()
            line = self.format(record) + self.terminator
            for after_rollover_attempt in (False, True):
                with self._lock_writes() as locked:
                    if after_rollover_attempt or not locked or not self._needs_rollover(line):
                        self.stream.write(line)
                        self.flush()
                        return
                self.doRollover()
        except Exception:
            self.handleError(record)

    def shouldRollover(self, record: logging.LogRecord) -> int:
        """
        Tell whether the active file must be rotated before ``record`` is written.

        The size of the file at that moment is kept. Another process may empty the
        file before this process gets the rotation lock; the file is then compared
        with that size.
        """
        if self.stream is None:
            self.stream = self._open()
        return int(self._needs_rollover(self.format(record) + self.terminator))

    def _needs_rollover(self, line: str) -> bool:
        self._size_when_found_full = None
        if self.maxBytes <= 0 or self.backupCount <= 0:
            return False
        size = os.fstat(self.stream.fileno()).st_size
        if not size:
            return False
        encoded_size = len(line.replace("\n", os.linesep).encode(self.stream.encoding, self.stream.errors))
        if size + encoded_size >= self.maxBytes:
            self._size_when_found_full = size
            return True
        return False

    def doRollover(self) -> None:
        """Rotate the active file without closing other processes' append handles."""
        self.acquire()
        try:
            if self.backupCount > 0:
                self._rotate_backups()
        finally:
            self.release()

    def _rotate_backups(self) -> None:
        size_before = self._size_when_found_full or self._file_size()
        self._size_when_found_full = None
        if not size_before:
            return
        if self._rotation_retry_at is not None:
            if time.monotonic() < self._rotation_retry_at:
                return
            self._rotation_retry_at = None

        if self._rollover_failed_size is not None and size_before <= self._rollover_failed_size * 2:
            return
        with ExitStack() as locks:
            if self._write_lock_file != self.lock_file:
                lock = _RotationLock(self.lock_file)
                if not lock.acquire():
                    self._rotation_retry_at = time.monotonic() + _ROTATION_RETRY_SECONDS
                    return
                locks.callback(lock.release)
            if not locks.enter_context(self._lock_writes(exclusive=True)):
                return
            size = self._file_size()
            if size is None or size < size_before:
                return
            try:
                self._archive_active_file()
            except OSError:
                self._rollover_failed_size = size
            else:
                self._rollover_failed_size = None

    def _backup_name(self, index: int) -> str:
        return self.backup_file_pattern.format(baseFilename=self.baseFilename, index=index)

    def _timestamped_backup(self) -> Optional[tuple[str, list[str]]]:
        directory, filename = os.path.split(self.baseFilename)
        stem, extension = os.path.splitext(filename)
        now = datetime.now(timezone.utc).astimezone()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        backup = os.path.join(directory, f"{stem}_{timestamp}{extension}")
        if os.path.lexists(backup):
            # Continue appending without reacquiring the rotation lock this second.
            self._rotation_retry_at = time.monotonic() + (1_000_000 - now.microsecond) / 1_000_000
            return None

        archives = self._timestamped_archives()
        excess = max(0, len(archives) + 1 - self.backupCount)
        return backup, archives[:excess]

    def _timestamped_archives(self) -> list[str]:
        directory, filename = os.path.split(self.baseFilename)
        stem, extension = os.path.splitext(filename)
        pattern = re.compile(rf"{re.escape(stem)}_[0-9]{{8}}_[0-9]{{6}}{re.escape(extension)}")
        # Archive names can span time zones, so order by the on-disk modification time.
        archives = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if pattern.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    try:
                        archives.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.path))
                    except FileNotFoundError:
                        continue
        return [path for _, path in sorted(archives)]

    @staticmethod
    def _remove_backup(path: str) -> None:
        if os.name == "nt":
            os.chmod(path, 0o640)
        os.unlink(path)

    def _shift_numbered_backups(self, rollback: ExitStack) -> None:
        # Keep the oldest existing archive until the truncate succeeds.
        oldest = self._backup_name(self.backupCount + 1)
        if os.path.exists(oldest):
            self._remove_backup(oldest)
        for index in range(self.backupCount, 0, -1):
            source, target = self._backup_name(index), self._backup_name(index + 1)
            if os.path.exists(source):
                os.replace(source, target)
                rollback.callback(os.replace, target, source)

    def _archive_active_file(self) -> None:
        if self.backup_file_pattern:
            newest = self._backup_name(1)
            expired = [self._backup_name(self.backupCount + 1)]
        else:
            timestamped = self._timestamped_backup()
            if timestamped is None:
                return
            newest, expired = timestamped
        fd, staged = tempfile.mkstemp(prefix=f".{os.path.basename(newest)}.", dir=os.path.dirname(newest) or ".")
        os.close(fd)
        try:
            shutil.copy2(self.baseFilename, staged)
            os.chmod(staged, 0o600 if self._owner_only else 0o440)
            with open(self.baseFilename, "r+b", buffering=0) as active, ExitStack() as rollback:
                if self.backup_file_pattern:
                    self._shift_numbered_backups(rollback)
                os.replace(staged, newest)
                rollback.callback(self._remove_backup, newest)
                active.truncate(0)
                rollback.pop_all()
            # The active file is already archived and truncated. Retry any
            # failed deletions during the next rotation.
            for backup in expired:
                with suppress(OSError):
                    self._remove_backup(backup)
        finally:
            if os.path.exists(staged):
                self._remove_backup(staged)

    def _file_size(self) -> Optional[int]:
        """Return the size of the active log file, or ``None`` when it cannot be read."""
        try:
            return os.path.getsize(self.baseFilename)
        except OSError:
            return None


_FOLLOW_STANDARD_STREAM = object()


class _DynamicStreamHandler(logging.StreamHandler):
    """Follow the active standard stream until the caller explicitly binds a stream."""

    def __init__(self, stream_name: str = "stdout") -> None:
        if stream_name not in ("stdout", "stderr"):
            raise ValueError("stream_name must be 'stdout' or 'stderr'")
        self._stream_name = stream_name
        self._stream_override = _FOLLOW_STANDARD_STREAM
        # Passing the sentinel avoids StreamHandler.__init__(None) pinning sys.stderr.
        super().__init__(stream=_FOLLOW_STANDARD_STREAM)

    def _resolve_stream(self) -> Any:
        if self._stream_override is not _FOLLOW_STANDARD_STREAM:
            return self._stream_override
        return getattr(sys, self._stream_name, None)

    @property
    def stream(self) -> Any:
        return self._resolve_stream()

    @stream.setter
    def stream(self, value: Any) -> None:
        with self.lock:
            self._stream_override = value

    @staticmethod
    def _is_stream_available(stream: Any) -> bool:
        return stream is not None and getattr(stream, "closed", False) is not True

    def setStream(self, stream: Any) -> Any:
        with self.lock:
            current = self._resolve_stream()
            if stream is current:
                return None
            self._write_and_flush(current)
            self._stream_override = stream
            return current

    def flush(self) -> None:
        with self.lock:
            self._write_and_flush(self._resolve_stream())

    def emit(self, record: logging.LogRecord) -> None:
        with self.lock:
            try:
                self._write_and_flush(self._resolve_stream(), record)
            except RecursionError:
                raise
            except Exception:
                self.handleError(record)

    def _write_and_flush(self, stream: Any, record: Optional[logging.LogRecord] = None) -> None:
        """Flush one snapshot, optionally writing a record to it first."""
        if not self._is_stream_available(stream):
            return
        # Formatting errors must reach handleError even if the stream closes meanwhile.
        line = self.format(record) + self.terminator if record is not None else None
        try:
            if line is not None:
                stream.write(line)
            flush = getattr(stream, "flush", None)
            if callable(flush):
                flush()
        except ValueError as error:
            if isinstance(error, UnicodeError) or getattr(stream, "closed", False) is not True:
                raise


class ContextFilter(logging.Filter):
    """
    Context filter

    Adds context information (trace_id and log_type) to log records.
    Adapted for async environments, uses contextvars to get context information.
    """

    def __init__(self, log_type: str) -> None:
        """
        Initialize context filter

        Args:
            log_type: Log type identifier
        """
        super().__init__()
        self.log_type = log_type

    def filter(self, record: logging.LogRecord) -> bool:
        """
        Filter log record, add context information

        Args:
            record: Log record object

        Returns:
            Always returns True (does not filter any records)
        """
        # Get trace_id from context variable (adapted for async environments)
        record.trace_id = get_session_id()

        from openjiuwen.core.common.logging.utils import get_member_id
        record.member_id = get_member_id()

        # Set log type, special handling for performance type
        record.log_type = resolve_log_type_label(self.log_type)

        # Correlation keys of this line, read now because the record may be
        # written later from another thread or task without this context.
        record.correlation = format_correlation_keys(record.trace_id)

        return True


class DefaultStructuredLoggerMixin(StructuredLoggerMixin):
    """Structured logging helpers specific to the stdlib backend."""

    def _get_structured_output_format(self) -> str:
        output_format = str(self.config.get("structured_output_format", "json")).lower()
        return output_format if output_format in {"json", "text"} else "json"

    def _serialize_structured_event(self, event_dict: Dict[str, Any]) -> str:
        if self._get_structured_output_format() == "text":
            return self._format_structured_event_as_text(event_dict)

        try:
            return json.dumps(event_dict, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(event_dict)

    def _format_structured_event_as_text(self, event_dict: Dict[str, Any]) -> str:
        message = self._sanitize_message(event_dict.get("message", ""))
        key_values = []

        for key, value in event_dict.items():
            if key == "message":
                continue
            if value is None:
                continue
            if isinstance(value, str) and value == "":
                continue
            if isinstance(value, (dict, list, tuple, set)) and not value:
                continue

            rendered_value = str(dict(value)) if isinstance(value, Mapping) else str(value)
            key_values.append(f"{key}={rendered_value}")

        if message and key_values:
            return f"{message}; {'; '.join(key_values)}"
        if key_values:
            return "; ".join(key_values)
        return message

    def _process_log_message(
        self,
        log_level: LogLevel,
        msg: str,
        event_type=None,
        event=None,
        **kwargs: Any,
    ) -> str:
        event_dict = self._build_structured_event_dict(log_level, msg, event_type, event, **kwargs)
        if event_dict is None:
            return self._sanitize_message(msg)
        return self._serialize_structured_event(event_dict)


class DefaultLogger(DefaultStructuredLoggerMixin, LoggerProtocol):
    """
    Default logger implementation

    Implements LoggerProtocol interface, providing complete logging functionality:
    - Supports console and file output
    - Supports log rotation
    - Automatic control character cleanup
    - Automatic caller information detection
    - Automatic context information injection
    """

    def __init__(self, log_type: str, config: Dict[str, Any]) -> None:
        """
        Initialize default logger

        Args:
            log_type: Log type identifier
            config: Log configuration dictionary
        """
        self.log_type = log_type
        self.config = config.copy()  # Use copy to avoid external modification impact
        self._logger = logging.getLogger(log_type)
        self._setup_logger()

    def _setup_logger(self) -> None:
        """
        Setup logger

        Set log level, output targets, and formatter according to configuration.
        """
        # Parse log level
        level_config = self.config.get("level", "WARNING")
        if isinstance(level_config, str):
            level = getattr(logging, level_config.upper(), logging.WARNING)
        elif isinstance(level_config, int):
            level = level_config
        else:
            level = logging.WARNING

        self._logger.setLevel(level)
        self._logger.propagate = self.config.get("propagate", True)

        # Get output targets and log file path
        output = self.config.get("output", ["console"])
        log_file = self.config.get("log_file", f"{self.log_type}.log")

        normalize_and_validate_log_path(log_file)

        # The directory of the rotation lock files is a path as well. It is checked
        # here as well, because a logger can be built without going through the
        # configuration loader that checks it.
        lock_path = self.config.get("lock_path")
        if lock_path:
            normalize_and_validate_log_path(lock_path)

        # Clear existing handlers
        for handler in self._logger.handlers[:]:
            handler.close()
            self._logger.removeHandler(handler)

        # Add console handler
        if "console" in output:
            handler = _DynamicStreamHandler("stdout")
            handler.addFilter(ContextFilter(self.log_type))
            handler.setFormatter(self._get_formatter())
            self._logger.addHandler(handler)

        # Add file handler
        if "file" in output:
            try:
                abs_log_file = os.path.abspath(os.path.expanduser(log_file))
            except (OSError, TypeError):
                # If path normalization fails, use original path
                abs_log_file = log_file

            # Ensure log directory exists
            log_dir = os.path.dirname(abs_log_file)
            if log_dir:
                try:
                    os.makedirs(log_dir, mode=0o750, exist_ok=True)
                except OSError as e:
                    raise build_error(
                        StatusCode.COMMON_LOG_PATH_INIT_FAILED,
                        error_msg=f"the log_dir is `{log_dir}`, error detail: {e}"
                    ) from e

            # Get configuration parameters
            backup_count = self.config.get("backup_count", 20)
            max_bytes = get_log_max_bytes(self.config.get("max_bytes", 20 * 1024 * 1024))
            log_file_pattern = self.config.get("log_file_pattern", None)
            backup_file_pattern = self.config.get("backup_file_pattern", None)

            # Create file handler
            file_handler = SafeRotatingFileHandler(
                filename=abs_log_file,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
                errors="backslashreplace",
                log_file_pattern=log_file_pattern,
                backup_file_pattern=backup_file_pattern,
                lock_path=lock_path,
                log_lock_dir=self.config.get("log_lock_dir"),
                lock_on_log_file=self.config.get("lock_on_log_file", False),
            )
            file_handler.addFilter(ContextFilter(self.log_type))
            file_handler.setFormatter(self._get_formatter())
            self._logger.addHandler(file_handler)

    def _get_formatter(self) -> logging.Formatter:
        """
        Get formatter

        Returns:
            Configured formatter instance
        """
        log_format = (
                self.config.get("format")
                or "%(asctime)s.%(msecs)03d | %(levelname)s | %(log_type)s | %(correlation)s | %(message)s"
        )
        return logging.Formatter(log_format, datefmt="%Y-%m-%d %H:%M:%S")

    _LOG_LEVEL_TO_STD: Dict[LogLevel, int] = {
        LogLevel.DEBUG: logging.DEBUG,
        LogLevel.INFO: logging.INFO,
        LogLevel.WARNING: logging.WARNING,
        LogLevel.ERROR: logging.ERROR,
        LogLevel.CRITICAL: logging.CRITICAL,
    }

    def _emit(self, level: str, log_level: LogLevel, msg: str, *args: Any, **kwargs: Any) -> None:
        self._capture_invocation_log(log_level, msg, args, kwargs)
        if not self._logger.isEnabledFor(self._LOG_LEVEL_TO_STD.get(log_level, logging.INFO)):
            return
        event_type = kwargs.pop("event_type", None)
        event = kwargs.pop("event", None)
        stacklevel = kwargs.pop("stacklevel", 3)
        # ``exc_info`` is a stdlib logging contract (``Logger.error(msg,
        # exc_info=True)`` captures the in-flight exception's traceback), not
        # a structured-log field. Pop it here so it neither leaks into the
        # structured event payload (where it would be mis-serialised as a
        # field) nor gets dropped: forward it to the underlying stdlib logger
        # so tracebacks actually print. Without this, every
        # ``logger.error(..., exc_info=True)`` call silently lost its stack.
        exc_info = kwargs.pop("exc_info", None)
        extra = {"exc_info": exc_info} if exc_info is not None else {}
        formatted_msg = self._auto_format_message(msg, args)
        processed_msg = self._process_log_message(log_level, formatted_msg, event_type, event, **kwargs)
        if is_browser_agent_log_context():
            browser_logger = logging.getLogger("openjiuwen.browser_agent")
            getattr(browser_logger, level)(processed_msg, stacklevel=stacklevel, **extra)
            mirror_common = os.getenv(
                "OPENJIUWEN_BROWSER_AGENT_LOG_MIRROR_COMMON",
                "0",
            ).strip().lower()
            if mirror_common not in {"1", "true", "yes", "on"}:
                return
        getattr(self._logger, level)(processed_msg, stacklevel=stacklevel, **extra)

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._emit("debug", LogLevel.DEBUG, msg, *args, **kwargs)

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._emit("info", LogLevel.INFO, msg, *args, **kwargs)

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._emit("warning", LogLevel.WARNING, msg, *args, **kwargs)

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._emit("error", LogLevel.ERROR, msg, *args, **kwargs)

    def critical(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self._emit("critical", LogLevel.CRITICAL, msg, *args, **kwargs)

    def exception(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """
        Log exception (includes stack trace)

        Args:
            msg: Log message (string)
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments (can include event_type, event for structured logging)
        """
        import traceback

        self._capture_invocation_log(LogLevel.ERROR, msg, args, kwargs, exception=True)
        # Extract event_type, event, and stacklevel from kwargs
        event_type = kwargs.pop("event_type", None)
        event = kwargs.pop("event", None)
        stacklevel = kwargs.pop("stacklevel", 2)

        # Capture stack trace if not already provided
        if event is None and "stacktrace" not in kwargs:
            try:
                stacktrace = "".join(traceback.format_exc())
                if stacktrace and stacktrace.strip() != "NoneType: None":
                    kwargs["stacktrace"] = stacktrace
            except Exception:
                pass  # If traceback capture fails, continue without it

        formatted_msg = self._auto_format_message(msg, args)
        processed_msg = self._process_log_message(LogLevel.ERROR, formatted_msg, event_type, event, **kwargs)
        self._logger.exception(processed_msg, stacklevel=stacklevel)

    def log(self, level: int, msg: str, *args: Any, **kwargs: Any) -> None:
        """
        Log message at specified level

        Args:
            level: Log level (integer)
            msg: Log message (string)
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments (can include event_type, event for structured logging)
        """
        # Map logging level to LogLevel enum
        log_level_map = {
            logging.DEBUG: LogLevel.DEBUG,
            logging.INFO: LogLevel.INFO,
            logging.WARNING: LogLevel.WARNING,
            logging.ERROR: LogLevel.ERROR,
            logging.CRITICAL: LogLevel.CRITICAL,
        }
        log_level = log_level_map.get(level, LogLevel.INFO)
        self._capture_invocation_log(log_level, msg, args, kwargs)
        # Extract event_type, event, and stacklevel from kwargs
        event_type = kwargs.pop("event_type", None)
        event = kwargs.pop("event", None)
        stacklevel = kwargs.pop("stacklevel", 2)
        formatted_msg = self._auto_format_message(msg, args)
        processed_msg = self._process_log_message(log_level, formatted_msg, event_type, event, **kwargs)
        self._logger.log(level, processed_msg, stacklevel=stacklevel)

    def set_level(self, level: int) -> None:
        """Set log level"""
        self._logger.setLevel(level)

    def add_handler(self, handler: logging.Handler) -> None:
        """Add log handler"""
        self._logger.addHandler(handler)

    def remove_handler(self, handler: logging.Handler) -> None:
        """Remove log handler"""
        self._logger.removeHandler(handler)

    def add_filter(self, log_filter: logging.Filter) -> None:
        """Add log filter"""
        self._logger.addFilter(log_filter)

    def remove_filter(self, log_filter: logging.Filter) -> None:
        """Remove log filter"""
        self._logger.removeFilter(log_filter)

    def get_config(self) -> Dict[str, Any]:
        """
        Get log configuration

        Returns:
            Copy of configuration dictionary
        """
        return self.config.copy()

    def reconfigure(self, config: Dict[str, Any]) -> None:
        """
        Reconfigure logger

        Args:
            config: New configuration dictionary
        """
        self.config = config.copy()
        self._setup_logger()

    def logger(self):
        return self._logger

    def close(self) -> None:
        """Release logger handlers owned by this instance."""
        for handler in self._logger.handlers[:]:
            try:
                handler.close()
            finally:
                self._logger.removeHandler(handler)
