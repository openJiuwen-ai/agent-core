# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine.base import ModelContext
from openjiuwen.core.context_engine.content_sanitize import sanitize_content_for_text
from openjiuwen.core.context_engine.context.context_utils import ContextUtils
from openjiuwen.core.context_engine.context.session_memory_manager import (
    group_completed_api_rounds as group_completed_api_round_ranges,
)
from openjiuwen.core.context_engine.schema.config import CompressionRecallConfig
from openjiuwen.core.context_engine.usage.context_tokens import (
    count_messages_tokens as _shared_count_messages_tokens,
)
from openjiuwen.core.context_engine.usage.context_tokens import (
    count_usage_tokens_with_tail as _shared_count_usage_tokens_with_tail,
)
from openjiuwen.core.context_engine.usage.context_tokens import (
    estimate_content_tokens as _shared_estimate_content_tokens,
)
from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, ToolMessage, UserMessage

STATE_REINJECTION_MARKER = "[STATE_REINJECTION]"
TEAM_STATE_LABEL = "TEAM_STATE"
TEAM_MESSAGES_LABEL = "TEAM_MESSAGES"
TEAM_POLICY_LABEL = "TEAM_POLICY"
TEAM_TOOL_CALL_NAMES = {"send_message", "view_task", "claim_task", "member_complete_task"}
TEAM_MESSAGE_TOOL_CALL_NAMES = {"send_message"}
TEAM_POLICY_TOOL_CALL_NAME = "build_team"
TEAM_POLICY_BLOCK_TAG = "<team-policy>"
TEAM_POLICY_RESULT_PREFIXES = ("Team created", "Existing team taken over")

# Prefixes marking user-role messages that carry internal state rather than
# real user input; such messages must not be treated as genuine user turns.
INTERNAL_USER_PREFIXES = (
    "<system-reminder>",
    "<memory_block_current>",
    "<memory_block_dialogue>",
    "<memory_block_round>",
    "<memory_block_session>",
    "<recovered_context>",
    "[STATE_REINJECTION]",
)

_TOOL_RESULT_HINT_FIELDS: dict[str, tuple[str, str]] = {
    "glob": ("count", "matches"),
    "grep": ("count", "hits"),
    "edit_file": ("replacements", "replacements"),
    "write_file": ("bytes_written", "bytes_written"),
}


@dataclass(frozen=True)
class ReinjectedStateBuilderSpec:
    name: str
    label: str
    builder: Callable[..., Any]


class FullCompactStateReinjector:
    def __init__(self) -> None:
        self._builders: List[ReinjectedStateBuilderSpec] = []

    def register_builder(
        self,
        *,
        name: str,
        label: str,
        builder: Callable[..., Any],
    ) -> None:
        spec = ReinjectedStateBuilderSpec(name=name, label=label, builder=builder)
        for index, existing in enumerate(self._builders):
            if existing.name == name:
                self._builders[index] = spec
                return
        self._builders.append(spec)

    def iter_builders(self) -> Tuple[ReinjectedStateBuilderSpec, ...]:
        return tuple(self._builders)


def build_team_collaboration_reinjected_messages(messages: List[BaseMessage]) -> List[UserMessage]:
    state_lines = ["Task-board observations and updates recovered from compressed dialogue:"]
    message_lines = ["Member messages recovered from compressed dialogue:"]
    for message in messages:
        if _is_state_reinjection_message(message) or not isinstance(message, AssistantMessage):
            continue
        for tool_call in getattr(message, "tool_calls", None) or []:
            tool_name = getattr(tool_call, "name", "") or ""
            if tool_name not in TEAM_TOOL_CALL_NAMES:
                continue
            rendered = _render_team_tool_call_line(
                tool_call,
                find_tool_result_text(messages, getattr(tool_call, "id", None)),
            )
            if rendered:
                if tool_name in TEAM_MESSAGE_TOOL_CALL_NAMES:
                    message_lines.append(rendered)
                else:
                    state_lines.append(rendered)
    sections: List[str] = []
    if len(state_lines) > 1:
        sections.append(f"[{TEAM_STATE_LABEL}]\n" + "\n".join(state_lines))
    if len(message_lines) > 1:
        sections.append(f"[{TEAM_MESSAGES_LABEL}]\n" + "\n".join(message_lines))
    if not sections:
        return []
    return [UserMessage(content=f"{STATE_REINJECTION_MARKER}\n" + "\n\n".join(sections))]


def holds_team_policy(messages: List[BaseMessage]) -> bool:
    """Whether a transcript carries the leader's collaboration policy."""
    for message in messages:
        if isinstance(message, UserMessage):
            if f"[{TEAM_POLICY_LABEL}]" in str(message.content):
                return True
            continue
        if not isinstance(message, AssistantMessage):
            continue
        for tool_call in getattr(message, "tool_calls", None) or []:
            if (getattr(tool_call, "name", "") or "") != TEAM_POLICY_TOOL_CALL_NAME:
                continue
            result_text = find_tool_result_text(messages, getattr(tool_call, "id", None)).strip()
            if result_text.startswith(TEAM_POLICY_RESULT_PREFIXES):
                return True
    return False


def build_team_policy_reinjected_messages(
    processor: Any,
    *,
    context: Any,
    messages: List[BaseMessage],
    messages_to_keep: List[BaseMessage],
) -> List[UserMessage]:
    """Re-inject the team leader's collaboration policy verbatim after a compact."""
    _ = processor, context
    keep_signatures = {message_signature(message) for message in messages_to_keep}
    for message in reversed(messages):
        if not isinstance(message, AssistantMessage):
            continue
        for tool_call in getattr(message, "tool_calls", None) or []:
            if (getattr(tool_call, "name", "") or "") != TEAM_POLICY_TOOL_CALL_NAME:
                continue
            result_text = find_tool_result_text(messages, getattr(tool_call, "id", None)).strip()
            if not result_text:
                continue
            if _policy_already_kept(result_text, keep_signatures):
                return []
            return [_team_policy_reinjection(result_text)]
    block_text = _find_team_policy_block(messages)
    if not block_text or _policy_already_kept(block_text, keep_signatures):
        return []
    return [_team_policy_reinjection(block_text)]


def _team_policy_reinjection(policy_text: str) -> UserMessage:
    return UserMessage(
        content=(
            f"{STATE_REINJECTION_MARKER}\n[{TEAM_POLICY_LABEL}]\n"
            f"Team collaboration policy recovered from compressed dialogue "
            f"(still in force, follow it verbatim):\n{policy_text}"
        )
    )


def _find_team_policy_block(messages: List[BaseMessage]) -> str:
    closing_tag = "</team-policy>"
    for message in reversed(messages):
        if not isinstance(message, UserMessage):
            continue
        text = message_to_text(message)
        if text.startswith(STATE_REINJECTION_MARKER):
            continue
        start = text.find(TEAM_POLICY_BLOCK_TAG)
        if start < 0:
            continue
        end = text.find(closing_tag, start)
        if end < 0:
            continue
        return text[start : end + len(closing_tag)]
    return ""


def _policy_already_kept(result_text: str, keep_signatures: set[str]) -> bool:
    return any(result_text in signature for signature in keep_signatures)


def _is_state_reinjection_message(message: BaseMessage) -> bool:
    return isinstance(message, UserMessage) and message_to_text(message).startswith(STATE_REINJECTION_MARKER)


def _render_team_tool_call_line(tool_call: Any, result_text: str) -> str:
    tool_name = getattr(tool_call, "name", "") or ""
    args = parse_tool_arguments(getattr(tool_call, "arguments", "") or "")
    line = f"- {_describe_team_tool_action(tool_name, args)} [{tool_name}]".rstrip()
    result_text = (result_text or "").strip()
    if result_text:
        compacted = " ".join(part.strip() for part in result_text.splitlines() if part.strip())
        if len(compacted) > 200:
            compacted = compacted[:200] + "..."
        line += f"\n  -> {compacted}"
    return line


def _describe_team_tool_action(tool_name: str, args: Dict[str, Any]) -> str:
    if tool_name == "send_message":
        to_raw = args.get("to")
        if isinstance(to_raw, list):
            targets = "、".join(str(item) for item in to_raw if item)
            base = f"向 {targets} 发送消息" if targets else "发送消息"
        elif to_raw == "*":
            base = "向全队广播消息"
        elif to_raw:
            base = f"向 {to_raw} 发送消息"
        else:
            base = "发送消息"
        summary = str(args.get("summary") or "").strip()
        if not summary:
            content = str(args.get("content") or "")
            summary = (content[:80] + "...") if len(content) > 80 else content
        return f"{base}：{summary}" if summary else base

    if tool_name == "view_task":
        action = args.get("action") or "list"
        if action == "get":
            task_id = args.get("task_id")
            return f"查看任务 #{task_id} 详情" if task_id else "查看任务详情"
        if action == "claimable":
            return "查询可领取的任务"
        status = args.get("status")
        return f"列出任务（状态={status}）" if status else "列出任务"

    if tool_name == "claim_task":
        task_id = args.get("task_id") or "?"
        status = args.get("status")
        if status == "completed":
            return f"完成任务 #{task_id}"
        if status == "claimed":
            return f"认领任务 #{task_id}"
        return f"处理任务 #{task_id}（status={status or '?'}）"

    if tool_name == "member_complete_task":
        task_id = args.get("task_id") or "?"
        note = str(args.get("note") or "").strip()
        note_short = (note[:80] + "...") if len(note) > 80 else note
        return f"完成自己负责的任务 #{task_id}，备注：{note_short}" if note_short else f"完成自己负责的任务 #{task_id}"

    return f"调用 {tool_name}"


def build_skill_reinjected_content(
    processor: Any,
    *,
    context: Any,
    messages: List[BaseMessage],
    messages_to_keep: List[BaseMessage],
) -> List[UserMessage]:
    _ = context
    keep_signatures = {message_signature(message) for message in messages_to_keep}
    selected_rounds: List[List[BaseMessage]] = []
    seen_round_signatures: set[tuple[str, ...]] = set()

    for round_messages in reversed(group_completed_api_rounds(messages)):
        round_signatures = tuple(message_signature(message) for message in round_messages)
        if round_signatures in seen_round_signatures:
            continue
        if any(signature in keep_signatures for signature in round_signatures):
            continue
        if not round_contains_skill_read(round_messages):
            continue
        selected_rounds.append([message.model_copy(deep=True) for message in round_messages])
        seen_round_signatures.add(round_signatures)
        if len(selected_rounds) >= processor.advanced_config.reinject_recent_skills:
            break

    selected_rounds.reverse()
    return [
        UserMessage(
            content=(
                f"{processor.state_marker}\n[SKILLS]\n"
                + processor.truncate_state_text(
                    "\n".join(f"role={msg.role}, content={message_to_text(msg)}" for msg in round_messages)
                )
            )
        )
        for round_messages in selected_rounds
    ]


def build_task_status_reinjected_content(
    processor: Any,
    *,
    context: Any,
    messages: List[BaseMessage],
    messages_to_keep: List[BaseMessage],
) -> str:
    _ = messages, messages_to_keep
    session_state = context.get_session_ref().get_state()
    task_state = session_state.get("task_state")
    if not isinstance(task_state, dict):
        task_state = {}
    try:
        iteration = int(task_state.get("iteration") or 0)
    except Exception:
        iteration = 0
    try:
        pending_follow_ups = list(task_state.get("pending_follow_ups") or [])
    except Exception:
        pending_follow_ups = []

    stop_condition_state = task_state.get("stop_condition_state")
    stop_reason = stop_condition_state.get("stop_reason") if isinstance(stop_condition_state, dict) else None

    if not iteration and not pending_follow_ups and not stop_reason:
        return ""

    lines = [
        "Current task-loop status for this session:",
        f"- Completed outer-loop rounds: {iteration}.",
        f"- Pending follow-up queries: {len(pending_follow_ups)}.",
    ]
    if stop_reason:
        lines.append(f"- Last recorded stop reason: {stop_reason}.")
    return processor.truncate_state_text("\n".join(lines))


def build_plan_mode_reinjected_content(
    processor: Any,
    *,
    context: Any,
    messages: List[BaseMessage],
    messages_to_keep: List[BaseMessage],
) -> str:
    _ = messages, messages_to_keep
    session_state = context.get_session_ref().get_state()
    try:
        plan_mode = session_state.get("plan_mode", {})
    except Exception:
        plan_mode = None
    if not isinstance(plan_mode, dict):
        return ""

    lines = [
        "Current plan-mode status for this session:",
        f"- Active mode: {plan_mode.get('mode', 'auto')}.",
    ]
    if pre_plan_mode := plan_mode.get("pre_plan_mode", ""):
        lines.append(f"- Previous mode before entering plan mode: {pre_plan_mode}.")
    if plan_slug := plan_mode.get("plan_slug", ""):
        lines.append(f"- Active plan identifier: {plan_slug}.")
    return processor.truncate_state_text("\n".join(lines))


def is_skill_file_path(file_path: str) -> bool:
    if not file_path:
        return False
    return file_path.replace("\\", "/").lower().endswith(("/skill.md", "skill.md"))


def round_contains_skill_read(messages: List[BaseMessage]) -> bool:
    for message in messages:
        if not isinstance(message, AssistantMessage):
            continue
        for tool_call in getattr(message, "tool_calls", None) or []:
            if (getattr(tool_call, "name", "") or "") != "read_file":
                continue
            arguments_text = getattr(tool_call, "arguments", "") or ""
            file_path = extract_argument_value(parse_tool_arguments(arguments_text), arguments_text, ("file_path",))
            if is_skill_file_path(file_path):
                return True
    return False


def group_completed_api_rounds(messages: List[BaseMessage]) -> List[List[BaseMessage]]:
    return [list(messages[start:end]) for start, end in group_completed_api_round_ranges(messages)]


def message_signature(message: BaseMessage) -> str:
    tool_call_ids = (
        [getattr(tool_call, "id", "") or "" for tool_call in (getattr(message, "tool_calls", None) or [])]
        if isinstance(message, AssistantMessage)
        else []
    )
    return f"{message.role}|{message_to_text(message)}|{'|'.join(tool_call_ids)}"


def parse_tool_arguments(arguments_text: str) -> Dict[str, Any]:
    if not arguments_text:
        return {}
    try:
        parsed = json.loads(arguments_text)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def extract_argument_value(
    parsed_arguments: Dict[str, Any],
    arguments_text: str,
    keys: Tuple[str, ...],
) -> str:
    for key in keys:
        value = parsed_arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for key in keys:
        match = re.search(rf'"{re.escape(key)}"\s*:\s*"([^"]+)"', arguments_text)
        if match:
            return match.group(1).strip()
    return ""


def find_tool_result_text(
    messages: List[BaseMessage],
    tool_call_id: Optional[str],
) -> str:
    if not tool_call_id:
        return ""
    for message in reversed(messages):
        if isinstance(message, ToolMessage) and getattr(message, "tool_call_id", None) == tool_call_id:
            return message_to_text(message)
    return ""


def extract_tool_result_hint(
    tool_name: str,
    result_text: str,
    allowed_tool_names: List[str],
) -> str:
    if not result_text or tool_name not in set(allowed_tool_names):
        return ""
    if tool_name == "read_file":
        file_path_match = re.search(r'"file_path"\s*:\s*"([^"]+)"', result_text)
        line_count_match = re.search(r'"line_count"\s*:\s*(\d+)', result_text)
        parts = []
        if file_path_match:
            parts.append(f"result_path={file_path_match.group(1)}")
        if line_count_match:
            parts.append(f"lines={line_count_match.group(1)}")
        return " ".join(parts)
    field_spec = _TOOL_RESULT_HINT_FIELDS.get(tool_name)
    if field_spec is not None:
        json_key, label = field_spec
        match = re.search(rf'"{json_key}"\s*:\s*(\d+)', result_text)
        if match:
            return f"{label}={match.group(1)}"
    return ""


def message_to_text(message: BaseMessage) -> str:
    return sanitize_content_for_text(getattr(message, "content", ""))


def is_summary_message(message: BaseMessage, summary_marker: str) -> bool:
    """Return whether a message is a compressed memory block with the given marker."""
    return (
        isinstance(message, UserMessage)
        and isinstance(message.content, str)
        and message.content.startswith(summary_marker)
    )


def collect_summary_indices(messages: List[BaseMessage], summary_marker: str) -> List[int]:
    """Return indices of all compressed summary messages with the given marker."""
    return [i for i, msg in enumerate(messages) if is_summary_message(msg, summary_marker)]


def estimate_content_tokens(content: Any) -> int:
    """Approximate token count when no token counter is available."""
    return _shared_estimate_content_tokens(content)


def count_messages_tokens(
    messages: List[BaseMessage],
    token_counter: Any,
    processor_type: str = "",
    *,
    usage_aware: bool = False,
) -> int:
    """Count tokens with tokenizer-first strategy and character fallback."""
    return _shared_count_messages_tokens(
        messages,
        token_counter,
        processor_type,
        usage_aware=usage_aware,
    )


def count_usage_tokens_with_tail(messages: List[BaseMessage]) -> Optional[int]:
    """Return a valid model-reported usage baseline plus its appended tail."""
    return _shared_count_usage_tokens_with_tail(messages)


def resolve_context_max(context: ModelContext, model_name: str | None = None) -> int:
    """Resolve the token capacity used by context processor ratio thresholds."""
    return ContextUtils.resolve_context_max(
        model_name=model_name or getattr(context, "_model_name", None),
        fallback_context_window_tokens=getattr(context, "_context_window_tokens", None),
        model_context_window_tokens=getattr(context, "_model_context_window_tokens", None),
    )


def resolve_ratio_token_threshold(context_max: int, ratio: float) -> int:
    """Convert a context-capacity ratio to a positive token threshold."""
    return max(int(context_max * ratio), 1)


def build_head_tail_truncated_text(
    text: str,
    kept_chars: int,
    *,
    head_ratio: float = 0.2,
    marker: str = "...[TRUNCATED]...",
) -> str:
    if kept_chars <= 0:
        return marker
    head_chars = max(int(kept_chars * head_ratio), 0)
    tail_chars = max(kept_chars - head_chars, 0)
    head = text[:head_chars]
    tail = text[-tail_chars:] if tail_chars > 0 else ""
    if head and tail:
        return f"{head}\n{marker}\n{tail}"
    return head or tail or marker


def truncate_state_text(text: str, max_chars: int) -> str:
    """Truncate long state text head/tail-wise with a truncation marker."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = text[: max_chars // 2]
    tail_start = -max(max_chars - len(head), 0)
    tail = text[tail_start:]
    return f"{head}\n...[STATE_REINJECTION_TRUNCATED]...\n{tail}"


def get_session_state_for_reinjection(context: Any) -> dict[str, Any]:
    """Best-effort read of the session state dict for state reinjection."""
    if context is None or not hasattr(context, "get_session_ref"):
        return {}
    try:
        session = context.get_session_ref()
    except Exception:
        return {}
    if session is None or not hasattr(session, "get_state"):
        return {}
    try:
        state = session.get_state()
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


def get_workspace_root_for_reinjection(context: Any) -> str | None:
    """Best-effort resolve of the workspace root for state reinjection."""
    if context is None or not hasattr(context, "workspace_dir"):
        return None
    try:
        workspace_root = context.workspace_dir()
    except Exception:
        return None
    return workspace_root or None


def build_compressor_reinjected_state_message(
    *,
    source_messages: List[BaseMessage],
    messages_to_keep: List[BaseMessage],
    context: Any,
    config: Any,
    builder_names: List[str] | None,
    session_state: dict[str, Any] | None = None,
) -> UserMessage | None:
    """Assemble a single reinjected-state user message for a compressor."""
    from openjiuwen.core.context_engine.processor.compressor.reinjection import (
        ReinjectContext,
        build_single_reinjected_state_message,
    )

    ctx = ReinjectContext(
        session_state=session_state if session_state is not None else get_session_state_for_reinjection(context),
        source_messages=source_messages,
        messages_to_keep=messages_to_keep,
        workspace_root=get_workspace_root_for_reinjection(context),
        config=config,
        state_marker=STATE_REINJECTION_MARKER,
        truncate=lambda text: truncate_state_text(
            text,
            int(getattr(config, "reinject_max_chars_per_section", 12000) or 12000),
        ),
        context=context,
    )
    return build_single_reinjected_state_message(ctx, builder_names=builder_names)


async def archive_compressed_messages_best_effort(
    *,
    context: ModelContext,
    processor_type: str,
    original_messages: list[BaseMessage],
    messages_to_compress: list[BaseMessage],
    preceding_messages: list[BaseMessage],
) -> Any | None:
    """Best-effort archive of messages replaced by compression for later recall."""
    get_recall_config = getattr(context, "compression_recall_config", None)
    recall_config = get_recall_config() if callable(get_recall_config) else None
    if not isinstance(recall_config, CompressionRecallConfig) or not recall_config.enabled:
        return None
    if not messages_to_compress:
        return None
    from openjiuwen.core.context_engine.processor.compressor.recall import archive_compression_messages

    try:
        return await asyncio.to_thread(
            archive_compression_messages,
            context=context,
            processor_type=processor_type,
            original_messages=original_messages,
            messages_to_compress=messages_to_compress,
            preceding_messages=preceding_messages,
            chunk_size_tokens=recall_config.chunk_size_tokens,
            chunk_overlap_tokens=recall_config.chunk_overlap_tokens,
        )
    except Exception as exc:
        logger.warning(
            "[%s] compression recall archive failed; continuing without a recall marker: %s",
            processor_type,
            exc,
            exc_info=True,
        )
        return None


def find_last_completed_api_round_end_idx(
    messages: List[BaseMessage],
    start_idx: int,
    end_idx: int,
) -> int:
    """Return absolute end index for the last complete API round in the selected range."""
    if end_idx < start_idx:
        return end_idx
    candidate_messages = messages[start_idx : end_idx + 1]
    completed_rounds = group_completed_api_round_ranges(candidate_messages)
    if not completed_rounds:
        return start_idx - 1
    _, completed_end = completed_rounds[-1]
    return start_idx + completed_end - 1


def iter_summary_merge_ranges(
    messages: List[BaseMessage],
    summary_marker: str,
    min_blocks: int,
) -> List[Tuple[int, int]]:
    """Return contiguous summary-message ranges eligible for second-stage merge."""
    ranges: List[Tuple[int, int]] = []
    start_idx: Optional[int] = None
    previous_idx: Optional[int] = None

    for idx, message in enumerate(messages):
        if is_summary_message(message, summary_marker):
            if start_idx is None:
                start_idx = idx
            previous_idx = idx
            continue
        if start_idx is not None and previous_idx is not None:
            if previous_idx - start_idx + 1 >= min_blocks:
                ranges.append((start_idx, previous_idx))
            start_idx = None
            previous_idx = None

    if start_idx is not None and previous_idx is not None and previous_idx - start_idx + 1 >= min_blocks:
        ranges.append((start_idx, previous_idx))

    return ranges
