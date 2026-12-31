"""OpenJiuwen rail that persists compact, reconstructable subagent traces."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

_CST = timezone(timedelta(hours=8))
from pathlib import Path
from typing import Any

from openjiuwen.harness.rails.base import DeepAgentRail

from openjiuwen.rsi.artifact_rsi.paper_opt.auto_research.common.logging import (
    current_context,
    current_settings,
    digest_text,
    sanitize_for_trace,
)
from openjiuwen.rsi.artifact_rsi.paper_opt.auto_research.common.workspace import (
    ensure_module_attempt_dir,
    modules_dir,
    to_project_relative,
    workspace_dir,
)
from openjiuwen.rsi.usage import usage_tokens

TRACE_SCHEMA_VERSION = 2
_lock = threading.Lock()


def with_observability(rails: list[Any] | None = None) -> list[Any]:
    """Prepend the observability rail so every DeepAgent records a disk trace."""
    return [ObservabilityRail(), *(rails or [])]


class ObservabilityRail(DeepAgentRail):
    """Append-only JSONL traces; never raises into the agent loop."""

    priority = 10

    def __init__(self) -> None:
        super().__init__()
        self._reset_state()

    def _reset_state(self) -> None:
        self._seq = 0
        self._header_written = False
        self._last_agent: tuple[str, str, str] | None = None
        self._last_messages: list[dict[str, Any]] = []
        # Fingerprint of the previous request that was actually sent (final
        # window), used to explain prompt-cache misses; see _request_fields.
        self._last_request_keys: list[str] | None = None
        self._last_system_digest: str | None = None
        self._last_tools_digest: str | None = None
        self._model_started: dict[int, tuple[float, str]] = {}
        self._tool_started: dict[int, tuple[float, str]] = {}
        self._task_started: dict[int, float] = {}
        self._invoke_started: float | None = None
        self._model_seq = 0
        self._tool_seq = 0
        self._model_calls = 0
        self._tool_calls = 0
        self._token_totals: dict[str, int] = {}
        self._saw_error = False
        self._task_query_emitted = False

    async def before_invoke(self, ctx) -> None:
        self._reset_state()
        self._invoke_started = time.monotonic()
        self._emit("trace_start", ctx, extra=_agent_meta(ctx), header=True)

    async def after_invoke(self, ctx) -> None:
        extra = {
            "status": "error" if self._saw_error else "ok",
            "duration_ms": _elapsed_ms(self._invoke_started),
            "model_calls": self._model_calls,
            "tool_calls": self._tool_calls,
            "usage": dict(self._token_totals),
        }
        self._emit("trace_end", ctx, extra=extra)

    async def before_task_iteration(self, ctx) -> None:
        iteration = _iteration(ctx)
        self._task_started[iteration] = time.monotonic()
        extra: dict[str, Any] = {"iteration": iteration}
        if not self._task_query_emitted:
            extra.update(_task_preview(ctx))
            self._task_query_emitted = True
        else:
            extra["conversation_id"] = _conversation_id(ctx)
        self._emit("task_iteration_start", ctx, extra=extra)

    async def after_task_iteration(self, ctx) -> None:
        iteration = _iteration(ctx)
        extra = {
            "iteration": iteration,
            "duration_ms": _elapsed_ms(self._task_started.pop(iteration, None)),
        }
        self._emit("task_iteration_end", ctx, extra=extra)

    async def after_react_iteration(self, ctx) -> None:
        return

    async def before_model_call(self, ctx) -> None:
        self._model_seq += 1
        call_id = f"m{self._model_seq}"
        self._model_started[id(ctx)] = (time.monotonic(), call_id)
        self._model_calls += 1
        inputs = getattr(ctx, "inputs", None)
        extra = {
            "call_id": call_id,
            "tool_count": _tool_count(inputs),
            **_context_delta(self._last_messages, _normalize_messages(inputs)),
        }
        self._last_messages = _normalize_messages(inputs)
        extra["messages"] = sanitize_for_trace(extra["messages"])
        self._emit("model_call_start", ctx, extra=extra)

    async def after_model_call(self, ctx) -> None:
        started, call_id = self._pop_call(self._model_started, ctx)
        inputs = getattr(ctx, "inputs", None)
        usage = _token_usage(inputs)
        _accumulate_usage(self._token_totals, usage)
        extra = {
            "call_id": call_id,
            "duration_ms": _elapsed_ms(started),
            "response": sanitize_for_trace(_response_preview(inputs)),
            "usage": usage,
        }
        hit_rate = _cache_hit_rate(usage)
        if hit_rate is not None:
            extra["cache_hit_rate"] = hit_rate
        extra["request"] = self._request_fields(inputs)
        self._emit("model_call_end", ctx, extra=extra)

    def _request_fields(self, inputs: Any) -> dict[str, Any]:
        """Fingerprint the request that was actually sent and diff it with the last one.

        ``before_model_call`` only sees a preview (the system prompt is built
        before this call's rails run, and attachment/window projection has not
        happened yet), so it cannot explain cache misses. By ``after_model_call``
        ``inputs.messages`` / ``inputs.tools`` hold the final window. Only
        digests are stored, never message text.
        """
        messages = list(getattr(inputs, "messages", None) or [])
        keys = [_full_message_key(message) for message in messages]
        system_digest = digest_text("\n".join(_leading_system_keys(messages, keys)))
        tools_digest = _tools_digest(getattr(inputs, "tools", None))
        previous = self._last_request_keys
        if previous is None:
            change, match_len = "first", 0
        else:
            match_len = _common_prefix_len(previous, keys)
            change = "append" if match_len == len(previous) else "replace"
        fields = {
            "message_count": len(keys),
            "system_digest": system_digest,
            "tools_digest": tools_digest,
            "change": change,
            "prefix_match_len": match_len,
            "system_changed": previous is not None and system_digest != self._last_system_digest,
            "tools_changed": previous is not None and tools_digest != self._last_tools_digest,
        }
        self._last_request_keys = keys
        self._last_system_digest = system_digest
        self._last_tools_digest = tools_digest
        return fields

    async def on_model_exception(self, ctx) -> None:
        self._saw_error = True
        started, call_id = self._pop_call(self._model_started, ctx)
        extra = {
            "call_id": call_id,
            "duration_ms": _elapsed_ms(started),
            "error": _exception_payload(ctx),
        }
        self._emit("model_call_error", ctx, extra=extra)

    async def before_tool_call(self, ctx) -> None:
        self._tool_seq += 1
        call_id = f"t{self._tool_seq}"
        self._tool_started[id(ctx)] = (time.monotonic(), call_id)
        self._tool_calls += 1
        inputs = getattr(ctx, "inputs", None)
        extra = {
            "call_id": call_id,
            "tool_name": _tool_name(inputs),
            "arguments": sanitize_for_trace(_tool_args(inputs)),
        }
        self._emit("tool_call_start", ctx, extra=extra)

    async def after_tool_call(self, ctx) -> None:
        started, call_id = self._pop_call(self._tool_started, ctx)
        inputs = getattr(ctx, "inputs", None)
        extra = {
            "call_id": call_id,
            "duration_ms": _elapsed_ms(started),
            "tool_name": _tool_name(inputs),
            "result": sanitize_for_trace(_tool_result(inputs)),
            "status": "ok",
        }
        self._emit("tool_call_end", ctx, extra=extra)

    async def on_tool_exception(self, ctx) -> None:
        self._saw_error = True
        started, call_id = self._pop_call(self._tool_started, ctx)
        inputs = getattr(ctx, "inputs", None)
        extra = {
            "call_id": call_id,
            "duration_ms": _elapsed_ms(started),
            "tool_name": _tool_name(inputs),
            "error": _exception_payload(ctx),
            "status": "error",
        }
        self._emit("tool_call_error", ctx, extra=extra)

    def _pop_call(
        self, store: dict[int, tuple[float, str]], ctx: Any
    ) -> tuple[float | None, str | None]:
        started, call_id = store.pop(id(ctx), (None, None))
        return started, call_id

    def _emit(
        self,
        event: str,
        ctx: Any,
        *,
        extra: dict[str, Any] | None = None,
        header: bool = False,
    ) -> None:
        if not current_settings().enabled:
            return
        try:
            path = _trace_path()
            if path is None:
                return
            with _lock:
                records = []
                if not self._header_written and not header:
                    records.append(self._header_record(ctx))
                records.append(self._event_record(event, ctx, extra=extra, header=header))
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    for record in records:
                        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception:  # noqa: BLE001, S110 — observability must not break agents
            pass

    def _header_record(self, ctx: Any) -> dict[str, Any]:
        self._header_written = True
        self._seq += 1
        record: dict[str, Any] = {
            "schema_version": TRACE_SCHEMA_VERSION,
            "seq": self._seq,
            "ts": _now(),
            "event": "trace_start",
        }
        ctx_fields = current_context()
        if ctx_fields is not None:
            record.update(ctx_fields.as_dict())
        meta = _agent_meta(ctx)
        record.update(meta)
        self._last_agent = (meta["agent_id"], meta["agent_name"], meta["session_id"])
        return record

    def _event_record(
        self,
        event: str,
        ctx: Any,
        *,
        extra: dict[str, Any] | None,
        header: bool,
    ) -> dict[str, Any]:
        if header:
            self._header_written = True
        self._seq += 1
        record: dict[str, Any] = {
            "seq": self._seq,
            "ts": _now(),
            "event": event,
        }
        if header:
            record["schema_version"] = TRACE_SCHEMA_VERSION
            ctx_fields = current_context()
            if ctx_fields is not None:
                record.update(ctx_fields.as_dict())
        meta = _agent_meta(ctx)
        key = (meta["agent_id"], meta["agent_name"], meta["session_id"])
        if header or key != self._last_agent:
            record.update(meta)
            self._last_agent = key
        if extra:
            record.update(extra)
        return record


def _now() -> str:
    return datetime.now(_CST).isoformat()


def _trace_path() -> Path | None:
    ctx = current_context()
    if ctx is None or not ctx.run_id:
        return None
    if ctx.module and ctx.round_index is not None and ctx.attempt is not None:
        directory = ensure_module_attempt_dir(
            ctx.run_id, ctx.module, ctx.round_index, ctx.attempt
        )
        return directory / "agent_trace.jsonl"
    directory = workspace_dir(ctx.run_id) / "modules" / (ctx.module or "pipeline")
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "agent_trace.jsonl"


def _elapsed_ms(started: float | None) -> int | None:
    if started is None:
        return None
    return int((time.monotonic() - started) * 1000)


def _iteration(ctx: Any) -> int:
    inputs = getattr(ctx, "inputs", None)
    value = getattr(inputs, "iteration", None)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _conversation_id(ctx: Any) -> str:
    inputs = getattr(ctx, "inputs", None)
    return str(getattr(inputs, "conversation_id", None) or "")


def _agent_meta(ctx: Any) -> dict[str, Any]:
    agent = getattr(ctx, "agent", None)
    card = getattr(agent, "card", None)
    session = getattr(ctx, "session", None)
    return {
        "agent_id": getattr(card, "id", None) or getattr(card, "name", None) or "",
        "agent_name": getattr(card, "name", None) or "",
        "session_id": getattr(session, "session_id", None) or "",
    }


def _task_preview(ctx: Any) -> dict[str, Any]:
    inputs = getattr(ctx, "inputs", None)
    return {
        "conversation_id": getattr(inputs, "conversation_id", None) or "",
        "query": sanitize_for_trace(getattr(inputs, "query", None) or ""),
    }


def _normalize_messages(inputs: Any) -> list[dict[str, Any]]:
    messages = getattr(inputs, "messages", None)
    if not messages:
        return []
    out: list[dict[str, Any]] = []
    for message in list(messages):
        if isinstance(message, dict):
            out.append({"role": message.get("role"), "content": message.get("content")})
            continue
        out.append(
            {
                "role": getattr(message, "role", None),
                "content": getattr(message, "content", None),
            }
        )
    return out


def _message_key(message: dict[str, Any]) -> str:
    content = message.get("content")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str, sort_keys=True)
    return f"{message.get('role')}\0{content}"


def _json_default(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump()
        except Exception:  # noqa: BLE001 — fall back to repr for fingerprinting only
            pass
    return str(value)


def _field(message: Any, name: str) -> Any:
    if isinstance(message, dict):
        return message.get(name)
    return getattr(message, name, None)


def _full_message_key(message: Any) -> str:
    """Everything that reaches the provider for one message, as a stable string.

    Unlike ``_message_key`` this includes tool calls / tool_call_id: two
    assistant messages with empty content but different tool calls are
    different bytes on the wire and must not share a cache prefix.
    """
    payload = {
        "role": _field(message, "role"),
        "content": _field(message, "content"),
        "name": _field(message, "name"),
        "tool_calls": _field(message, "tool_calls"),
        "tool_call_id": _field(message, "tool_call_id"),
    }
    return json.dumps(payload, ensure_ascii=False, default=_json_default, sort_keys=True)


def _is_system(message: Any) -> bool:
    role = _field(message, "role")
    return str(getattr(role, "value", role)) == "system"


def _leading_system_keys(messages: list[Any], keys: list[str]) -> list[str]:
    leading: list[str] = []
    for message, key in zip(messages, keys):
        if not _is_system(message):
            break
        leading.append(key)
    return leading


def _tools_digest(tools: Any) -> str:
    items = []
    for tool in list(tools or []):
        items.append(
            {
                "name": _field(tool, "name"),
                "description": _field(tool, "description"),
                "parameters": _field(tool, "parameters"),
            }
        )
    return digest_text(json.dumps(items, ensure_ascii=False, default=_json_default, sort_keys=True))


def _common_prefix_len(previous: list[str], current: list[str]) -> int:
    length = 0
    for left, right in zip(previous, current):
        if left != right:
            break
        length += 1
    return length


def _cache_hit_rate(usage: dict[str, Any]) -> float | None:
    """Per-call hit share of input tokens; None when the provider did not report it."""
    hit = usage.get("cache_read_tokens")
    total = usage.get("input_tokens", usage.get("prompt_tokens"))
    try:
        hit_value, total_value = int(hit), int(total)
    except (TypeError, ValueError):
        return None
    if total_value <= 0 or hit_value < 0:
        return None
    return round(hit_value / total_value, 4)


def _context_delta(
    previous: list[dict[str, Any]], current: list[dict[str, Any]]
) -> dict[str, Any]:
    prev_keys = [_message_key(item) for item in previous]
    curr_keys = [_message_key(item) for item in current]
    from_index = 0
    for left, right in zip(prev_keys, curr_keys):
        if left != right:
            break
        from_index += 1
    change = "append" if from_index == len(previous) else "replace"
    digest_source = "\n".join(curr_keys)
    return {
        "message_count": len(current),
        "context_digest": digest_text(digest_source),
        "change": change,
        "from_index": from_index,
        "messages": current[from_index:],
    }


def _tool_count(inputs: Any) -> int:
    tools = getattr(inputs, "tools", None)
    try:
        return len(tools) if tools is not None else 0
    except TypeError:
        return 0


def _response_preview(inputs: Any) -> Any:
    response = getattr(inputs, "response", None)
    if response is None:
        return None
    content = getattr(response, "content", None)
    if content is None and isinstance(response, dict):
        content = response.get("content") or response.get("output")
    tool_calls = getattr(response, "tool_calls", None)
    if tool_calls is None and isinstance(response, dict):
        tool_calls = response.get("tool_calls")
    names: list[str] = []
    if tool_calls:
        for item in tool_calls:
            name = getattr(item, "name", None) or getattr(getattr(item, "function", None), "name", None)
            if name is None and isinstance(item, dict):
                name = item.get("name") or (item.get("function") or {}).get("name")
            if name:
                names.append(str(name))
    return {"content": content, "tool_calls": names}


def _token_usage(inputs: Any) -> dict[str, Any]:
    response = getattr(inputs, "response", None)
    candidates: list[Any] = []
    for name in ("usage_metadata", "usage"):
        value = response.get(name) if isinstance(response, dict) else getattr(response, name, None)
        if value is not None:
            candidates.append(value)
    keys = (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_miss_tokens",
        "cache_write_tokens",
        "cache_status",
        "prompt_cache_hit_tokens",
        "cache_hit",
    )
    for usage in candidates:
        if isinstance(usage, dict):
            payload = {key: usage.get(key) for key in keys if usage.get(key) is not None}
        else:
            payload = {
                key: getattr(usage, key, None)
                for key in keys
                if getattr(usage, key, None) is not None
            }
        if payload:
            return payload
    return {}


def _accumulate_usage(totals: dict[str, int], usage: dict[str, Any]) -> None:
    for key, value in usage.items():
        try:
            totals[key] = totals.get(key, 0) + int(value)
        except (TypeError, ValueError):
            continue


def _tool_name(inputs: Any) -> str:
    return str(getattr(inputs, "tool_name", None) or "")


def _tool_args(inputs: Any) -> Any:
    return getattr(inputs, "tool_args", None)


def _tool_result(inputs: Any) -> Any:
    result = getattr(inputs, "tool_result", None)
    if result is not None:
        return result
    return getattr(inputs, "tool_msg", None)


def _exception_payload(ctx: Any) -> dict[str, Any]:
    exc = getattr(ctx, "exception", None)
    if exc is None:
        return {}
    return {
        "type": type(exc).__name__,
        "message": sanitize_for_trace(str(exc)),
    }


def reconstruct_messages(records: list[dict[str, Any]]) -> list[Any]:
    """Rebuild the latest model context from schema-v2 deltas (tests / debugging)."""
    messages: list[Any] = []
    for record in records:
        if record.get("event") != "model_call_start":
            continue
        incoming = list(record.get("messages") or [])
        from_index = int(record.get("from_index") or 0)
        if record.get("change") == "append":
            messages.extend(incoming)
            continue
        messages = messages[:from_index] + incoming
    return messages


def trace_file_relative(run_id: str, module: str, round_index: int, attempt: int) -> str:
    path = ensure_module_attempt_dir(run_id, module, round_index, attempt) / "agent_trace.jsonl"
    try:
        return to_project_relative(path)
    except ValueError:
        return path.as_posix()


USAGE_COUNTERS = (
    "calls",
    "failed_calls",
    "calls_without_usage",
    "input_tokens",
    "output_tokens",
    "cache_hit_tokens",
)


def summarize_model_usage(run_id: str) -> dict[str, dict[str, int]]:
    """Model calls and tokens per module, summed from the run's agent traces.

    Every ``model_call_end`` record of a call counts as a call. A call whose
    response reported no token counters is counted in ``calls_without_usage``
    and never estimated; ``model_call_error`` records count as
    ``failed_calls``. Counters are normalized by
    :func:`openjiuwen.rsi.usage.usage_tokens`, so ``cache_hit_tokens`` is a
    subset of ``input_tokens``. Returns ``{}`` when the run wrote no traces.
    """
    root = modules_dir(run_id)
    summary: dict[str, dict[str, int]] = {}
    if not root.is_dir():
        return summary
    for path in sorted(root.rglob("agent_trace.jsonl")):
        module = path.relative_to(root).parts[0]
        entry = summary.setdefault(module, dict.fromkeys(USAGE_COUNTERS, 0))
        for record in _trace_records(path):
            event = record.get("event")
            if event == "model_call_error":
                entry["failed_calls"] += 1
                continue
            usage = record.get("usage") or {}
            # after_model_call also closes a failed call, with no call id and no usage.
            if event != "model_call_end" or (record.get("call_id") is None and not usage):
                continue
            entry["calls"] += 1
            tokens = usage_tokens(usage) if isinstance(usage, dict) else None
            if tokens is None or (tokens.input is None and tokens.output is None):
                entry["calls_without_usage"] += 1
                continue
            entry["input_tokens"] += tokens.input or 0
            entry["output_tokens"] += tokens.output or 0
            entry["cache_hit_tokens"] += tokens.cache_hit or 0
    return summary


def _trace_records(path: Path) -> Iterator[dict[str, Any]]:
    # Decode each JSONL record separately: an in-progress write may end mid-character.
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:  # includes JSONDecodeError and UnicodeDecodeError
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


__all__ = [
    "ObservabilityRail",
    "TRACE_SCHEMA_VERSION",
    "USAGE_COUNTERS",
    "reconstruct_messages",
    "summarize_model_usage",
    "trace_file_relative",
    "with_observability",
]
