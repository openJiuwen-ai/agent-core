# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""ReActAgent Implementation
ReAct (Reasoning + Acting) paradigm Agent implementation

Created on: 2025-11-25
Author: huenrui1@huawei.com
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, Iterable, List, Optional, Tuple, Union

from pydantic import BaseModel, Field

from openjiuwen.core.common.constants.constant import RESUME_SIGNAL
from openjiuwen.core.common.exception.errors import BaseError, Termination, raise_error
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.events.builtins.event_types.prompt_compose import (
    PROMPT_COMPOSE,
    PromptComposeInput,
    PromptComposeOutput,
    PromptSectionSpec,
)
from openjiuwen.core.common.logging import logger
from openjiuwen.core.common.timing_log import emit_timing
from openjiuwen.core.runner.callback.errors import AbortError
from openjiuwen.core.session.interaction.base import AgentInterrupt
from openjiuwen.core.single_agent.schema.steering import SteeringInput

try:
    from openjiuwen.harness.tools.browser_move.playwright_runtime.browser_logging import (
        browser_agent_log_info,
    )
except Exception:  # pragma: no cover - browser runtime is optional here
    browser_agent_log_info = None
from openjiuwen.core.common.security.user_config import UserConfig
from openjiuwen.core.context_engine import ContextEngine, ContextEngineConfig, ModelContext
from openjiuwen.core.context_engine.base import ContextWindow
from openjiuwen.core.context_engine.usage import (
    CacheAggregationKey,
    ContextCategory,
    ContextUsageAnalyzer,
    SessionKVCacheAggregator,
    request_usage_from_metadata,
)
from openjiuwen.core.foundation.kv_cache import (
    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV,
    KVCacheAffinityConfig,
)
from openjiuwen.core.foundation.llm import (
    OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER,
    OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
    OPENJIUWEN_MESSAGE_ORIGIN_METADATA,
    OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA,
    AssistantMessage,
    Model,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from openjiuwen.core.foundation.llm.model_error_normalizer import model_error_code_from_exception
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.utils.control_tokens import (
    contains_model_control_token,
    strip_model_control_tokens,
)
from openjiuwen.core.foundation.prompt import PromptTemplate
from openjiuwen.core.foundation.tool import ToolInfo
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import Session, create_agent_session
from openjiuwen.core.session.checkpointer.step_storage import StepResume
from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.session.stream.base import StreamMode
from openjiuwen.core.single_agent.ability_manager import AbilityManager, illegal_tool_call_reason
from openjiuwen.core.single_agent.tool_call_events import react_tool_call_scope
from openjiuwen.core.single_agent.base import BaseAgent
from openjiuwen.core.single_agent.interrupt.handler import ResumeContext, ToolInterruptHandler
from openjiuwen.core.single_agent.interrupt.resume_guard import (
    should_abandon_unmatched_confirm_resume,
)
from openjiuwen.core.single_agent.interrupt.state import (
    INTERRUPTION_KEY,
    RESUME_START_ITERATION_KEY,
    BaseInterruptionState,
    ToolInterruptionState,
)
from openjiuwen.core.single_agent.kv_cache import kv_cache_hooks
from openjiuwen.core.single_agent.prompts.builder import (
    PromptSection,
    SystemPromptBuilder,
)
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentCallbackEvent,
    InvokeInputs,
    ModelCallInputs,
    UserMessageInputs,
    rail,
)
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

_IDENTITY_SECTION = "identity"
_SKILLS_SECTION = "legacy_skills"
_IDENTITY_SECTION_PRIORITY = 10
_SKILLS_SECTION_PRIORITY = 90
_IMAGE_INPUT_SCAN_MAX_DEPTH = 8
# Above this, the per-stage breakdown of invoke preparation is reported at INFO
# so a slow start shows up without having to enable debug logging. Preparation
# loads interruption state and builds the prompt, which is normal work worth a
# few hundred milliseconds; the bar sits above that so an INFO line means a
# genuine stall. Kept in step with ``SLOW_RAIL_CHAIN_SECONDS``.
SLOW_INVOKE_PREP_SECONDS = 1.0
_IMAGE_INPUT_UNSUPPORTED_ERROR_CODES = (
    "invalid_image_input",
    "image_input_unsupported",
    "unsupported_content_type",
    "unsupported_image",
    "unsupported_image_input",
    "unsupported_message_content_type",
)
_IMAGE_INPUT_UNSUPPORTED_ERROR_PATTERNS = (
    "no endpoints found that support image input",
    "does not accept images",
    "does not support image",
    "doesn't accept images",
    "doesn't support image",
    "do not support image",
    "image input is not supported",
    "image input not supported",
    "image_url is not supported",
    "images are not supported",
    "multimodal input is not supported",
    "not support image input",
    "unsupported image",
    "vision is not supported",
)


def _summarize_tool_call(tc: Any) -> str:
    """Format a single tool call for logging."""
    if isinstance(tc, dict):
        fn = tc.get("function", {})
        return f"{fn.get('name', '?')}({str(fn.get('arguments', ''))[:100]})"
    fn = getattr(tc, "function", tc)
    name = getattr(fn, "name", getattr(tc, "name", "?"))
    args = str(getattr(fn, "arguments", getattr(tc, "arguments", "")))[:100]
    return f"{name}({args})"


def log_llm_request(
        log: Any,
        messages: Optional[List[Any]],
        tools: Optional[List[Any]],
) -> None:
    """Log LLM request messages and tools."""
    msgs = messages or []
    tool_count = len(tools) if tools else 0
    log.info(
        f"[LLM] >>> request: msg_count={len(msgs)}, "
        f"tool_count={tool_count}"
    )
    if UserConfig.is_sensitive():
        return
    for idx, msg in enumerate(msgs):
        if isinstance(msg, dict):
            role = msg.get("role", "")
            content = str(msg.get("content", ""))
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id", "")
        else:
            role = getattr(msg, "role", "")
            content = str(getattr(msg, "content", ""))
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", "")
        parts: List[str] = [f"[LLM]   msg[{idx}] role={role}"]
        if content:
            parts.append(f"content={content[:300]}")
        if tool_calls:
            tc_summary = [_summarize_tool_call(tc) for tc in tool_calls]
            parts.append(f"tool_calls=[{', '.join(tc_summary)}]")
        if tool_call_id:
            parts.append(f"tool_call_id={tool_call_id}")
        log.info(", ".join(parts))


def log_llm_response(log: Any, ai_message: Any) -> None:
    """Log LLM response content and tool calls."""
    usage = getattr(ai_message, "usage_metadata", None)
    usage_str = ""
    if usage:
        usage_str = (
            f", tokens={{input={getattr(usage, 'input_tokens', '?')}, "
            f"output={getattr(usage, 'output_tokens', '?')}}}"
        )
    finish_reason = getattr(ai_message, "finish_reason", None)
    if UserConfig.is_sensitive():
        tc_count = len(ai_message.tool_calls) if ai_message.tool_calls else 0
        log.info(
            f"[LLM] <<< response: "
            f"content_len={len(ai_message.content or '')}, "
            f"tool_call_count={tc_count}, "
            f"finish_reason={finish_reason}{usage_str}"
        )
    else:
        log.info(
            f"[LLM] <<< response: "
            f"content={ai_message.content or ''}, "
            f"finish_reason={finish_reason}{usage_str}"
        )
        if ai_message.tool_calls:
            for tc in ai_message.tool_calls:
                log.info(
                    f"[LLM]   tool_call: "
                    f"{tc.name}({tc.arguments})"
                )


# --- tool_call streaming progress heartbeat --------------------------------
# During sustained tool_calls-only streaming (long tool_call argument gen,
# e.g. debate long replies / writing large files), dev-stable react_agent
# accumulates tool_call chunks WITHOUT writing to the session stream. The
# member's stream goes silent → relay's team stall watchdog (300s) kills the
# round (OA.05000090). Emit a throttled llm_toolcall_progress frame so sidecar
# → relay sees a business frame (mapped to chat.processing_status). True stalls
# (chunks stop) naturally stop the heartbeat → watchdog still catches them.
# Mirrors the contentless probe in foundation/llm/model.py.
_TOOLCALL_PROGRESS_GRACE_S = 15.0
_TOOLCALL_PROGRESS_INTERVAL_S = 30.0

# --- abort markers (context-integrity placeholders) --------------------------
# A turn that ends by cancellation or by an unexpected exception must not leave
# the context ending on a bare UserMessage: providers that require strict
# role alternation reject such a request. ``_sanitize_cancelled_turn_messages``
# closes the turn with a synthetic AssistantMessage instead.
#
# That placeholder is a *context-integrity device*, never an answer. It must not
# reach the model as quotable assistant prose: a resumed turn that sees it in its
# own history treats it as something it already said, and echoes the raw English
# error text back to the user (observed as a visible
# "[Request failed with unexpected error]" in a chat bubble after an ask_user
# resume). The neutralised wording below is what the model actually reads; the
# persisted placeholder text is kept byte-identical for history compatibility.
ABORT_MARKER_CANCELLED = "[Request cancelled by user]"
ABORT_MARKER_UNEXPECTED = "[Request failed with unexpected error]"
ABORT_MARKER_TEXTS = frozenset({ABORT_MARKER_CANCELLED, ABORT_MARKER_UNEXPECTED})
ABORT_MARKER_META_KEY = "openjiuwen.abort_marker"
# Model-visible replacement. Deliberately short, neutral, and free of any English
# error/HTTP vocabulary the model could mistake for a message worth repeating.
ABORT_MARKER_NEUTRAL_TEXT = "（上一轮未完成，未产生有效回复）"

# --- soft-stop (Termination) bounded continue --------------------------------
# Rails (e.g. Agent RAS thinking-loop abort) raise Termination mid-stream and
# may tag details.soft_stop_needs_continue. When the partial has no content and
# no tool_calls, continue at most SOFT_STOP_MAX_CONTINUES times with steering;
# then hard-fail. Non-tagged empty turns get one same-round EMPTY_RESPONSE
# retry, then the OA.05000090 empty-response error (must not silent-succeed).
SOFT_STOP_NEEDS_CONTINUE_KEY = "_soft_stop_needs_continue"
SOFT_STOP_CONTINUE_COUNT_KEY = "_soft_stop_continue_count"
SOFT_STOP_MAX_CONTINUES = 1
# ⑥: AgentRASRail.before_invoke bridges RecoveryConfig.max_recovery_attempts
# here; the soft-stop path reads this budget instead of the compiled-in
# default. Harness writes the literal (core must not import harness).
AGENT_RAS_MAX_RECOVERY_ATTEMPTS_KEY = "agent_ras_max_recovery_attempts"
SOFT_STOP_RECOVERY_FAILED_MSG = "思考循环恢复失败，请重试或简化任务。"
SOFT_STOP_FALLBACK_STEERING = (
    "Previous turn was interrupted during thinking with no user-visible "
    "content and no tool calls. Continue the unfinished task now: call a "
    "tool or reply with concrete user-facing content. Do not repeat the "
    "same long reasoning loop."
)
EMPTY_RESPONSE_MSG = "模型未返回有效内容（空响应），请重试或检查上下文。"
# Ordinary reasoning-only / blank no-tool turns (not RAS soft-stop): bounded
# same-round retry after injecting [EMPTY_RESPONSE], then hard error. The
# budget covers consecutive empty turns only: a productive tool-call turn
# resets it, so an isolated empty turn later in a long task still gets its
# own retry (2026-11-18 E-1118-0853-3c4f: the 3rd call's empty turn used the
# budget and recovered, the 5th call's empty turn then hard-failed).
EMPTY_RESPONSE_MAX_RETRIES = 1
# The empty turn itself is never committed to context: it is often cut
# mid-thought by a leaked end-of-turn token (2026-12-07 E-1207-0910-aafe), and
# replaying it fed that broken reasoning back to the model. The retry instead
# carries this notice for that one model call only (see
# _attach_empty_response_notice), so neither a recovered nor a failed round
# leaves it in context or persisted history.
EMPTY_RESPONSE_NOTICE = (
    "[EMPTY_RESPONSE] The previous attempt had no content and no tool_calls "
    "and was discarded. Reply now with user-visible content or a tool call; "
    "do not end the turn inside your reasoning."
)
# ctx.extra flag: the next model call is an empty-response retry.
EMPTY_RESPONSE_RETRY_KEY = "_empty_response_retry_pending"


def _has_semantic_text(text: object) -> bool:
    """正文是否含可读内容：除标点、空白和控制字符外的字符均算内容。

    空响应判定的不变量：只有不含任何可读字符（如只剩「:」）才按空响应处理，
    不得以空结果静默收尾；emoji、数学符号等短答仍是有效终答。
    """
    return any(unicodedata.category(ch)[0] not in "PZC" for ch in str(text or ""))
# Truncated streams (finish_reason == "length"): first a retry with a larger
# budget, then persist-continuations across iterations. Real server-side
# "length" cuts keep the historical unbounded-until-max_iterations behavior,
# but normalized gateway cuts (model client sets metadata
# finish_reason_detail == "gateway_cut"; the cut is not the model's own limit)
# tend to repeat on every request, so persist-continuations are capped for
# those to bound worst-case cost.
TRUNCATION_MAX_PERSISTS = 2


def _truncation_gives_up(persist_count: int, finish_reason_detail: object) -> bool:
    """Whether to stop persist-continuations for a truncated turn.

    Only normalized gateway cuts (model client sets metadata
    finish_reason_detail == "gateway_cut") are capped: the cut is not the
    model's own limit, so it tends to repeat on every request (budget/quota
    exhaustion) and re-asking cannot complete the reply. Real server-side
    "length" cuts keep the historical unbounded persist-until-max_iterations
    behavior.
    """
    return finish_reason_detail == "gateway_cut" and persist_count >= TRUNCATION_MAX_PERSISTS


def _termination_requests_soft_stop_continue(exc: Termination) -> bool:
    """True when a soft-stop Termination asks ReAct for a bounded continue."""
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and details.get("soft_stop_needs_continue"):
        return True
    # Backward-compatible: older rails only set the thinking-loop message.
    msg = getattr(exc, "message", None) or str(exc)
    return "thinking-loop" in msg


def _soft_stop_max_continues(ctx: AgentCallbackContext) -> int:
    """Effective soft-stop recovery budget (⑥).

    AgentRASRail.before_invoke bridges RecoveryConfig.max_recovery_attempts
    into ctx.extra; deployments may raise it above the compiled-in default.
    Missing/invalid/negative values fall back to SOFT_STOP_MAX_CONTINUES so
    a broken bridge cannot disable recovery entirely. 0 is honored ("never
    continue": the first soft-stop partial hard-fails immediately).
    """
    try:
        value = int(
            ctx.extra.get(
                AGENT_RAS_MAX_RECOVERY_ATTEMPTS_KEY, SOFT_STOP_MAX_CONTINUES
            )
        )
    except (TypeError, ValueError):
        return SOFT_STOP_MAX_CONTINUES
    return value if value >= 0 else SOFT_STOP_MAX_CONTINUES


def _strip_leaked_control_tokens(ai_message: AssistantMessage, session_id: str, iteration: int) -> None:
    """Remove leaked end-of-turn tokens before the message is judged or stored.

    The model client already cleans each stream chunk and non-stream response;
    this catches a token split across two stream chunks.
    """
    leaked = [
        field for field in ("content", "reasoning_content")
        if contains_model_control_token(getattr(ai_message, field, None))
    ]
    if not leaked:
        return
    for field in leaked:
        setattr(ai_message, field, strip_model_control_tokens(getattr(ai_message, field)))
    logger.warning(
        "[ReActAgent] leaked model control token stripped session_id=%s iteration=%s "
        "fields=%s finish_reason=%s has_tool_calls=%s content_empty=%s",
        session_id,
        iteration,
        leaked,
        getattr(ai_message, "finish_reason", "null"),
        bool(ai_message.tool_calls),
        not (ai_message.content or "").strip(),
    )


async def _attach_empty_response_notice(context: ModelContext, window: ContextWindow) -> ContextWindow:
    """Window mutator: add EMPTY_RESPONSE_NOTICE to this model call only, never to context.

    Folded into a trailing plain-text user message, because servers with strict
    user/assistant alternation reject two user messages in a row; after a tool
    result (or a multimodal user message) it goes in as its own user message.
    """
    del context
    messages = list(window.context_messages)
    last = messages[-1] if messages else None
    if isinstance(last, UserMessage) and isinstance(last.content, str):
        messages[-1] = last.model_copy(update={"content": f"{last.content}\n\n{EMPTY_RESPONSE_NOTICE}"})
    else:
        messages.append(UserMessage(content=EMPTY_RESPONSE_NOTICE))
    return window.model_copy(update={"context_messages": messages})


def _soft_stop_abs_start(text: str, window: str, start_pos: int) -> Optional[int]:
    """Convert a detector-window offset into an absolute offset in ``text``.

    ``window`` is the detector's rolling buffer — the tail suffix of this
    call's accumulated stream text — and ``start_pos`` points inside that
    window, not into the full text. Returns ``None`` when the window cannot
    be aligned (missing/empty or not a suffix of ``text``): callers must then
    skip truncation — a leftover tail is recoverable, a lost head is not.
    """
    if not isinstance(window, str) or not window or not text.endswith(window):
        return None
    abs_start = len(text) - len(window) + start_pos
    if abs_start <= 0 or abs_start >= len(text):
        return None
    return abs_start


_LITERAL_REPEAT_PROBE_CHARS = 200
_LITERAL_REPEAT_MAX_UNIT_CHARS = 32_768
_LITERAL_REPEAT_MAX_PROBES = 8


def _literal_repeat_cut(text: str, abs_start: int) -> int:
    """Move a literal-hit cut back to the first copy of a verbatim repeat.

    L1/L2 evidence only points at the repetition inside the detector's last
    rolling window, so earlier verbatim copies of the same block stay in the
    partial. When the text right before ``abs_start`` is an exact copy of the
    text starting there, walk backwards over further exact copies and keep
    only the first one. Anything that is not an exact copy stops the walk, so
    productive reasoning is never removed.
    """
    head, tail = text[:abs_start], text[abs_start:]
    probe = tail[:_LITERAL_REPEAT_PROBE_CHARS]
    if len(probe) < _LITERAL_REPEAT_PROBE_CHARS or not head:
        return abs_start
    end = len(head)
    for _ in range(_LITERAL_REPEAT_MAX_PROBES):
        idx = head.rfind(probe, 0, end)
        if idx < 0:
            return abs_start
        unit = len(head) - idx
        if unit <= _LITERAL_REPEAT_MAX_UNIT_CHARS and head[idx:] == tail[:unit]:
            break
        end = idx
    else:
        return abs_start
    start = idx
    while start - unit >= 0 and head[start - unit:start] == head[idx:]:
        start -= unit
    return start + unit


def _truncate_soft_stop_tail(ai_message: AssistantMessage, exc: Termination) -> None:
    """Drop the repeated tail from an Agent RAS soft-stop partial (④).

    Prefers ``details.abs_start`` — the detector-reported absolute offset in
    this call's accumulated stream text (L3 semantic hits carry no usable
    chunk-local position) — and truncates there. Older evidence without it is
    still handled by aligning ``details.scanned_text`` (the detector's rolling
    window, i.e. the tail suffix of the stream text) against the end of the
    matching field and converting ``details.start_pos`` into an absolute
    position, so a task longer than the window keeps its productive head.
    Literal hits (``details.literal_repeat``) additionally drop verbatim
    copies of the repeated block that precede the window, keeping the first
    copy. Missing/invalid evidence (older rails, non-RAS terminations) or an
    unalignable window leaves the partial untouched.
    """
    details = getattr(exc, "details", None)
    if not isinstance(details, dict):
        return
    chunk_type = details.get("chunk_type")
    if chunk_type == "llm_reasoning":
        field = "reasoning_content"
    elif chunk_type == "llm_output":
        field = "content"
    else:
        return
    text = getattr(ai_message, field, None) or ""
    cut: Optional[int] = None
    abs_start = details.get("abs_start")
    if (
        isinstance(abs_start, int)
        and not isinstance(abs_start, bool)
        and 0 < abs_start < len(text)
    ):
        cut = abs_start
    else:
        start_pos = details.get("start_pos")
        if (
            isinstance(start_pos, int)
            and not isinstance(start_pos, bool)
            and start_pos >= 0
        ):
            cut = _soft_stop_abs_start(text, details.get("scanned_text"), start_pos)
    if cut is None:
        return
    if details.get("literal_repeat") is True:
        cut = _literal_repeat_cut(text, cut)
    setattr(ai_message, field, text[:cut])


# Task-planning rail mirrors todo.json into session state under this key
# (openjiuwen/harness/rails/task_planning_rail.py STEP_TODO_SNAPSHOT_KEY).
# core must not import harness modules; the literal is the shared contract.
_SOFT_STOP_TODO_SNAPSHOT_KEY = "__step_todo_snapshot__"

# Windows drive paths and absolute/~/relative paths ending in a file
# extension — the shapes file-write tools echo back in ToolMessage content.
_TOOL_ARTIFACT_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/][^\s\"'`]+|[~/][\w.\-/]+)\.[A-Za-z][A-Za-z0-9]{1,4}"
)
# ⑤: keep the exhausted soft-stop output useful without dumping the whole
# reply. Long-task answers (OCR/QR/question lists) live in assistant content,
# not in tool artifact paths.
_SOFT_STOP_PARTIAL_CONTENT_MAX_CHARS = 400


def _soft_stop_partial_result_summary(
    session: Any,
    context: ModelContext,
    max_tool_artifacts: int = 3,
) -> str:
    """Compact partial-result summary for the exhausted soft-stop turn (⑤).

    The exhausted error output stays actionable instead of a bare apology:
    confirmed todo progress from the task-planning snapshot plus recent tool
    artifact paths from the model context, so the user can pick up where the
    run stopped. Returns "" when nothing user-visible was produced yet.
    """
    lines: list[str] = []
    done_count = total_count = 0
    done_items: list[str] = []
    try:
        snapshot = session.get_state(_SOFT_STOP_TODO_SNAPSHOT_KEY)
    except Exception:
        snapshot = None
    if isinstance(snapshot, dict) and snapshot.get("exists"):
        try:
            data = json.loads(snapshot.get("content") or "")
        except Exception:
            data = None
        todos = data.get("todos") if isinstance(data, dict) else data
        if isinstance(todos, list):
            for item in todos:
                if not isinstance(item, dict):
                    continue
                total_count += 1
                status = str(item.get("status") or "pending")
                text = str(
                    item.get("content") or item.get("description") or ""
                ).strip()
                if status == "completed":
                    done_count += 1
                    if text:
                        done_items.append(text)
    if total_count:
        lines.append(f"任务进度：{done_count}/{total_count} 项已完成")
        if done_items:
            lines.append("已完成：" + "；".join(done_items[:3]))
    artifacts: list[str] = []
    # ⑤: ModelContext implementations expose get_messages(), not a
    # ``messages`` attribute — the old getattr silently returned None for
    # real contexts and the artifacts section never rendered.
    try:
        messages = context.get_messages() or []
    except Exception:
        messages = []
    # ⑤: answers produced for a long task often live in assistant content,
    # not in tool artifact paths (OCR/QR tasks list the answers in the reply).
    # Without this the exhausted error is a bare apology even though the agent
    # already produced user-visible results. Keep the last substantive reply
    # only, truncated — never the reasoning stream.
    last_content = ""
    for message in reversed(messages):
        if not isinstance(message, AssistantMessage):
            continue
        text = getattr(message, "content", None)
        if isinstance(text, str) and _has_semantic_text(text):
            last_content = text.strip()
            break
    if last_content:
        if len(last_content) > _SOFT_STOP_PARTIAL_CONTENT_MAX_CHARS:
            last_content = (
                last_content[:_SOFT_STOP_PARTIAL_CONTENT_MAX_CHARS].rstrip() + "…"
            )
        lines.append("最近输出：" + last_content)
    for message in reversed(messages):
        if len(artifacts) >= max_tool_artifacts:
            break
        if not isinstance(message, ToolMessage):
            continue
        text = getattr(message, "content", None)
        if not isinstance(text, str) or not text:
            continue
        for match in _TOOL_ARTIFACT_PATH_RE.finditer(text):
            path = match.group(0)
            if path not in artifacts:
                artifacts.append(path)
            if len(artifacts) >= max_tool_artifacts:
                break
    if artifacts:
        lines.append("工具产物：" + "；".join(artifacts))
    return "\n".join(lines)


def _maybe_toolcall_progress_output(
        *,
        last_contentful_at: float,
        last_progress_at: float,
        now: float,
        chunk_count: int,
        index: int,
) -> Optional["OutputSchema"]:
    """Return an llm_toolcall_progress OutputSchema when a tool_calls-only
    streak has outlasted GRACE and the previous progress frame is older than
    INTERVAL; else None. Caller updates last_contentful_at on content/reasoning
    chunks and last_progress_at after emitting."""
    if (now - last_contentful_at >= _TOOLCALL_PROGRESS_GRACE_S) and (
        now - last_progress_at >= _TOOLCALL_PROGRESS_INTERVAL_S
    ):
        return OutputSchema(
            type="llm_toolcall_progress",
            index=index,
            payload={
                "elapsed_s": round(now - last_contentful_at, 1),
                "chunk_count": chunk_count,
                "result_type": "answer",
            },
        )
    return None


class ReActAgentConfig(BaseModel):
    """ReActAgent Configuration Class

    Attributes:
        max_iterations: Maximum number of ReAct loop iterations
    """
    mem_scope_id: str = Field(default="", description="Memory scope ID")
    model_name: str = Field(default="", description="Model name")
    model_provider: str = Field(default="openai", description="Model provider")
    api_key: str = Field(default="", description="API key")
    api_base: str = Field(default="", description="API base URL")
    custom_headers: Optional[dict[str, Any]] = Field(default=None, description="Additional headers for LLM requests")
    prompt_template_name: str = Field(
        default="",
        description="Prompt template name"
    )
    prompt_template: List[Dict] = Field(
        default_factory=list,
        description="Prompt template list"
    )

    max_iterations: int = Field(default=5, description="Maximum iterations")
    on_max_iterations: str = "error"
    max_iterations_hard_limit: int | None = Field(default=None, gt=0)

    llm_return_token_ids: bool = Field(
        default=False,
        description="Whether to request token IDs from LLM (for RL trajectory collection)"
    )
    llm_logprobs: bool = Field(
        default=False,
        description="Whether to request logprobs from LLM (requires provider support)",
    )
    llm_top_logprobs: int = Field(
        default=1,
        ge=0,
        le=20,
        description="Number of top logprobs per token when llm_logprobs is True (OpenAI: 0–20)",
    )

    # LLM configuration objects (for Model initialization)
    model_client_config: Optional[ModelClientConfig] = Field(
        default=None,
        description="Model client configuration"
    )
    model_config_obj: Optional[ModelRequestConfig] = Field(
        default=None,
        description="Model request configuration"
    )

    sys_operation_id: Optional[str] = None

    context_engine_config: ContextEngineConfig = Field(
        default=ContextEngineConfig(
            max_context_message_num=None,
            default_window_round_num=None
        ),
        description="Context engine configuration"
    )
    kv_cache_affinity_config: KVCacheAffinityConfig = Field(
        default_factory=KVCacheAffinityConfig,
        description="KV cache release and affinity configuration",
    )

    context_processors: List[Tuple[str, BaseModel]] = Field(
        default=None,
        description="Context processors configuration"
    )

    workspace: Optional[Any] = Field(default=None, description="Workspace instance for filesystem operations")

    parallel_tool_calls: bool = Field(
        default=True,
        description="Whether to execute tool calls in parallel (as opposed to in sequence)",
    )

    # Native image input policy for the send path. ``None`` (default) disables
    # both stripping and budget eviction, preserving historical behavior.
    image_input_supported_resolver: Optional[Callable[[], Optional[bool]]] = Field(
        default=None,
        description="Callable returning whether the current model accepts native image input; "
        "False strips image blocks from the request (history preserved), None leaves them untouched.",
    )
    # Image budget eviction is opt-in: both fields default to ``None``, which
    # disables eviction and forwards the request's images unchanged. Callers
    # (the host/config layer, e.g. jiuwenswarm) must set at least one of them
    # to enable oldest-image eviction.
    max_image_bytes_per_request: Optional[int] = Field(
        default=None,
        description="Per-request image byte budget; oldest images are evicted to text when exceeded. "
        "None (default) disables eviction.",
    )
    max_images_per_request: Optional[int] = Field(
        default=None,
        description="Per-request image count budget; oldest images are evicted to text when exceeded. "
        "None (default) disables eviction.",
    )

    def configure_model(self, model_name: str) -> 'ReActAgentConfig':
        """Configure model name

        Args:
            model_name: Model name

        Returns:
            self (supports chaining)
        """
        self.model_name = model_name
        return self

    def configure_model_provider(
            self,
            provider: str,
            api_key: str,
            api_base: str
    ) -> 'ReActAgentConfig':
        """Configure model provider details

        Args:
            provider: Model provider name (e.g., "openai")
            api_key: API key
            api_base: API base URL

        Returns:
            self (supports chaining)
        """
        self.model_provider = provider
        self.api_key = api_key
        self.api_base = api_base
        return self

    def configure_prompt(self, prompt_name: str) -> 'ReActAgentConfig':
        """Configure prompt template name

        Args:
            prompt_name: Prompt template name

        Returns:
            self (supports chaining)
        """
        self.prompt_template_name = prompt_name
        return self

    def configure_prompt_template(
            self,
            prompt_template: List[Dict]
    ) -> 'ReActAgentConfig':
        """Configure prompt template directly

        Args:
            prompt_template: Prompt template list, format like
                [{"role": "system", "content": "..."}]

        Returns:
            self (supports chaining)
        """
        self.prompt_template = prompt_template
        return self

    def configure_context_engine(
            self,
            max_context_message_num: Optional[int] = None,
            default_window_round_num: Optional[int] = None,
            enable_reload: bool = False,
    ) -> 'ReActAgentConfig':
        """
        Configure the context-engine parameters that control how conversation history
        is truncated and offloaded.

        Parameters
        ----------
        max_context_message_num : int, optional, default 200
            Hard upper bound on the total number of messages kept in the context
            window.  `None` means no hard limit.
        default_window_round_num : int, optional, default 10
            Number of **most-recent conversation rounds** to retain (a round =
            user message → final assistant reply without tool calls).  When set,
            it takes precedence over `default_window_message_num`.  Must be > 0
            if given.
        enable_reload : bool, default False
            Whether the agent is allowed to **automatically reload** messages that
            were previously off-loaded (via hints such as `[[OFFLOAD:...]]`).
            Enable this if you want the model to retrieve long content on demand;
            disable it to keep hints as plain text.
        """
        self.context_engine_config = ContextEngineConfig(
            max_context_message_num=max_context_message_num,
            default_window_round_num=default_window_round_num,
            enable_reload=enable_reload,
        )
        return self

    def configure_kv_cache_affinity(
            self,
            *,
            enable_kv_cache_release: bool = False,
            enable_kv_cache_affinity: bool = False,
    ) -> 'ReActAgentConfig':
        """Configure provider-side KV-cache release or Ascend affinity."""
        self.kv_cache_affinity_config = KVCacheAffinityConfig(
            enable_kv_cache_release=enable_kv_cache_release,
            enable_kv_cache_affinity=enable_kv_cache_affinity,
        )
        return self

    def configure_mem_scope(self, mem_scope_id: str) -> 'ReActAgentConfig':
        """Configure memory scope ID

        Args:
            mem_scope_id: Memory scope ID

        Returns:
            self (supports chaining)
        """
        self.mem_scope_id = mem_scope_id
        return self

    def configure_max_iterations(
            self,
            max_iterations: int
    ) -> 'ReActAgentConfig':
        """Configure maximum iterations

        Args:
            max_iterations: Maximum number of ReAct loop iterations

        Returns:
            self (supports chaining)
        """
        self.max_iterations = max_iterations
        return self

    def configure_model_client(
            self,
            provider: str,
            api_key: str,
            api_base: str,
            model_name: str,
            verify_ssl: bool = False,
    ) -> 'ReActAgentConfig':
        """Configure model client for LLM initialization

        This method creates ModelClientConfig and ModelRequestConfig
        for the Model class initialization.

        Args:
            provider: Model provider name (e.g., "OpenAI", "SiliconFlow")
            api_key: API key
            api_base: API base URL
            model_name: Model name
            verify_ssl: Whether to verify SSL (default False)

        Returns:
            self (supports chaining)
        """
        self.model_provider = provider
        self.api_key = api_key
        self.api_base = api_base
        self.model_name = model_name

        self.model_client_config = ModelClientConfig(
            client_provider=provider,
            api_key=api_key,
            api_base=api_base,
            verify_ssl=verify_ssl,
            custom_headers=self.custom_headers,
        )
        if self.model_config_obj is None:
            self.model_config_obj = ModelRequestConfig(model_name=model_name)
        else:
            self.model_config_obj.model_name = model_name
        return self

    def configure_custom_headers(
            self,
            custom_headers: Optional[dict[str, Any]] = None,
    ) -> 'ReActAgentConfig':
        """Configure additional headers sent with each model request.

        Args:
            custom_headers: Additional headers sent with each model request

        Returns:
            self (supports chaining)
        """
        self.custom_headers = custom_headers
        if self.model_client_config is not None:
            self.model_client_config.custom_headers = custom_headers
        return self

    def configure_context_processors(
            self,
            processors: List[Tuple[str, BaseModel]]
    ) -> 'ReActAgentConfig':
        self.context_processors = processors
        return self

    def configure_parallel_tool_calls(
            self,
            parallel_tool_calls: bool
    ) -> 'ReActAgentConfig':
        self.parallel_tool_calls = parallel_tool_calls
        return self


@dataclass
class WorkflowInterruptEntry:
    """Per-workflow interruption record."""
    tool_call: Any
    component_ids: List[str]
    workflow_execution_state: Any
    collected_input: Any = None  # None means not yet collected


class InterruptionState(BaseInterruptionState):
    """Workflow interruption state for resume support.

    interrupted_workflows: per-workflow entries keyed by workflow_id
    pending_workflow_id: workflow_id currently waiting for user feedback
    pending_component_id: component_id currently waiting for user feedback
    original_query: the original user query from the first invoke (before any resume)
    """
    interrupted_workflows: Dict[str, WorkflowInterruptEntry]
    pending_workflow_id: str
    pending_component_id: str


class ReActAgent(BaseAgent):
    """ReAct paradigm Agent implementation
    ReAct loop: Reasoning -> Acting -> Observation -> Repeat

    Input format (compatible with legacy):
        {"query": "user question", "conversation_id": "session_123"}

    Output format (compatible with legacy):
        invoke: {"output": "response content", "result_type": "answer|error"}
        stream: yields OutputSchema objects

    Note:
        This agent currently does not support Runner.run_agent().
        Use agent.invoke() directly with a session parameter.
    """

    def __init__(
            self,
            card: AgentCard,
    ):
        """Initialize ReActAgent

        Args:
            card: Agent card (required)
        """
        self._config = self._create_default_config()
        # Get sys_operation if configured
        sys_operation = None
        if self._config.sys_operation_id:
            from openjiuwen.core.runner import Runner
            sys_operation = Runner.resource_mgr.get_sys_operation(self._config.sys_operation_id)
        self.context_engine = ContextEngine(
            self._config.context_engine_config,
            workspace=self._config.workspace,
            sys_operation=sys_operation,
        )
        self._llm = None
        self.prompt_builder: SystemPromptBuilder = SystemPromptBuilder()
        self.system_prompt_builder: SystemPromptBuilder = self.prompt_builder
        super().__init__(card)
        self._hitl_handler = ToolInterruptHandler(self)
        self._ability_manager.set_context_engine(self.context_engine)
        self._kv_cache_model_call_hook = kv_cache_hooks.KVCacheModelCallHook()
        self._context_usage_aggregator = SessionKVCacheAggregator()
        self._context_usage_sequences: dict[str, int] = {}
        self._last_model_tools: list[ToolInfo] | None = None

    def _create_default_config(self) -> ReActAgentConfig:
        """Create default configuration"""
        return ReActAgentConfig()

    @staticmethod
    def _resolve_context_engine_model_provider(config: ReActAgentConfig) -> str:
        candidates = (
            getattr(config, "model_provider", None),
            getattr(getattr(config, "model_client_config", None), "model_provider", None),
            getattr(getattr(config, "model_config_obj", None), "model_provider", None),
        )
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return ""

    @staticmethod
    def _resolve_context_engine_model_name(config: ReActAgentConfig) -> str:
        candidates = (
            getattr(config, "model_name", None),
            getattr(getattr(config, "model_config_obj", None), "model_name", None),
            getattr(getattr(config, "model_client_config", None), "model_name", None),
        )
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return ""

    @classmethod
    def _with_context_engine_model_name(cls, config: ReActAgentConfig) -> ReActAgentConfig:
        context_config = config.context_engine_config
        if getattr(context_config, "model_name", None):
            return config

        model_name = cls._resolve_context_engine_model_name(config)
        if not model_name:
            return config

        return config.model_copy(
            update={
                "context_engine_config": context_config.model_copy(
                    update={"model_name": model_name}
                )
            }
        )

    def configure(self, config: ReActAgentConfig) -> 'BaseAgent':
        """Set configuration

        Args:
            config: ReActAgentConfig configuration object

        Returns:
            self (supports chaining)

        Note:
            After config update, context_engine and memory_scope
            will be updated accordingly
        """
        config = self._with_context_engine_model_name(config)
        old_config = self._config
        self._config = config
        kv_config_changed = old_config.kv_cache_affinity_config != config.kv_cache_affinity_config

        # Reset LLM if model config changed
        if (old_config.model_provider != config.model_provider or
                old_config.api_key != config.api_key or
                old_config.api_base != config.api_base):
            self._llm = None
            self._kv_cache_model_call_hook.reset_warnings()
        elif kv_config_changed:
            self._kv_cache_model_call_hook.reset_warnings()

        # Get sys_operation from Runner.resource_mgr if sys_operation_id is configured
        sys_operation = None
        if config.sys_operation_id:
            from openjiuwen.core.runner import Runner
            sys_operation = Runner.resource_mgr.get_sys_operation(config.sys_operation_id)

        # Update context_engine if context settings or runtime dependencies changed.
        context_engine_runtime_changed = (
                old_config.context_engine_config != config.context_engine_config
                or old_config.workspace != config.workspace
                or old_config.sys_operation_id != config.sys_operation_id
        )
        if context_engine_runtime_changed:
            self.context_engine = ContextEngine(
                config.context_engine_config,
                workspace=config.workspace,
                sys_operation=sys_operation,
            )
            self._ability_manager.set_context_engine(self.context_engine)
        # Reset sys operation id if changed
        if old_config.sys_operation_id != config.sys_operation_id:
            self.lazy_init_skill()

        # Always rebuild prompt_builder from prompt_template so it reflects the
        # new config. DeepAgent will replace this with the shared builder after
        # calling configure().
        system_content = "\n\n".join(
            msg["content"]
            for msg in config.prompt_template
            if msg.get("role") == "system" and msg.get("content")
        )
        self.prompt_builder = SystemPromptBuilder()
        self.system_prompt_builder = self.prompt_builder
        self.add_prompt_builder_section(
            _IDENTITY_SECTION,
            system_content,
            priority=_IDENTITY_SECTION_PRIORITY,
        )

        return self

    def set_llm(self, llm: Model) -> None:
        """Set LLM model instance directly.

        Args:
            llm: Pre-built Model instance to use.
        """
        self._llm = llm

    def _get_llm(self) -> Model:
        """Get LLM instance (lazy initialization)

        Returns:
            Model instance

        Raises:
            ValueError: If model_client_config is not configured
        """
        if self._llm is None:
            if self._config.model_client_config is None:
                raise ValueError(
                    "model_client_config is required. "
                    "Use configure_model_client() to set it."
                )
            self._llm = Model(
                model_client_config=self._config.model_client_config,
                model_config=self._config.model_config_obj
            )
        return self._llm

    def add_prompt_builder_section(
            self,
            name: str,
            content: Optional[str],
            *,
            priority: int,
            category: Optional[str] = None,
    ) -> None:
        """Add/update one text section, or remove it when content is empty."""
        text = (content or "").strip()
        if not text:
            self.prompt_builder.remove_section(name)
            return

        self.prompt_builder.add_section(PromptSection(
            name=name,
            content={"cn": text, "en": text},
            priority=priority,
            category=category,
        ))

    def _build_rendered_system_prompt(
            self,
            inputs: Any,
            extra_render_fields: Optional[Dict[str, str]] = None,
    ) -> str:
        """Render system prompt_template messages and join them into one string."""
        system_messages = [
            SystemMessage(role=msg["role"], content=msg["content"])
            for msg in self._config.prompt_template
            if msg.get("role") == "system" and isinstance(msg.get("content"), str)
        ]
        self._render_system_messages(
            system_messages,
            inputs,
            extra_render_fields=extra_render_fields,
        )
        return "\n\n".join(
            msg.content for msg in system_messages
            if isinstance(msg.content, str) and msg.content
        )

    async def _update_skill_prompt_builder_section(
            self,
            rendered_system_prompt: str,
            tools: List[ToolInfo],
    ) -> None:
        """Update skills section on prompt_builder in the invoke-stage flow."""
        if self._skill_util is None:
            return

        if not rendered_system_prompt or not self._skill_util.has_skill():
            self.prompt_builder.remove_section(_SKILLS_SECTION)
            return

        await self._warn_missing_skill_read_file_tool(tools)
        self.add_prompt_builder_section(
            _SKILLS_SECTION,
            self._skill_util.get_skill_prompt(),
            priority=_SKILLS_SECTION_PRIORITY,
        )

    async def _admit_user_message(
            self,
            ctx: AgentCallbackContext,
            context: ModelContext,
            parts: List[str],
            *,
            source: str,
            prefix: str = "",
    ) -> None:
        """Join one batch of consumed inputs into the conversation, rails first.

        Every input the agent consumes -- a new round's query, the follow-ups
        that queued up while it was busy, a batch of steering messages, a
        resumed workflow interrupt -- lands here. ON_USER_MESSAGE fires on the
        list, *before* it is joined, so a rail still sees the individual inputs
        and can drop a whole one that a later entry supersedes. This is the one
        moment a rail can treat them as *inputs*: joined and written, they are
        ordinary history, subject to compaction, and can no longer be located by
        position.

        Args:
            ctx: Callback context; ``inputs`` carries the part list for rails.
            context: Model context the joined message is written into.
            parts: The queued inputs, oldest first. Handed to rails as a mutable
                list and consumed afterwards, so rails may reorder, drop or
                prepend entries.
            source: Which input path this came from (see UserMessageInputs).
            prefix: Literal text put in front of the joined body (the steering
                marker). It is not a part, so a rail prepending at index 0
                lands after it rather than displacing it.
        """
        tracked = [part for part in parts if isinstance(part, SteeringInput)]
        previous_inputs = ctx.inputs
        ctx.inputs = UserMessageInputs(parts=parts, source=source)
        try:
            try:
                await ctx.fire(AgentCallbackEvent.ON_USER_MESSAGE)
            finally:
                ctx.inputs = previous_inputs
            retained = [part for part in tracked if any(part is value for value in parts)]
            for part in tracked:
                if not any(part is value for value in retained):
                    part.settle("not_applied", "filtered_before_context")
            if not parts:
                return
            body = "\n".join(parts)
            metadata = {
                OPENJIUWEN_MESSAGE_ORIGIN_METADATA: OPENJIUWEN_MESSAGE_ORIGIN_EXTERNAL_USER,
                OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: source,
            }
            if retained:
                metadata["steering_input_ids"] = [part.input_id for part in retained]
            for part in retained:
                part.begin_context_write()
            await context.add_messages(
                UserMessage(content=f"{prefix}{body}", metadata=metadata),
                system_messages=ctx.extra.get("_active_system_messages") or [],
                tools=ctx.extra.get("_active_tools") or [],
            )
            for part in retained:
                part.settle("consumed")
            if retained and ctx.extra.get("_streaming"):
                # Keep this boundary on the original output stream, after the
                # context write and before the next model call. Receipt polling
                # alone cannot order old/new visible output reliably.
                try:
                    await ctx.session.write_stream(OutputSchema(
                        type="steering_consumed",
                        index=0,
                        payload={"input_ids": [part.input_id for part in retained]},
                    ))
                except Exception:
                    # This optional display marker must not fail a task whose
                    # input is already committed. External cancellation still
                    # propagates through the normal BaseException path below.
                    logger.warning("Failed to emit steering display boundary", exc_info=True)
        except BaseException:
            # A failed/cancelled write may have partially committed; do not
            # claim consumption or automatically replay uncertain inputs.
            for part in tracked:
                part.settle("unknown", "context_write_unconfirmed")
            raise
        finally:
            ctx.inputs = previous_inputs

    def _extract_user_parts(self, ctx: AgentCallbackContext, user_input: Any) -> List[str]:
        """Normalize a round's query into the input list ON_USER_MESSAGE sees.

        A round may be driven by several inputs that queued up together; the
        caller hands those over unjoined so rails still see the seams. The
        query itself is the same content already joined, and is the single
        input in every other case.
        """
        parts = ctx.extra.get("_input_parts")
        if parts:
            return [str(part) for part in parts]
        return [self._extract_user_text(user_input)]

    def _build_preview_messages(self, context: ModelContext) -> List[Any]:
        """Build a lightweight preview of the current model input messages."""
        preview_messages = copy.deepcopy(context.get_messages())
        preview_system_prompt = self.prompt_builder.build()
        if preview_system_prompt:
            preview_messages.insert(0, SystemMessage(content=preview_system_prompt))
        return preview_messages

    @staticmethod
    def _next_turn_step(ctx: AgentCallbackContext) -> tuple[str, int] | None:
        from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime

        session = ctx.session
        if not isinstance(session, Session):
            return None
        owner = get_agent_runtime().get(session.get_session_id(), agent_id=session.get_agent_id() or None)
        if getattr(owner, "react_agent", None) is not ctx.agent or not callable(getattr(owner, "current_turn", None)):
            return None
        turn_state = owner.current_turn(session)
        if turn_state is None:
            return None
        turn_id = getattr(turn_state, "turn_id", None)
        if not isinstance(turn_id, str) or not turn_id:
            return None
        step_index = getattr(turn_state, "step_index", None)
        if not isinstance(step_index, int) or isinstance(step_index, bool):
            return None
        if step_index < 0:
            return None
        turn_state.step_index = step_index + 1
        return turn_id, step_index

    async def _call_model(
        self,
        ctx: AgentCallbackContext,
        context: ModelContext,
        tools: Optional[List[ToolInfo]],
    ) -> object:
        """Run one model step directly or through the active turn event bus."""
        from openjiuwen.core.events import Event
        from openjiuwen.core.events.builtins.event_types.turn import (
            TURN_STEP,
            TurnStepInput,
            TurnStepTriggerContext,
            apply_turn_step_output,
            build_turn_step_message,
            turn_step_core_executed,
            validate_turn_step_identity,
        )
        from openjiuwen.core.runner import Runner

        bus = Runner.get_extension_bus()
        step = self._next_turn_step(ctx) if bus is not None else None
        if step is None or bus is None:
            return await self._execute_model_step(ctx, context, tools)

        turn_id, index = step
        step_input = TurnStepInput(
            turn_id=turn_id,
            index=index,
            model=str(self._config.model_name or ""),
            agent_id=getattr(self.card, "id", None),
        )

        async def execute_step(final_input: TurnStepInput) -> object:
            if final_input != step_input:
                raise_error(
                    StatusCode.EVENTS_PAYLOAD_INVALID,
                    reason="turn.step input cannot be modified",
                )
            return await self._execute_model_step(ctx, context, tools)

        trigger_context = TurnStepTriggerContext(execute_step=execute_step)
        output = await bus.trigger(
            Event(TURN_STEP, step_input),
            ctx.session,
            trigger_context=trigger_context,
        )
        step_output = validate_turn_step_identity(output, turn_id, index)

        if not turn_step_core_executed(trigger_context):
            message = build_turn_step_message(
                step_output,
                turn_id=turn_id,
                index=index,
            )
            ctx.inputs.response = message
            return message

        original = trigger_context.original_result
        if not isinstance(original, AssistantMessage):
            return original

        message = apply_turn_step_output(
            original,
            step_output,
            turn_id=turn_id,
            index=index,
        )
        ctx.inputs.response = message
        return message

    async def _execute_model_step(
            self,
            ctx: AgentCallbackContext,
            context: ModelContext,
            tools: Optional[List[ToolInfo]],
    ) -> AssistantMessage:
        """Fire before_model_call rails then invoke the LLM.

        get_context_window is deferred to _railed_model_call so that
        ContextProcessor sees the final system message after all
        BEFORE_MODEL_CALL rails have updated self.prompt_builder.

        Args:
            ctx: Shared AgentCallbackContext for this invoke
            context: Current ModelContext
            tools: Tool definitions

        Returns:
            AssistantMessage from LLM
        """
        ctx.inputs = ModelCallInputs(
            messages=self._build_preview_messages(context),
            tools=list(tools) if tools else None,
            model_context=context,
            react_iteration=int(ctx.extra.get("_react_iteration", 0) or 0),
        )

        emit_timing("model_round_start", ctx=ctx, agent_id=self.card.id)
        ai_message = await self._railed_model_call(ctx)
        emit_timing(
            "model_round_end", ctx=ctx, agent_id=self.card.id,
            context_usage_request_id=ctx.context_usage_request_id,
        )

        if not isinstance(ai_message, AssistantMessage):
            return ai_message

        # Before truncation handling, judging or storing sees the message.
        _strip_leaked_control_tokens(
            ai_message,
            ctx.session.get_session_id() if ctx.session is not None else ctx.context.session_id(),
            int(ctx.extra.get("_react_iteration", 0) or 0),
        )

        log_llm_response(logger, ai_message)

        return ai_message

    def _build_context_window_kwargs(
            self,
            ctx: AgentCallbackContext,
            final_system: List[SystemMessage],
    ) -> dict:
        """Build the final ContextWindow inputs after model-call rails run."""
        context_window_kwargs = {
            "system_messages": final_system,
            "tools": ctx.inputs.tools if ctx.inputs.tools else None,
        }

        window_mutators = []
        if ctx.extra.get(EMPTY_RESPONSE_RETRY_KEY):
            window_mutators.append(_attach_empty_response_notice)
        prompt_attachment_manager = getattr(self, "prompt_attachment_manager", None)
        make_window_mutator = getattr(prompt_attachment_manager, "make_window_mutator", None)
        if callable(make_window_mutator):
            session_id = (
                ctx.session.get_session_id()
                if ctx.session is not None
                else ctx.context.session_id()
            )
            agent_id = ctx.session.get_agent_id() if isinstance(ctx.session, Session) else None
            if not agent_id:
                agent_id = getattr(getattr(ctx.agent, "card", None), "id", None)
            window_mutators.append(make_window_mutator(session_id, agent_id=agent_id or None))
        if window_mutators:
            context_window_kwargs["window_mutators"] = window_mutators

        return context_window_kwargs

    async def _compose_prompt_sections(self, ctx: AgentCallbackContext) -> PromptComposeOutput | None:
        """Trigger prompt composition at the final post-rail render boundary."""
        from openjiuwen.core.events import Event, SessionContext
        from openjiuwen.core.runner import Runner

        bus = Runner.get_extension_bus()
        session = ctx.session
        if bus is None or not isinstance(session, Session):
            return None

        from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime

        session_context = SessionContext(
            session.get_session_id(),
            agent_id=session.get_agent_id() or None,
        )
        bound_agent = get_agent_runtime().get(session_context.session_id, agent_id=session_context.agent_id)
        if bound_agent is None or not callable(getattr(bound_agent, "compose_prompt_sections", None)):
            # Standalone ReActAgent callers can publish the Bus for unrelated
            # events without having a DeepAgent composition owner.
            return None
        if getattr(bound_agent, "react_agent", None) is not self:
            # The resolved composition owner must be this very agent: an
            # explicit id can still alias another member (duplicate card ids),
            # while a session-only lookup can select another owner.
            return None

        prompt_mode = getattr(self.prompt_builder, "mode", None)
        compose_input = PromptComposeInput(
            model=str(self._config.model_name or ""),
            prompt_model=None,
            surfaces=(),
            tools=tuple(
                str(getattr(tool, "name", ""))
                for tool in (getattr(ctx.inputs, "tools", None) or ())
                if str(getattr(tool, "name", ""))
            ),
            output_style=None,
            traits=(),
            detail={
                "language": str(getattr(self.prompt_builder, "language", "")),
                "prompt_mode": getattr(prompt_mode, "value", prompt_mode),
            },
        )
        output = await bus.trigger(
            Event(PROMPT_COMPOSE, compose_input),
            session_context,
        )
        if not isinstance(output, PromptComposeOutput):
            raise_error(StatusCode.EVENTS_PAYLOAD_INVALID, reason="prompt.compose returned an invalid output")
        return output

    def _context_usage_prompt_sections(
        self,
        composed: tuple[PromptSectionSpec, ...] | None = None,
    ) -> list[tuple[ContextCategory, str, str]]:
        """Return builder sections using the four-category product taxonomy."""
        sections: list[tuple[ContextCategory, str, str]] = []
        if composed is not None:
            return [
                (self._context_usage_section_category(item, item.id), item.text, item.carrier)
                for item in composed if item.text and item.text.strip()
            ]
        get_sections_for_build = getattr(self.prompt_builder, "_get_sections_for_build", None)
        prompt_sections = (
            get_sections_for_build()
            if callable(get_sections_for_build)
            else self.prompt_builder.get_all_sections().values()
        )
        for section in prompt_sections:
            name = getattr(section, "name", "")
            content = section.render(self.prompt_builder.language)
            if not content.strip():
                continue
            category = self._context_usage_section_category(section, name)
            sections.append((category, content, str(getattr(section, "carrier", "system_message"))))
        return sections

    @staticmethod
    def _context_usage_section_category(section: Any, name: Any) -> ContextCategory:
        """Map a prompt section to context-usage.v1 parts.

        Prefer an explicit ``section.category``. When unset (legacy
        ``PromptSection``), treat names containing ``skill`` as the skills
        catalog bucket so SkillUseRail's ``skills`` section is not folded
        into ``system_prompt``.
        """
        raw_category = getattr(section, "category", None)
        raw_category = getattr(raw_category, "value", raw_category)
        name_lower = str(name or "").lower()
        if raw_category:
            try:
                return ContextCategory(raw_category)
            except ValueError:
                pass
        if "skill" in name_lower:
            return ContextCategory.SKILLS
        return ContextCategory.SYSTEM_PROMPT

    @staticmethod
    def _call_usage_identifier(target: Any, *method_names: str) -> str | None:
        """Read an optional identifier from a session/context duck type."""
        if target is None:
            return None
        for method_name in method_names:
            getter = getattr(target, method_name, None)
            if not callable(getter):
                continue
            try:
                value = getter()
            except Exception:  # telemetry must not affect model execution
                continue
            if value is not None:
                identifier = str(value).strip()
                if identifier:
                    return identifier
        return None

    @classmethod
    def _usage_session_id(cls, ctx: AgentCallbackContext) -> str:
        """Resolve a session id across supported session/context implementations."""
        session_id = cls._call_usage_identifier(ctx.session, "get_session_id", "session_id")
        if session_id:
            return session_id
        context_id = cls._call_usage_identifier(ctx.context, "session_id")
        return context_id or "default"

    @classmethod
    def _usage_context_id(cls, context: Any, fallback: str) -> str:
        """Resolve a context id with a session-id fallback for lightweight contexts."""
        return cls._call_usage_identifier(context, "context_id", "session_id") or fallback

    def _context_usage_attribution(
        self,
        ctx: AgentCallbackContext,
        session: Session,
    ) -> dict[str, Any]:
        """Resolve owner and invocation metadata for one model-call report.

        The resolver is deliberately capability-based.  Core ``Session``
        exposes cache identity and team sessions add source metadata, while a
        plain standalone session still produces a complete single-agent
        attribution without importing team or subagent packages.
        """
        usage_metadata_getter = getattr(session, "get_context_usage_metadata", None)
        session_usage_metadata = (
            usage_metadata_getter()
            if callable(usage_metadata_getter)
            else dict(getattr(session, "_context_usage_metadata", {}) or {})
        )
        values = {
            **dict(session_usage_metadata or {}),
            **dict(getattr(ctx, "context_usage_attribution", {}) or {}),
        }
        source_metadata_getter = getattr(session, "get_source_metadata", None)
        source_metadata = (
            source_metadata_getter()
            if callable(source_metadata_getter)
            else dict(getattr(session, "_source_metadata", {}) or {})
        )
        build_context = getattr(self, "_usage_build_context", None)
        agent_id = (
            values.get("agent_id")
            or getattr(self, "_usage_agent_id", None)
            or getattr(self.card, "id", None)
            or getattr(self.card, "name", None)
        )
        team_id = (
            values.get("team_id")
            or source_metadata.get("source_team_id")
            or getattr(session, "get_team_id", lambda: None)()
        )
        member_name = values.get("member_name") or source_metadata.get("source_member_name")
        if not member_name and build_context is not None:
            member_name = getattr(build_context, "member_name", None)
        if not member_name:
            member_name = getattr(self, "member_name", None)

        execution_session_id = self._usage_session_id(ctx)
        parent_session_id_getter = getattr(session, "get_parent_session_id", None)
        parent_session_id = values.get("parent_session_id") or (
            parent_session_id_getter() if callable(parent_session_id_getter) else None
        )
        if not parent_session_id:
            get_env = getattr(session, "get_env", None)
            if callable(get_env):
                parent_session_id = get_env(KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV)
        product_session_id = values.get("product_session_id") or parent_session_id or execution_session_id

        cache_identity = values.get("cache_identity")
        parent_cache_identity = values.get("parent_cache_identity")
        identity_getter = getattr(session, "get_cache_identity", None)
        if callable(identity_getter):
            try:
                identity = identity_getter()
                cache_identity = cache_identity or getattr(identity, "cache_id", None)
                parent_cache_identity = parent_cache_identity or getattr(identity, "parent_cache_id", None)
            except Exception:  # pragma: no cover - defensive for third-party sessions
                logger.debug("Failed to resolve session cache identity for usage telemetry", exc_info=True)

        context_id = self._usage_context_id(ctx.context, execution_session_id)
        context_owner_id = values.get("context_owner_id")
        if not context_owner_id:
            owner_parts = [team_id, member_name or agent_id or "agent", execution_session_id, context_id]
            context_owner_id = "|".join(str(part) for part in owner_parts if part)

        agent_path = list(values.get("agent_path") or [])
        if not agent_path:
            agent_path = [str(member_name or agent_id or "agent")]
        return {
            **values,
            "product_session_id": str(product_session_id),
            "execution_session_id": execution_session_id,
            "context_owner_id": context_owner_id,
            "agent_id": agent_id,
            "team_id": team_id,
            "member_name": member_name,
            "agent_path": agent_path,
            "depth": int(values.get("depth") or max(len(agent_path) - 1, 0)),
            "cache_identity": cache_identity or execution_session_id,
            "parent_cache_identity": parent_cache_identity or product_session_id,
            "cache_mode": values.get("cache_mode") or "provider",
            "cache_scope": values.get("cache_scope") or "session",
        }

    def _begin_context_usage_request(self, ctx: AgentCallbackContext) -> tuple[str, int]:
        """Create the identity for one actual provider request.

        The usage event is emitted after the provider returns, but request IDs
        must be allocated before the call so debug records, retries, and the
        post-call event all refer to the same request.  Calling this once at
        the start of ``_railed_model_call`` also makes a recovery retry a new
        request instead of reusing the failed attempt's sequence.
        """
        session = ctx.session
        if session is None:
            return "", 0
        request_id = uuid.uuid4().hex
        session_id = self._usage_session_id(ctx)
        sequence = self._context_usage_sequences.get(session_id, 0)
        self._context_usage_sequences[session_id] = sequence + 1
        ctx.context_usage_request_id = request_id
        ctx.context_usage_sequence = sequence
        if isinstance(ctx.inputs, ModelCallInputs):
            ctx.inputs.context_usage_request_id = request_id
            ctx.inputs.context_usage_sequence = sequence
        return request_id, sequence

    async def _emit_context_usage(
        self,
        ctx: AgentCallbackContext,
        context_window,
        *,
        phase: str,
        usage_metadata=None,
        emit_stream: bool = True,
        record_session_usage: bool = True,
    ) -> dict[str, Any] | None:
        """Send a context usage snapshot without affecting model execution."""
        session = ctx.session
        if emit_stream and (session is None or not hasattr(session, "write_stream")):
            return

        context_config = self._config.context_engine_config
        model_name = str(getattr(context_config, "model_name", None) or self._config.model_name or "")
        model_provider = str(
            getattr(context_config, "model_provider", None)
            or self._resolve_context_engine_model_provider(self._config)
            or ""
        )

        if phase == "pre_call":
            # Kept for callers that used the old helper directly.  The
            # built-in model-call path no longer emits this phase.
            request_id, sequence = self._begin_context_usage_request(ctx)
        elif ctx.context_usage_request_id:
            request_id = ctx.context_usage_request_id
            sequence = int(ctx.context_usage_sequence or 0)
        else:
            # Compatibility for integrations calling the post helper without
            # the new explicit begin step.
            request_id, sequence = self._begin_context_usage_request(ctx)

        attribution = self._context_usage_attribution(ctx, session)
        ctx.context_usage_attribution.clear()
        ctx.context_usage_attribution.update(attribution)
        if isinstance(ctx.inputs, ModelCallInputs):
            ctx.inputs.context_usage_request_id = request_id
            ctx.inputs.context_usage_sequence = sequence
            ctx.inputs.context_usage_attribution = dict(attribution)

        report = ctx.context_usage_report
        if report is None and isinstance(ctx.inputs, ModelCallInputs):
            report = ctx.inputs.context_usage_report
        if report is None:
            build_report = getattr(ctx.context, "build_context_usage_report", None)
            if callable(build_report):
                try:
                    report = build_report(
                        context_window,
                        system_prompt_sections=tuple(
                            self._context_usage_prompt_sections(ctx.extra.get("_prompt_compose_sections"))
                        ),
                        model=model_name,
                        provider=model_provider or None,
                        deployment=str(self._config.api_base or "") or None,
                        attribution=attribution,
                    )
                    ctx.context_usage_report = report
                    if isinstance(ctx.inputs, ModelCallInputs):
                        ctx.inputs.context_usage_report = report
                except Exception:
                    logger.debug("Failed to build request-local context usage report", exc_info=True)

        try:
            request_usage = request_usage_from_metadata(usage_metadata)
            session_id = self._usage_session_id(ctx)
            scope_key = CacheAggregationKey(
                session_id=session_id,
                provider=model_provider,
                model=model_name,
                deployment=str(self._config.api_base or ""),
                product_session_id=attribution.get("product_session_id"),
                execution_session_id=attribution.get("execution_session_id"),
                cache_identity=attribution.get("cache_identity"),
                parent_cache_identity=attribution.get("parent_cache_identity"),
                team_id=attribution.get("team_id"),
                agent_id=attribution.get("agent_id"),
                member_name=attribution.get("member_name"),
                cache_mode=attribution.get("cache_mode") or "provider",
                cache_scope=attribution.get("cache_scope") or "session",
            )
            if phase == "post_call" and record_session_usage:
                session_usage = self._context_usage_aggregator.record(
                    request_id=request_id,
                    scope_key=scope_key,
                    usage=request_usage,
                )
            else:
                # A pre-call event also carries the aggregate from completed calls
                # in this scope, so the value means "session to date" at every
                # emission point rather than only on post-call events.  An
                # out-of-band compact event likewise observes the aggregate but
                # must not add a synthetic model call.
                session_usage = self._context_usage_aggregator.snapshot(scope_key)

            token_counter = ctx.context.token_counter()
            if token_counter is None:
                from openjiuwen.core.context_engine.token.string_length_counter import (
                    StringLengthCounter,
                )

                token_counter = StringLengthCounter(
                    model=model_name,
                    fallback_reason="counter_unavailable",
                )
            analyzer = ContextUsageAnalyzer(
                token_counter,
                model=model_name,
                context_window_limit=ctx.context.context_window_tokens(),
            )
            kv_cache = {
                "request": (
                    request_usage.model_dump(mode="json")
                    if phase == "post_call"
                    else {
                        "status": "not_reported",
                        "source": (
                            "manual_context_operation" if phase == "post_compact" else "awaiting_provider_response"
                        ),
                    }
                ),
                "session": session_usage.model_dump(mode="json") if session_usage is not None else {},
                "measurement_cache": getattr(report, "measurement_cache", {}) if report is not None else {},
                "context_changes": getattr(report, "context_changes", {}) if report is not None else {},
                "management": {},
                "diagnostics": {"status": "not_collected"},
            }
            event_session_id = attribution.get("product_session_id") or session_id
            if report is not None:
                snapshot = analyzer.analyze_from_report(
                    report,
                    request_id=request_id,
                    session_id=event_session_id,
                    phase=phase,
                    provider=model_provider or None,
                    agent_id=attribution.get("agent_id") or getattr(self.card, "id", None),
                    sequence=sequence,
                    provider_input_tokens=request_usage.input_tokens if phase == "post_call" else None,
                    kv_cache=kv_cache,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=attribution,
                )
            else:
                snapshot = analyzer.analyze(
                    context_window,
                    request_id=request_id,
                    session_id=event_session_id,
                    phase=phase,
                    provider=model_provider or None,
                    agent_id=attribution.get("agent_id") or getattr(self.card, "id", None),
                    sequence=sequence,
                    provider_input_tokens=request_usage.input_tokens if phase == "post_call" else None,
                    system_prompt_sections=tuple(
                        self._context_usage_prompt_sections(ctx.extra.get("_prompt_compose_sections"))
                    ),
                    kv_cache=kv_cache,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=attribution,
                )
            snapshot_payload = snapshot.model_dump(mode="json")
            if emit_stream:
                await session.write_stream(
                    OutputSchema(
                        type="context.usage",
                        index=sequence,
                        payload=snapshot_payload,
                    )
                )
                # Swarm's compatibility rail can emit a legacy snapshot for older
                # core versions.  Mark the callback context after the complete
                # core event is actually accepted by the session writer so that
                # the compatibility rail never adds a second event.
                ctx.extra["_context_usage_event_emitted"] = True
            return snapshot_payload
        except Exception as exc:  # telemetry must never fail an LLM call
            logger.warning("Failed to emit context usage snapshot: %s", exc)
            return None

    async def build_context_usage_snapshot(
        self,
        context: ModelContext,
        *,
        session: Session | None = None,
        tools: Optional[List[ToolInfo]] = None,
        request_id: str | None = None,
        phase: str = "post_compact",
        attribution: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Build a local usage snapshot for an out-of-band context operation.

        Manual context operations, such as a standalone ``/compact`` command,
        run outside the normal model-call callback chain and therefore have no
        provider ``usage_metadata``.  The returned ``post_compact`` event is
        based on local measurement/estimation and is not an authoritative
        provider token count.  The caller decides how to transport and persist
        it.
        """
        if context is None:
            return None

        if session is None:
            get_session_ref = getattr(context, "get_session_ref", None)
            if callable(get_session_ref):
                session = get_session_ref()

        if tools is None:
            if self._last_model_tools is not None:
                tools = list(self._last_model_tools)
            else:
                try:
                    tools = list(await self.ability_manager.list_tool_info() or [])
                except Exception:  # usage telemetry must not block the caller
                    logger.debug("Failed to collect tools for context usage snapshot", exc_info=True)
                    tools = []

        ctx = AgentCallbackContext(
            agent=self,
            inputs=ModelCallInputs(
                messages=[],
                tools=list(tools or []),
                model_context=context,
            ),
            session=session,
            context=context,
        )
        if isinstance(attribution, dict):
            ctx.context_usage_attribution.update(attribution)

        usage_prompt_sections = tuple(self._context_usage_prompt_sections())
        final_system = [SystemMessage(content=self.prompt_builder.build())]
        sync_attachments = getattr(self, "_sync_prompt_attachments", None)
        if callable(sync_attachments):
            await sync_attachments(ctx, context)

        context_window = await context.get_context_window(
            **self._build_context_window_kwargs(ctx, final_system)
        )
        ctx.inputs.messages = context_window.get_messages()
        ctx.inputs.tools = context_window.get_tools()

        if isinstance(request_id, str) and request_id.strip():
            # Allocate the monotonic sequence through the normal request path,
            # then replace only the identifier with the command's request id.
            self._begin_context_usage_request(ctx)
            ctx.context_usage_request_id = request_id.strip()
            ctx.inputs.context_usage_request_id = request_id.strip()

        usage_attribution = self._context_usage_attribution(ctx, session)
        ctx.context_usage_attribution.clear()
        ctx.context_usage_attribution.update(usage_attribution)
        build_report = getattr(context, "build_context_usage_report", None)
        if callable(build_report):
            try:
                context_config = self._config.context_engine_config
                model_name = str(
                    getattr(context_config, "model_name", None) or self._config.model_name or ""
                )
                model_provider = str(
                    getattr(context_config, "model_provider", None)
                    or self._resolve_context_engine_model_provider(self._config)
                    or ""
                )
                ctx.context_usage_report = build_report(
                    context_window,
                    system_prompt_sections=usage_prompt_sections,
                    model=model_name,
                    provider=model_provider or None,
                    deployment=str(self._config.api_base or "") or None,
                    attribution=usage_attribution,
                )
                ctx.inputs.context_usage_report = ctx.context_usage_report
                ctx.inputs.context_usage_attribution = dict(usage_attribution)
            except NotImplementedError:
                logger.debug("ModelContext does not provide a context usage report")
            except Exception:
                logger.warning(
                    "Failed to build manual context usage report; using compatibility analyzer path",
                    exc_info=True,
                )

        return await self._emit_context_usage(
            ctx,
            context_window,
            phase=phase,
            emit_stream=False,
            record_session_usage=False,
        )

    @rail(
        before=AgentCallbackEvent.BEFORE_MODEL_CALL,
        after=AgentCallbackEvent.AFTER_MODEL_CALL,
        on_exception=AgentCallbackEvent.ON_MODEL_EXCEPTION,
    )
    async def _railed_model_call(self, ctx: AgentCallbackContext) -> AssistantMessage:
        """Execute LLM call with @rail before/after/on_exception hooks.

        All BEFORE_MODEL_CALL rails have run at this point and may have
        added/removed sections on self.prompt_builder. build() is called
        once here so ContextProcessor receives the accurate final token
        budget.

        ctx.inputs.messages and ctx.inputs.tools are updated after
        get_context_window so after_model_call hooks can inspect what was
        actually sent to the LLM.

        Uses llm.stream() when ctx.extra["_streaming"] is True,
        falls back to llm.invoke() otherwise.
        """
        self._begin_context_usage_request(ctx)
        emit_timing(
            "before_model_call_done", ctx=ctx, agent_id=self.card.id,
            retry_attempt=ctx.retry_attempt, context_usage_request_id=ctx.context_usage_request_id,
        )
        # --- Finalize system message and context window (post-rails) ---
        composition = await self._compose_prompt_sections(ctx)
        if composition is None:
            ctx.extra.pop("_prompt_compose_sections", None)
            prompt = self.prompt_builder.build()
        else:
            ctx.extra["_prompt_compose_sections"] = composition.sections
            prompt = "\n\n".join(item.text for item in composition.sections if item.text and item.text.strip())
        final_system = [SystemMessage(content=prompt)]
        llm = self._get_llm()
        kv_runtime = self._kv_cache_model_call_hook.resolve_runtime(
            llm,
            self._config.kv_cache_affinity_config,
        )

        context_window = await ctx.context.get_context_window(
            **self._build_context_window_kwargs(
                ctx,
                final_system,
            )
        )
        # Update ctx.inputs: after_model_call hooks inspect these to see
        # what was actually sent. (LLM call uses them too, but could
        # equally pass context_window.get_*() directly.)
        ctx.inputs.messages = context_window.get_messages()
        ctx.inputs.tools = context_window.get_tools()
        ctx.inputs.messages = self._apply_image_input_policy(ctx.inputs.messages)
        # Abort placeholders keep the context valid for the provider but are not
        # answers. Rewrite them to neutral text so a resumed turn cannot quote the
        # raw error marker back to the user. Runs after every rail has had its say
        # and before the request is logged, so logs match what the model sees.
        ctx.inputs.messages = self._neutralize_abort_markers(ctx.inputs.messages)
        self._last_model_tools = list(ctx.inputs.tools or [])

        log_llm_request(logger, ctx.inputs.messages, ctx.inputs.tools)
        # --- End context window finalization ---

        session = ctx.session
        session_id, parent_session_id = self._kv_cache_model_call_hook.resolve_lineage(
            kv_runtime,
            session,
            ctx.context.session_id(),
        )
        image_input_present = self._messages_contain_image_input(ctx.inputs.messages)

        await self._kv_cache_model_call_hook.handle_context_window_change(
            runtime=kv_runtime,
            llm=llm,
            context=ctx.context,
            context_window=context_window,
            session_id=session_id,
            parent_session_id=parent_session_id,
            model_name=self._config.model_name,
        )
        extra_kwargs = self._kv_cache_model_call_hook.build_invoke_kwargs(
            runtime=kv_runtime,
            llm=llm,
            session=session,
            session_id=session_id,
            parent_session_id=parent_session_id,
        )

        if self._config.llm_return_token_ids:
            extra_kwargs["return_token_ids"] = True

        if self._config.llm_logprobs:
            extra_kwargs["logprobs"] = True
            extra_kwargs["top_logprobs"] = self._config.llm_top_logprobs

        # Optional per-call overrides from BEFORE_MODEL_CALL rails
        # (e.g. thinking/extra_body). Pop once per iteration; no-op if absent.
        # Core never depends on upstream products — unknown/malformed payloads
        # are ignored so swarm-less / old-rail deployments keep working.
        extra_kwargs = self._apply_llm_call_kwargs(ctx, extra_kwargs)

        _max_tokens_override = ctx.extra.get("_max_tokens_override")
        if _max_tokens_override is not None:
            extra_kwargs["max_tokens"] = _max_tokens_override

        # Observability: report registry abilities callable this round that the
        # request's ``tools`` param does not declare (prompt-guided MCP
        # connector tools / tools_search-invoke_tool flows). Callback-only
        # kwarg; every model client filters it out of the provider request.
        try:
            extra_kwargs["_dynamic_tool_names"] = self.ability_manager.list_undeclared_tool_names(
                ctx.inputs.tools,
            )
        except Exception:
            logger.debug("Failed to collect undeclared registry tool names", exc_info=True)

        if not ctx.extra.get("_streaming"):
            try:
                ai_message = await llm.invoke(
                    model=self._config.model_name,
                    messages=ctx.inputs.messages,
                    tools=ctx.inputs.tools or None,
                    **extra_kwargs,
                )
            except Exception as exc:
                if image_input_present and self._is_image_input_unsupported_error(exc):
                    ai_message = self._build_image_input_unsupported_message()
                else:
                    raise
            ctx.inputs.response = ai_message
            await self._emit_context_usage(
                ctx,
                context_window,
                phase="post_call",
                usage_metadata=getattr(ai_message, "usage_metadata", None),
            )
            return ai_message

        # Streaming path: accumulate chunks via __add__, write to session in real-time
        accumulated_chunk = None
        chunk_index = 0
        call_start_time = time.monotonic()
        call_first_token_time = None
        call_last_token_time = None
        call_chunk_count = 0
        last_contentful_at = call_start_time
        last_progress_at = call_start_time
        try:
            async for chunk in llm.stream(
                    model=self._config.model_name,
                    messages=ctx.inputs.messages,
                    tools=ctx.inputs.tools or None,
                    **extra_kwargs,
            ):
                if accumulated_chunk is None:
                    accumulated_chunk = chunk
                else:
                    accumulated_chunk = accumulated_chunk + chunk

                if call_first_token_time is None:
                    call_first_token_time = time.monotonic()
                call_last_token_time = time.monotonic()
                call_chunk_count += 1

                inspectors = ctx.extra.get("_stream_chunk_inspectors") or []
                if isinstance(inspectors, dict):
                    inspectors = inspectors.values()
                for inspector in list(inspectors):
                    if not callable(inspector):
                        continue
                    inspect_result = inspector(ctx, chunk)
                    if asyncio.iscoroutine(inspect_result):
                        await inspect_result

                now = time.monotonic()
                if chunk.reasoning_content or chunk.content:
                    last_contentful_at = now
                if chunk.reasoning_content:
                    await session.write_stream(OutputSchema(
                        type="llm_reasoning",
                        index=chunk_index,
                        payload={"content": chunk.reasoning_content, "result_type": "answer"},
                    ))
                    chunk_index += 1
                if chunk.content:
                    await session.write_stream(OutputSchema(
                        type="llm_output",
                        index=chunk_index,
                        payload={"content": chunk.content, "result_type": "answer"},
                    ))
                    chunk_index += 1
                elif not (chunk.reasoning_content or chunk.content):
                    # tool_calls-only chunk (or empty): maybe emit throttled
                    # progress heartbeat so relay's stall watchdog sees life.
                    progress = _maybe_toolcall_progress_output(
                        last_contentful_at=last_contentful_at,
                        last_progress_at=last_progress_at,
                        now=now,
                        chunk_count=call_chunk_count,
                        index=chunk_index,
                    )
                    if progress is not None:
                        await session.write_stream(progress)
                        chunk_index += 1
                        last_progress_at = now
        except Exception as exc:
            if image_input_present and self._is_image_input_unsupported_error(exc):
                ai_message = self._build_image_input_unsupported_message()
                ctx.inputs.response = ai_message
                await session.write_stream(OutputSchema(
                    type="llm_output",
                    index=chunk_index,
                    payload={"content": ai_message.content, "result_type": "answer"},
                ))
                # Match non-streaming invoke: emit window snapshot even on early return.
                await self._emit_context_usage(
                    ctx,
                    context_window,
                    phase="post_call",
                    usage_metadata=getattr(ai_message, "usage_metadata", None),
                )
                return ai_message
            # Generic soft-stop (control-flow termination): keep partial for steering.
            # Raised by reliability/other rails; core only knows the type + optional
            # details.soft_stop_needs_continue (bounded continue on empty partial).
            if isinstance(exc, Termination):
                ai_message = self._assistant_message_from_chunk(accumulated_chunk)
                _truncate_soft_stop_tail(ai_message, exc)
                ctx.inputs.response = ai_message
                if _termination_requests_soft_stop_continue(exc):
                    ctx.extra[SOFT_STOP_NEEDS_CONTINUE_KEY] = True
                # Soft-stop still ends this model call; emit so legacy rails do not
                # treat a missing v1 frame as "never sent".
                await self._emit_context_usage(
                    ctx,
                    context_window,
                    phase="post_call",
                    usage_metadata=getattr(ai_message, "usage_metadata", None),
                )
                return ai_message
            raise

        ai_message = self._assistant_message_from_chunk(accumulated_chunk)
        ctx.inputs.response = ai_message
        if ai_message.usage_metadata:

            perf_metrics = {}
            call_latency = (time.monotonic() - call_start_time) * 1000
            perf_metrics["total_latency_ms"] = round(call_latency, 2)
            if call_first_token_time is not None:
                perf_metrics["ttft_ms"] = round((call_first_token_time - call_start_time) * 1000, 2)
            output_tokens = ai_message.usage_metadata.output_tokens
            if call_first_token_time is not None and call_last_token_time is not None and output_tokens > 1:
                perf_metrics["tpot_ms"] = round(
                    (call_last_token_time - call_first_token_time) / (output_tokens - 1) * 1000, 2
                )
                emit_timing(
                    "llm_tpot", ctx=ctx, agent_id=self.card.id,
                    context_usage_request_id=ctx.context_usage_request_id, tpot_ms=perf_metrics["tpot_ms"],
                    output_tokens=output_tokens,
                )

            await session.write_stream(OutputSchema(
                type="llm_usage",
                index=0,
                payload={
                    "usage_metadata": ai_message.usage_metadata.model_dump(),
                    "result_type": "answer",
                    **perf_metrics,
                },
            ))
        await self._emit_context_usage(
            ctx,
            context_window,
            phase="post_call",
            usage_metadata=getattr(ai_message, "usage_metadata", None),
        )
        return ai_message

    @staticmethod
    def _messages_contain_image_input(messages: Optional[List[Any]]) -> bool:
        if not messages:
            return False

        for message in messages:
            content = getattr(message, "content", None)
            if isinstance(message, dict):
                content = message.get("content")
            if ReActAgent._json_like_contains_image_input(content):
                return True
        return False

    @staticmethod
    def _json_like_contains_image_input(
            value: Any,
            depth: int = 0,
    ) -> bool:
        if depth > _IMAGE_INPUT_SCAN_MAX_DEPTH:
            return False

        if isinstance(value, dict):
            value_type = value.get("type")
            if value_type in ("image", "image_url", "input_image"):
                return True
            if "image_url" in value or "image" in value or "input_image" in value:
                return True
            for child in value.values():
                if ReActAgent._json_like_contains_image_input(child, depth + 1):
                    return True
            return False

        if isinstance(value, (list, tuple)):
            for child in value:
                if ReActAgent._json_like_contains_image_input(child, depth + 1):
                    return True
            return False

        return False

    @staticmethod
    def _iter_exception_error_values(value: Any, depth: int = 0) -> Iterable[str]:
        if depth > _IMAGE_INPUT_SCAN_MAX_DEPTH or value is None:
            return

        if isinstance(value, str):
            yield value
            return

        if isinstance(value, (int, float)):
            yield str(value)
            return

        if isinstance(value, dict):
            for child in value.values():
                yield from ReActAgent._iter_exception_error_values(child, depth + 1)
            return

        if isinstance(value, (list, tuple)):
            for child in value:
                yield from ReActAgent._iter_exception_error_values(child, depth + 1)
            return

    @staticmethod
    def _extract_exception_error_values(exc: Exception) -> List[str]:
        values = [str(exc)]

        for attr in ("code", "status_code", "message", "body"):
            attr_value = getattr(exc, attr, None)
            values.extend(ReActAgent._iter_exception_error_values(attr_value))

        response = getattr(exc, "response", None)
        if response is not None:
            values.extend(
                ReActAgent._iter_exception_error_values(
                    getattr(response, "status_code", None)
                )
            )
            json_fn = getattr(response, "json", None)
            if callable(json_fn):
                try:
                    values.extend(ReActAgent._iter_exception_error_values(json_fn()))
                except (TypeError, ValueError):
                    pass
            text = getattr(response, "text", None)
            values.extend(ReActAgent._iter_exception_error_values(text))

        return values

    @staticmethod
    def _is_image_input_unsupported_error(exc: Exception) -> bool:
        values = ReActAgent._extract_exception_error_values(exc)
        lowered_values = [value.lower() for value in values if value]
        for value in lowered_values:
            normalized = value.replace("-", "_").replace(" ", "_")
            for code in _IMAGE_INPUT_UNSUPPORTED_ERROR_CODES:
                if normalized == code or normalized.endswith(f"_{code}"):
                    return True

        text = "\n".join(lowered_values)
        for pattern in _IMAGE_INPUT_UNSUPPORTED_ERROR_PATTERNS:
            if pattern in text:
                return True

        return False

    @staticmethod
    def _build_image_input_unsupported_message() -> AssistantMessage:
        return AssistantMessage(
            content=(
                "当前主模型或模型服务端点不支持图片输入，因此无法直接读取这张图片的内容。"
                "请切换到支持视觉输入的主模型，或配置专用视觉模型工具后再读取图片。"
            ),
            tool_calls=[],
        )

    def _resolve_image_input_supported(self) -> Optional[bool]:
        """Resolve whether the current model accepts native image input.

        ``None`` means undetermined: the send path then leaves image blocks
        untouched so an image-capable model is never stripped by accident.
        """
        resolver = getattr(self._config, "image_input_supported_resolver", None)
        if resolver is None:
            return None
        try:
            resolved = resolver()
        except Exception as exc:  # pragma: no cover - defensive resolver guard
            logger.debug("image input supported resolver failed: %s", exc)
            return None
        if resolved is None:
            return None
        return bool(resolved)

    @staticmethod
    def _content_block_is_image(block: Any) -> bool:
        """Whether one content block carries an image in any accepted wire shape.

        Keep the accepted types aligned with
        :data:`openjiuwen.core.context_engine.token.image_tokens._IMAGE_BLOCK_TYPES`:
        a block this helper misses is also missed by stripping, by the count/byte
        budget and by the visual token estimator.
        """
        if not isinstance(block, dict):
            return False
        if block.get("type") in ("image", "image_url", "input_image"):
            return True
        return isinstance(block.get("image_url"), dict) or isinstance(
            block.get("input_image"), (dict, str)
        )

    @staticmethod
    def _image_block_byte_size(block: Any) -> int:
        """Approximate decoded byte size of the image payload carried by *block*.

        Covers the inline shapes this repo forwards: an OpenAI-style
        ``image_url`` data URL (also used by ``input_image``) and an
        Anthropic-style ``source`` holding ``base64`` data. Remote references
        carry no payload and count as zero bytes.
        """
        if not isinstance(block, dict):
            return 0
        image_url = block.get("image_url")
        if image_url is None:
            image_url = block.get("input_image")
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        payload = ""
        if isinstance(url, str) and url.startswith("data:"):
            _, _, payload = url.partition("base64,")
        if not payload:
            source = block.get("source")
            if isinstance(source, dict) and isinstance(source.get("data"), str):
                payload = source["data"]
        if not payload:
            return 0
        return (len(payload) * 3) // 4

    def _apply_image_input_policy(self, messages: List[Any]) -> List[Any]:
        """Apply image support + budget policy to the outgoing message list.

        When the current model is known to reject image input, image blocks are
        stripped from a copy so the request stays text-only while history keeps
        its base64. Otherwise, oldest images are evicted (converted to text) from
        a copy when the request exceeds its per-request image budget; history
        again keeps its base64.
        """
        if not messages:
            return messages
        if self._resolve_image_input_supported() is False:
            return self._strip_image_blocks(messages)
        return self._evict_images_over_budget(messages)

    @classmethod
    def _strip_image_blocks(cls, messages: List[Any]) -> List[Any]:
        """Return a copy of *messages* with image blocks replaced by text."""
        stripped: List[Any] = []
        for message in messages:
            content = getattr(message, "content", None)
            if isinstance(message, dict):
                content = message.get("content")
            if not isinstance(content, list):
                stripped.append(message)
                continue
            new_content = []
            for block in content:
                if cls._content_block_is_image(block):
                    new_content.append({
                        "type": "text",
                        "text": "[image omitted: current model does not support image input]",
                    })
                else:
                    new_content.append(block)
            stripped.append(cls._message_with_content(message, new_content))
        return stripped

    @staticmethod
    def _message_with_content(message: Any, content: Any) -> Any:
        if isinstance(message, dict):
            clone = dict(message)
            clone["content"] = content
            return clone
        model_copy = getattr(message, "model_copy", None)
        if callable(model_copy):
            return model_copy(update={"content": content})
        clone = copy.copy(message)
        clone.content = content
        return clone

    def _evict_images_over_budget(self, messages: List[Any]) -> List[Any]:
        """Return a copy of *messages* with the oldest images replaced by text.

        Only the request copy is rewritten; like :meth:`_strip_image_blocks` the
        stored history keeps its base64, so a later round can still re-admit the
        image when the budget allows and a sharper render stays reproducible.

        Eviction is opt-in: when no budget is configured (both config fields are
        ``None``), *messages* is returned unchanged.
        """
        max_bytes = getattr(self._config, "max_image_bytes_per_request", None)
        max_images = getattr(self._config, "max_images_per_request", None)
        if max_bytes is None and max_images is None:
            return messages

        image_slots: List[Tuple[int, int, int]] = []
        total_bytes = 0
        for message_index, message in enumerate(messages):
            content = getattr(message, "content", None)
            if isinstance(message, dict):
                content = message.get("content")
            if not isinstance(content, list):
                continue
            for block_index, block in enumerate(content):
                if self._content_block_is_image(block):
                    block_bytes = self._image_block_byte_size(block)
                    image_slots.append((message_index, block_index, block_bytes))
                    total_bytes += block_bytes

        evicted: Dict[int, set] = {}
        removed_bytes = 0
        for offset, (message_index, block_index, block_bytes) in enumerate(image_slots):
            remaining_images = len(image_slots) - offset
            remaining_bytes = total_bytes - removed_bytes
            within_images = max_images is None or remaining_images <= max_images
            within_bytes = max_bytes is None or remaining_bytes <= max_bytes
            if within_images and within_bytes:
                break
            removed_bytes += block_bytes
            evicted.setdefault(message_index, set()).add(block_index)

        if not evicted:
            return messages

        rebuilt: List[Any] = []
        for message_index, message in enumerate(messages):
            block_indexes = evicted.get(message_index)
            content = getattr(message, "content", None)
            if isinstance(message, dict):
                content = message.get("content")
            if not block_indexes or not isinstance(content, list):
                rebuilt.append(message)
                continue
            new_content = list(content)
            for block_index in block_indexes:
                new_content[block_index] = {
                    "type": "text",
                    "text": "[image omitted: per-request image budget exceeded]",
                }
            rebuilt.append(self._message_with_content(message, new_content))
        return rebuilt

    @staticmethod
    def _assistant_message_from_chunk(chunk: Any) -> AssistantMessage:
        """Build an AssistantMessage from an accumulated stream chunk (or None)."""
        if chunk is None:
            return AssistantMessage(content="", tool_calls=[])
        return AssistantMessage(
            content=chunk.content or "",
            metadata=chunk.metadata,
            tool_calls=chunk.tool_calls or [],
            usage_metadata=chunk.usage_metadata,
            reasoning_content=chunk.reasoning_content,
            finish_reason=chunk.finish_reason,
            prompt_token_ids=chunk.prompt_token_ids,
            completion_token_ids=chunk.completion_token_ids,
            logprobs=chunk.logprobs,
        )

    # Key consumed once per model call. Rails may write this before invoke/stream;
    # unknown producers are fine — merge is best-effort and never raises.
    _LLM_CALL_KWARGS_KEY = "llm_call_kwargs"
    # Security: only thinking-related request overrides are accepted from rails.
    _ALLOWED_LLM_CALL_KWARG_KEYS = frozenset({"extra_body", "reasoning_effort"})
    _ALLOWED_EXTRA_BODY_KEYS = frozenset(
        {"thinking", "enable_thinking", "reasoning_effort"}
    )

    @staticmethod
    def _deep_merge_dicts(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
        """Shallow-copy merge with recursive merge for nested dict values (e.g. extra_body)."""
        result: Dict[str, Any] = dict(base)
        for key, value in overlay.items():
            existing = result.get(key)
            if isinstance(existing, dict) and isinstance(value, dict):
                result[key] = ReActAgent._deep_merge_dicts(existing, value)
            else:
                result[key] = value
        return result

    @classmethod
    def _filter_llm_call_kwargs(
            cls,
            per_call: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], List[str]]:
        """Whitelist top-level and ``extra_body`` subkeys; drop the rest.

        Allowed top-level: ``extra_body``, ``reasoning_effort``.
        Allowed ``extra_body`` keys: ``thinking``, ``enable_thinking``,
        ``reasoning_effort``.
        """
        filtered: Dict[str, Any] = {}
        dropped: List[str] = []
        for key, value in per_call.items():
            if key not in cls._ALLOWED_LLM_CALL_KWARG_KEYS:
                dropped.append(str(key))
                continue
            if key == "extra_body":
                if not isinstance(value, dict):
                    dropped.append("extra_body")
                    continue
                body: Dict[str, Any] = {}
                for sub_key, sub_val in value.items():
                    if sub_key in cls._ALLOWED_EXTRA_BODY_KEYS:
                        body[sub_key] = sub_val
                    else:
                        dropped.append(f"extra_body.{sub_key}")
                if body:
                    filtered[key] = body
                continue
            filtered[key] = value
        return filtered, dropped

    def _apply_llm_call_kwargs(
            self,
            ctx: AgentCallbackContext,
            extra_kwargs: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Pop and merge ``ctx.extra['llm_call_kwargs']`` into call kwargs.

        Defensive by design:
        - Missing / empty / non-dict payloads are ignored (backward compatible).
        - Only allowlisted keys are merged (thinking-related overrides).
        - Any exception is logged and swallowed so core never breaks when
          only core is upgraded and no rail writes this key.
        """
        try:
            extra = getattr(ctx, "extra", None)
            if not isinstance(extra, dict):
                return extra_kwargs
            per_call = extra.pop(self._LLM_CALL_KWARGS_KEY, None)
            if not isinstance(per_call, dict) or not per_call:
                return extra_kwargs
            safe, dropped = self._filter_llm_call_kwargs(per_call)
            if dropped:
                logger.warning(
                    "[ReActAgent] llm_call_kwargs dropped non-allowlisted keys=%s",
                    dropped,
                )
            if not safe:
                return extra_kwargs
            merged = self._deep_merge_dicts(extra_kwargs, safe)
            logger.debug(
                "[ReActAgent] llm_call_kwargs merged keys=%s",
                sorted(safe.keys()),
            )
            return merged
        except Exception as exc:
            logger.warning(
                "[ReActAgent] llm_call_kwargs merge ignored: %s",
                exc,
            )
            return extra_kwargs

    @staticmethod
    def _render_system_messages(
            system_messages: List,
            inputs: Any,
            *,
            extra_render_fields: Optional[Dict[str, str]] = None,
    ) -> None:
        """Render inputs fields into system message placeholders in-place."""
        from openjiuwen.core.session import InteractiveInput

        render_fields: Dict[str, str] = {}
        if isinstance(inputs, dict):
            render_fields.update({k: v for k, v in inputs.items() if isinstance(v, str)})
        elif not isinstance(inputs, InteractiveInput):
            render_fields["query"] = str(inputs)
        if extra_render_fields:
            render_fields.update({
                key: value for key, value in extra_render_fields.items()
                if isinstance(value, str)
            })
        if not render_fields:
            return
        for msg in system_messages:
            if not isinstance(msg.content, str):
                continue
            try:
                msg.content = PromptTemplate(content=msg.content).format(render_fields).content
            except BaseError as e:
                logger.warning("Failed to render system message placeholder: %s", e)


    @staticmethod
    def _is_browser_tool_name(tool_name: str) -> bool:
        lowered_name = str(tool_name or "").lower()
        return (
            lowered_name.startswith("browser_")
            or "browser_" in lowered_name
            or lowered_name.startswith("mcp_playwright")
        )

    @staticmethod
    def _summarize_tool_args_for_log(tool_name: str, tool_args: Any) -> Any:
        """Redact high-risk tool arguments while keeping generic logs useful."""
        name = str(tool_name or "")
        lowered_name = name.lower()

        def parse_args(value: Any) -> Any:
            if isinstance(value, (dict, list)):
                return value
            if not isinstance(value, str):
                return value
            text = value.strip()
            if not text:
                return value
            try:
                return json.loads(text)
            except (TypeError, ValueError):
                return value

        def redact_text(value: Any) -> Dict[str, Any]:
            text = "" if value is None else str(value)
            return {"redacted": True, "kind": type(value).__name__, "length": len(text)}

        parsed = parse_args(tool_args)

        if lowered_name == "task_tool" and isinstance(parsed, dict):
            task_description = parsed.get("task_description")
            task_text = "" if task_description is None else str(task_description)
            summary: Dict[str, Any] = {
                "kind": "task_tool",
                "keys": sorted(str(key) for key in parsed.keys()),
            }
            if "subagent_type" in parsed:
                summary["subagent_type"] = str(parsed.get("subagent_type") or "")[:120]
            if task_text:
                task_hash = hashlib.sha256(
                    task_text.encode("utf-8", errors="ignore")
                ).hexdigest()[:12]
                summary["task_description"] = {
                    "redacted": True,
                    "length": len(task_text),
                    "sha256_12": task_hash,
                }
            return summary

        is_browser_tool = ReActAgent._is_browser_tool_name(lowered_name)
        if not is_browser_tool:
            return tool_args

        if not isinstance(parsed, dict):
            return {"kind": type(parsed).__name__, "repr_length": len(str(parsed)), "redacted": True}

        if lowered_name == "browser_batch_interact":
            steps = parsed.get("steps") if isinstance(parsed.get("steps"), list) else []
            op_counts: Dict[str, int] = {}
            preview = []
            value_keys = {
                "value", "text", "choose_text", "option_text", "option_label",
                "option_value", "label_value", "option_name", "values",
            }
            target_keys = {
                "selector", "label", "placeholder", "role", "name", "testid",
                "option_selector", "option_role", "year_selector", "month_selector", "day_selector",
            }
            for index, step in enumerate(steps[:10]):
                if not isinstance(step, dict):
                    preview.append({"index": index, "kind": type(step).__name__})
                    continue
                op = str(step.get("op") or "<missing>")
                op_counts[op] = op_counts.get(op, 0) + 1
                keys = {str(key) for key in step.keys()}
                preview.append({
                    "index": index,
                    "op": op[:80],
                    "target_keys": sorted(keys & target_keys),
                    "value_keys_redacted": sorted(keys & value_keys),
                })
            for step in steps[10:]:
                if isinstance(step, dict):
                    op = str(step.get("op") or "<missing>")
                    op_counts[op] = op_counts.get(op, 0) + 1
            return {
                "kind": "browser_batch_interact",
                "step_count": len(steps),
                "op_counts": dict(sorted(op_counts.items())),
                "steps_preview": preview,
                "truncated": len(steps) > len(preview),
                "continue_on_error": bool(parsed.get("continue_on_error", False)),
                "timeout_ms": parsed.get("timeout_ms"),
                "global_timeout_ms": parsed.get("global_timeout_ms"),
            }

        if "run_code" in lowered_name or "evaluate" in lowered_name:
            code = parsed.get("code") or parsed.get("script") or parsed.get("expression") or parsed.get("function")
            return {
                "kind": "code_execution",
                "keys": sorted(str(key) for key in parsed.keys()),
                "code_length": len(str(code or "")),
                "code_redacted": True,
            }

        summary: Dict[str, Any] = {"kind": "dict", "keys": sorted(str(key) for key in parsed.keys())}
        safe_values: Dict[str, Any] = {}
        redacted_values: Dict[str, Any] = {}
        text_keys = {
            "value", "text", "query", "name", "email", "phone",
            "mobile", "password", "address", "code", "script", "js",
        }
        for key, value in parsed.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if key_lower in text_keys or any(token in key_lower for token in ("password", "token", "secret")):
                redacted_values[key_str] = redact_text(value)
            elif key_lower in {
                "selector", "role", "label", "placeholder", "checked", "timeout", "timeout_ms", "max_items"
            }:
                safe_values[key_str] = value if isinstance(value, (bool, int, float)) else str(value)[:120]
        if safe_values:
            summary["safe_values"] = safe_values
        if redacted_values:
            summary["redacted_values"] = redacted_values
        return summary

    @react_tool_call_scope
    async def _execute_tool_call(
            self,
            ctx: AgentCallbackContext,
            tool_calls: List,
            session: Optional[Session],
            context: ModelContext,
    ) -> list:
        """Execute tool calls in parallel and commit tool messages into context.

        Returns:
            List of (tool_result, tool_message) tuples from ability_manager
        """
        if not tool_calls:
            return []

        # Split out tool calls that the LLMStabilityRail flagged as
        # truncated / illegal. They must NOT be executed; instead a feedback
        # ToolMessage is committed so the model can re-emit properly.
        force_skip_all = bool(ctx.extra.get("llm_stability_force_skip_all"))
        skip_map = ctx.extra.get("llm_stability_skip") or {}
        execute_list = [
            tc for tc in tool_calls
            if not force_skip_all and getattr(tc, "id", None) not in skip_map
        ]
        skip_list = [
            tc for tc in tool_calls
            if force_skip_all or getattr(tc, "id", None) in skip_map
        ]

        for tool_call in execute_list:
            log_args = self._summarize_tool_args_for_log(tool_call.name, tool_call.arguments)
            tool_name = str(tool_call.name or "")
            is_browser_tool = self._is_browser_tool_name(tool_name)
            if is_browser_tool and browser_agent_log_info is not None:
                browser_agent_log_info("Executing tool: %s with args: %s", tool_name, log_args)
            else:
                logger.info("Executing tool: %s with args: %s", tool_name, log_args)

        results = []
        if execute_list:
            results = await self.ability_manager.execute(
                ctx=ctx,
                tool_call=execute_list,
                session=session,
                parallel_tool_calls=self._config.parallel_tool_calls,
            )

        add_kwargs = {
            "system_messages": ctx.extra.get("_active_system_messages") or [],
            "tools": ctx.extra.get("_active_tools") or [],
        }
        for tool_result, tool_message in results:
            if tool_message is not None:
                await context.add_messages(tool_message, **add_kwargs)

        if skip_list:
            await self._commit_sanitized_tool_messages(ctx, skip_list, context)

        multimodal_message = self._build_multimodal_tool_results_message(
            tool_result for tool_result, _ in results
        )
        if multimodal_message is not None:
            await context.add_messages(multimodal_message, **add_kwargs)

        return results

    async def _commit_sanitized_tool_messages(
            self,
            ctx: AgentCallbackContext,
            skip_calls: list,
            context: ModelContext,
    ) -> None:
        """Commit feedback ToolMessages for truncated/illegal tool calls.

        Uses the guidance text while the bounded retry budget lasts, then falls
        back to the redirect text so the loop always makes forward progress.
        """
        retries = int(ctx.extra.get("llm_stability_retries", 0) or 0)
        max_retries = int(ctx.extra.get("llm_stability_max_retries", 0) or 0)
        guidance = ctx.extra.get("llm_stability_guidance", "")
        fallback = ctx.extra.get("llm_stability_fallback", "")
        for tc in skip_calls:
            content = guidance if retries <= max_retries else fallback
            await context.add_messages(
                ToolMessage(content=content, tool_call_id=getattr(tc, "id", ""))
            )
            logger.info(
                "LLMStability: skipping tool call %s (%s)",
                getattr(tc, "name", ""), getattr(tc, "id", ""),
            )

    @staticmethod
    def _build_multimodal_tool_result_messages(tool_result: Any) -> List[UserMessage]:
        message = ReActAgent._build_multimodal_tool_results_message([tool_result])
        return [message] if message is not None else []

    @staticmethod
    def _build_multimodal_tool_results_message(tool_results: Any) -> Optional[UserMessage]:
        content: List[dict[str, Any]] = []
        loaded_paths: List[str] = []

        for tool_result in tool_results:
            for item in ReActAgent._iter_multimodal_image_items(tool_result):
                source_path = str(item.get("source_path") or "unknown image")
                data_url = item["data_url"]
                loaded_paths.append(source_path)
                content.append(
                    {
                        "type": "text",
                        "text": f"Image loaded from read_file: {source_path}",
                    }
                )
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": data_url,
                        },
                    }
                )

        if not content:
            return None

        if len(loaded_paths) > 1:
            summary_lines = [
                "Images loaded by tool results:",
                *[f"{index}. {path}" for index, path in enumerate(loaded_paths, start=1)],
            ]
            content.insert(0, {"type": "text", "text": "\n".join(summary_lines)})

        # The bridge stays a user-role multimodal message on the wire, but the
        # origin markers let the compressors treat it as harness-internal
        # input instead of a new genuine user turn.
        return UserMessage(
            content=content,
            metadata={
                OPENJIUWEN_MESSAGE_ORIGIN_METADATA: OPENJIUWEN_MESSAGE_ORIGIN_HARNESS_INTERNAL,
                OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: "tool_media",
            },
        )

    @staticmethod
    def _iter_multimodal_image_items(tool_result: Any) -> List[dict[str, Any]]:
        data = getattr(tool_result, "data", None)
        if not isinstance(data, dict):
            return []

        multimodal_items = data.get("multimodal")
        if not isinstance(multimodal_items, list):
            return []

        image_items: List[dict[str, Any]] = []
        for item in multimodal_items:
            if not isinstance(item, dict) or item.get("type") != "image":
                continue

            data_url = item.get("data_url")
            if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
                continue

            image_items.append(item)

        return image_items

    def _is_interrupted(self, tool_result: Any) -> bool:
        """Detect whether a tool result signals workflow interruption."""
        from openjiuwen.core.workflow import WorkflowExecutionState, WorkflowOutput
        if isinstance(tool_result, WorkflowOutput):
            return tool_result.state == WorkflowExecutionState.INPUT_REQUIRED
        if isinstance(tool_result, list):
            return any(
                hasattr(item, "type") and item.type == "__interaction__"
                for item in tool_result
            )
        return False

    def _extract_component_ids(self, tool_result: Any) -> List[str]:
        """Extract component IDs from an interrupted workflow result, sorted for stability."""
        from openjiuwen.core.workflow import WorkflowOutput
        if isinstance(tool_result, WorkflowOutput) and isinstance(tool_result.result, list):
            ids = []
            for item in tool_result.result:
                if getattr(item, "type", None) != "__interaction__":
                    continue
                payload = getattr(item, "payload", None)
                if hasattr(payload, "id"):
                    ids.append(payload.id)
            return sorted(ids)
        if isinstance(tool_result, list):
            ids = []
            for item in tool_result:
                if getattr(item, "type", None) != "__interaction__":
                    continue
                payload = getattr(item, "payload", None)
                if isinstance(payload, dict):
                    ids.append(payload.get("component_id", ""))
            return sorted(ids)
        return []

    def _extract_workflow_id(self, tool_call: Any) -> str:
        """Resolve workflow_id from tool_call.name via ability_manager."""
        for ability in self._ability_manager.list():
            if ability.name == tool_call.name:
                return ability.id
        return tool_call.name  # fallback

    def _after_execute_tool_call(
            self,
            results: list,
            tool_calls: list,
            ai_message: AssistantMessage,
            iteration: int,
            original_query: str = "",
    ) -> Optional[InterruptionState]:
        """Check tool results for workflow interruption and build InterruptionState if found.

        Collects ALL interrupted workflows into interrupted_workflows dict.
        Sets pending_workflow_id/pending_component_id to the first interrupted one.

        Returns:
            InterruptionState if any workflow result is interrupted, else None
        """
        interrupted: Dict[str, WorkflowInterruptEntry] = {}
        first_workflow_id = None
        first_component_id = None

        for i, (tool_result, _) in enumerate(results):
            if self._is_interrupted(tool_result):
                workflow_id = self._extract_workflow_id(tool_calls[i])
                component_ids = self._extract_component_ids(tool_result)
                interrupted[workflow_id] = WorkflowInterruptEntry(
                    tool_call=tool_calls[i],
                    component_ids=component_ids,
                    workflow_execution_state=tool_result,
                )
                if first_workflow_id is None:
                    first_workflow_id = workflow_id
                    first_component_id = component_ids[0] if component_ids else ""

        if not interrupted:
            return None

        return InterruptionState(
            ai_message=ai_message,
            iteration=iteration,
            interrupted_workflows=interrupted,
            pending_workflow_id=first_workflow_id,
            pending_component_id=first_component_id,
            original_query=original_query,
        )

    def _after_execute_tool_call_for_hitl(
            self,
            results: list,
            tool_calls: list,
            ai_message: AssistantMessage,
            iteration: int,
            original_query: str = "",
    ) -> tuple[Optional['ToolInterruptionState'], list]:
        return self._hitl_handler.build_interrupt_state(
            results, tool_calls, ai_message, iteration, original_query=original_query
        )

    def _save_interruption_state(self, state: InterruptionState, session) -> None:
        if session:
            session.update_state({INTERRUPTION_KEY: state})

    def _load_interruption_state(self, session) -> Optional[InterruptionState]:
        if session:
            return session.get_state(INTERRUPTION_KEY)
        return None

    def _clear_interruption_state(self, session) -> None:
        if session:
            session.update_state({INTERRUPTION_KEY: None})

    def _build_interrupt_result(self, state: InterruptionState) -> Dict[str, Any]:
        """Build the interrupt result dict returned to the caller."""
        pending_entry = state.interrupted_workflows[state.pending_workflow_id]
        return {
            "result_type": "interrupt",
            "workflow_execution_state": pending_entry.workflow_execution_state,
            "component_ids": [state.pending_component_id],
        }

    async def _commit_interrupt(
            self,
            interrupt: Union[InterruptionState, 'ToolInterruptionState'],
            context: ModelContext,
            session: Optional[Session],
            invoke_inputs: InvokeInputs,
            sub_agent_outputs: list = None,
    ) -> Dict[str, Any]:
        """Persist interruption state and return the interrupt result dict.

        Writes a single placeholder ToolMessage for the pending workflow's tool_call.
        """
        if isinstance(interrupt, ToolInterruptionState):
            return await self._hitl_handler.commit_interrupt(
                interrupt, context, session, invoke_inputs, sub_agent_outputs
            )

        pending_entry = interrupt.interrupted_workflows[interrupt.pending_workflow_id]
        await context.add_messages(ToolMessage(
            tool_call_id=pending_entry.tool_call.id,
            content="[INTERRUPTED - Waiting for user input]",
        ))
        await self.context_engine.save_contexts(session)
        self._save_interruption_state(interrupt, session)
        result = self._build_interrupt_result(interrupt)
        invoke_inputs.result = result
        return result

    async def _handle_resume(
            self,
            interruption_state: Union[InterruptionState, 'ToolInterruptionState'],
            user_input: Any,
            ctx: AgentCallbackContext,
            context: ModelContext,
            session: Optional[Session],
            *,
            invoke_inputs: InvokeInputs,
    ) -> Optional[Dict[str, Any]]:
        """Process one resume step.

        Collects user feedback for the pending workflow/component.
        Triggers concurrent resume only when ALL interrupted workflows have feedback.

        Returns interrupt result dict if still waiting, or None to continue ReAct loop.
        """
        if isinstance(interruption_state, ToolInterruptionState):
            self._hitl_handler.clear(session)
            resume_ctx = ResumeContext(
                state=interruption_state,
                user_input=user_input,
                ctx=ctx,
                context=context,
                session=session,
                invoke_inputs=invoke_inputs,
                execute_tool_call=self._execute_tool_call,
            )
            return await self._hitl_handler.handle_resume(resume_ctx)

        self._clear_interruption_state(session)
        resume_iteration = interruption_state.iteration
        logger.info(f"Resuming ReAct from iteration {resume_iteration + 1}")

        # Step 1: record feedback for the current pending workflow
        pending_wf_id = interruption_state.pending_workflow_id
        pending_comp_id = interruption_state.pending_component_id
        pending_entry = interruption_state.interrupted_workflows[pending_wf_id]

        interactive_input = self._build_interactive_input(user_input, [pending_comp_id])
        pending_entry.collected_input = interactive_input

        # Step 2: check if all interrupted workflows have collected feedback
        all_collected = all(
            entry.collected_input is not None
            for entry in interruption_state.interrupted_workflows.values()
        )

        if not all_collected:
            # Find next workflow without feedback and commit interrupt for it
            for wf_id, entry in interruption_state.interrupted_workflows.items():
                if entry.collected_input is None:
                    next_comp_id = entry.component_ids[0] if entry.component_ids else ""
                    interruption_state.pending_workflow_id = wf_id
                    interruption_state.pending_component_id = next_comp_id
                    return await self._commit_interrupt(interruption_state, context, session, invoke_inputs)

        # Step 3: all feedbacks collected — write ai_message and concurrently resume all workflows
        resume_ai_message = copy.deepcopy(interruption_state.ai_message)
        await context.add_messages(
            resume_ai_message,
            system_messages=ctx.extra.get("_active_system_messages") or [],
            tools=ctx.extra.get("_active_tools") or [],
        )

        all_tool_calls = []
        for entry in interruption_state.interrupted_workflows.values():
            tc_copy = copy.deepcopy(entry.tool_call)
            tc_copy.arguments = entry.collected_input
            all_tool_calls.append(tc_copy)

        async with AbilityManager.tool_batch_scope(session):
            results = await self._execute_tool_call(
                ctx, all_tool_calls, session, context,
            )
        workflow_interrupt = self._after_execute_tool_call(
            results, all_tool_calls, resume_ai_message, resume_iteration,
            original_query=interruption_state.original_query,
        )
        if workflow_interrupt:
            return await self._commit_interrupt(workflow_interrupt, context, session, invoke_inputs)

        # All workflows completed — continue ReAct loop from next iteration
        ctx.extra[RESUME_START_ITERATION_KEY] = resume_iteration + 1
        return None

    async def _inject_truncation_notice(
        self,
        ai_message: AssistantMessage,
        context: ModelContext,
    ) -> None:
        """Inject the truncated AssistantMessage and a TRUNCATION_NOTICE
        UserMessage into context so the model knows its previous response
        was truncated and can adjust accordingly."""
        await context.add_messages(
            AssistantMessage(
                content=ai_message.content or "",
                tool_calls=ai_message.tool_calls,
                reasoning_content=getattr(ai_message, "reasoning_content", None),
                usage_metadata=ai_message.usage_metadata,
                finish_reason=ai_message.finish_reason,
            )
        )
        await context.add_messages(
            UserMessage(
                content=(
                    "[TRUNCATION_NOTICE] Your previous response was "
                    "truncated due to output length limits. Please "
                    "continue from where you left off, or provide a "
                    "more concise response."
                ),
            )
        )

    def _extract_user_text(self, user_input: Any) -> str:
        """Extract plain text from user_input (supports InteractiveInput or str)."""
        from openjiuwen.core.session import InteractiveInput
        if isinstance(user_input, InteractiveInput):
            if user_input.user_inputs:
                return str(next(iter(user_input.user_inputs.values())))
            if user_input.raw_inputs is not None:
                return str(user_input.raw_inputs)
            return ""
        return str(user_input)

    def _build_interactive_input(self, user_query: Any, component_ids: List[str]) -> Any:
        """Build an InteractiveInput from user feedback and component IDs."""
        from openjiuwen.core.session import InteractiveInput
        if isinstance(user_query, InteractiveInput):
            if user_query.raw_inputs is not None:
                interactive_input = InteractiveInput()
                for comp_id in component_ids:
                    interactive_input.update(comp_id, user_query.raw_inputs)
                return interactive_input
            provided_ids = set(user_query.user_inputs.keys())
            fallback = next(iter(user_query.user_inputs.values()), "") if provided_ids else ""
            for comp_id in component_ids:
                if comp_id not in provided_ids:
                    user_query.update(comp_id, fallback)
            return user_query
        if component_ids:
            interactive_input = InteractiveInput()
            for comp_id in component_ids:
                interactive_input.update(comp_id, str(user_query))
            return interactive_input
        return InteractiveInput(raw_inputs=str(user_query))

    async def _warn_missing_skill_read_file_tool(self, tool_infos: List[ToolInfo]) -> None:
        """
        Log a warning when skill prompt is enabled but the required read_file tool
        is missing from ability_manager.
        """
        has_read_file = False
        existing_tool_names: List[str] = []

        for t in tool_infos or []:
            name = getattr(t, "name", None)
            if isinstance(name, str) and name:
                existing_tool_names.append(name)
                if name == "read_file":
                    has_read_file = True

        if has_read_file:
            return

        from openjiuwen.core.common.exception.errors import build_error

        err = build_error(
            StatusCode.AGENT_TOOL_NOT_FOUND,
            error_msg=(
                "skill prompt requires tool 'read_file' but it is not found in ability_manager. "
                f"existing_tools={sorted(set(existing_tool_names))}"
            )
        )
        logger.warning(str(err))

    async def _init_context(
            self,
            session: Optional[Session]
    ) -> ModelContext:
        if self._config.context_processors:
            context = await self.context_engine.create_context(
                session=session,
                processors=self._config.context_processors,
            )
        else:
            context = await self.context_engine.create_context(
                session=session
            )
        return context

    async def invoke(
            self,
            inputs: Any,
            session: Optional[Session] = None,
            **kwargs,
    ) -> Dict[str, Any]:
        """Execute ReAct process

        Args:
            inputs: User input, supports the following formats:
                - dict: {"query": "...", "conversation_id": "..."}
                - str: Used directly as query
            session: Session object (required for tool execution)
            **kwargs: Internal flags. _streaming=True selects
                the llm.stream() path inside _railed_model_call.

        Returns:
            Dict with output and result_type
        """
        if not isinstance(inputs, (dict, str)):
            raise ValueError("Input must be dict with 'query' or str")

        if isinstance(inputs, dict):
            query = inputs.get("query", "")
            conversation_id = inputs.get("conversation_id")
        else:
            query = inputs
            conversation_id = None

        # Auto-create session when not provided
        need_cleanup = False
        if session is None:
            session_id = conversation_id or "default_session"
            parent_session_id = (
                inputs.get("parent_session_id")
                if isinstance(inputs, dict)
                else None
            )
            session_kwargs = {}
            if parent_session_id:
                session_kwargs["envs"] = {
                    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV: parent_session_id,
                }
            session = create_agent_session(
                session_id=session_id, card=self.card, **session_kwargs
            )
            await session.pre_run(inputs=inputs if isinstance(inputs, dict) else None)
            need_cleanup = True
        return await self._inner_invoke(session=session, inputs=inputs, query=query, conversation_id=conversation_id,
                                        need_cleanup=need_cleanup, **kwargs)

    @with_session()
    async def _inner_invoke(self, session, inputs, query, need_cleanup, conversation_id, **kwargs):
        invoke_inputs = InvokeInputs(query=query, conversation_id=conversation_id)
        ctx = AgentCallbackContext(agent=self, inputs=invoke_inputs, session=session)
        ctx.extra["_streaming"] = kwargs.get("_streaming", False)
        if isinstance(inputs, dict):
            ctx.extra["user_id"] = inputs.get("user_id", "")
            ctx.extra["run_kind"] = inputs.get("run_kind", "")
            ctx.extra["run_context"] = inputs.get("run_context", "")
            _sq = inputs.get("_steering_queue")
            if _sq is not None:
                ctx.bind_steering_queue(_sq)
            # Harness-driven continuation (NativeHarness.resume): continue the
            # loop over the existing context, without a new user turn.
            if inputs.get("_resume_continuation"):
                ctx.extra["_resume_continuation"] = True
            # Several inputs queued up together and drive this one round. The
            # query is already their joined text; these are the same content
            # unjoined, so ON_USER_MESSAGE rails still see the seams.
            if inputs.get("_input_parts"):
                ctx.extra["_input_parts"] = list(inputs["_input_parts"])

        abort_persisted = False
        agent_interrupted = False
        steps_started = False
        try:
            emit_timing(
                "reactagent_invoke_start", ctx=ctx, agent_id=self.card.id, agent_name=self.card.name,
                conversation_id=invoke_inputs.conversation_id, parent_session_id=invoke_inputs.parent_session_id,
            )
            async with ctx.lifecycle(AgentCallbackEvent.BEFORE_INVOKE, AgentCallbackEvent.AFTER_INVOKE):
                emit_timing(
                    "reactagent_before_invoke_done", ctx=ctx, agent_id=self.card.id, agent_name=self.card.name,
                    conversation_id=invoke_inputs.conversation_id,
                )
                user_input = ctx.inputs.query
                # A continuation round carries no new query: it picks the
                # preserved context of a paused round back up in place.
                resume_continuation = bool(ctx.extra.get("_resume_continuation"))
                if not user_input and not resume_continuation:
                    raise ValueError("Input must contain 'query'")

                # Invoke preparation runs between BEFORE_INVOKE and the first
                # ReAct iteration with no events of its own; stage timings turn
                # that window into something a slow-start report can name.
                prep_started_at = time.monotonic()

                hitl_state = self._hitl_handler.load(session)
                interruption_state = hitl_state or self._load_interruption_state(session)
                if interruption_state is not None:
                    # Restore original query so MemoryRail.after_invoke writes the right UserMessage
                    ctx.extra["_original_query"] = interruption_state.original_query
                # Step increments are consumed once, before the loop decides what
                # the first iteration of this run is. A pending HITL interrupt
                # never leaves a resume point behind, so the two cannot overlap.
                step_resume = self._begin_agent_steps(session)
                steps_started = True

                state_loaded_at = time.monotonic()

                context = await self._init_context(session)
                ctx.context = context
                context_ready_at = time.monotonic()

                rendered_system_prompt = self._build_rendered_system_prompt(
                    inputs,
                    extra_render_fields=ctx.extra.get("memory_variables"),
                )
                self.add_prompt_builder_section(
                    _IDENTITY_SECTION,
                    rendered_system_prompt,
                    priority=_IDENTITY_SECTION_PRIORITY,
                )
                system_prompt_ready_at = time.monotonic()

                tools = await self.ability_manager.list_tool_info()
                tools_ready_at = time.monotonic()
                await self._update_skill_prompt_builder_section(rendered_system_prompt, tools)
                skills_ready_at = time.monotonic()

                ctx.extra["_active_system_messages"] = [
                    SystemMessage(content=rendered_system_prompt)
                ]
                ctx.extra["_active_tools"] = tools

                background_messages = session.get_state("background_messages")
                if background_messages:
                    await context.add_messages(
                        background_messages,
                        system_messages=ctx.extra.get("_active_system_messages") or [],
                        tools=ctx.extra.get("_active_tools") or [],
                    )

                prep_elapsed = skills_ready_at - prep_started_at
                if prep_elapsed >= SLOW_INVOKE_PREP_SECONDS:
                    logger.info(
                        "[InvokePrep] slow invoke preparation, total_ms=%.1f "
                        "(interruption_state=%.1f context=%.1f system_prompt=%.1f "
                        "skills=%.1f tools=%.1f)",
                        prep_elapsed * 1000,
                        (state_loaded_at - prep_started_at) * 1000,
                        (context_ready_at - state_loaded_at) * 1000,
                        (system_prompt_ready_at - context_ready_at) * 1000,
                        (skills_ready_at - tools_ready_at) * 1000,
                        (tools_ready_at - system_prompt_ready_at) * 1000,
                    )

                start_iteration = 0
                if interruption_state is not None:
                    is_tool_interruption = isinstance(interruption_state, ToolInterruptionState)

                    # Protocol-level resume signal (P2): emit an explicit marker
                    # chunk so downstream host adapters can clear HITL stream
                    # suppression precisely on this frame instead of sniffing
                    # the first non-noise chunk. Best-effort only; the chunk
                    # carries no user-visible payload. Host adapters must
                    # recognize RESUME_SIGNAL and drop it from user-visible
                    # output; the companion consumption test lives in
                    # jiuwenswarm (test_hitl_resume_signal_protocol.py).
                    if session is not None:
                        try:
                            await session.write_stream(OutputSchema(
                                type=RESUME_SIGNAL,
                                index=0,
                                payload={
                                    "source": "tool_interrupt" if is_tool_interruption else "workflow_interrupt",
                                },
                            ))
                        except AbortError:
                            # AbortError is the callback framework's control-flow
                            # exception (the only one trigger() lets through);
                            # swallowing it here would silently break HITL abort
                            # semantics for any future write_stream rail.
                            raise
                        except Exception:
                            logger.debug("emit resume signal failed", exc_info=True)

                    if is_tool_interruption:
                        # Permission/confirm cards: plain text is not an
                        # approval and must not re-emit the same ASK.
                        # InteractiveInput (including empty / wrong id) still
                        # goes through handle_resume so the card can be retried.
                        # Ask-user / SkillTurbo / other tool interrupts keep
                        # the existing resume path.
                        if should_abandon_unmatched_confirm_resume(
                            user_input, interruption_state
                        ):
                            logger.info(
                                "[ReActAgent] reject unmatched resume for confirm-payload "
                                "interrupt; abandon leftover confirm and treat input as new query"
                            )
                            await self._hitl_handler.abandon_unmatched_confirm_interrupt(
                                interruption_state, session, context
                            )
                            await self._admit_user_message(
                                ctx,
                                context,
                                self._extract_user_parts(ctx, user_input),
                                source="query",
                            )
                        else:
                            # Tool Interrupt: not write UserMessage, recovery input is passed to Rail via ctx.extra
                            await self._handle_resume(
                                interruption_state, user_input, ctx, context, session, invoke_inputs=invoke_inputs
                            )
                            start_iteration = ctx.extra.pop(RESUME_START_ITERATION_KEY, 0)
                    else:
                        # Workflow Interrupt
                        await self._admit_user_message(
                            ctx,
                            context,
                            [self._extract_user_text(user_input)],
                            source="resume",
                        )
                        resume_result = await self._handle_resume(
                            interruption_state, user_input, ctx, context, session, invoke_inputs=invoke_inputs
                        )
                        if resume_result is not None:
                            pass  # invoke_inputs.result already set by _handle_resume/_commit_interrupt
                        else:
                            start_iteration = ctx.extra.pop(RESUME_START_ITERATION_KEY, 0)
                elif step_resume is not None:
                    # Crash/soft-stop resume: the recorded context already
                    # contains the original question. Only the same task may
                    # continue from ``iteration + 1``; a genuinely new query in
                    # the same session must start fresh instead of appending to
                    # the old task's steps (the resume point was consumed by
                    # ``begin_agent_steps`` and is discarded).
                    same_task = resume_continuation or (
                        self._step_query(ctx, user_input) == step_resume.query
                    )
                    if same_task:
                        start_iteration = step_resume.iteration + 1
                    else:
                        await self._admit_user_message(
                            ctx,
                            context,
                            self._extract_user_parts(ctx, user_input),
                            source="query",
                        )
                elif not resume_continuation:
                    await self._admit_user_message(
                        ctx,
                        context,
                        self._extract_user_parts(ctx, user_input),
                        source="query",
                    )

                if invoke_inputs.result is None:
                    _truncation_retry_count = 0
                    _truncation_persist_count = 0
                    _empty_response_retry_count = 0
                    iteration_limit = min(
                        self._config.max_iterations,
                        self._config.max_iterations_hard_limit or self._config.max_iterations,
                    )
                    for iteration in range(start_iteration, iteration_limit):
                        logger.info(f"ReAct iteration {iteration + 1}/{iteration_limit}")
                        ctx.extra["_react_iteration"] = iteration + 1

                        # Honor force_finish requests set at iteration boundary
                        # (e.g. by rails on AFTER_REACT_ITERATION). This lets a
                        # graceful abort take effect at the top of the next
                        # iteration, after the previous one fully completes.
                        boundary_finish = ctx.consume_force_finish()
                        if boundary_finish:
                            await self.context_engine.save_contexts(session)
                            invoke_inputs.result = boundary_finish.result
                            break

                        # Inject pending steering messages
                        # before the next model call.
                        steering = ctx.drain_steering()
                        if steering:
                            await self._admit_user_message(
                                ctx,
                                context,
                                list(steering),
                                source="steering",
                                prefix="[STEERING] ",
                            )

                        async with AbilityManager.tool_batch_scope(session):
                            ai_message = await self._call_model(
                                ctx,
                                context,
                                tools,
                            )
                            ctx.extra.pop(EMPTY_RESPONSE_RETRY_KEY, None)

                            finish = ctx.consume_force_finish()
                            if finish:
                                await self.context_engine.save_contexts(session)
                                invoke_inputs.result = finish.result
                                break

                            if not isinstance(ai_message, AssistantMessage):
                                invoke_inputs.result = ai_message if isinstance(ai_message, dict) else {}
                                break

                            if ai_message.tool_calls:
                                kept_tool_calls = []
                                for tc in ai_message.tool_calls:
                                    illegal_reason = illegal_tool_call_reason(tc)
                                    if illegal_reason:
                                        session_id = ""
                                        if session is not None:
                                            try:
                                                session_id = str(session.get_session_id() or "")
                                            except Exception:
                                                session_id = ""
                                        logger.warning(
                                            "[ReActAgent] illegal tool_call stripped before context "
                                            "session_id=%s reason=%s name=%r tool_call_id=%r",
                                            session_id,
                                            illegal_reason,
                                            getattr(tc, "name", ""),
                                            getattr(tc, "id", ""),
                                        )
                                        continue
                                    kept_tool_calls.append(tc)
                                ai_message.tool_calls = kept_tool_calls

                            _truncation_detected = (
                                ai_message is not None
                                and getattr(ai_message, "finish_reason", "null") == "length"
                            )

                            if _truncation_detected and _truncation_retry_count < 1:
                                _truncation_retry_count += 1
                                logger.info(
                                    "[ReActAgent] truncation detected session_id=%s iteration=%s, "
                                    "retrying with increased max_tokens",
                                    session.get_session_id(),
                                    iteration + 1,
                                )
                                await session.write_stream(OutputSchema(
                                    type="truncation_retry",
                                    index=0,
                                    payload={
                                        "finish_reason": "length",
                                        "truncated_content": (ai_message.content or "")[:200],
                                        "phase": "retry_attempt",
                                    },
                                ))
                                _truncated_output_tokens = (
                                    getattr(ai_message.usage_metadata, "output_tokens", None)
                                    or 16384
                                )
                                ctx.extra["_max_tokens_override"] = _truncated_output_tokens
                                await self._inject_truncation_notice(ai_message, context)
                                ai_message = await self._call_model(
                                    ctx,
                                    context,
                                    tools,
                                )
                                ctx.extra.pop("_max_tokens_override", None)
                                logger.debug(
                                    "[ReActAgent] truncation_retry done session_id=%s iteration=%s "
                                    "finish_reason=%s",
                                    session.get_session_id(),
                                    iteration + 1,
                                    getattr(ai_message, "finish_reason", "null"),
                                )
                                finish = ctx.consume_force_finish()
                                if finish:
                                    await self.context_engine.save_contexts(session)
                                    invoke_inputs.result = finish.result
                                    break

                                if not isinstance(ai_message, AssistantMessage):
                                    invoke_inputs.result = ai_message if isinstance(ai_message, dict) else {}
                                    break

                                _truncation_detected = (
                                    ai_message is not None
                                    and getattr(ai_message, "finish_reason", "null") == "length"
                                )

                            if _truncation_detected:
                                _cut_detail = (getattr(ai_message, "metadata", None) or {}).get(
                                    "finish_reason_detail"
                                )
                                if _truncation_gives_up(_truncation_persist_count, _cut_detail):
                                    # Normalized gateway cuts that keep coming back
                                    # (budget/quota exhaustion) will not complete by
                                    # re-asking: keep the truncated content and fall
                                    # through to the normal completion path below.
                                    logger.warning(
                                        "[ReActAgent] gateway-cut truncation persists %s times, "
                                        "give up session_id=%s iteration=%s",
                                        _truncation_persist_count + 1,
                                        session.get_session_id(),
                                        iteration + 1,
                                    )
                                    await session.write_stream(OutputSchema(
                                        type="truncation_retry",
                                        index=0,
                                        payload={
                                            "finish_reason": "length",
                                            "truncated_content": (ai_message.content or "")[:200],
                                            "phase": "exhausted",
                                        },
                                    ))
                                else:
                                    _truncation_persist_count += 1
                                    logger.info(
                                        "[ReActAgent] truncation persists session_id=%s iteration=%s, "
                                        "continuing to next iteration with truncation notice",
                                        session.get_session_id(),
                                        iteration + 1,
                                    )
                                    await self._inject_truncation_notice(ai_message, context)
                                    await session.write_stream(OutputSchema(
                                        type="truncation_retry",
                                        index=0,
                                        payload={
                                            "finish_reason": "length",
                                            "truncated_content": (ai_message.content or "")[:200],
                                            "phase": "persist",
                                        },
                                    ))
                                    continue

                            # An ordinary empty no-tool turn is not committed (see
                            # EMPTY_RESPONSE_NOTICE); soft-stop partials still are.
                            # "Empty" means no semantic text: punctuation-only output
                            # (e.g. ":") is not a valid answer either.
                            _discard_empty_turn = (
                                not ai_message.tool_calls
                                and not _has_semantic_text(ai_message.content)
                                and not ctx.extra.get(SOFT_STOP_NEEDS_CONTINUE_KEY)
                            )
                            if not _discard_empty_turn:
                                await context.add_messages(
                                    AssistantMessage(
                                        content=ai_message.content,
                                        metadata=ai_message.metadata,
                                        tool_calls=ai_message.tool_calls,
                                        reasoning_content=ai_message.reasoning_content,
                                        usage_metadata=ai_message.usage_metadata,
                                        finish_reason=ai_message.finish_reason,
                                    ),
                                    system_messages=ctx.extra.get("_active_system_messages") or [],
                                    tools=ctx.extra.get("_active_tools") or [],
                                )

                            if not ai_message.tool_calls:
                                content = (getattr(ai_message, "content", None) or "").strip()
                                reasoning = (
                                    getattr(ai_message, "reasoning_content", None) or ""
                                ).strip()
                                soft_stop_continue = bool(
                                    ctx.extra.pop(SOFT_STOP_NEEDS_CONTINUE_KEY, False)
                                )

                                # Soft-stop empty partial (e.g. RAS thinking-loop abort
                                # mid-reasoning): bounded continue before empty-response
                                # error or silent end. Check BEFORE close_steering_if_empty
                                # so we do not close the steering inbox then fail to drain.
                                if soft_stop_continue and not content:
                                    used = int(
                                        ctx.extra.get(SOFT_STOP_CONTINUE_COUNT_KEY, 0) or 0
                                    )
                                    # ⑥: deployment-configured recovery budget
                                    # (RecoveryConfig.max_recovery_attempts,
                                    # bridged by AgentRASRail.before_invoke).
                                    budget = _soft_stop_max_continues(ctx)
                                    if used < budget:
                                        ctx.extra[SOFT_STOP_CONTINUE_COUNT_KEY] = used + 1
                                        if not ctx.has_pending_steering():
                                            # Queue missing/stale or inject landed on
                                            # context only — force a steer into context.
                                            await context.add_messages(
                                                UserMessage(
                                                    content=(
                                                        f"[STEERING] "
                                                        f"{SOFT_STOP_FALLBACK_STEERING}"
                                                    ),
                                                )
                                            )
                                        logger.warning(
                                            "[ReActAgent] soft-stop empty partial; "
                                            "bounded continue recovery=%s/%s "
                                            "session_id=%s reasoning_present=%s "
                                            "pending_steering=%s",
                                            used + 1,
                                            budget,
                                            session.get_session_id(),
                                            bool(reasoning),
                                            ctx.has_pending_steering(),
                                        )
                                        continue
                                    logger.warning(
                                        "[ReActAgent] soft-stop recovery exhausted "
                                        "session_id=%s iteration=%s budget=%s "
                                        "reasoning_present=%s",
                                        session.get_session_id(),
                                        iteration + 1,
                                        budget,
                                        bool(reasoning),
                                    )
                                    await context.add_messages(
                                        UserMessage(
                                            content=(
                                                "[SOFT_STOP_RECOVERY_FAILED] Thinking-loop "
                                                "soft-stop recovery exhausted after "
                                                f"{budget} continue(s)."
                                            ),
                                        )
                                    )
                                    await self.context_engine.save_contexts(session)
                                    # ⑤: keep the legacy error contract
                                    # (result_type=error +
                                    # soft_stop_recovery_exhausted) but make the
                                    # output actionable — append confirmed todo
                                    # progress and recent tool artifacts
                                    # instead of failing with a bare apology.
                                    partial_summary = _soft_stop_partial_result_summary(
                                        session, context
                                    )
                                    failed_output = SOFT_STOP_RECOVERY_FAILED_MSG
                                    if partial_summary:
                                        failed_output = (
                                            f"{SOFT_STOP_RECOVERY_FAILED_MSG}\n"
                                            f"中断前的部分结果：\n{partial_summary}"
                                        )
                                    result = {
                                        "output": failed_output,
                                        "result_type": "error",
                                        "finish_reason": getattr(
                                            ai_message, "finish_reason", "null"
                                        ),
                                        "reasoning_present": bool(reasoning),
                                        "soft_stop_recovery_exhausted": True,
                                    }
                                    invoke_inputs.result = result
                                    break

                                # If steering arrived while the
                                # model was generating, continue
                                # the loop so the next iteration
                                # drains and injects it.
                                if not ctx.close_steering_if_empty():
                                    continue
                                # Reasoning-only (or fully blank) no-tool turns are not a
                                # valid ReAct answer: they deliver nothing to the user /
                                # team board (see 2026-09-11 team stall: OA.05000090).
                                # Retry once in-loop with an [EMPTY_RESPONSE] notice so
                                # the model can recover; exhaust → explicit error (never
                                # silent empty success). Soft-stop RAS empties are handled
                                # above and do not consume this budget. Only continue when
                                # another for-loop iteration remains — otherwise continue
                                # falls into for-else as "Max iterations reached" and
                                # loses EMPTY_RESPONSE / finish_reason / reasoning_present.
                                # 空响应判定同样按「无语义字符」：纯标点终答
                                # （如「:」）不得当作有效 answer 直接收尾。
                                if not _has_semantic_text(content):
                                    has_next_iteration = iteration + 1 < iteration_limit
                                    if (
                                        _empty_response_retry_count < EMPTY_RESPONSE_MAX_RETRIES
                                        and has_next_iteration
                                    ):
                                        _empty_response_retry_count += 1
                                        ctx.extra[EMPTY_RESPONSE_RETRY_KEY] = True
                                        logger.info(
                                            "[ReActAgent] empty no-tool turn; "
                                            "same-round retry=%s/%s session_id=%s "
                                            "iteration=%s finish_reason=%s reasoning_present=%s",
                                            _empty_response_retry_count,
                                            EMPTY_RESPONSE_MAX_RETRIES,
                                            session.get_session_id(),
                                            iteration + 1,
                                            getattr(ai_message, "finish_reason", "null"),
                                            bool(reasoning),
                                        )
                                        continue
                                    finish_reason = getattr(ai_message, "finish_reason", "null")
                                    logger.warning(
                                        "[ReActAgent] empty no-tool turn; retries exhausted "
                                        "session_id=%s iteration=%s finish_reason=%s "
                                        "reasoning_present=%s",
                                        session.get_session_id(),
                                        iteration + 1,
                                        finish_reason,
                                        bool(reasoning),
                                    )
                                    await self.context_engine.save_contexts(session)
                                    result = {
                                        "output": EMPTY_RESPONSE_MSG,
                                        "result_type": "error",
                                        "finish_reason": finish_reason,
                                        "reasoning_present": bool(reasoning),
                                    }
                                    if (
                                        str(finish_reason or "").strip().lower()
                                        not in {"sensitive", "content_filter"}
                                    ):
                                        result["code"] = "model_empty_response"
                                else:
                                    await self.context_engine.save_contexts(session)
                                    result = {
                                        "output": ai_message.content,
                                        "result_type": "answer",
                                        "finish_reason": getattr(
                                            ai_message, "finish_reason", "null"
                                        ),
                                    }
                                # The final answer is a completed step too; record
                                # it before the result is handed back.
                                await self._save_agent_step(
                                    session, iteration, self._step_query(ctx, user_input), final=True
                                )
                                invoke_inputs.result = result
                                break

                            # A tool-call turn means the model recovered; a later
                            # isolated empty turn gets a fresh retry budget.
                            _empty_response_retry_count = 0
                            # Same for the soft-stop bounded-continue budget: it
                            # bounds a *consecutive* soft-stop streak, not the
                            # whole invocation. Without this reset one early
                            # soft-stop in a long task would leave a later
                            # isolated soft-stop (after productive tool work)
                            # with no recovery budget and hard-fail the run.
                            ctx.extra.pop(SOFT_STOP_CONTINUE_COUNT_KEY, None)

                            results = await self._execute_tool_call(ctx, ai_message.tool_calls, session, context)

                            finish = ctx.consume_force_finish()
                            if finish:
                                await self.context_engine.save_contexts(session)
                                invoke_inputs.result = finish.result
                                break

                            hitl_interrupt, sub_agent_outputs = self._after_execute_tool_call_for_hitl(
                                results, ai_message.tool_calls, ai_message, iteration,
                                original_query=ctx.extra.get("_original_query", ""),
                            )
                            if hitl_interrupt:
                                await self._commit_interrupt(hitl_interrupt, context, session, invoke_inputs,
                                                             sub_agent_outputs)
                                break

                            workflow_interrupt = self._after_execute_tool_call(
                                results, ai_message.tool_calls, ai_message, iteration,
                                original_query=ctx.extra.get("_original_query", ""),
                            )
                            if workflow_interrupt:
                                await self._commit_interrupt(workflow_interrupt, context, session, invoke_inputs)
                                break

                            # Iteration fully succeeded (LLM + all tools + ToolMessages
                            # all written). Fire AFTER_REACT_ITERATION so rails (e.g.
                            # SnapshotRail) can capture a safe-state snapshot.
                            await ctx.fire(AgentCallbackEvent.AFTER_REACT_ITERATION)
                            # Persist the increment only after rails had their say:
                            # the todo snapshot they wrote belongs to this record.
                            await self.context_engine.save_contexts(session)
                            await self._save_agent_step(
                                session, iteration, self._step_query(ctx, user_input)
                            )
                    else:
                        # The loop exhausted its iteration budget. Honor a
                        # force_finish requested by the final iteration's
                        # AFTER_REACT_ITERATION hook (e.g. graceful abort),
                        # which has no next iteration-top to consume it.
                        boundary_finish = ctx.consume_force_finish()
                        await self.context_engine.save_contexts(session)
                        if boundary_finish is not None:
                            invoke_inputs.result = boundary_finish.result
                        else:
                            # browser_move matches this text (MAX_ITERATION_MESSAGE); keep them in sync.
                            result = {
                                "output": "Max iterations reached without completion",
                                "result_type": "error",
                                "finish_reason": "max_iterations",
                                "termination_reason": "max_iterations",
                                "iterations_used": int(ctx.extra.get("_react_iteration", 0)),
                                "truncated_by_max_iterations": True,
                            }
                            if self._config.on_max_iterations == "return_observations":
                                result["observations"] = self._iteration_observations_from_context(context)
                            invoke_inputs.result = result
                emit_timing(
                    "reactagent_body_done", ctx=ctx, agent_id=self.card.id, agent_name=self.card.name,
                    conversation_id=invoke_inputs.conversation_id,
                )

            # after_invoke rails have fired; return result (possibly adapted by rails via ctx.extra)
            emit_timing(
                "reactagent_invoke_end", ctx=ctx, agent_id=self.card.id, agent_name=self.card.name,
                conversation_id=invoke_inputs.conversation_id,
            )
            return ctx.extra.get("invoke_result", invoke_inputs.result)
        except asyncio.CancelledError:
            if kwargs.get("_stream_lifecycle_owner"):
                raise
            # 外部取消（非工具级 CancelledError）。
            # Fix 1 确保工具级 CancelledError 在 asyncio.gather 中被捕获并转为
            # ToolMessage，不会传播到这里。
            # 只丢弃本轮残缺的 tool_call / 部分 ToolMessage，保留 UserMessage 与
            # 已完成的 tool 对，以及历史对话（with_history=False）。
            # 若整轮 clear 会把用户问题一并抹掉，下一轮同 session 就丢上下文。
            try:
                await asyncio.shield(self._cleanup_context_on_cancel(session))
            except asyncio.CancelledError:
                logger.info(
                    "Context cleanup was shielded but the caller was cancelled again for session %s",
                    session.get_session_id(),
                )
            except Exception:
                logger.warning(
                    "Failed to cleanup context on cancel for session %s",
                    session.get_session_id(),
                    exc_info=True,
                )
            # 上面的清理只改了内存 buffer，必须同步写回 session state。
            # 否则下一轮 create_context 会用取消前的旧快照 rebuild 整个
            # buffer，把本轮保留的 UserMessage 覆盖掉（外部传入 session 时
            # need_cleanup=False，下面的 finally 不会帮忙保存）。
            abort_persisted = await self._persist_context_after_abort(
                session, "[Request cancelled by user]", cleanup=False,
                commit_session=not need_cleanup and self._session_supports_agent_lifecycle(session),
                close_steps=steps_started,
            )
            raise  # Re-raise to propagate cancellation signal
        except Exception as exc:
            agent_interrupted = isinstance(exc, AgentInterrupt)
            if isinstance(exc, (AbortError, AgentInterrupt)):
                raise
            if not kwargs.get("_stream_lifecycle_owner"):
                abort_persisted = await self._persist_context_after_abort(
                    session, "[Request failed with unexpected error]",
                    commit_session=not need_cleanup and self._session_supports_agent_lifecycle(session),
                    close_steps=steps_started,
                )
            raise
        finally:
            # Close this run's step records before any commit, so
            # post_agent_execute sees an idle or interrupted agent rather than
            # one still in progress. Every exit path after the run started
            # lands here (cancel, exception, exhausted iterations), which is
            # what stops a finished task from being resumed after a crash. An
            # invoke rejected before the loop began keeps its resume point.
            if steps_started:
                step_result = invoke_inputs.result
                await self._end_agent_steps(
                    session,
                    interrupted=agent_interrupted
                    or (isinstance(step_result, dict) and step_result.get("result_type") == "interrupt"),
                    # Soft-stop recovery exhaustion is a recoverable stop: keep
                    # the last step record so a retry of the same task resumes
                    # from iteration + 1 instead of restarting the whole task.
                    preserve_resume=(
                        isinstance(step_result, dict)
                        and bool(step_result.get("soft_stop_recovery_exhausted"))
                    ),
                )
            if need_cleanup:
                if not abort_persisted:
                    await self.context_engine.save_contexts(session)
                await session.close_stream()
                await session.commit()

    async def write_invoke_result_to_stream(
            self,
            result: Dict[str, Any],
            session: Session,
    ) -> None:
        """Public wrapper — delegates to the internal implementation."""
        await self._write_invoke_result_to_stream(result, session)

    async def _write_invoke_result_to_stream(
            self,
            result: Dict[str, Any],
            session: Session,
    ) -> None:
        """Write the final invoke result to the session stream.

        For interrupt results, only emit the single OutputSchema whose payload.id
        matches the pending_component_id, so callers see exactly one interaction chunk.
        """
        result_type = result.get("result_type", "")
        if result_type == "interrupt":
            if "interrupt_ids" in result:
                await self._hitl_handler.write_interrupt_to_stream(result, session)
            else:
                workflow_state = result.get("workflow_execution_state")
                component_ids = result.get("component_ids", [])
                pending_id = component_ids[0] if component_ids else None
                schemas = (
                    workflow_state.result
                    if workflow_state is not None
                    and isinstance(getattr(workflow_state, "result", None), list)
                    else []
                )
                for schema in schemas:
                    if (pending_id is None
                            or (hasattr(schema, "payload")
                                and hasattr(schema.payload, "id")
                                and schema.payload.id == pending_id)):
                        await session.write_stream(schema)
        else:
            payload = {
                "output": result.get("output", ""),
                "result_type": result_type,
                "finish_reason": result.get("finish_reason"),
            }
            if result.get("code"):
                payload["code"] = result["code"]
            if result.get("error_code"):
                payload["error_code"] = result["error_code"]
                payload.setdefault("code", result["error_code"])
            if result.get("soft_stop_recovery_exhausted"):
                payload["soft_stop_recovery_exhausted"] = True
            if result.get("error_origin_class"):
                payload["error_origin_class"] = result["error_origin_class"]
            await session.write_stream(OutputSchema(
                type="answer",
                index=0,
                payload=payload,
            ))

    async def stream(
            self,
            inputs: Any,
            session: Optional[Session] = None,
            stream_modes: Optional[List[StreamMode]] = None
    ) -> AsyncIterator[Any]:
        """Stream execute ReAct process

        Args:
            inputs: User input
            session: Session object (if None, auto create)
            stream_modes: Stream output modes (optional)

        Yields:
            OutputSchema objects from stream_iterator
        """
        # Auto-create session when not provided
        need_cleanup = False
        if session is None:
            if isinstance(inputs, dict):
                conversation_id = inputs.get("conversation_id")
            else:
                conversation_id = None
            session_id = conversation_id or "default_session"
            parent_session_id = (
                inputs.get("parent_session_id")
                if isinstance(inputs, dict)
                else None
            )
            session_kwargs = {}
            if parent_session_id:
                session_kwargs["envs"] = {
                    KV_CACHE_AFFINITY_PARENT_SESSION_ID_ENV: parent_session_id,
                }
            session = create_agent_session(
                session_id=session_id, card=self.card, **session_kwargs
            )
            need_cleanup = True

        # Only manage agent-session stream lifecycle, not workflow sessions.
        self.is_agent_session = (
            hasattr(session, "pre_run")
            and hasattr(session, "close_stream")
            and hasattr(session, "commit")
        )
        # self.is_agent_session = isinstance(session, AgentSession)
        if self.is_agent_session:
            await session.pre_run(
                inputs=inputs if isinstance(inputs, dict) else None
            )

        async for chunk in self._inner_stream(session=session, inputs=inputs, need_cleanup=need_cleanup):
            yield chunk

    @with_session()
    async def _inner_stream(self, session, inputs, need_cleanup):
        async def stream_process():
            abort_persisted = False
            try:
                final_result = await self.invoke(
                    inputs, session, _streaming=True, _stream_lifecycle_owner=True
                )
                if isinstance(final_result, list):
                    for schema in final_result:
                        await session.write_stream(schema)
                else:
                    await self._write_invoke_result_to_stream(
                        final_result, session
                    )
            except asyncio.CancelledError:
                abort_persisted = await self._persist_context_after_abort(
                    session, "[Request cancelled by user]"
                )
                raise
            except Exception as e:
                if isinstance(e, (AbortError, AgentInterrupt)):
                    raise
                logger.error(f"ReActAgent stream error: {e}", exc_info=True)
                abort_persisted = await self._persist_context_after_abort(
                    session, "[Request failed with unexpected error]"
                )
                # str(e) flattens the exception chain; error_origin_class keeps a
                # structured origin so hosts can classify the failure stage.
                error_result = {
                    "output": str(e),
                    "result_type": "error",
                    "error_origin_class": f"{type(e).__module__}.{type(e).__qualname__}",
                }
                error_code = model_error_code_from_exception(e)
                if error_code:
                    error_result["code"] = error_code
                await self._write_invoke_result_to_stream(
                    error_result, session
                )
            finally:
                if need_cleanup and not abort_persisted:
                    await self.context_engine.save_contexts(session)
                if self.is_agent_session:
                    await session.close_stream()
                    await session.commit()

        if self.is_agent_session:
            # Agent sessions use stream_iterator for consuming output
            task = asyncio.create_task(stream_process())

            async for result in session.stream_iterator():
                yield result

            await task
        else:
            # Workflow sessions: just run stream_process, output goes to session.write_stream()
            # The workflow graph consumes from session.write_stream() via StreamWriterManager
            await stream_process()

    async def clear_session(self, session_id: str = "default_session"):
        """Release session resources and clear context cache."""
        from openjiuwen.core.runner import Runner
        await Runner.release(session_id=session_id)
        await self.context_engine.clear_context(session_id=session_id)

    async def clear_context_messages(
            self,
            session_id: str = "default_session_id",
            context_id: str = "default_context_id",
    ) -> bool:
        """Clear messages in context without removing the context instance.

        Clears messages from the specified context while keeping the context
        instance in the pool, allowing subsequent requests to reuse the same context.

        Args:
            session_id: Session identifier
            context_id: Context identifier (defaults to "default_context_id")

        Returns:
            True if context exists and messages were cleared
            False if context does not exist

        Note:
            Triggers ContextEvents.CONTEXT_CLEARED event
        """
        context = self.context_engine.get_context(
            context_id=context_id,
            session_id=session_id,
        )
        if context is None:
            return False

        await context.clear_messages(with_history=False)
        return True

    async def _cleanup_context_on_cancel(
            self, session: Session, marker: str = "[Request cancelled by user]"
    ) -> None:
        """Keep the cancelled turn's user query; drop incomplete tool debris.

        Unlike ``clear_context_messages``, this preserves the current-turn
        ``UserMessage`` (and any fully completed tool pairs) so the next turn
        in the same session still sees what the user asked before cancelling.
        """
        session_id = session.get_session_id()
        context = self.context_engine.get_context(session_id=session_id)
        if context is None:
            return

        current = context.get_messages(with_history=False)
        if not current:
            return

        kept = self._sanitize_cancelled_turn_messages(current, marker=marker)
        context.set_messages(kept, with_history=False)

    async def _persist_context_after_abort(
            self, session: Session, marker: str, *, cleanup: bool = True,
            commit_session: bool = False, close_steps: bool = False,
    ) -> bool:
        """Checkpoint the safe prefix after cancellation or a model failure."""
        if cleanup:
            try:
                await asyncio.shield(self._cleanup_context_on_cancel(session, marker))
            except asyncio.CancelledError:
                logger.info("Context cleanup was shielded for session %s", session.get_session_id())
            except Exception:
                logger.warning("Failed to clean context after abort", exc_info=True)
        save_task = asyncio.ensure_future(self.context_engine.save_contexts(session))
        try:
            while not save_task.done():
                try:
                    await asyncio.shield(save_task)
                except asyncio.CancelledError:
                    logger.info("Waiting for shielded context save for session %s", session.get_session_id())
            save_task.result()
        except asyncio.CancelledError:
            logger.warning("Context save task was cancelled for session %s", session.get_session_id())
            return False
        except Exception:
            logger.warning("Failed to save context after abort", exc_info=True)
            return False
        if commit_session:
            # Close the run first: post_agent_execute writes the full state only
            # once the agent is idle, so committing while the track is active
            # would drop the cleaned prefix this method just saved.
            if close_steps:
                await self._end_agent_steps(session, interrupted=False)
            try:
                result = session.commit()
                if inspect.isawaitable(result):
                    await asyncio.shield(result)
            except (asyncio.CancelledError, Exception):
                logger.warning("Failed to commit session after abort", exc_info=True)
                return False
        return True

    @staticmethod
    def _session_supports_agent_lifecycle(session: Session) -> bool:
        return all(
            callable(getattr(session, name, None))
            for name in ("pre_run", "close_stream", "commit")
        )

    @staticmethod
    def _begin_agent_steps(session) -> "StepResume | None":
        """Take the step resume point, if this session keeps step records.

        Sessions that do not implement the step API (mocks, workflow sessions,
        non-persistence checkpointers) return None from the base-class default,
        and anything that is not a real ``StepResume`` is ignored.
        """
        begin = getattr(session, "begin_agent_steps", None)
        if not callable(begin):
            return None
        try:
            resume = begin()
        except Exception:  # noqa: BLE001 - a broken checkpointer must not break the turn
            logger.debug("[ReActAgent] begin_agent_steps failed", exc_info=True)
            return None
        return resume if isinstance(resume, StepResume) else None

    async def _save_agent_step(
        self,
        session,
        iteration: int,
        query: str,
        *,
        final: bool = False,
    ) -> None:
        """Append the increment. Authoritative backends may require durable writes.

        A failed write leaves the storage baseline where it was, so the next
        round's increment covers both rounds.
        """
        save = getattr(session, "save_agent_step", None)
        if not callable(save):
            return
        try:
            result = save(iteration, query, final=final)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            if getattr(exc, "fatal_checkpoint_error", False) is True:
                raise
            logger.warning(
                "[ReActAgent] failed to persist agent step session_id=%s iteration=%s final=%s",
                session.get_session_id() if hasattr(session, "get_session_id") else "",
                iteration,
                final,
                exc_info=True,
            )

    async def _end_agent_steps(
        self, session, *, interrupted: bool, preserve_resume: bool = False,
    ) -> None:
        """Close step records without masking the exception that got us here.

        Authoritative backends (``fatal_checkpoint_error=True``) fail loudly:
        the write error propagates instead of being downgraded to a warning.
        """
        end = getattr(session, "end_agent_steps", None)
        if not callable(end):
            return
        try:
            try:
                supports_resume = "preserve_resume" in inspect.signature(end).parameters
            except (TypeError, ValueError):
                supports_resume = False
            result = (
                end(interrupted, preserve_resume=preserve_resume)
                if supports_resume
                else end(interrupted)
            )
            if inspect.isawaitable(result):
                await asyncio.shield(result)
        except (Exception, asyncio.CancelledError) as exc:
            if getattr(exc, "fatal_checkpoint_error", False) is True:
                raise
            logger.warning(
                "[ReActAgent] failed to close agent steps session_id=%s interrupted=%s",
                session.get_session_id() if hasattr(session, "get_session_id") else "",
                interrupted,
                exc_info=True,
            )

    @staticmethod
    def _step_query(ctx, user_input) -> str:
        """Query the step records against.

        A HITL resume keeps the original question so the resumed rounds belong
        to the same run. Otherwise prefer the host-provided raw user query
        (``RunContext.extra["raw_query"]``): hosts may wrap the prompt with
        volatile per-request metadata (timestamps, dynamic supplementary
        text), and comparing on the wrapped prompt would make an identical
        retry look like a new question and re-admit the user turn. The raw
        query is only trusted when the current input still carries it, so a
        stale raw_query left on a reused RunContext cannot hide a new query.
        """
        original = ctx.extra.get("_original_query")
        if original:
            return original
        raw_query = ReActAgent._raw_step_query(ctx, user_input)
        if raw_query:
            return raw_query
        return user_input if isinstance(user_input, str) else repr(user_input)

    @staticmethod
    def _raw_step_query(ctx, user_input) -> str:
        if not isinstance(user_input, str):
            return ""
        run_context = ctx.extra.get("run_context")
        if not run_context:
            return ""
        candidates = []
        extra = getattr(run_context, "extra", None)
        if isinstance(extra, dict):
            candidates.append(extra.get("raw_query"))
        if isinstance(run_context, dict):
            candidates.append(run_context.get("raw_query"))
            nested = run_context.get("extra")
            if isinstance(nested, dict):
                candidates.append(nested.get("raw_query"))
        for raw in candidates:
            if (
                isinstance(raw, str)
                and raw
                and ReActAgent._raw_query_matches_user_input(raw, user_input)
            ):
                return raw
        return ""

    @staticmethod
    def _raw_query_matches_user_input(raw: str, user_input: str) -> bool:
        """Whether the current prompt still carries ``raw`` (plain or JSON-escaped)."""
        if raw == user_input or raw in user_input:
            return True
        escaped = json.dumps(raw, ensure_ascii=False)[1:-1]
        return bool(escaped) and escaped in user_input

    async def _save_contexts_on_cancel(self, session: Session) -> None:
        """Legacy compatibility helper; production aborts use _persist_context_after_abort."""
        try:
            await asyncio.shield(self.context_engine.save_contexts(session))
        except asyncio.CancelledError:
            logger.info(
                "Context save was shielded but the caller was cancelled again for session %s",
                session.get_session_id(),
            )
        except Exception:
            logger.warning(
                "Failed to save context on cancel for session %s",
                session.get_session_id(),
                exc_info=True,
            )

    @staticmethod
    def _sanitize_cancelled_turn_messages(
            messages: List[Any], marker: str = "[Request cancelled by user]"
    ) -> List[Any]:
        """Return a LLM-safe prefix of the cancelled turn's messages.

        Keeps user text and completed assistant/tool pairs. Drops incomplete
        tool_call blocks. Ensures the turn does not end on a bare UserMessage
        by appending a short cancelled marker when needed.
        """
        kept: List[Any] = []
        i = 0
        n = len(messages)
        while i < n:
            msg = messages[i]
            if isinstance(msg, AssistantMessage) and msg.tool_calls:
                tool_ids = [
                    getattr(tc, "id", None) for tc in msg.tool_calls if getattr(tc, "id", None)
                ]
                needed = set(tool_ids)
                found: Dict[str, ToolMessage] = {}
                j = i + 1
                while j < n and isinstance(messages[j], ToolMessage):
                    tool_msg = messages[j]
                    found[tool_msg.tool_call_id] = tool_msg
                    j += 1
                if needed and needed <= set(found.keys()):
                    kept.append(msg)
                    for tool_id in tool_ids:
                        kept.append(found[tool_id])
                    i = j
                else:
                    # Incomplete tool block: drop assistant + partial tools.
                    i = j
                continue

            if isinstance(msg, ToolMessage):
                # Orphan tool result without a matching assistant tool_calls.
                i += 1
                continue

            kept.append(msg)
            i += 1

        if kept and isinstance(kept[-1], UserMessage):
            # Tag the placeholder so _neutralize_abort_markers can identify it
            # without inspecting the text, and so downstream consumers can tell
            # a synthetic turn-closer from a real assistant reply.
            kept.append(
                AssistantMessage(
                    content=marker,
                    metadata={ABORT_MARKER_META_KEY: True},
                )
            )
        return kept

    @staticmethod
    def _neutralize_abort_markers(messages: List[Any]) -> List[Any]:
        """Replace abort placeholders with neutral text before the model reads them.

        The placeholder written by :meth:`_sanitize_cancelled_turn_messages` keeps
        the context valid for providers that require strict role alternation, but
        it is not an answer. Left verbatim it becomes quotable assistant prose: a
        resumed turn sees the raw English error text in its own history and can
        repeat it to the user.

        This rewrites only the *model-visible* copy. Persisted history keeps the
        original marker text, so existing snapshots stay readable and the tests
        that assert on the persisted form remain valid.

        Legacy messages written before the metadata tag existed are matched by
        exact text, so already-polluted sessions are healed on their next call.
        """
        if not messages:
            return messages
        rewritten: List[Any] = []
        neutralized = 0
        for message in messages:
            if not isinstance(message, AssistantMessage):
                rewritten.append(message)
                continue
            metadata = getattr(message, "metadata", None)
            tagged = isinstance(metadata, dict) and bool(metadata.get(ABORT_MARKER_META_KEY))
            content = getattr(message, "content", None)
            legacy = isinstance(content, str) and content.strip() in ABORT_MARKER_TEXTS
            if not tagged and not legacy:
                rewritten.append(message)
                continue
            # Rebuild rather than mutate: the caller may still hold the original
            # list (preview paths, rails inspecting ctx.inputs.messages).
            replacement_meta = dict(metadata) if isinstance(metadata, dict) else {}
            replacement_meta[ABORT_MARKER_META_KEY] = True
            rewritten.append(
                AssistantMessage(
                    content=ABORT_MARKER_NEUTRAL_TEXT,
                    metadata=replacement_meta,
                )
            )
            neutralized += 1
        if not neutralized:
            return messages
        logger.debug(
            "[ReActAgent] neutralized %d abort marker(s) before model call",
            neutralized,
        )
        return rewritten

    @staticmethod
    def _iteration_observations_from_context(context: ModelContext) -> list[dict[str, Any]]:
        """Recover persisted evidence from the current user turn, including HITL resumes."""
        observations: list[dict[str, Any]] = []
        tool_names: dict[str, str] = {}
        for message in context.get_messages():
            if isinstance(message, UserMessage):
                metadata = message.metadata or {}
                source = metadata.get(OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA)
                if source in (None, "query"):
                    observations.clear()
                    tool_names.clear()
            elif isinstance(message, AssistantMessage):
                tool_names.update({call.id: call.name for call in message.tool_calls or []})
            elif isinstance(message, ToolMessage):
                observation = message.model_dump(mode="json")
                observation["name"] = observation.get("name") or tool_names.get(message.tool_call_id)
                observations.append(observation)
        return observations



__all__ = [
    "ReActAgent",
    "ReActAgentConfig",
]
