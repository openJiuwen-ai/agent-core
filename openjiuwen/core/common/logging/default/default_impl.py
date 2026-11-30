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
import shutil
import sys
import threading
from collections.abc import Mapping
from contextlib import nullcontext
from logging.handlers import RotatingFileHandler
from typing import (
    Any,
    Dict,
    Optional,
)

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging.base_impl import (
    StructuredLoggerMixin,
    format_log_filename,
    resolve_log_type_label,
)
from openjiuwen.core.common.logging.browser_context import is_browser_agent_log_context
from openjiuwen.core.common.logging.default.queued_output import ConsoleHandler, QueuedOutput
from openjiuwen.core.common.logging.events import (
    LogLevel,
)
from openjiuwen.core.common.logging.protocol import LoggerProtocol
from openjiuwen.core.common.logging.utils import (
    get_log_max_bytes,
    get_session_id,
    normalize_and_validate_log_path,
)


def _close_handlers_after_error(handlers: list[logging.Handler], error: Exception) -> None:
    """Close every unused handler without replacing the original setup failure."""
    for handler in handlers:
        try:
            handler.close()
        except Exception as cleanup_error:  # noqa: BLE001 - preserve the original failure
            error.add_note(f"Failed to close a log output handler: {cleanup_error}")


class SafeRotatingFileHandler(RotatingFileHandler):
    """
    Secure log file rotation handler

    Extends standard RotatingFileHandler, providing:
    - Secure file permission settings
    - Support for log file name patterns
    - Automatic log directory creation
    - Backup file permission management
    """

    def __init__(
        self,
        filename: str,
        *args: Any,
        log_file_pattern: Optional[str] = None,
        backup_file_pattern: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize secure log file rotation handler

        Args:
            filename: Log file path
            *args: Other positional arguments for RotatingFileHandler
            log_file_pattern: Log file name pattern (supports {name}, {ext}, {pid}, {timestamp}, etc.)
            backup_file_pattern: Backup file name pattern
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
        # Rollover throttle: when the backup copy keeps failing (ENOSPC, file
        # lock), the active file is never truncated and stdlib
        # RotatingFileHandler.emit would re-run doRollover for every record
        # (O(file) copy attempt per log line). Skip rollover attempts until
        # the active file has grown past this size again; reset on success.
        self._rollover_failed_size: Optional[int] = None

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

    def doRollover(self) -> None:
        """
        Perform log rotation

        Uses copy + truncate for the active log to handle Windows file locks (WinError 32).
        Backup file permissions are set during rotation for security.
        """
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
        record.__dict__.setdefault("trace_id", get_session_id())

        from openjiuwen.core.common.logging.utils import get_member_id
        record.__dict__.setdefault("member_id", get_member_id())

        # request_id for precise log↔span join (diagnosis evidence). Falls back
        # to empty when outside a run span — keeps the format string valid.
        try:
            from openjiuwen.extensions.observability.span_context import (
                get_current_request_id,
            )

            record.__dict__.setdefault("request_id", get_current_request_id())
        except Exception:
            record.__dict__.setdefault("request_id", "")

        # Set log type, special handling for performance type
        record.__dict__.setdefault("log_type", resolve_log_type_label(self.log_type))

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

    _setup_lock = threading.RLock()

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
        with self._setup_lock:
            self._setup_logger()

    def _setup_logger(self) -> None:
        """
        Setup logger

        Set log level, output targets, and formatter according to configuration.
        """
        # Validate and wait before sealing old output. A rejected replacement
        # leaves its ingress, queued records and configuration untouched.
        handlers = self._create_output_handlers()
        previous = next((handler for handler in self._logger.handlers if isinstance(handler, QueuedOutput)), None)
        try:
            # Keep producers out only for the commit, not while waiting for I/O:
            # Condition.wait_for releases the lock while the listener drains.
            with previous.condition if previous is not None else nullcontext():
                if previous is not None and not previous.ready_for_replacement():
                    raise build_error(
                        StatusCode.COMMON_LOG_CONFIG_INVALID,
                        error_msg="previous log output is still blocked; retry after it recovers",
                    )

                level_config = self.config.get("level", "WARNING")
                if isinstance(level_config, str):
                    level = getattr(logging, level_config.upper(), logging.WARNING)
                elif isinstance(level_config, int):
                    level = level_config
                else:
                    level = logging.WARNING
                level = logging._checkLevel(level)  # type: ignore[attr-defined]  # pylint: disable=protected-access

                # Starting the consumer can fail too; old output remains live
                # until its successor has successfully started.
                output = QueuedOutput(handlers)
                output.addFilter(ContextFilter(self.log_type))
                self._logger.setLevel(level)
                self._logger.propagate = self.config.get("propagate", True)
                self._queue_handler = output
                with logging._lock:  # type: ignore[attr-defined]  # pylint: disable=protected-access
                    self._logger.handlers = [output] + [
                        handler for handler in self._logger.handlers if not isinstance(handler, QueuedOutput)
                    ]
                if previous is not None:
                    output.route = previous.route
                    output.route[0] = output
                    previous.request_stop()
        except Exception as error:
            _close_handlers_after_error(handlers, error)
            raise

        if previous is not None:
            # The swap is committed. Slow final flush/close cannot turn success
            # into a rejection with a sealed old route. Bound cleanup and reject
            # another replacement until that retiring consumer has exited.
            output.retiring_thread = previous.listener._thread  # pylint: disable=protected-access
            previous.stop()
            previous.close()

    def _create_output_handlers(self) -> list[logging.Handler]:
        """Create sinks owned and closed exclusively by the output consumer."""
        # Get output targets and log file path
        output = self.config.get("output", ["console"])
        log_file = self.config.get("log_file", f"{self.log_type}.log")

        normalize_and_validate_log_path(log_file)

        handlers: list[logging.Handler] = []
        formatter = self._get_formatter()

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
                log_file_pattern=log_file_pattern,
                backup_file_pattern=backup_file_pattern,
            )
            file_handler.setFormatter(formatter)
            handlers.append(file_handler)

        # Add console handler
        if "console" in output:
            try:
                stream_handler = ConsoleHandler(stream=sys.stdout)
                stream_handler.setFormatter(formatter)
                handlers.insert(0, stream_handler)
            except Exception as error:
                _close_handlers_after_error(handlers, error)
                raise

        return handlers

    def _get_formatter(self) -> logging.Formatter:
        """
        Get formatter

        Returns:
            Configured formatter instance
        """
        log_format = (
                self.config.get("format")
                or "%(asctime)s.%(msecs)03d | %(log_type)s | %(trace_id)s | %(request_id)s | %(levelname)s "
                   "| %(filename)s:%(lineno)d | %(message)s"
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
        with self._setup_lock:
            previous_config = self.config
            self.config = config.copy()
            try:
                self._setup_logger()
            except Exception:
                self.config = previous_config
                raise

    def logger(self):
        return self._logger

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait up to timeout seconds for previously queued built-in output.

        This explicit barrier can block. Call from a worker when used in asyncio.
        True means records were processed, not that every sink succeeded; inspect
        get_queue_stats() for failures and discards.
        """
        return self._current_output().drain(timeout)

    def _current_output(self) -> QueuedOutput:
        # Same-name wrappers log through the shared stdlib logger. Barriers and
        # diagnostics must follow its active pipeline, while close stays owned.
        return next(
            (handler for handler in self._logger.handlers if isinstance(handler, QueuedOutput)),
            self._queue_handler,
        )

    def get_queue_stats(self) -> dict[str, Any]:
        """Snapshot queue depth, peak, drops by level and output failures."""
        return self._current_output().stats()

    def close(self) -> None:
        """Seal and drain owned output for at most two seconds.

        Keep the sealed handler attached to prevent stdlib lastResort fallback.
        A later setup replaces it. User handlers remain owned by their callers.
        """
        with self._setup_lock:
            self._queue_handler.close()
