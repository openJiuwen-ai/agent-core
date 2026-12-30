# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TaskTool implementation for subagent delegation."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import os
import threading
import time
import uuid
from contextlib import aclosing, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Collection, List, Optional

if TYPE_CHECKING:
    from openjiuwen.harness.deep_agent import DeepAgent

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool import Input, Output, Tool, ToolCard
from openjiuwen.core.foundation.tool.base import render_payload_text
from openjiuwen.core.foundation.tool.timeout import resolve_subagent_timeout
from openjiuwen.core.session import get_current_session
from openjiuwen.core.session.agent import Session, create_agent_session
from openjiuwen.core.single_agent.agent_runtime import get_agent_runtime
from openjiuwen.core.single_agent.rail.base import (
    bind_usage_delegation,
    build_usage_delegation_attribution,
    current_usage_invocation_id,
    reset_usage_delegation,
)
from openjiuwen.harness.browser_task_deadline import BROWSER_SUMMARY_ONLY_S, browser_task_budget_s, browser_task_type
from openjiuwen.extensions.observability.semconv import DEFAULT_EXECUTION_SUBJECT_ID
from openjiuwen.harness.execution_subject import (
    ExecutionSubject,
    current_execution_subject,
    execution_subject_scope,
)
from openjiuwen.harness.kv_cache import kv_cache_subagent_lifecycle
from openjiuwen.harness.prompts.tools import ToolCardBuildOptions, build_tool_card
from openjiuwen.harness.subagent_lifecycle import (
    cleanup_subagent_task_resources,
    prepare_subagent_task_resources,
)
from openjiuwen.harness.subagent_type import canonical_subagent_key, resolve_subagent_type_name
from openjiuwen.harness.stream_restart import AnswerStart
from openjiuwen.harness.tools.base_tool import ToolOutput

try:
    from openjiuwen.harness.tools.browser_move.playwright_runtime.browser_logging import (
        browser_agent_log_info,
    )
except Exception:  # pragma: no cover - browser runtime is optional here
    browser_agent_log_info = None


# Generic synchronous delegation fallback; browser queries have their own deadline.
DEFAULT_SUBAGENT_TASK_TIMEOUT_S = 720.0
EXECUTION_DEADLINE_STATE_KEY = "__subagent_execution_deadline_at__"
BROWSER_PARENT_QUERY_STATE_KEY = "__browser_parent_user_query__"
BROWSER_PARENT_TURN_STATE_KEY = "__browser_parent_turn_id__"
# Operators raise the budget for long desktop/browser work without a code
# change; a value that does not parse as a positive number keeps the default.
SUBAGENT_TASK_TIMEOUT_ENV = "OPENJIUWEN_SUBAGENT_TASK_TIMEOUT_S"
# cua_agent stops itself this far before the tool-call ceiling so the model
# receives a resumable result instead of a bare "timed out" error that loses
# every step the desktop agent already took.
_CUA_TIMEOUT_MARGIN_S = 20.0


def resolve_subagent_task_timeout_s() -> float:
    """Delegation ceiling in seconds: env override when valid, else the default."""
    raw = (os.getenv(SUBAGENT_TASK_TIMEOUT_ENV) or "").strip()
    if not raw:
        return DEFAULT_SUBAGENT_TASK_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value <= 0:
        logger.warning(
            "[TaskTool] ignoring %s=%r (need a positive number of seconds); using %ss",
            SUBAGENT_TASK_TIMEOUT_ENV,
            raw,
            DEFAULT_SUBAGENT_TASK_TIMEOUT_S,
        )
        return DEFAULT_SUBAGENT_TASK_TIMEOUT_S
    return value


_BROWSER_QUERY_STATE_KEY = "__browser_query_delegation_state__"
# Last resume_context per cua sub-session, keyed by resume_task_id, so a
# resumed delegation can carry the retained desktop context into its query.
_CUA_DELEGATION_STATE_KEY = "__cua_delegation_state__"
_BROWSER_RESULT_GRACE_S = 5.0
_BROWSER_QUERY_RESUME_LIMIT = 1

# Subagent types that support an explicit resume_task_id opt-in instead of a
# sticky (always-same) sub-session: both are non-sticky by default (see
# kv_cache_subagent_lifecycle.is_sticky_subagent_type) so two unrelated delegations don't
# collide into one session, and a caller that deliberately wants the earlier
# session back (FAIL -> fix -> re-verify) passes the resume_task_id that call
# returned.
_EXPLICIT_RESUME_SUBAGENT_TYPES = frozenset({"browser_agent", "cua_agent"})


def _summarize_task_description(task_description: Any) -> dict[str, Any]:
    task_text = str(task_description or "")
    task_hash = ""
    if task_text:
        task_hash = hashlib.sha256(task_text.encode("utf-8", errors="ignore")).hexdigest()[:12]

    return {
        "redacted": True,
        "length": len(task_text),
        "sha256_12": task_hash,
    }


async def _run_subagent_with_observable_stream(
    subagent: Any,
    inputs: dict[str, Any],
    session: Session | None = None,
) -> dict[str, Any]:
    """Run a subagent through its public stream while returning invoke-style output.

    Builtin DeepAgent subagents expose both ``invoke`` and ``stream``.  The
    streaming path is required for truthful first-token and generation timing;
    chunks stay inside this task tool and only the terminal answer is returned
    to the parent agent.  Third-party test/adaptor agents that only implement
    ``invoke`` retain their existing behavior.
    """
    invoke_kwargs = {"session": session} if session is not None else {}
    stream = getattr(subagent, "stream", None)
    if not callable(stream):
        return await subagent.invoke(inputs, **invoke_kwargs)

    output_parts: list[str] = []
    # Drops the text of a model answer that restarts from output_parts.
    answer_start = AnswerStart()
    terminal_result: dict[str, Any] | None = None
    chunks = stream(inputs, **invoke_kwargs)
    stream_context = aclosing(chunks) if callable(getattr(chunks, "aclose", None)) else nullcontext(chunks)
    async with stream_context:
        async for chunk in chunks:
            chunk_type = getattr(chunk, "type", None)
            payload = getattr(chunk, "payload", None)
            if isinstance(chunk, dict):
                chunk_type = chunk.get("type", chunk_type)
                payload = chunk.get("payload", payload)
            answer_start.see(chunk_type, output_parts)
            if not isinstance(payload, dict):
                continue
            if chunk_type == "llm_output":
                content = payload.get("content")
                if isinstance(content, str):
                    output_parts.append(content)
                continue
            if chunk_type != "answer":
                continue
            terminal_result = dict(payload)
            terminal_result.setdefault("result_type", "answer")
            if "output" not in terminal_result:
                content = terminal_result.get("content")
                if isinstance(content, str):
                    terminal_result["output"] = content

    if terminal_result is None:
        terminal_result = {
            "output": "".join(output_parts),
            "result_type": "answer",
        }
    has_browser_result = isinstance(terminal_result.get("authoritative_browser_result"), dict)
    if terminal_result.get("result_type") == "error" and not has_browser_result:
        raise build_error(
            StatusCode.TOOL_TASK_TOOL_INVOKED,
            reason=str(terminal_result.get("output") or "subagent failed"),
        )
    return terminal_result


@dataclass
class _BrowserQueryContext:
    """State shared by one initial browser delegation and its focused resume."""

    record: dict[str, Any]
    task_description: Any
    resume_task_id: str
    early_output: ToolOutput | None = None


@dataclass(frozen=True)
class _SubagentInputContext:
    """Related invocation metadata used to build one subagent request."""

    sub_session_id: str
    parent_session_id: str
    parent_invocation_id: str | None
    affinity_enabled: bool
    browser_query: _BrowserQueryContext | None
    cua_resume_task_id: str = ""


class TaskTool(Tool):
    """Tool for delegating tasks to ephemeral subagents with isolated context.

    This tool creates a new subagent instance, assigns it an independent
    session to prevent context pollution, and returns the subagent's
    final output after task completion.
    """

    # A checkpoint describes past dispatch, not ownership of a live browser.
    # Share only live query IDs across rebuilt tools in this process.
    _active_browser_queries: dict[str, str] = {}
    _browser_dispatch_lock = threading.Lock()

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
        allowed_subagent_types: Collection[str] | None = None,
    ):
        """Initialize TaskTool.

        Args:
            card: Tool metadata card.
            parent_agent: Parent DeepAgent instance used to clone config
                and create subagents.
            language: Language for prompts ('cn' or 'en').
        """
        super().__init__(card)
        self.parent_agent = parent_agent
        self.language = language
        self.set_allowed_subagent_types(allowed_subagent_types)

    @property
    def allowed_subagent_types(self) -> frozenset[str] | None:
        """Return the current dispatch allowlist, or None for all configured types."""
        return self._allowed_subagent_types

    def set_allowed_subagent_types(
        self,
        allowed_subagent_types: Collection[str] | None,
    ) -> None:
        """Restrict which configured subagents may use synchronous delegation."""
        self._allowed_subagent_types = (
            None
            if allowed_subagent_types is None
            else frozenset(str(name).strip() for name in allowed_subagent_types if str(name).strip())
        )

    def get_call_timeout(self, inputs: dict, *, default_timeout: float) -> float:
        """Use the selected subagent type's whole-task deadline."""
        name = str(inputs.get("subagent_type", "")).strip()
        if canonical_subagent_key(name) == "browseragent" and (
            resolve_subagent_type_name(self.parent_agent, name, self._allowed_subagent_types) == "browser_agent"
        ):
            ceiling = self._browser_transport_ceiling(default_timeout)
            return min(self._browser_call_budget(inputs, ceiling) + _BROWSER_RESULT_GRACE_S, ceiling)
        return resolve_subagent_timeout(self.parent_agent, name, "task_timeout_s", default_timeout)

    @staticmethod
    def _build_sub_session_id(
        parent_session_id: str,
        subagent_type: str,
        resume_task_id: str = "",
    ) -> str:
        normalized_type = str(subagent_type or "").strip()
        normalized_resume_id = str(resume_task_id or "").strip()
        if normalized_resume_id:
            expected_prefix = f"{parent_session_id}_sub_{normalized_type}_"
            if normalized_type not in _EXPLICIT_RESUME_SUBAGENT_TYPES or not normalized_resume_id.startswith(
                expected_prefix
            ):
                raise ValueError("resume_task_id is not valid for this parent task")
            return normalized_resume_id
        if kv_cache_subagent_lifecycle.is_sticky_subagent_type(normalized_type):
            # Deterministic ID so the session can be resumed on a FAIL → fix → re-verify loop.
            return f"{parent_session_id}_sub_{normalized_type}"
        return f"{parent_session_id}_sub_{normalized_type}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _extract_browser_result(result: Any, output: Any) -> dict[str, Any]:
        if isinstance(result, dict) and isinstance(result.get("authoritative_browser_result"), dict):
            return dict(result["authoritative_browser_result"])
        try:
            parsed = json.loads(str(output or ""))
        except (TypeError, ValueError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        browser_result = parsed.get("browser_result")
        return dict(browser_result) if isinstance(browser_result, dict) else {}

    @staticmethod
    def _extract_cua_result(result: Any, output: Any) -> dict[str, Any]:
        # CuaProgressRail.after_invoke sets this directly on the answer
        # payload (mirrors authoritative_browser_result above); cua_agent
        # never round-trips it through the model's own output text.
        if isinstance(result, dict) and isinstance(result.get("cua_result"), dict):
            return dict(result["cua_result"])
        return {}

    @classmethod
    def _build_result_data(
        cls,
        result: Any,
        output: Any,
        *,
        agent_id: str,
        subagent_type: str,
        sub_session_id: str,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"output": output, "agent_id": agent_id}
        normalized_type = str(subagent_type)
        if normalized_type == "browser_agent":
            browser_result = cls._extract_browser_result(result, output)
            data["resume_task_id"] = sub_session_id
            if not browser_result:
                return data
            data["browser_result"] = browser_result
            data["retryable"] = bool(browser_result.get("retryable"))
            # Transport the same facts and scope; do not maintain a second lossy field projection.
            data["resume_context"] = dict(browser_result)
            return data
        if normalized_type == "cua_agent":
            cua_result = cls._extract_cua_result(result, output)
            data["resume_task_id"] = sub_session_id
            if not cua_result:
                return data
            data["cua_result"] = cua_result
            data["retryable"] = cua_result.get("status") != "completed"
            resume_keys = ("status", "blockers", "current_window", "recommended_recovery", "resume_count")
            data["resume_context"] = {key: cua_result.get(key) for key in resume_keys}
            return data
        return data

    @staticmethod
    def _browser_turn_id(session: Session) -> str:
        invocation_id = str(current_usage_invocation_id() or "").strip()
        return (invocation_id or str(session.get_state(BROWSER_PARENT_TURN_STATE_KEY) or "").strip())[:128]

    @staticmethod
    def _fallback_browser_query_id(parent_session_id: str, task_description: Any) -> str:
        # Preserve the IDs of direct SDK calls made without a parent rail.
        fallback = f"{parent_session_id}\x1f{str(task_description or '').strip()}"
        return f"fallback-{hashlib.sha256(fallback.encode('utf-8')).hexdigest()[:20]}"

    def _browser_transport_ceiling(self, default_timeout: float | None = None) -> float:
        """Read the host's actual policy card without treating the factory fallback as a limit."""
        from openjiuwen.core.single_agent.ability_manager import (
            MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT,
            AbilityManager,
        )

        manager = getattr(self.parent_agent, "ability_manager", None)
        card = self.card
        if isinstance(manager, AbilityManager):
            registered = manager.get(card.name)
            card = manager.get_tool_timeout_card(registered if isinstance(registered, ToolCard) else card)
        config = getattr(self.parent_agent, "deep_config", None)
        overrides = getattr(getattr(config, "tool_call_timeouts", None), "tools", {})
        if not isinstance(manager, AbilityManager) and isinstance(overrides, dict) and "task_tool" in overrides:
            ceiling = overrides.get("task_tool")
        elif "call_timeout" in card.model_fields_set:
            ceiling = card.call_timeout
        elif os.getenv(SUBAGENT_TASK_TIMEOUT_ENV):
            ceiling = resolve_subagent_task_timeout_s()
        else:
            ceiling = math.inf
        if ceiling is None:
            ceiling = MAX_TOOL_CALL_TIMEOUT_HARD_LIMIT
        if default_timeout is not None and default_timeout != AbilityManager.resolve_call_timeout(self.card):
            ceiling = min(ceiling, default_timeout)
        return ceiling

    @staticmethod
    def _browser_work_ceiling(transport_ceiling: float) -> float:
        # Keep cleanup inside an explicit transport limit, even for sub-second calls.
        return max(transport_ceiling - _BROWSER_RESULT_GRACE_S, transport_ceiling / 2)

    def _browser_budget(self, tier: str, transport_ceiling: float) -> float:
        return min(browser_task_budget_s(self.parent_agent, tier), self._browser_work_ceiling(transport_ceiling))

    def _browser_call_budget(self, inputs: dict, transport_ceiling: float) -> float:
        task = inputs.get("task_description")
        resume_id = str(inputs.get("resume_task_id") or "").strip()
        session = get_current_session()
        if isinstance(session, Session):
            _, record = self._find_browser_query_record(
                self._load_browser_query_records(session), self._browser_turn_id(session), task, resume_id,
                parent_session_id=session.get_session_id(),
            )
            now = time.time()
            if record and record.get("deadline_at"):
                remaining = float(record["deadline_at"]) - now
            else:
                remaining = self._browser_budget(browser_task_type(task), transport_ceiling)
            outer_deadline = session.get_state(EXECUTION_DEADLINE_STATE_KEY)
            if isinstance(outer_deadline, (int, float)) and outer_deadline > 0:
                remaining = min(remaining, outer_deadline - now)
            return max(0.0, remaining)
        elif resume_id:
            # A caller outside the agent context cannot inspect the saved query here.
            # invoke() still enforces the original absolute deadline from its explicit session.
            return max(self._browser_budget(tier, transport_ceiling) for tier in ("simple", "complex"))
        return self._browser_budget(browser_task_type(task), transport_ceiling)

    @staticmethod
    def _load_browser_query_records(parent_session: Session) -> dict[str, dict[str, Any]]:
        records = parent_session.get_state(_BROWSER_QUERY_STATE_KEY)
        if not isinstance(records, dict):
            return {}
        return {str(key): dict(value) for key, value in records.items() if isinstance(value, dict)}

    @classmethod
    def _save_browser_query_record(cls, parent_session: Session, record: dict[str, Any]) -> None:
        # An invocation can await the browser for minutes. Never write its old
        # snapshot of another query back over a newer result.
        records = cls._load_browser_query_records(parent_session)
        records[str(record["query_id"])] = record
        parent_session.update_state({_BROWSER_QUERY_STATE_KEY: records})

    @staticmethod
    def _browser_task_prefix(turn_id: str) -> str:
        return f"browser-{hashlib.sha256(turn_id.encode()).hexdigest()[:20]}-"

    @staticmethod
    def _legacy_tab_receipt(entry: Any) -> bool:
        # Pre-fix journals put the same interrupted tab in both recent and
        # unresolved. Only accept a native tab receipt with a single tab step.
        if not isinstance(entry, dict) or entry.get("requires_verification"):
            return False
        tool = str(entry.get("tool") or "")
        steps = entry.get("steps")
        return (
            (tool == "browser_tabs" or (tool.startswith("mcp_") and tool.endswith("_browser_tabs")))
            and entry.get("impact") == "unknown"
            and isinstance(steps, list) and len(steps) == 1 and isinstance(steps[0], dict)
            and steps[0].get("op") == "tabs" and steps[0].get("impact") == "unknown"
            and not steps[0].get("effect_domain")
        )

    @classmethod
    def _has_browser_write_risk(cls, record: dict[str, Any]) -> bool:
        result = record.get("browser_result") or {}
        if not isinstance(result, dict):
            return True
        execution = result.get("execution", {})
        if not isinstance(execution, dict) or execution.get("business_effects"):
            return True
        unresolved = execution.get("unresolved", [])
        if not isinstance(unresolved, list) or any(not cls._legacy_tab_receipt(e) for e in unresolved):
            return True
        # Unclassified operations and uncertain delivery are separate facts.
        recent = execution.get("recent", [])
        if not isinstance(recent, list):
            return True
        for entry in recent:
            if not isinstance(entry, dict):
                return True
            if entry.get("execution_state") == "rejected_before_dispatch":
                continue
            if entry.get("impact") == "business" or entry.get("requires_verification"):
                return True
            if (
                entry.get("execution_state") in ("prepared", "dispatched", "dispatched_unknown")
                and entry.get("impact") not in ("read", "local_ui")
                and not cls._legacy_tab_receipt(entry)
            ):
                return True
        return False

    @classmethod
    def _find_browser_query_record(
        cls,
        records: dict[str, dict[str, Any]],
        turn_id: str,
        task_description: Any,
        resume_task_id: str,
        *,
        parent_session_id: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Resolve identity only. A sibling's recovery limits never define this task's budget."""
        if resume_task_id:
            for key, record in records.items():
                if record.get("sub_session_id") == resume_task_id:
                    return key, record
            return turn_id, None

        if not turn_id:
            query_id = cls._fallback_browser_query_id(parent_session_id, task_description)
            return query_id, records.get(query_id)

        first = records.get(turn_id)
        task = str(task_description or "").strip()
        if first is None or str(first.get("original_task") or "").strip() == task:
            return turn_id, first

        # Keep the legacy ID for the first task and stable IDs for later tasks.
        digest = hashlib.sha256(task.encode("utf-8", errors="surrogatepass")).hexdigest()[:20]
        task_id = cls._browser_task_prefix(turn_id) + digest
        return task_id, records.get(task_id)

    @staticmethod
    def _focused_browser_resume_task(record: dict[str, Any], repair_instruction: str = "") -> str:
        browser_result = record.get("browser_result")
        browser_result = browser_result if isinstance(browser_result, dict) else {}
        recovery = str(browser_result.get("recommended_recovery") or "").strip()
        original_goal = record.get("original_user_goal") or record.get("original_task", "")
        return (
            "Resume the same browser task from its current page and retained evidence. "
            f"Original user goal and constraints: {original_goal}. "
            f"Focused repair instruction: {repair_instruction}. "
            f"Last observed page: {(browser_result.get('current_page') or {}).get('url', '')}. "
            f"Recovery hint: {recovery or 'continue_from_current_page'}. "
            "Repair only what is needed for the original goal using retained source observations. "
            "Read retained observations/raw recall before requesting fresh reads. Keep valid facts and correct "
            "contradictions; do not repeat satisfied work or expand scope. A model error did not undo ACKed "
            "actions. Inspect the current state before any further mutation; never blindly replay ACKed or "
            "uncertain writes. Missing entries in a bounded excerpt do not mean work was not performed."
        )

    @staticmethod
    def _save_cua_resume_context(
        parent_session: Session,
        sub_session_id: str,
        resume_context: dict[str, Any],
    ) -> None:
        records = parent_session.get_state(_CUA_DELEGATION_STATE_KEY)
        records = dict(records) if isinstance(records, dict) else {}
        records[str(sub_session_id)] = dict(resume_context)
        parent_session.update_state({_CUA_DELEGATION_STATE_KEY: records})

    @staticmethod
    def _focused_cua_resume_task(
        parent_session: Session,
        resume_task_id: str,
        task_description: Any,
    ) -> Any:
        """Prefix a cua resume with the context its last run reported.

        browser_agent narrows a resume to its unresolved evidence slots; a
        desktop run has no slot model, so the retained context is the last
        reported window, blockers and recovery hint, with the parent's own
        (already narrowed) description as the remaining work. A run that was
        cancelled on the delegation budget additionally has to re-verify the
        desktop: the action in flight at cancellation may have executed
        without being recorded. Without a stored record the description
        passes through unchanged.
        """
        records = parent_session.get_state(_CUA_DELEGATION_STATE_KEY)
        record = records.get(str(resume_task_id)) if isinstance(records, dict) else None
        if not isinstance(record, dict):
            return task_description
        lines = [
            "Resume the same desktop task from its current window and retained progress; do not restart from scratch.",
            f"Previous run status: {record.get('status') or 'unknown'}.",
        ]
        if record.get("current_window"):
            lines.append(f"Last window: {json.dumps(record['current_window'], ensure_ascii=False)}.")
        if record.get("blockers"):
            lines.append(f"Reported blockers: {json.dumps(record['blockers'], ensure_ascii=False)}.")
        if record.get("recommended_recovery"):
            lines.append(f"Recovery hint: {record['recommended_recovery']}")
        if record.get("status") == "timeout":
            lines.append(
                "The previous run was cut off mid-run: its last desktop action may have executed "
                "without being recorded. Re-snapshot the current window and verify whether that "
                "action already took effect before repeating it."
            )
        else:
            lines.append("Re-snapshot the current window with get_window_state before acting.")
        lines.append(f"Remaining task: {task_description}")
        return "\n".join(lines)

    @classmethod
    def _browser_resume_denial(cls, record: dict[str, Any], *, explicit: bool) -> str:
        """Use the dispatch decision for both actual resumes and suggested recovery."""
        remaining = float(record.get("deadline_at") or 0) - time.time()
        if remaining <= 0:
            return "task_deadline_exhausted"
        if int(record.get("resume_count") or 0) >= _BROWSER_QUERY_RESUME_LIMIT:
            return "resume_limit_exhausted"
        if remaining <= BROWSER_SUMMARY_ONLY_S and cls._has_browser_write_risk(record):
            return "task_deadline_insufficient_for_action"
        result = record.get("browser_result")
        result = result if isinstance(result, dict) else {}
        status = result.get("status") or record.get("status")
        if status == "completed" and explicit:
            return ""
        if status in ("partial", "blocked") and result.get("retryable"):
            return ""
        return "result_not_retryable"

    @staticmethod
    def _without_browser_retry(result: dict[str, Any]) -> dict[str, Any]:
        """Retire recovery instructions without mutating saved execution facts."""
        result = {**result, "retryable": False}
        if "recommended_recovery" in result:
            result["recommended_recovery"] = "report_retained_facts_without_retry"
        execution = result.get("execution")
        if isinstance(execution, dict) and "recovery" in execution:
            result["execution"] = {**execution, "recovery": "report_retained_facts_without_retry"}
        return result

    @classmethod
    def _existing_browser_query_output(
        cls,
        record: dict[str, Any],
        *,
        code: str,
        blocked_by_write: bool = False,
    ) -> ToolOutput:
        browser_result = record.get("browser_result")
        browser_result = dict(browser_result) if isinstance(browser_result, dict) else {}
        payload = {
            "status": str(browser_result.get("status") or "in_progress"),
            "code": code,
            "query_id": record.get("query_id"),
            "resume_task_id": record.get("sub_session_id"),
            "retryable": bool(browser_result.get("retryable")),
            "browser_result": browser_result,
        }
        if code in ("browser_query_resume_not_allowed", "browser_query_deadline_expired"):
            payload["retryable"] = False
            reason = cls._browser_resume_denial(record, explicit=blocked_by_write)
            if code == "browser_query_resume_not_allowed":
                payload["resume_denial_reason"] = (
                    "browser_write_requires_reconciliation" if blocked_by_write else reason
                )
            if blocked_by_write and not reason and record.get("sub_session_id"):
                payload["reporting_guidance"] = (
                    "New work is blocked by a possible business effect. Use the prior resume_task_id only to "
                    "inspect the current state with fixed reads. Do not replay the action."
                )
            else:
                payload["browser_result"] = cls._without_browser_retry(browser_result)
                guidance = (
                    f"This request cannot resume the prior query ({reason or 'result_not_retryable'}). "
                    "Report retained facts and any uncertain effects. Do not repeat the action. "
                )
                if blocked_by_write:
                    guidance += "New work is blocked by a possible business effect. Do not retry in this turn."
                else:
                    guidance += "This local limit does not diagnose backend availability."
                payload["reporting_guidance"] = guidance
        return ToolOutput(
            success=True,
            data={
                "output": json.dumps({"browser_orchestration": payload}, ensure_ascii=False),
                **payload,
            },
            error=None,
        )

    @staticmethod
    def _failed_browser_result(reason: str) -> dict[str, Any]:
        transport_failure = reason == "authoritative_browser_result_missing"
        return {
            "status": "failed",
            "retryable": False,
            "missing_fields": [],
            "missing_slots": [],
            "blockers": [] if transport_failure else [str(reason or "browser_subagent_failed")[:300]],
            "evidence": [],
            "terminal_reason": (
                "browser_result_transport_failure" if transport_failure
                else str(reason or "browser_subagent_failed")[:120]
            ),
        }

    def _parse_invocation_inputs(
        self,
        inputs: Input,
    ) -> tuple[str, Any, str, Optional[List[str]]]:
        if not isinstance(inputs, dict):
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason=f"Invalid inputs type: {type(inputs)}",
            )
        subagent_type = inputs.get("subagent_type")
        task_description = inputs.get("task_description")
        resume_task_id = str(inputs.get("resume_task_id") or "").strip()
        if not subagent_type or not task_description:
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason="Both 'subagent_type' and 'task' are required",
            )
        normalized_type = resolve_subagent_type_name(
            self.parent_agent,
            subagent_type,
            self._allowed_subagent_types,
        )
        if self._allowed_subagent_types is not None and normalized_type not in self._allowed_subagent_types:
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason=(f"Subagent type '{normalized_type}' is not available through task_tool"),
            )
        if normalized_type != "browser_agent":
            if resume_task_id and normalized_type not in _EXPLICIT_RESUME_SUBAGENT_TYPES:
                raise build_error(
                    StatusCode.TOOL_TASK_TOOL_INVOKED,
                    reason=(f"'resume_task_id' is supported only for {sorted(_EXPLICIT_RESUME_SUBAGENT_TYPES)}"),
                )
            return normalized_type, task_description, resume_task_id, None

        raw_capabilities = inputs.get("browser_capabilities")
        if raw_capabilities is None:
            return normalized_type, task_description, resume_task_id, []
        if isinstance(raw_capabilities, list) and all(
            isinstance(capability_name, str) for capability_name in raw_capabilities
        ):
            return normalized_type, task_description, resume_task_id, list(raw_capabilities)
        raise build_error(
            StatusCode.TOOL_TASK_TOOL_INVOKED,
            reason="'browser_capabilities' must be a list of strings",
        )

    def _prepare_browser_query(
        self,
        parent_session: Session,
        parent_session_id: str,
        task_description: Any,
        requested_resume_id: str,
    ) -> _BrowserQueryContext:
        records = self._load_browser_query_records(parent_session)
        active_id = self._active_browser_queries.get(parent_session_id)
        if active_id:
            active_query = records.get(active_id) or {
                "query_id": active_id,
                "status": "running",
                "retryable": False,
            }
            return _BrowserQueryContext(
                active_query,
                task_description,
                requested_resume_id,
                self._existing_browser_query_output(
                    active_query,
                    code="browser_query_already_running",
                ),
            )

        turn_id = self._browser_turn_id(parent_session)
        query_id, existing_query = self._find_browser_query_record(
            records, turn_id, task_description, requested_resume_id,
            parent_session_id=parent_session_id,
        )
        outer_deadline = parent_session.get_state(EXECUTION_DEADLINE_STATE_KEY)
        if existing_query is None:
            if requested_resume_id:
                raise build_error(
                    StatusCode.TOOL_TASK_TOOL_INVOKED,
                    reason="resume_task_id has no browser query state in this parent session",
                )
            # Without any turn signal, only this parent's direct SDK calls
            # share the fallback write boundary. Their task IDs remain distinct.
            prefix = self._browser_task_prefix(turn_id) if turn_id else ""
            for old_id, prior in records.items():
                if turn_id:
                    same_turn = old_id == turn_id or old_id.startswith(prefix)
                else:
                    same_turn = old_id == self._fallback_browser_query_id(parent_session_id, prior.get("original_task"))
                if same_turn and self._has_browser_write_risk(prior):
                    if isinstance(outer_deadline, (int, float)) and outer_deadline > 0:
                        prior["deadline_at"] = min(float(prior.get("deadline_at") or 0), outer_deadline)
                    return _BrowserQueryContext(
                        prior, task_description, "",
                        self._existing_browser_query_output(
                            prior, code="browser_query_resume_not_allowed",
                            blocked_by_write=True,
                        ),
                    )
            started_at = time.time()
            budget_s = self._browser_budget(browser_task_type(task_description), self._browser_transport_ceiling())
            deadline_at = started_at + budget_s
            if isinstance(outer_deadline, (int, float)) and outer_deadline > 0:
                deadline_at = min(deadline_at, outer_deadline)
            record = {
                "query_id": query_id,
                "status": "running",
                "retryable": False,
                "resume_count": 0,
                "started_at": started_at,
                "deadline_at": deadline_at,
                "budget_s": budget_s,
                "original_task": str(task_description),
                "original_user_goal": str(parent_session.get_state(BROWSER_PARENT_QUERY_STATE_KEY) or task_description),
                "updated_at": started_at,
            }
            return _BrowserQueryContext(record, task_description, "")

        query = _BrowserQueryContext(
            record=existing_query,
            task_description=task_description,
            resume_task_id=requested_resume_id,
        )
        if isinstance(outer_deadline, (int, float)) and outer_deadline > 0:
            query.record["deadline_at"] = min(query.record["deadline_at"], outer_deadline)
        invocation_ceiling = self._browser_work_ceiling(self._browser_transport_ceiling())
        query.record["deadline_at"] = min(query.record["deadline_at"], time.time() + invocation_ceiling)
        return self._prepare_existing_browser_query(parent_session, query)

    def _prepare_existing_browser_query(
        self,
        parent_session: Session,
        query: _BrowserQueryContext,
    ) -> _BrowserQueryContext:
        """Validate and focus the only permitted continuation for a browser query."""

        existing_query = query.record
        requested_resume_id = query.resume_task_id
        stored_resume_id = str(existing_query.get("sub_session_id") or "").strip()
        if requested_resume_id and requested_resume_id != stored_resume_id:
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason="resume_task_id does not match the active browser query",
            )
        if existing_query.get("status") == "running":
            # No live owner was found. Keep any prior evidence, but never
            # automatically replay an interrupted query from a checkpoint.
            expired = float(existing_query.get("deadline_at") or 0) <= time.time()
            self._set_browser_query_failure(
                parent_session, existing_query,
                "browser_query_deadline_expired" if expired else "browser_subagent_cancelled",
            )

        if self._browser_resume_denial(existing_query, explicit=bool(requested_resume_id)):
            return _BrowserQueryContext(
                existing_query,
                query.task_description,
                stored_resume_id,
                self._existing_browser_query_output(
                    existing_query,
                    code="browser_query_resume_not_allowed",
                ),
            )
        existing_query.update(
            {
                "resume_count": int(existing_query.get("resume_count") or 0) + 1,
                "status": "running",
                "updated_at": time.time(),
            }
        )
        return _BrowserQueryContext(
            existing_query,
            self._focused_browser_resume_task(existing_query, str(query.task_description)),
            stored_resume_id,
        )

    @classmethod
    def _set_browser_query_failure(
        cls,
        parent_session: Session,
        record: dict[str, Any],
        reason: str,
    ) -> None:
        previous = record.get("browser_result")
        failure = cls._failed_browser_result(reason)
        result = dict(previous) if isinstance(previous, dict) else dict(failure)
        result.update({key: failure[key] for key in ("status", "retryable", "terminal_reason")})
        result["blockers"] = list(dict.fromkeys([*(result.get("blockers") or []), *failure["blockers"]]))
        if result.get("observations") or result.get("evidence") or result.get("execution"):
            result["status"] = "partial"
        record.update(
            {
                "browser_result": result,
                "status": result["status"],
                "retryable": False,
                "updated_at": time.time(),
            }
        )
        cls._save_browser_query_record(parent_session, record)

    @classmethod
    def _save_browser_result(
        cls,
        parent_session: Session,
        query: _BrowserQueryContext,
        browser_result: dict[str, Any],
    ) -> None:
        query.record.update(
            {
                "browser_result": browser_result,
                "status": str(browser_result.get("status") or "failed"),
                "retryable": bool(browser_result.get("retryable")),
                "updated_at": time.time(),
            }
        )
        cls._save_browser_query_record(parent_session, query.record)

    @staticmethod
    def _browser_run_context(query: _BrowserQueryContext) -> dict[str, Any]:
        return {
            "browser_query_id": query.record["query_id"],
            "browser_query_started_at": query.record["started_at"],
            "browser_query_deadline_at": query.record["deadline_at"],
            "browser_query_budget_s": query.record["budget_s"],
            "browser_resume": bool(query.resume_task_id),
            "browser_original_user_goal": (
                query.record.get("original_user_goal") or query.record.get("original_task", "")
            ),
            "resume_task_id": query.record["sub_session_id"],
        }

    def _create_subagent(
        self,
        normalized_type: str,
        sub_session_id: str,
        browser_capabilities: Optional[List[str]],
        *,
        parent_session: Session,
        browser_query: _BrowserQueryContext | None,
    ) -> Any:
        try:
            if browser_capabilities is None:
                return self.parent_agent.create_subagent(normalized_type, sub_session_id)
            return self.parent_agent.create_subagent(
                normalized_type,
                sub_session_id,
                browser_capabilities=browser_capabilities,
            )
        except Exception as exc:
            if browser_query is not None:
                self._set_browser_query_failure(
                    parent_session,
                    browser_query.record,
                    "browser_subagent_creation_failed",
                )
            logger.error(f"[TaskTool] Subagent creation failed: type={normalized_type}, error={exc}")
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason=f"Subagent {normalized_type} creation failed: {exc}",
            ) from exc

    @staticmethod
    def _build_subagent_inputs(
        task_description: Any,
        context: _SubagentInputContext,
    ) -> dict[str, Any]:
        subagent_inputs: dict[str, Any] = {
            "query": task_description,
            "conversation_id": context.sub_session_id,
        }
        if context.browser_query is not None:
            subagent_inputs["run"] = {
                "context": {"extra": TaskTool._browser_run_context(context.browser_query)},
            }
        elif context.cua_resume_task_id:
            subagent_inputs["run"] = {
                "context": {"extra": {"cua_resume": True, "resume_task_id": context.sub_session_id}},
            }
        if not context.affinity_enabled:
            return subagent_inputs
        subagent_inputs.update(
            {
                "parent_session_id": context.parent_session_id,
                "delegation_id": context.sub_session_id,
            }
        )
        if context.parent_invocation_id:
            subagent_inputs["parent_invocation_id"] = context.parent_invocation_id
        return subagent_inputs

    async def _invoke_subagent(
        self,
        subagent: Any,
        subagent_inputs: dict[str, Any],
        *,
        parent_session_id: str,
        session: Session | None = None,
    ) -> Any:
        """Narrow dispatch seam for host-side tracing without replacing TaskTool."""
        del parent_session_id
        return await _run_subagent_with_observable_stream(
            subagent,
            subagent_inputs,
            session=session,
        )

    async def _invoke_with_usage_delegation(
        self,
        subagent: Any,
        subagent_inputs: dict[str, Any],
        *,
        parent_session_id: str,
        sub_session_id: str,
        parent_invocation_id: str | None,
        session: Session | None,
    ) -> Any:
        delegation_token = bind_usage_delegation(
            build_usage_delegation_attribution(
                agent_id=getattr(getattr(subagent, "card", None), "id", None),
                parent_session_id=parent_session_id,
                delegation_id=sub_session_id,
                parent_invocation_id=parent_invocation_id,
            )
        )
        try:
            return await self._invoke_subagent(
                subagent,
                subagent_inputs,
                parent_session_id=parent_session_id,
                session=session,
            )
        finally:
            reset_usage_delegation(delegation_token)

    def _build_task_output(
        self,
        result: Any,
        *,
        normalized_type: str,
        sub_session_id: str,
        parent_session: Session,
        browser_query: _BrowserQueryContext | None,
        subagent: Any,
    ) -> ToolOutput:
        # A resumed child can fail during setup, before loading its session. The
        # same query's saved facts remain valid historical observations in that case.
        browser_result = result.get("authoritative_browser_result")
        previous = browser_query.record.get("browser_result") if browser_query is not None else None
        if (isinstance(browser_result, dict) and isinstance(previous, dict)
                and result.get("result_type") == "error"):
            if not browser_result.get("observations") and previous.get("observations"):
                browser_result["observations"] = previous["observations"]
                if previous.get("observation_excerpt"):
                    browser_result["observation_excerpt"] = previous["observation_excerpt"]
            for field in ("evidence", "current_page"):
                if not browser_result.get(field) and previous.get(field):
                    browser_result[field] = previous[field]
            if not any((browser_result.get("execution") or {}).get(key)
                       for key in ("recent", "business_effects", "unresolved")) and previous.get("execution"):
                browser_result["execution"] = previous["execution"]
                if previous["execution"].get("unresolved"):
                    browser_result["missing_fields"] = list(dict.fromkeys([
                        *(browser_result.get("missing_fields") or []), "unknown_browser_write",
                    ]))
            if browser_result.get("observations") or any(
                (browser_result.get("execution") or {}).get(key) for key in ("recent", "business_effects", "unresolved")
            ):
                browser_result["status"] = "partial"
            result = {**result, "output": json.dumps({"browser_result": browser_result}, ensure_ascii=False)}
        # A restored child can report a stale resume count. The parent owns
        # the actual allowance, including the remaining tool-enabled window.
        if browser_query is not None and isinstance(browser_result, dict):
            execution = browser_result.get("execution")
            if isinstance(execution, dict) and execution.get("unresolved") and self._browser_resume_denial(
                {**browser_query.record, "browser_result": browser_result}, explicit=True,
            ):
                browser_result = self._without_browser_retry(browser_result)
                result = {**result, "authoritative_browser_result": browser_result}
                if self._extract_browser_result({}, result.get("output")):
                    result["output"] = json.dumps({"browser_result": browser_result}, ensure_ascii=False)
        output = result.get("output", "")
        data = self._build_result_data(
            result,
            output,
            agent_id=subagent.card.id,
            subagent_type=normalized_type,
            sub_session_id=sub_session_id,
        )
        if normalized_type == "cua_agent" and isinstance(data.get("resume_context"), dict):
            self._save_cua_resume_context(parent_session, sub_session_id, data["resume_context"])
        if browser_query is None:
            return ToolOutput(success=True, data=data, error=None)
        browser_result = data.get("browser_result")
        if not isinstance(browser_result, dict):
            logger.error(
                "[TaskTool] browser result transport failure: missing authoritative_browser_result; keys=%s",
                sorted(str(key) for key in result) if isinstance(result, dict) else [],
            )
            browser_result = self._failed_browser_result("authoritative_browser_result_missing")
            data.update(
                {
                    "browser_result": browser_result,
                    "retryable": False,
                    "resume_context": dict(browser_result),
                }
            )
        data["query_id"] = browser_query.record["query_id"]
        self._save_browser_result(parent_session, browser_query, browser_result)
        return ToolOutput(success=True, data=data, error=None)

    def _record_browser_execution_failure(
        self,
        parent_session: Session,
        browser_query: _BrowserQueryContext | None,
        reason: str,
    ) -> None:
        if browser_query is None:
            return
        self._set_browser_query_failure(
            parent_session,
            browser_query.record,
            reason,
        )

    def _cua_delegation_budget_s(self) -> float:
        """Seconds a cua delegation may run before it is returned as resumable.

        Derived from the tool card's ``call_timeout`` (the ceiling the
        AbilityManager enforces) minus a margin, so this path always wins the
        race against the hard timeout. Per-type overrides and the None
        hard-limit fallback follow the same rules as the outer invocation.
        """
        from openjiuwen.core.single_agent.ability_manager import AbilityManager

        manager = getattr(self.parent_agent, "ability_manager", None)
        if not isinstance(manager, AbilityManager):
            manager = AbilityManager()
        ceiling = manager.get_tool_call_timeout(self, {"subagent_type": "cua_agent"})
        if not isinstance(ceiling, (int, float)) or isinstance(ceiling, bool) or ceiling <= 0:
            ceiling = resolve_subagent_task_timeout_s()
        return max(float(ceiling) - _CUA_TIMEOUT_MARGIN_S, float(ceiling) * 0.5)

    @staticmethod
    def _build_cua_timeout_output(
        subagent: Any,
        *,
        parent_session: Session,
        sub_session_id: str,
        budget_s: float,
    ) -> ToolOutput:
        message = (
            f"cua_agent ran out of its {budget_s:.0f}s delegation budget and was cancelled "
            "mid-run. Its desktop session and the steps it recorded are preserved, but the "
            "action in flight at cancellation may have executed without being recorded. To "
            "continue, call task_tool again with subagent_type='cua_agent', the same "
            "resume_task_id, and a task_description covering only what is still missing; the "
            "resumed run re-verifies the desktop before acting."
        )
        resume_context = {
            "status": "timeout",
            # Nothing records whether a cancelled desktop call took effect, so
            # the resumed run must verify.
            "last_action_confirmed": False,
            "recommended_recovery": (
                "Resume with the same resume_task_id; do not restart from scratch. "
                "Re-snapshot and verify whether the interrupted action took effect "
                "before repeating it."
            ),
        }
        TaskTool._save_cua_resume_context(parent_session, sub_session_id, resume_context)
        data = {
            "output": message,
            "agent_id": getattr(getattr(subagent, "card", None), "id", None),
            "resume_task_id": sub_session_id,
            "status": "timeout",
            "retryable": True,
            "resume_context": resume_context,
        }
        return ToolOutput(success=True, data=data, error=None)

    async def _invoke_created_subagent(
        self,
        subagent: Any,
        *,
        normalized_type: str,
        task_description: Any,
        sub_session_id: str,
        parent_session_id: str,
        parent_cache_id: str,
        parent_session: Session,
        browser_query: _BrowserQueryContext | None,
        affinity_enabled: bool,
        cua_resume_task_id: str = "",
    ) -> ToolOutput:
        succeeded = False
        child_session: Session | None = None
        parent_subject = current_execution_subject()
        parent_subject_id = parent_subject.subject_id if parent_subject else DEFAULT_EXECUTION_SUBJECT_ID
        subject = ExecutionSubject(
            subject_id=f"subagent:{uuid.uuid4().hex}",
            display_name=str(getattr(getattr(subagent, "card", None), "name", None) or normalized_type),
            kind="subagent",
            parent_subject_id=parent_subject_id,
            session_id=sub_session_id,
        )
        owner_root = None
        task_timeout = None
        cua_budget_s = None
        try:
            from openjiuwen.extensions.observability.span_context import get_root_span
            from openjiuwen.harness.observability.span_context import (
                register_run_root_span,
                unregister_run_root_span,
            )

            owner_root = get_root_span(session_id=parent_session_id)
            if owner_root is not None and owner_root.is_recording():
                register_run_root_span(owner_root, session_id=sub_session_id)
            else:
                owner_root = None
        except Exception as exc:
            logger.debug(
                "[TaskTool] Failed to bind subagent observability owner: %s",
                exc,
            )

        with execution_subject_scope(subject):
            try:
                await prepare_subagent_task_resources(subagent)
                parent_invocation_id = current_usage_invocation_id()
                if affinity_enabled:
                    child_session = kv_cache_subagent_lifecycle.create_subagent_session(
                        parent_session,
                        sub_session_id=sub_session_id,
                        parent_cache_id=parent_cache_id,
                        card=subagent.card,
                    )
                elif browser_query is not None and self._accepts_runtime_session(subagent):
                    child_session = create_agent_session(session_id=sub_session_id, card=subagent.card)
                subagent_inputs = self._build_subagent_inputs(
                    task_description,
                    _SubagentInputContext(
                        sub_session_id=sub_session_id,
                        parent_session_id=parent_cache_id,
                        parent_invocation_id=parent_invocation_id,
                        affinity_enabled=affinity_enabled,
                        browser_query=browser_query,
                        cua_resume_task_id=cua_resume_task_id,
                    ),
                )
                if child_session is not None:
                    await child_session.pre_run(inputs=subagent_inputs)
                if child_session is not None and affinity_enabled:
                    await kv_cache_subagent_lifecycle.prepare_subagent(
                        child_session,
                        subagent_type=normalized_type,
                    )
                remaining = None
                if normalized_type == "cua_agent":
                    # Stop before the tool-call ceiling fires: a desktop run
                    # that ran out of time still has its session (and every
                    # snapshot/action so far) checkpointed under
                    # sub_session_id, so hand the model a resumable result
                    # instead of letting AbilityManager raise a bare timeout.
                    cua_budget_s = remaining = self._cua_delegation_budget_s()
                task_timeout = asyncio.timeout(remaining)
                async with task_timeout:
                    result = await self._invoke_with_usage_delegation(
                        subagent,
                        subagent_inputs,
                        parent_session_id=parent_session_id,
                        sub_session_id=sub_session_id,
                        parent_invocation_id=parent_invocation_id,
                        session=child_session,
                    )
                succeeded = True
                return self._build_task_output(
                    result,
                    normalized_type=normalized_type,
                    sub_session_id=sub_session_id,
                    parent_session=parent_session,
                    browser_query=browser_query,
                    subagent=subagent,
                )
            except TimeoutError as exc:
                if cua_budget_s is not None and task_timeout.expired():
                    logger.warning(
                        "[TaskTool] cua_agent delegation exceeded %.0fs; returning resumable result for sub_session=%s",
                        cua_budget_s,
                        sub_session_id,
                    )
                    return self._build_cua_timeout_output(
                        subagent,
                        parent_session=parent_session,
                        sub_session_id=sub_session_id,
                        budget_s=cua_budget_s,
                    )
                if browser_query is None:
                    raise
                from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserRuntimeRail

                failure = BrowserRuntimeRail.model_failure_details(exc)
                result = BrowserRuntimeRail.interrupted_task_result(
                    child_session, failure["code"], failure=failure,
                )
                return self._build_task_output(
                    result, normalized_type=normalized_type, sub_session_id=sub_session_id,
                    parent_session=parent_session, browser_query=browser_query, subagent=subagent,
                )
            except asyncio.CancelledError:
                if browser_query is not None:
                    from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserRuntimeRail

                    expired = float(browser_query.record["deadline_at"]) <= time.time()
                    reason = "task_deadline_exhausted" if expired else "browser_subagent_cancelled"
                    result = BrowserRuntimeRail.interrupted_task_result(child_session, reason)
                    self._save_browser_result(parent_session, browser_query, result["authoritative_browser_result"])
                raise
            except Exception as exc:
                succeeded = False
                if browser_query is not None:
                    from openjiuwen.harness.tools.browser_move.playwright_runtime.runtime import BrowserRuntimeRail

                    failure = BrowserRuntimeRail.model_failure_details(exc)
                    reason = failure["code"] if failure["code"] != "model_error" else "browser_execution_error"
                    if reason == "browser_execution_error":
                        logger.error("[TaskTool] Browser execution failed: exception_type=%s",
                                     type(exc).__name__, exc_info=True)
                    else:
                        logger.warning("[TaskTool] Browser interrupted: code=%s exception_type=%s",
                                       reason, type(exc).__name__)
                    result = BrowserRuntimeRail.interrupted_task_result(child_session, reason, failure=failure)
                    output = self._build_task_output(
                        result, normalized_type=normalized_type, sub_session_id=sub_session_id,
                        parent_session=parent_session, browser_query=browser_query, subagent=subagent,
                    )
                    if reason == "browser_execution_error":
                        # Only an unknown exception escaping execution is a tool
                        # failure; a runtime-finalized partial result is not.
                        output.success = False
                        output.error = (
                            "browser_execution_error: unexpected browser subagent failure; "
                            "observations and execution receipts are preserved."
                        )
                    return output
                self._record_browser_execution_failure(
                    parent_session,
                    browser_query,
                    "browser_subagent_execution_failed",
                )
                logger.error(f"[TaskTool] Subagent: {normalized_type} execution failed, error={exc}")
                raise build_error(
                    StatusCode.TOOL_TASK_TOOL_INVOKED,
                    reason=f"Subagent {normalized_type} execution failed: {exc}",
                ) from exc
            finally:
                try:
                    if owner_root is not None:
                        unregister_run_root_span(
                            owner_root,
                            session_id=sub_session_id,
                        )
                    try:
                        await cleanup_subagent_task_resources(subagent)
                    finally:
                        try:
                            if child_session is not None and affinity_enabled:
                                await kv_cache_subagent_lifecycle.finish_subagent(
                                    child_session,
                                    subagent_type=normalized_type,
                                    succeeded=succeeded,
                                )
                        finally:
                            if child_session is not None:
                                await child_session.post_run()
                finally:
                    get_agent_runtime().unbind(sub_session_id, subagent)

    @staticmethod
    def _accepts_runtime_session(subagent: Any) -> bool:
        method = getattr(subagent, "stream", None) or subagent.invoke
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return False
        return "session" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        """Execute task by delegating to a subagent.

        Args:
            inputs: input_params containing subagent_type and task description.
            **kwargs: Additional parameters, including 'session' for parent session context.

        Returns:
            subagent's final result.

        Raises:
            ToolError: If subagent creation or execution fails.
        """
        parent_session = kwargs.get("session", None)
        if not isinstance(parent_session, Session):
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason="TaskTool requires a valid session in kwargs",
            )

        normalized_type, task_description, resume_task_id, browser_capabilities = self._parse_invocation_inputs(inputs)
        runtime_parent_session_id = parent_session.get_session_id()
        browser_query: _BrowserQueryContext | None = None
        if normalized_type == "browser_agent":
            # Reserve synchronously, before creating the child. Never hold
            # the registry lock across an await or during browser execution.
            with self._browser_dispatch_lock:
                browser_query = self._prepare_browser_query(
                    parent_session, runtime_parent_session_id, task_description, resume_task_id,
                )
                if browser_query.early_output is not None:
                    return browser_query.early_output
                self._active_browser_queries[runtime_parent_session_id] = browser_query.record["query_id"]
            task_description = browser_query.task_description
            resume_task_id = browser_query.resume_task_id
        elif normalized_type == "cua_agent" and resume_task_id:
            task_description = self._focused_cua_resume_task(parent_session, resume_task_id, task_description)

        try:
            return await self._dispatch_task(
                parent_session, normalized_type, task_description, resume_task_id, browser_capabilities, browser_query,
            )
        finally:
            if browser_query is not None:
                with self._browser_dispatch_lock:
                    self._active_browser_queries.pop(runtime_parent_session_id, None)

    async def _dispatch_task(
        self,
        parent_session: Session,
        normalized_type: str,
        task_description: Any,
        resume_task_id: str,
        browser_capabilities: Optional[List[str]],
        browser_query: _BrowserQueryContext | None,
    ) -> ToolOutput:
        runtime_parent_session_id = parent_session.get_session_id()
        affinity_enabled = kv_cache_subagent_lifecycle.affinity_enabled(self.parent_agent)
        parent_cache_id = runtime_parent_session_id
        if affinity_enabled:
            parent_cache_id = kv_cache_subagent_lifecycle.resolve_subagent_parent_cache_id(parent_session)
        try:
            sub_session_id = self._build_sub_session_id(
                runtime_parent_session_id,
                normalized_type,
                str(resume_task_id or ""),
            )
        except ValueError as exc:
            raise build_error(
                StatusCode.TOOL_TASK_TOOL_INVOKED,
                reason=str(exc),
            ) from exc
        if affinity_enabled and not resume_task_id:
            sub_session_id = kv_cache_subagent_lifecycle.scope_sub_session_id(
                sub_session_id,
                runtime_parent_session_id=runtime_parent_session_id,
                parent_cache_id=parent_cache_id,
            )
        if browser_query is not None:
            browser_query.record["sub_session_id"] = sub_session_id
            self._save_browser_query_record(parent_session, browser_query.record)
        logger.info(
            f"[TaskTool] Creating subagent: {normalized_type}, "
            f"runtime_parent_session={runtime_parent_session_id}, "
            f"cache_parent_session={parent_cache_id}, sub_session={sub_session_id}"
        )

        query_summary = _summarize_task_description(task_description)
        invoke_log = "[TaskTool] Invoking subagent with isolated session: %s, subagent_type=%s, query_summary=%s"
        if normalized_type == "browser_agent" and browser_agent_log_info is not None:
            browser_agent_log_info(invoke_log, sub_session_id, normalized_type, query_summary)
        else:
            logger.info(invoke_log, sub_session_id, normalized_type, query_summary)
        subagent = self._create_subagent(
            normalized_type,
            sub_session_id,
            browser_capabilities,
            parent_session=parent_session,
            browser_query=browser_query,
        )
        outer_deadline = (
            browser_query.record["deadline_at"] if browser_query is not None
            else parent_session.get_state(EXECUTION_DEADLINE_STATE_KEY)
        )
        remaining = None
        if isinstance(outer_deadline, (int, float)) and outer_deadline > 0:
            remaining = max(0.0, outer_deadline - time.time())
        outer_timeout = asyncio.timeout(remaining)
        try:
            async with outer_timeout:
                return await self._invoke_created_subagent(
                    subagent,
                    normalized_type=normalized_type,
                    task_description=task_description,
                    sub_session_id=sub_session_id,
                    parent_session_id=runtime_parent_session_id,
                    parent_cache_id=parent_cache_id,
                    parent_session=parent_session,
                    browser_query=browser_query,
                    affinity_enabled=affinity_enabled,
                    cua_resume_task_id=(resume_task_id if normalized_type == "cua_agent" else ""),
                )
        except TimeoutError:
            if browser_query is None or not outer_timeout.expired():
                raise
            # The child may have finished reading but hit the host deadline during cleanup.
            # Preserve the runtime payload saved before that cleanup, never an empty timeout.
            browser_result = browser_query.record.get("browser_result")
            if not isinstance(browser_result, dict):
                browser_result = self._failed_browser_result("task_deadline_exhausted")
            browser_result = {**browser_result, "retryable": False}
            self._save_browser_result(parent_session, browser_query, browser_result)
            return self._existing_browser_query_output(browser_query.record, code="browser_query_deadline_expired")

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render one browser result, retaining execution facts and worker interpretation."""
        data = output.data
        answer = render_payload_text(data["output"])
        orchestration = {
            key: value for key, value in data.items() if key not in ("output", "agent_id", "resume_context")
        }
        if not orchestration or "code" in orchestration:
            return answer or "Subagent finished without output."
        browser_result = orchestration.get("browser_result")
        if isinstance(browser_result, dict):
            if not output.success:
                orchestration.update(success=False, error=output.error)
            # The runtime's output already wraps this same result. Plain legacy answers
            # are retained once, explicitly as worker text rather than execution truth.
            if answer and not self._extract_browser_result({}, answer) and not browser_result.get("summary"):
                orchestration["worker_output"] = answer
            return json.dumps({"browser_orchestration": orchestration}, ensure_ascii=False)
        block = json.dumps({"browser_orchestration": orchestration}, ensure_ascii=False)
        return f"{answer}\n\n{block}" if answer else block

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        pass


def create_task_tool(
    parent_agent: "DeepAgent",
    available_agents: str,
    language: str = "cn",
    agent_id: Optional[str] = None,
    allowed_subagent_types: Collection[str] | None = None,
) -> List[Tool]:
    """Create TaskTool instance for the given parent agent.

    Args:
        parent_agent: Parent DeepAgent instance.
        available_agents: Formatted string describing available subagent types.
        language: Language for tool parameters ('cn' or 'en').
        agent_id: Optional agent ID for unique tool ID.

    Returns:
        List containing a single TaskTool instance.
    """
    card = build_tool_card(
        name="task_tool",
        tool_id="task_tool",
        language=language,
        agent_id=agent_id,
        options=ToolCardBuildOptions(format_args={"available_agents": available_agents}),
    )
    card.call_timeout = resolve_subagent_task_timeout_s()
    if not (os.getenv(SUBAGENT_TASK_TIMEOUT_ENV) or "").strip():
        # Keep 720s visible to generic callers and on the wire as a fallback, not
        # an explicit host limit. Subsequent card assignments (even 720) are explicit.
        card.properties.setdefault("resilience", {})["timeout_s"] = card.call_timeout
        card.model_fields_set.discard("call_timeout")

    return [
        TaskTool(
            card=card,
            parent_agent=parent_agent,
            language=language,
            allowed_subagent_types=allowed_subagent_types,
        )
    ]


__all__ = [
    "DEFAULT_SUBAGENT_TASK_TIMEOUT_S",
    "SUBAGENT_TASK_TIMEOUT_ENV",
    "resolve_subagent_task_timeout_s",
    "TaskTool",
    "create_task_tool",
]
