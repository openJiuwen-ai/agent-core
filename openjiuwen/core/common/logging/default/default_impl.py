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
import time
from collections.abc import Mapping
from logging.handlers import RotatingFileHandler
from typing import (
    Any,
    Dict,
    IO,
    Optional,
)

import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

from openjiuwen.core.common.logging.browser_context import is_browser_agent_log_context
from openjiuwen.core.common.logging.base_impl import (
    format_log_filename,
    resolve_log_type_label,
    StructuredLoggerMixin,
)
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging.events import (
    LogLevel,
)
from openjiuwen.core.common.logging.protocol import LoggerProtocol
from openjiuwen.core.common.logging.utils import (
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

    Several processes may append to the same log file. Ordinary writes do not
    need this lock; it only serializes rotation, so that one process copies and
    truncates the file while the others keep appending.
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
            process owns the lock. When locking is unavailable on this file
            system the caller goes ahead without it, as it did before locks
            existed, instead of letting the log file grow without limit.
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


class SafeRotatingFileHandler(RotatingFileHandler):
    """
    Secure log file rotation handler

    Extends standard RotatingFileHandler, providing:
    - Secure file permission settings
    - Support for log file name patterns
    - Automatic log directory creation
    - Backup file permission management
    - Safe use by several processes writing the same file

    On Windows the log file is opened with append access only, so concurrent
    writers append instead of overwriting each other. Rotation is serialized
    across processes with a lock file, and lines other processes wrote while
    the backup was being copied are kept in the backup.
    """

    def __init__(
        self,
        filename: str,
        *args: Any,
        log_file_pattern: Optional[str] = None,
        backup_file_pattern: Optional[str] = None,
        lock_path: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize secure log file rotation handler

        Args:
            filename: Log file path
            *args: Other positional arguments for RotatingFileHandler
            log_file_pattern: Log file name pattern (supports {name}, {ext}, {pid}, {timestamp}, etc.)
            backup_file_pattern: Backup file name pattern
            lock_path: Directory for the rotation lock file. The lock file is
                named ``<log file name>.lock``; without a directory it is placed
                next to the log file.
            **kwargs: Other keyword arguments for RotatingFileHandler
        """
        if log_file_pattern:
            filename = self._format_filename(filename, log_file_pattern)

        # Ensure log file directory exists
        log_dir = os.path.dirname(filename)
        if log_dir:
            try:
                abs_log_dir = os.path.abspath(os.path.expanduser(log_dir))
                os.makedirs(abs_log_dir, mode=0o750, exist_ok=True)
            except OSError:
                pass

        super().__init__(filename, *args, **kwargs)
        self.backup_file_pattern = backup_file_pattern or "{baseFilename}.{index}"
        self.lock_file = (
            os.path.join(lock_path, os.path.basename(self.baseFilename) + ".lock")
            if lock_path
            else self.baseFilename + ".lock"
        )
        # Rollover throttle: when the backup copy keeps failing (ENOSPC, file
        # lock), the active file is never truncated and stdlib
        # RotatingFileHandler.emit would re-run doRollover for every record
        # (O(file) copy attempt per log line). Skip rollover attempts until
        # the active file has grown past this size again; reset on success.
        self._rollover_failed_size: Optional[int] = None
        # After a wait for the rotation lock ran out, the time of the next attempt.
        self._rotation_retry_at: Optional[float] = None
        # The size of the active file when it was found to be full, until it is rotated.
        self._size_when_found_full: Optional[int] = None

        # Set log file permissions
        try:
            os.chmod(self.baseFilename, 0o640)
        except OSError as e:
            raise build_error(
                StatusCode.COMMON_LOG_EXECUTION_RUNTIME_ERROR,
                error_msg=f"failed to set file permissions: {e}"
            ) from e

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
        if os.name != "nt" or "a" not in self.mode:
            return super()._open()
        return _open_append_only(self.baseFilename, self.encoding, self.errors)

    def shouldRollover(self, record: logging.LogRecord) -> int:
        """
        Tell whether the active file must be rotated before ``record`` is written.

        The size of the file at that moment is kept. Another process may empty the
        file before this process gets the rotation lock; the file is then compared
        with that size.
        """
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes > 0:
            message = f"{self.format(record)}\n"
            self.stream.seek(0, 2)
            size = self.stream.tell()
            if size + len(message) >= self.maxBytes:
                self._size_when_found_full = size
                return 1
        return 0

    def doRollover(self) -> None:
        """
        Perform log rotation

        Uses copy + truncate for the active log to handle Windows file locks (WinError 32).
        Backup file permissions are set during rotation for security.
        """
        if self._rotation_retry_at is not None:
            if time.monotonic() < self._rotation_retry_at:
                # Another process held the rotation lock until the last wait ran out.
                # Until the next attempt, lines are written without waiting for it again.
                return
            self._rotation_retry_at = None

        # Throttle repeated attempts while the backup copy keeps failing:
        # stdlib emit() calls doRollover for every record once the active
        # file stays over maxBytes (it is no longer truncated on failure),
        # which would turn each log line into a full copy attempt.
        if self._rollover_failed_size is not None:
            try:
                current_size = os.path.getsize(self.baseFilename)
            except OSError:
                current_size = None
            if current_size is not None and current_size <= self._rollover_failed_size * 2:
                # The active file has not grown enough to justify another
                # attempt; keep appending and reopen the stream.
                if not self.delay:
                    self.stream = self._open()
                return
            self._rollover_failed_size = None

        if self.stream:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]

        if self.backupCount > 0:
            self._rotate_backups()

        # Reopen stream
        if not self.delay:
            self.stream = self._open()

        # Apply read-only permissions to backup files
        for i in range(self.backupCount, 0, -1):
            sfn = self.backup_file_pattern.format(baseFilename=self.baseFilename, index=i)
            if os.path.exists(sfn):
                try:
                    os.chmod(sfn, 0o440)
                except OSError as e:
                    raise build_error(
                        StatusCode.COMMON_LOG_EXECUTION_RUNTIME_ERROR,
                        error_msg=f"failed to set backup file permissions: {e}"
                    ) from e

        # Apply write permission to active log
        try:
            os.chmod(self.baseFilename, 0o640)
        except OSError as e:
            raise build_error(
                StatusCode.COMMON_LOG_EXECUTION_RUNTIME_ERROR,
                error_msg=f"failed to set log file permissions: {e}"
            ) from e

    def _rotate_backups(self) -> None:
        """
        Shift the backups and move the active log into the newest one.

        The archives are only changed while this process holds the rotation
        lock. Another process may be rotating the same file: when the lock
        cannot be taken in time, or the file became smaller because its holder
        already rotated it, nothing is changed here and the next record
        rotates again.
        """
        size_before = self._file_size()
        size_when_found_full = self._size_when_found_full
        self._size_when_found_full = None
        lock = _RotationLock(self.lock_file)
        if not lock.acquire():
            # The lock stayed with another process for the whole wait. The lines keep
            # being written; the next attempt is made after a pause, so that no line
            # waits for the lock again right away.
            self._rotation_retry_at = time.monotonic() + _ROTATION_RETRY_SECONDS
            return
        try:
            size_after = self._file_size()
            if size_before is not None and size_after is not None and size_after < size_before:
                return
            # The file was emptied by another process after this process found it full
            # and before the lock was taken: that process rotated it.
            if size_when_found_full is not None and size_after is not None and size_after < size_when_found_full:
                return

            # Restore write permission on oldest backup before deletion
            oldest_backup = self.backup_file_pattern.format(
                baseFilename=self.baseFilename, index=self.backupCount
            )
            if os.path.exists(oldest_backup):
                try:
                    os.chmod(oldest_backup, 0o640)
                except OSError:  # File may be locked
                    pass

            # Shift existing backups: .1 -> .2, .2 -> .3, etc.
            for i in range(self.backupCount - 1, 0, -1):
                sfn = self.backup_file_pattern.format(baseFilename=self.baseFilename, index=i)
                dfn = self.backup_file_pattern.format(baseFilename=self.baseFilename, index=i + 1)
                if os.path.exists(sfn):
                    if os.path.exists(dfn):
                        try:
                            os.remove(dfn)
                        except OSError:  # Try chmod fallback
                            try:
                                os.chmod(dfn, 0o640)
                                os.remove(dfn)
                            except OSError:  # File locked, skip
                                pass
                    try:
                        os.rename(sfn, dfn)
                    except OSError:  # Rename failed, try copy + delete
                        try:
                            shutil.copy2(sfn, dfn)
                            os.chmod(sfn, 0o640)
                            os.remove(sfn)
                        except OSError:  # Skip on failure
                            pass

            # Copy active log to .1 backup (Windows-safe)
            dfn = self.backup_file_pattern.format(baseFilename=self.baseFilename, index=1)
            if os.path.exists(dfn):
                try:
                    os.remove(dfn)
                except OSError:  # Try chmod fallback
                    try:
                        os.chmod(dfn, 0o640)
                        os.remove(dfn)
                    except OSError:  # File locked, skip
                        pass

            copied = False
            if os.path.exists(self.baseFilename):
                try:
                    shutil.copy2(self.baseFilename, dfn)
                    copied = True
                except OSError:  # Copy failed (e.g. ENOSPC): keep the active
                    pass      # file intact or the only copy is destroyed.

                # Truncate active log file only when the backup copy exists.
                if copied:
                    self._copy_tail_to_backup(dfn)
                    try:
                        with open(self.baseFilename, "r+b") as f:
                            f.seek(0)
                            f.truncate(0)
                    except OSError:  # Truncate failed, continue
                        pass

            # Record the failure so the next doRollover (which stdlib emit()
            # re-triggers on every record while the file stays over maxBytes)
            # is throttled until the active file grows past the recorded size.
            if not copied:
                try:
                    self._rollover_failed_size = os.path.getsize(self.baseFilename)
                except OSError:
                    self._rollover_failed_size = None
        finally:
            lock.release()

    def _file_size(self) -> Optional[int]:
        """Return the size of the active log file, or ``None`` when it cannot be read."""
        try:
            return os.path.getsize(self.baseFilename)
        except OSError:
            return None

    def _copy_tail_to_backup(self, backup_file: str) -> None:
        """
        Add to the new backup what other processes appended while it was copied.

        The backup holds the start of the active file up to the moment the copy
        ended; whatever was appended after that point is still at the end of
        the active file and would be lost when it is truncated.

        It runs while the rotation lock is held, right before the active file is
        emptied, so it does nothing else: :meth:`doRollover` reopens the stream and
        sets the permissions afterwards.
        """
        try:
            copied_size = os.path.getsize(backup_file)
            with open(self.baseFilename, "rb") as source, open(backup_file, "ab") as target:
                source.seek(copied_size)
                shutil.copyfileobj(source, target)
        except OSError:
            pass  # The tail stays in the active file only when it cannot be read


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

    def _resolve_console_stream(self, output) -> Any:
        """Resolve console output stream (stdout by default, stderr when configured or requested via env)."""
        configured = self.config.get("console_stream")
        if isinstance(configured, str) and configured.strip():
            return sys.stderr if configured.strip().lower() == "stderr" else sys.stdout
        if "stderr" in output:
            return sys.stderr
        env_stream = os.environ.get("OPENJIUWEN_LOG_STREAM", "stdout")
        if env_stream.strip().lower() == "stderr":
            return sys.stderr
        return sys.stdout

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
        if "console" in output or "stderr" in output:
            stream_handler = logging.StreamHandler(stream=self._resolve_console_stream(output))
            stream_handler.addFilter(ContextFilter(self.log_type))
            stream_handler.setFormatter(self._get_formatter())
            self._logger.addHandler(stream_handler)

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
