# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Recover one turn from a prompt that exceeds the served model's window.

A prompt longer than the window is a hard 400: retrying it unchanged only burns
wall-clock before the turn fails anyway. These helpers recognise that specific
error, read the real limit out of its message, and drop the oldest conversation
rounds so a single trimmed retry can still serve the turn.

The limit is taken from the error rather than from configuration on purpose: the
window that matters is the one the serving model enforces, and a configured
override (or a per-model mapping that does not cover this model) is exactly what
lets the prompt grow past it in the first place.
"""

from __future__ import annotations

import re
from typing import Any, List, Optional, Sequence, Tuple

# Wording used by OpenAI-compatible gateways (vLLM, DeepSeek, DashScope, GLM).
_OVERFLOW_MARKERS = (
    "maximum context length",
    "context length exceeded",
    "context_length_exceeded",
    "prompt is too long",
    "reduce the length of the input prompt",
    "too many tokens",
)

_PROMPT_TOKENS_PATTERNS = (
    re.compile(r"prompt contains at least (\d+) input tokens", re.IGNORECASE),
    re.compile(r"prompt contains (\d+) input tokens", re.IGNORECASE),
    re.compile(r"input tokens[:= ]+(\d+)", re.IGNORECASE),
)

_LIMIT_PATTERNS = (
    re.compile(r"maximum context length is (\d+)", re.IGNORECASE),
    re.compile(r"context length is (\d+)", re.IGNORECASE),
    re.compile(r"maximum context length[^0-9]{0,32}(\d+)", re.IGNORECASE),
    re.compile(r"context window[^0-9]{0,32}(\d+)", re.IGNORECASE),
    re.compile(r"maximum\D{0,16}(\d{4,})\s*tokens", re.IGNORECASE),
)

# Leave room for the response, so a trimmed retry does not overflow again.
RESERVE_RATIO = 0.9
# Always keep the newest messages: they carry the actual request.
MIN_KEEP_MESSAGES = 2
# Roughly three characters per token; only ratios matter here because the same
# estimator is used for every message.
_CHARS_PER_TOKEN = 3
_MESSAGE_OVERHEAD_TOKENS = 4


def _error_text(error: BaseException) -> str:
    """Return every string a gateway may have stuffed the limit into."""
    parts: List[str] = []
    current: Optional[BaseException] = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(str(current))
        details = getattr(current, "details", None)
        if isinstance(details, dict):
            parts.extend(str(value) for value in details.values())
        body = getattr(current, "body", None)
        if body is not None:
            parts.append(str(body))
        current = getattr(current, "cause", None) or getattr(current, "__cause__", None)
    return "\n".join(parts)


def is_context_overflow(error: BaseException) -> bool:
    """True when the failure is "prompt longer than the model window"."""
    text = _error_text(error).lower()
    return any(marker in text for marker in _OVERFLOW_MARKERS)


def parse_context_limit(error: BaseException) -> Optional[int]:
    """Read the model's real window out of the error message, if it states it."""
    text = _error_text(error)
    for pattern in _LIMIT_PATTERNS:
        match = pattern.search(text)
        if match:
            value = int(match.group(1))
            if value > 0:
                return value
    return None


def parse_prompt_tokens(error: BaseException) -> Optional[int]:
    """Read how large the gateway measured the prompt, if it states it.

    The local estimator is approximate; this number lets trimming work in
    "estimator units" scaled by the real ratio instead of trusting the estimate.
    """
    text = _error_text(error)
    for pattern in _PROMPT_TOKENS_PATTERNS:
        match = pattern.search(text)
        if match:
            value = int(match.group(1))
            if value > 0:
                return value
    return None


def _content_of(message: Any) -> Any:
    if isinstance(message, dict):
        return message.get("content")
    return getattr(message, "content", message)


def _role_of(message: Any) -> str:
    if isinstance(message, dict):
        role = message.get("role")
    else:
        role = getattr(message, "role", None)
    if isinstance(role, str):
        return role
    # Enum-like roles (MessageRole.SYSTEM) stringify to the member name.
    return str(role or "").lower()


def _is_pinned(message: Any) -> bool:
    """System/developer messages are instructions, never conversation rounds."""
    role = _role_of(message)
    return role.endswith("system") or role.endswith("developer")


def _is_tool_result(message: Any) -> bool:
    return _role_of(message).endswith("tool")


def _kept_tail(rounds: Sequence[Any], keep: int) -> List[Any]:
    """Return the newest ``keep`` rounds starting on a self-contained boundary.

    A ``tool`` message is only legal immediately after the ``assistant`` message
    that requested it, so slicing by count can leave the tail starting on an
    orphaned tool result. OpenAI-compatible gateways reject that with a 400 —
    the very failure this retry exists to escape — so advance the start past any
    orphaned tool results until the tail begins on a message that stands alone.
    """
    start = max(0, len(rounds) - keep)
    while start < len(rounds) and _is_tool_result(rounds[start]):
        start += 1
    return list(rounds[start:])


def _estimate_message_tokens(message: Any) -> int:
    content = _content_of(message)
    text = "" if content is None else str(content)
    return len(text) // _CHARS_PER_TOKEN + _MESSAGE_OVERHEAD_TOKENS


def estimate_tokens(messages: Sequence[Any]) -> int:
    return sum(_estimate_message_tokens(message) for message in messages)


def trim_messages_for_limit(
    messages: Optional[Sequence[Any]],
    limit_tokens: int,
    *,
    prompt_tokens: Optional[int] = None,
    reserve_ratio: float = RESERVE_RATIO,
) -> Optional[List[Any]]:
    """Drop the oldest conversation rounds until the prompt fits ``limit_tokens``.

    Returns ``None`` when nothing can be dropped (already fitting, too few
    messages, or only pinned system messages). Callers then let the original
    error surface instead of retrying the same oversized prompt.
    """
    if not messages or limit_tokens <= 0:
        return None
    current = list(messages)
    budget = int(limit_tokens * reserve_ratio)
    # Scale the budget into estimator units: the gateway's own prompt size is
    # authoritative, so a local underestimate cannot make an oversized prompt
    # look like it already fits.
    estimated = estimate_tokens(current)
    if prompt_tokens and prompt_tokens > 0 and estimated > 0:
        budget = int(budget * estimated / prompt_tokens)
    if estimated <= budget:
        return None

    pinned = [message for message in current if _is_pinned(message)]
    rounds = [message for message in current if not _is_pinned(message)]
    if len(rounds) <= MIN_KEEP_MESSAGES:
        return None

    keep = len(rounds)
    trimmed: Optional[List[Any]] = None
    while keep > MIN_KEEP_MESSAGES:
        # Halve the droppable head each round: few calls, and the tail (the
        # actual request) survives.
        keep = max(MIN_KEEP_MESSAGES, keep // 2)
        tail = _kept_tail(rounds, keep)
        if not tail:
            continue
        trimmed = pinned + tail
        if estimate_tokens(trimmed) <= budget:
            return trimmed
    return trimmed if trimmed is not None and estimate_tokens(trimmed) <= budget else None
