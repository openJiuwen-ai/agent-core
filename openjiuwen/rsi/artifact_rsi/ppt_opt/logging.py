"""Task-scoped flow logs using the core logger and safe rotating file sink."""

from __future__ import annotations

import inspect
import json
import logging as std_logging
import logging.handlers
import os
import re
import sys
import threading
import time
import traceback
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Iterator, Literal, TypeVar, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from openjiuwen.core.common.logging import LogManager
from openjiuwen.core.common.logging.default.default_impl import SafeRotatingFileHandler
from openjiuwen.core.common.logging.events import (
    BaseLogEvent,
    LogLevel,
    create_log_event,
    register_event_class,
    sanitize_event_for_logging,
)
from openjiuwen.core.common.logging.utils import normalize_and_validate_log_path

# 与 program_opt 一致：可读文本日志落在 ~/.jiuwenswarm/rsi/logs/
_HUMAN_ROOT = "openjiuwen.rsi.ppt_opt"
_HUMAN_SINK_ATTACHED = False
# logger=ppt_opt.flow；message 前缀=`__init__.py run_rounds`；其余为关联字段。
_HUMAN_FIELD_KEYS = (
    "task_id",
    "event",
    "caller",
    "stage",
    "status",
    "wait_reason",
    "artifact_id",
    "previous_status",
    "reason",
    "elapsed_seconds",
)


class PptLoggingConfig(BaseModel):
    """Flow logging only; SDK output and agent traces are unaffected."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    console: bool = False
    max_field_chars: int = Field(default=4000, ge=1)
    max_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    backup_count: int = Field(default=10, ge=1)


register_event_class("ppt_opt.flow", BaseLogEvent)
_CST = timezone(timedelta(hours=8))
_SENSITIVE = re.compile(
    r"api[_-]?key|authorization|password|passwd|secret|credential|private[_-]?key|(^|[_-])token$", re.I
)
_TOKEN_VALUE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}|\bBearer\s+\S+", re.I)
_PRIVATE_CONTENT = {
    "html",
    "html_content",
    "image",
    "image_data",
    "prompt",
    "messages",
    "model_config",
    "attachment_content",
}
_LOCK = threading.RLock()
_WIRED: weakref.WeakSet = weakref.WeakSet()
_TaskEntry = TypeVar("_TaskEntry", bound=Callable[..., Any])


@dataclass
class _Sink:
    path: Path
    config: PptLoggingConfig
    handler: SafeRotatingFileHandler | None = None
    console: std_logging.StreamHandler | None = None
    warned: bool = False
    closed: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)

    def fail(self) -> None:
        with self.lock:
            if self.warned:
                return
            self.warned = True
            try:
                # Emit directly to the fallback handler to avoid re-entering the failed sink.
                record = std_logging.LogRecord(
                    "ppt_opt", std_logging.WARNING, "", 0,
                    "PPT flow logging unavailable; task execution continues.", (), None,
                )
                _SafeConsoleHandler(sys.stderr).handle(record)
            except Exception:
                # The fallback stream failed too. Release the disabled outputs.
                self.close()

    def emit(self, text: str, level: int) -> None:
        with self.lock:
            if self.closed or self.warned:
                return
            try:
                if self.handler is None:
                    path = normalize_and_validate_log_path(self.path)
                    self.handler = _SafeHandler(
                        path, maxBytes=self.config.max_bytes, backupCount=self.config.backup_count, encoding="utf-8"
                    )
                    self.handler.setFormatter(std_logging.Formatter("%(message)s"))
                    if self.config.console:
                        self.console = _SafeConsoleHandler(sys.stdout)
                        self.console.setFormatter(std_logging.Formatter("%(message)s"))
                record = std_logging.LogRecord("ppt_opt", level, "", 0, text, (), None)
                self.handler.handle(record)
                if self.console:
                    self.console.handle(record)
            except Exception:
                self.fail()

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            for handler in (self.handler, self.console):
                if handler:
                    try:
                        handler.close()
                    except Exception:
                        self.fail()


class _SafeHandler(SafeRotatingFileHandler):
    def handleError(self, record: std_logging.LogRecord) -> None:
        # The standard handler otherwise prints the unsanitized exception and
        # record on a write failure. The task boundary reports one fixed warning.
        raise OSError("PPT flow log write failed")


class _SafeConsoleHandler(std_logging.StreamHandler):
    def handleError(self, record: std_logging.LogRecord) -> None:
        raise OSError("PPT flow console write failed")


@dataclass(frozen=True)
class _Context:
    sink: _Sink
    fields: dict[str, Any]
    secrets: tuple[str, ...] = ()


_CONTEXT: ContextVar[_Context | None] = ContextVar("ppt_flow_log_context", default=None)
_PAYLOAD: ContextVar[str | None] = ContextVar("ppt_flow_log_payload", default=None)
_SINKS: dict[Path, tuple[_Sink, int]] = {}


class _Router(std_logging.Handler):
    def emit(self, record: std_logging.LogRecord) -> None:
        context, payload = _CONTEXT.get(), _PAYLOAD.get()
        if context is not None and payload is not None:
            context.sink.emit(payload, record.levelno)


def _logger():
    # Resolve on every event so a host configuration reset cannot leave a stale
    # LoggerProtocol cached here. Only the PPT namespace is configured.
    with _LOCK:
        logger = LogManager.get_logger("ppt_opt.flow")
        if logger not in _WIRED:
            # DefaultLogger.close deliberately leaves caller-owned handlers on
            # its stdlib logger. Remove only our old router after a host reset.
            for handler in list(getattr(logger.logger(), "handlers", ())):
                if isinstance(handler, _Router):
                    logger.remove_handler(handler)
                    handler.close()
            logger.reconfigure({"level": "DEBUG", "output": [], "propagate": False})
            logger.add_handler(_Router())
            _WIRED.add(logger)
        return logger


@contextmanager
def logging_scope(
    workspace: str | Path,
    *,
    task_id: str | None = None,
    config: PptLoggingConfig | None = None,
    secrets: tuple[str, ...] = (),
    **fields: Any,
) -> Iterator[Path]:
    """Append to workspace/logs/pipeline.log; nested work inherits its task sink."""
    parent = _CONTEXT.get()
    owner = parent is None
    path = Path(workspace).resolve() / "logs" / "pipeline.log"
    if owner:
        with _LOCK:
            sink, count = _SINKS.get(path, (_Sink(path, config or PptLoggingConfig()), 0))
            _SINKS[path] = (sink, count + 1)
    else:
        sink = parent.sink
    context_fields = {**(parent.fields if parent else {}), **fields}
    if task_id is not None:
        context_fields["task_id"] = task_id
    context = _Context(sink, context_fields, (parent.secrets if parent else ()) + secrets)
    token = _CONTEXT.set(context)
    try:
        yield sink.path
    finally:
        _CONTEXT.reset(token)
        if owner:
            with _LOCK:
                _, count = _SINKS[path]
                if count == 1:
                    del _SINKS[path]
                    sink.close()
                else:
                    _SINKS[path] = (sink, count - 1)


def bind_context(**fields: Any) -> None:
    """Update correlation fields in this async execution context only."""
    context = _CONTEXT.get()
    if context:
        _CONTEXT.set(_Context(context.sink, {**context.fields, **fields}, context.secrets))


def human_log_path() -> Path:
    """Readable ppt_opt log path: ~/.jiuwenswarm/rsi/logs/ppt_opt.log."""
    home = (
        os.environ.get("JIUWENSWARM_HOME")
        or os.environ.get("HOME")
        or os.path.expanduser("~")
    )
    return Path(home) / ".jiuwenswarm" / "rsi" / "logs" / "ppt_opt.log"


def _attach_human_sink() -> None:
    """Mirror program_opt: rotating text sink under rsi/logs, propagate kept True."""
    global _HUMAN_SINK_ATTACHED
    if _HUMAN_SINK_ATTACHED:
        return
    _HUMAN_SINK_ATTACHED = True
    logger = std_logging.getLogger(_HUMAN_ROOT)
    logger.setLevel(std_logging.INFO)
    try:
        path = human_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        handler.setLevel(std_logging.INFO)
        handler.setFormatter(
            std_logging.Formatter(
                # 例: INFO openjiuwen.rsi.ppt_opt.flow __init__.py run_rounds: 加载任务执行状态
                "%(asctime)s.%(msecs)03d %(levelname)s %(name)s %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logger.addHandler(handler)
    except OSError:
        pass


def get_human_logger(name: str | None = None) -> std_logging.Logger:
    """Stdlib logger for human-readable ppt_opt lines (rsi/logs/ppt_opt.log)."""
    _attach_human_sink()
    return std_logging.getLogger(_HUMAN_ROOT if name is None else f"{_HUMAN_ROOT}.{name}")


def _caller_label() -> str:
    """Skip logging/contextlib frames; return module.function for the outer caller."""
    for frame in inspect.stack()[1:]:
        module = frame.frame.f_globals.get("__name__", "") or ""
        if (
            module.endswith("ppt_opt.logging")
            or module in {__name__, "contextlib"}
            or module.startswith("contextlib.")
        ):
            continue
        short = module.rsplit(".", 1)[-1] if module else Path(frame.filename).stem
        return f"{short}.{frame.function}"
    return ""


def _module_leaf(module: str) -> str:
    """Map Python module to logger child, e.g. ...ppt_opt.flow → flow（对应 flow/__init__.py）。"""
    text = (module or "").strip()
    marker = ".ppt_opt."
    if marker in text:
        return text.split(marker, 1)[1] or "flow"
    if text.endswith(".ppt_opt"):
        return "ppt_opt"
    return text.rsplit(".", 1)[-1] or "flow"


def _resolve_module_leaf(fields: dict[str, Any]) -> str:
    """Prefer task_entry 写入的 module；否则从调用栈落到 ppt_opt 下的真实子包。"""
    explicit = str(fields.get("module") or "").strip()
    if explicit:
        return _module_leaf(explicit)
    for frame in inspect.stack()[1:]:
        module = frame.frame.f_globals.get("__name__", "") or ""
        if "ppt_opt" not in module or module.endswith(".logging") or module == __name__:
            continue
        return _module_leaf(module)
    return "flow"


def _source_file_and_func(fields: dict[str, Any]) -> tuple[str, str]:
    """Locate ppt_opt call site → (`__init__.py`, `run_rounds`)."""
    for frame in inspect.stack()[1:]:
        module = frame.frame.f_globals.get("__name__", "") or ""
        outside_ppt = "ppt_opt" not in module or module == "contextlib" or module.startswith("contextlib.")
        if outside_ppt or module.endswith(".logging") or module == __name__:
            continue
        return Path(frame.filename).name, frame.function
    filename = str(fields.get("source_file") or "").strip()
    if not filename:
        module = str(fields.get("module") or "")
        filename = "__init__.py" if module.endswith(".flow") or module.endswith("ppt_opt.flow") else "unknown"
    function = str(fields.get("function") or fields.get("operation") or "flow").strip() or "flow"
    return filename, function


def _human_message(event: str, message: str, fields: dict[str, Any]) -> str:
    """`__init__.py run_rounds: 加载任务执行状态 event=task.created ...`."""
    filename, function = _source_file_and_func(fields)
    parts = [f"{filename} {function}: {message}"]
    merged = {**fields, "event": event}
    for key in _HUMAN_FIELD_KEYS:
        value = merged.get(key)
        if value is None or value == "":
            continue
        if key == "elapsed_seconds" and isinstance(value, (int, float)):
            parts.append(f"{key}={value:.3f}")
        else:
            parts.append(f"{key}={value}")
    return " ".join(parts)


def _emit_human(event: str, message: str, *, level: str, fields: dict[str, Any]) -> None:
    try:
        # run_rounds 在 flow/__init__.py → openjiuwen.rsi.ppt_opt.flow __init__.py run_rounds
        logger = get_human_logger(_resolve_module_leaf(fields))
        text = _human_message(event, message, fields)
        log_fn = getattr(logger, level.lower(), None)
        if callable(log_fn):
            log_fn("%s", text)
        else:
            logger.log(getattr(std_logging, level, std_logging.INFO), "%s", text)
    except Exception:
        return  # Logging handlers are best-effort during task execution.


def _sanitize(value: Any, config: PptLoggingConfig, secrets: tuple[str, ...], depth: int = 0) -> Any:
    if depth > 12:
        return "[depth limited]"
    if isinstance(value, dict):
        return {
            str(key): "[redacted]"
            if _SENSITIVE.search(str(key)) or str(key).lower() in _PRIVATE_CONTENT
            else _sanitize(item, config, secrets, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, config, secrets, depth + 1) for item in value]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    text = _TOKEN_VALUE.sub("[redacted]", text)
    if len(text) > config.max_field_chars:
        return {"text": text[: config.max_field_chars], "truncated": True, "chars": len(text)}
    return text


def log_event(
    event: str, message: str, *, level: str = "INFO", error: BaseException | None = None, **fields: Any
) -> None:
    """Emit a bounded, redacted lifecycle event without affecting business results."""
    context = _CONTEXT.get()
    if context is None or not context.sink.config.enabled:
        return
    config = context.sink.config
    try:
        if getattr(std_logging, level) < getattr(std_logging, config.level):
            return
        if error:
            fields.update(
                exception_type=type(error).__name__,
                error=str(error),
                stack=[
                    {"file": frame.filename, "line": frame.lineno, "function": frame.name}
                    for frame in traceback.extract_tb(error.__traceback__)
                ],
            )
        known = context.secrets + tuple(v for k, v in os.environ.items() if _SENSITIVE.search(k) and len(v) >= 8)
        meta = {**context.fields, "event": event, **fields}
        record = create_log_event(
            "ppt_opt.flow",
            message=message,
            timestamp=datetime.now(_CST),
            log_level=LogLevel[level],
            metadata=meta,
        )
        payload = json.dumps(_sanitize(sanitize_event_for_logging(record), config, known), ensure_ascii=False)
        token = _PAYLOAD.set(payload)
        try:
            if error:
                _logger().exception("%s", payload)
            else:
                _logger().log(getattr(std_logging, level), "%s", payload)
        finally:
            _PAYLOAD.reset(token)
        # 额外写一份 program_opt 风格可读日志到 ~/.jiuwenswarm/rsi/logs/ppt_opt.log
        _emit_human(event, message, level=level, fields=meta)
    except Exception:
        context.sink.fail()


def log_issues(report: dict[str, Any], *, report_path: str | Path | None = None) -> None:
    """Log every issue separately so a long list never hides later findings."""
    context = _CONTEXT.get()
    if context is None or not context.sink.config.enabled:
        return
    try:
        _log_issues(report, report_path=report_path)
    except Exception:
        context.sink.fail()


def _log_issues(report: dict[str, Any], *, report_path: str | Path | None = None) -> None:
    common = {
        "report_path": str(report_path or report.get("report_path") or ""),
        "evaluation_id": report.get("evaluation_id"),
    }
    quality = report.get("issues") or []
    tracked = {}
    if report.get("tracking_version") is not None:
        tracked = {
            "open_issue_count": sum(item.get("status") == "open" for item in quality),
            "resolved_issue_count": sum(item.get("status") == "resolved" for item in quality),
            "new_issue_count": sum(item.get("change") == "new" for item in quality),
            "reopened_issue_count": sum(item.get("change") == "reopened" for item in quality),
            "newly_resolved_issue_count": sum(item.get("change") == "resolved" for item in quality),
        }
    log_event(
        "issue_list",
        "检查问题清单",
        issue_count=len(quality),
        quality_issue_count=len(quality),
        coverage_complete=report.get("coverage_complete"),
        **common,
        **tracked,
    )
    if report.get("coverage_complete") is False:
        log_event("check.coverage_incomplete", "评估覆盖不完整，详见检查报告", level="WARNING", **common)
        for collection in ("checks", "probes"):
            for check in report.get(collection) or []:
                if check.get("status") in {"incomplete", "error", "not_run", "skipped", "uncertain"}:
                    log_event(
                        "check.unresolved",
                        "检查未完成",
                        level="WARNING",
                        check_id=check.get("check_id") or check.get("probe_id") or check.get("requirement_id"),
                        status=check.get("status"),
                        reason=check.get("reason"),
                        **common,
                    )
    for index, issue in enumerate(quality):
        evidence = issue.get("evidence") or {}
        log_event(
            "issue.item",
            "检查发现问题",
            kind="quality",
            index=index,
            issue_id=issue.get("issue_id") or issue.get("requirement_id") or issue.get("probe_id"),
            category=issue.get("category") or issue.get("probe_id"),
            severity=issue.get("severity"),
            affected_slides=issue.get("affected_slides")
            or (evidence.get("affected_slides") if isinstance(evidence, dict) else []),
            description=issue.get("description")
            or (evidence.get("description") if isinstance(evidence, dict) else evidence),
            suggestion=issue.get("suggestion"),
            blocking=issue.get("blocking"),
            status=issue.get("status"),
            change=issue.get("change"),
            **common,
        )


def task_entry(function: _TaskEntry) -> _TaskEntry:
    """Log each invocation, including validation/locking failures and WAIT_USER returns."""
    signature = inspect.signature(function)
    name = function.__name__

    @contextmanager
    def scope(args, kwargs):
        values = signature.bind(*args, **kwargs).arguments
        root = Path(values["workspace"])
        task = {}
        try:
            task = json.loads((root / "task.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        config = values.get("config")
        settings = PptLoggingConfig.model_validate((task.get("config") or {}).get("logging") or {})
        if not task and config is not None:
            settings = config.logging
        model = values.get("model")
        key = getattr(getattr(model, "model_client_config", None), "api_key", "")
        with logging_scope(
            root,
            task_id=task.get("task_id"),
            config=settings,
            secrets=(key,) if isinstance(key, str) else (),
            invocation_id=uuid4().hex,
            operation=name,
            function=name,
            module=function.__module__,
            source_file=Path(inspect.getfile(function)).name,
            caller=_caller_label(),
        ):
            started = time.monotonic()
            outcome: dict[str, Any] = {}
            log_event(name + ".start", "流程调用开始")
            try:
                yield outcome
            except BaseException as error:
                outcome["status"] = "error"
                log_event(name + ".error", "流程调用失败", level="ERROR", error=error)
                raise
            finally:
                log_event(name + ".return", "流程调用返回", elapsed_seconds=time.monotonic() - started, **outcome)

    if inspect.iscoroutinefunction(function):

        @wraps(function)
        async def async_wrapped(*args, **kwargs):
            with scope(args, kwargs) as outcome:
                result = await function(*args, **kwargs)
                outcome["status"] = getattr(result, "status", None)
                return result

        # The runtime branch changes how the call is awaited, not its public
        # parameters or result. Preserve the original callable's complete type.
        return cast(_TaskEntry, async_wrapped)

    @wraps(function)
    def wrapped(*args, **kwargs):
        with scope(args, kwargs) as outcome:
            result = function(*args, **kwargs)
            outcome["status"] = result.get("status") if isinstance(result, dict) else None
            return result

    return cast(_TaskEntry, wrapped)


@contextmanager
def check_logging(operation: str, args: tuple, kwargs: dict) -> Iterator[dict[str, Any]]:
    """Standalone check sidecars do not pre-create a requested output directory."""
    request = args[0] if args else kwargs.get("request", {})
    output = kwargs.get("output_dir") or (args[1] if operation == "review_run" and len(args) > 1 else None)
    if isinstance(request, dict):
        output = output or request.get("output_dir")
    parent = _CONTEXT.get()
    outcome: dict[str, Any] = {}
    # Invalid/missing output paths remain the checker's validation error, without
    # creating directories unrelated to a known request.
    if parent is None and (not isinstance(output, (str, Path)) or "\x00" in str(output)):
        yield outcome
        return
    try:
        root = Path(str(output)) if parent is None else parent.sink.path.parent.parent
        if parent is None:
            root = root.resolve().with_name(root.name + ".logs")
    except (OSError, ValueError, TypeError):
        # Path validation remains the public checker's responsibility. Logging
        # must not turn a framework validation error into a raw path exception.
        yield outcome
        return
    with logging_scope(
        root,
        stage=operation,
        check_id=(
            request.get("step_id")
            or request.get("turn_id")
            or request.get("submission_id")
            or request.get("evaluation_id")
        )
        if isinstance(request, dict)
        else None,
    ):
        # Sidecars are <output_dir>.logs/pipeline.log, rather than another logs/ level.
        context = _CONTEXT.get()
        if parent is None and context:
            context.sink.path = root / "pipeline.log"
        started = time.monotonic()
        log_event(operation + ".start", "检查开始")
        try:
            yield outcome
        except BaseException as error:
            outcome["status"] = "error"
            log_event(operation + ".error", "检查失败", level="ERROR", error=error)
            raise
        finally:
            log_event(operation + ".end", "检查结束", elapsed_seconds=time.monotonic() - started, **outcome)
