# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared debug-record writer and path/JSON helpers for context processors.

When ``ContextEngineConfig.enable_context_debug`` (or a processor-local
``enable_compression_dump`` / ``enable_debug_dump``) is on, context processors
call :func:`write_debug_record` to persist a single JSONL record describing one
stage of the compression/offload pipeline — a threshold check, a span split, a
compression retry, a before/after diff, etc.  The ReAct agent uses the same
writer for the final outbound model payload.

All filesystem errors are swallowed so tracing never breaks the context
pipeline.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from openjiuwen.core.common.logging import context_engine_logger as logger
from openjiuwen.core.context_engine.base import ModelContext

CONTEXT_DEBUG_DIR_ENV = "OPENJIUWEN_CONTEXT_DEBUG_DIR"


def write_debug_record(
    context: ModelContext,
    *,
    processor_type: str,
    event: str,
    enabled: bool,
    dump_dir: str | None,
    **payload: Any,
) -> str | None:
    """Append one JSONL debug record to the processor's debug log file."""
    if not enabled:
        return None
    log_dir = resolve_debug_dir(context, dump_dir)
    if not log_dir:
        return None
    record: dict[str, Any] = {
        "timestamp": time.time(),
        "event": event,
        "processor": processor_type,
        "session_id": safe_context_value(context, "session_id", "unknown_session"),
        "context_id": safe_context_value(context, "context_id", "unknown_context"),
    }
    record.update(payload)
    log_path = os.path.join(log_dir, _debug_log_file_name(processor_type))
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, default=str)
            handle.write("\n")
    except Exception as exc:  # pragma: no cover - tracing must not break the pipeline
        logger.warning("[%s] failed to write context debug record: %s", processor_type, exc, exc_info=True)
        return None
    return log_path


def write_llm_request_record(
    context: ModelContext,
    *,
    enabled: bool,
    dump_dir: str | None,
    model: str | None,
    provider: str | None,
    request_id: str | None,
    sequence: int | None,
    messages: Any,
    tools: Any,
    context_window_tokens: int | None,
    system_message_count: int | None = None,
    context_message_count: int | None = None,
    statistic: Any = None,
    usage_report: Any = None,
) -> str | None:
    """Persist the exact message/tool payload about to be sent to an LLM."""
    message_items = _as_debug_sequence(messages)
    tool_items = _as_debug_sequence(tools)
    return write_debug_record(
        context,
        processor_type="llm_request",
        event="pre_call",
        enabled=enabled,
        dump_dir=dump_dir,
        request_id=request_id,
        sequence=sequence,
        model=model,
        provider=provider,
        context_window_tokens=context_window_tokens,
        message_count=len(message_items),
        system_message_count=system_message_count,
        context_message_count=context_message_count,
        tool_count=len(tool_items),
        messages=to_jsonable_debug_value(message_items),
        tools=to_jsonable_debug_value(tool_items),
        statistic=to_jsonable_debug_value(statistic),
        usage_report=to_jsonable_debug_value(usage_report),
    )


def _as_debug_sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    return [value]


def to_jsonable_debug_value(value: Any, *, exclude_none: bool = False) -> Any:
    """Convert pydantic/custom objects while preserving structured payloads."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): to_jsonable_debug_value(item, exclude_none=exclude_none) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable_debug_value(item, exclude_none=exclude_none) for item in value]

    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dump_kwargs = {"exclude_none": True} if exclude_none else {"mode": "json"}
        try:
            return to_jsonable_debug_value(model_dump(**dump_kwargs), exclude_none=exclude_none)
        except Exception:
            try:
                return to_jsonable_debug_value(model_dump(), exclude_none=exclude_none)
            except Exception as exc:
                logger.debug(
                    "context debug model_dump() failed for %s: %s",
                    type(value).__name__,
                    exc,
                )
    if exclude_none and hasattr(value, "__dict__"):
        try:
            return to_jsonable_debug_value(vars(value), exclude_none=True)
        except TypeError:
            pass
    return str(value)


def resolve_debug_dir(
    context: ModelContext,
    dump_dir: str | None,
    *,
    env_var: str = CONTEXT_DEBUG_DIR_ENV,
    default_subdir: str = "context_debug",
    fallback_when_no_workspace: bool = True,
    abspath: bool = True,
) -> str:
    """Resolution order: explicit dump_dir -> env var -> workspace default."""
    if dump_dir:
        expanded = expand_context_dir_template(str(dump_dir), context)
        return os.path.abspath(expanded) if abspath else expanded
    env_dir = os.getenv(env_var)
    if env_dir:
        expanded = expand_context_dir_template(env_dir, context)
        return os.path.abspath(expanded) if abspath else expanded
    ws_dir = workspace_dir(context, abspath=abspath)
    if ws_dir:
        session_id = safe_context_value(context, "session_id", "unknown_session")
        return os.path.join(ws_dir, "context", f"{session_id}_context", default_subdir)
    if not fallback_when_no_workspace:
        return ""
    fallback = os.path.join("context", default_subdir)
    return os.path.abspath(fallback) if abspath else fallback


def _debug_log_file_name(processor_type: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", processor_type).strip("-") or "processor"
    return f"{safe}.jsonl"


def expand_context_dir_template(path: str, context: ModelContext) -> str:
    if "{session_id}" not in path and "{context_id}" not in path:
        return path
    return path.format(
        session_id=safe_filename_part(safe_context_value(context, "session_id", "unknown_session")),
        context_id=safe_filename_part(safe_context_value(context, "context_id", "unknown_context")),
    )


def workspace_dir(context: ModelContext, *, abspath: bool = True) -> str:
    method = getattr(context, "workspace_dir", None)
    if not callable(method):
        return ""
    try:
        raw = str(method() or "")
    except Exception:
        return ""
    if not raw:
        return ""
    return os.path.abspath(raw) if abspath else raw


def safe_context_value(context: ModelContext, method_name: str, fallback: str) -> str:
    method = getattr(context, method_name, None)
    if not callable(method):
        return fallback
    try:
        value = method()
    except Exception:
        return fallback
    return str(value or fallback)


def safe_filename_part(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")
    return safe[:80] or "unknown"


# Private aliases for internal callers/tests that reference original names
_resolve_debug_dir = resolve_debug_dir
_expand_template = expand_context_dir_template
_workspace_dir = workspace_dir
_safe_context_value = safe_context_value
_safe_filename_part = safe_filename_part
_json_safe_debug_value = to_jsonable_debug_value
