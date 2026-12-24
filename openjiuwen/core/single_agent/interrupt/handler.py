# -*- coding: UTF-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine import ModelContext
from openjiuwen.core.foundation.llm import AssistantMessage, ToolMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.session.agent import Session
from openjiuwen.core.session.interaction.interaction import InteractionOutput
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.session.stream.base import OutputSchema
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.interrupt.response import (
    InterruptRequest,
    ToolCallInterruptRequest,
)
from openjiuwen.core.single_agent.interrupt.state import INTERRUPTION_KEY, RESUME_USER_INPUT_KEY
from openjiuwen.core.single_agent.interrupt.state import (
    ToolInterruptEntry,
    ToolInterruptionState,
    RESUME_START_ITERATION_KEY, INTERRUPT_AUTO_CONFIRM_KEY,
    RESUME_BATCH_ALLOW_KEYS,
    APPROVAL_OWNER, HOST_PERMISSION_OWNER, RESUME_PERMISSION_CALL_IDS,
)
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, InvokeInputs

if TYPE_CHECKING:
    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent

_RESUME_USER_INPUT_KEY_METADATA = "resume_user_input_key"


@dataclass
class ResumeContext:
    """handle_resume 函数的上下文参数封装"""
    state: ToolInterruptionState
    user_input: Any
    ctx: AgentCallbackContext
    context: ModelContext
    session: Optional[Session] = None
    invoke_inputs: Optional[InvokeInputs] = None
    # Callback to execute tool calls. Passed from ReActAgent to avoid accessing protected member.
    # This fixes the Codex G.CLS.11 violation (accessing protected member outside class/subclass).
    execute_tool_call: Optional[Callable] = None


class ToolInterruptHandler:

    def __init__(self, agent: 'ReActAgent'):
        self._agent = agent
        self._key = INTERRUPTION_KEY

    def build_interrupt_state(
            self,
            results: list,
            tool_calls: list,
            ai_message: AssistantMessage,
            iteration: int,
            original_query: str = "",
    ) -> tuple[Optional[ToolInterruptionState], list]:

        interrupted_tools, payloads, auto_confirm_mapping = self._collect_interrupts(
            results, tool_calls
        )

        if not interrupted_tools:
            return None, []

        state = ToolInterruptionState(
            ai_message=ai_message,
            iteration=iteration,
            interrupted_tools=interrupted_tools,
            original_query=original_query,
            auto_confirm_mapping=auto_confirm_mapping,
        )

        return state, payloads

    @staticmethod
    def _is_sub_agent_interrupt(result: Any) -> bool:
        """Check if result is a sub-agent interrupt dict."""
        if isinstance(result, tuple) and len(result) >= 1:
            tool_result = result[0]
        else:
            tool_result = result

        return (
            isinstance(tool_result, dict)
            and tool_result.get("result_type") == "interrupt"
            and "interrupt_ids" in tool_result
        )

    @staticmethod
    def _process_sub_agent_interrupt(
            tool_result: dict,
            tool_call,
            interrupt_entries: Dict[str, ToolInterruptEntry],
            id_mappings: Dict[str, str],
            sub_agent_outputs: list,
    ) -> None:
        """Process sub-agent interrupt result."""
        sub_ids = tool_result.get("interrupt_ids", [])
        sub_state = tool_result.get("state", [])

        interrupt_requests: Dict[str, InterruptRequest] = {}
        for output in sub_state:
            inner_id = output.payload.id
            request_value = output.payload.value
            if isinstance(request_value, InterruptRequest):
                interrupt_requests[inner_id] = request_value

        interrupt_entries[tool_call.id] = ToolInterruptEntry(
            tool_call=tool_call,
            interrupt_requests=interrupt_requests,
        )
        for inner_id in sub_ids:
            id_mappings[inner_id] = tool_call.id

        sub_agent_outputs.extend(sub_state)

    def save(self, state: ToolInterruptionState, session: Optional[Session]) -> None:
        """Save tool interruption state to session."""
        if session:
            session.update_state({self._key: state})

    def load(self, session: Optional[Session]) -> Optional[ToolInterruptionState]:
        """Load tool interruption state from session."""
        if session:
            return session.get_state(self._key)
        return None

    def clear(self, session: Optional[Session]) -> None:
        """Clear tool interruption state from session."""
        if session:
            session.update_state({self._key: None})

    @staticmethod
    def _handle_tool_interrupt_exception(
            tool_result: ToolInterruptException,
            tool_call: ToolCall,
            interrupted_tools: Dict[str, ToolInterruptEntry],
            payloads: list,
            auto_confirm_mapping: Dict[str, str],
    ) -> None:
        tc = tool_result.tool_call or tool_call
        outer_id = tc.id
        inner_id = outer_id

        interrupted_tools[outer_id] = ToolInterruptEntry(
            tool_call=tc,
            interrupt_requests={inner_id: tool_result.request},
        )

        payload = ToolCallInterruptRequest.from_tool_call(
            request=tool_result.request,
            tool_call=tc,
        )
        payloads.append((inner_id, payload))

        auto_confirm_mapping[inner_id] = tool_result.request.auto_confirm_key

    @staticmethod
    def _handle_sub_agent_interrupt(
            tool_result: Any,
            tool_call: ToolCall,
            interrupted_tools: Dict[str, ToolInterruptEntry],
            payloads: list,
            auto_confirm_mapping: Dict[str, str],
    ) -> None:
        outer_id = tool_call.id

        if isinstance(tool_result, tuple) and len(tool_result) >= 1:
            actual_tool_result = tool_result[0]
        else:
            actual_tool_result = tool_result

        sub_state = actual_tool_result.get("state", [])
        interrupt_requests: Dict[str, InterruptRequest] = {}

        for output in sub_state:
            if not isinstance(output, OutputSchema):
                continue
            payload = output.payload
            if not isinstance(payload, InteractionOutput):
                continue

            inner_id = payload.id
            payload_obj = payload.value

            if isinstance(payload_obj, ToolCallInterruptRequest):
                interrupt_requests[inner_id] = payload_obj
                payloads.append((inner_id, output))
                if payload_obj.auto_confirm_key:
                    auto_confirm_mapping[inner_id] = payload_obj.auto_confirm_key

        if outer_id not in interrupted_tools:
            interrupted_tools[outer_id] = ToolInterruptEntry(
                tool_call=tool_call,
                interrupt_requests=interrupt_requests,
                is_sub_agent=True,
            )

    def _collect_interrupts(
            self,
            results: list,
            tool_calls: list,
    ) -> tuple[Dict[str, ToolInterruptEntry], list, Dict[str, str]]:
        """Collect tool interrupts and sub-agent interrupts.

        Returns:
            interrupted_tools: outer_id -> ToolInterruptEntry
            payloads: List[Tuple[inner_id, payload]]
            auto_confirm_mapping: inner_id -> auto_confirm_key
        """
        interrupted_tools: Dict[str, ToolInterruptEntry] = {}
        payloads: list = []
        auto_confirm_mapping: Dict[str, str] = {}

        for i, (tool_result, tool_msg) in enumerate(results):
            tool_call = tool_calls[i]

            if isinstance(tool_result, ToolInterruptException):
                self._handle_tool_interrupt_exception(
                    tool_result, tool_call, interrupted_tools, payloads, auto_confirm_mapping
                )
            elif self._is_sub_agent_interrupt(tool_result):
                self._handle_sub_agent_interrupt(
                    tool_result, tool_call, interrupted_tools, payloads, auto_confirm_mapping
                )

        return interrupted_tools, payloads, auto_confirm_mapping

    @staticmethod
    def build_interrupt_result(
            payloads: list = None,
    ) -> Dict[str, object]:
        """Build interrupt result from payloads.

        Args:
            payloads: List[(inner_id, payload)], payload is OutputSchema
        """

        interrupt_ids = []
        state_outputs = []

        if payloads:
            for idx, (inner_id, payload) in enumerate(payloads):
                interrupt_ids.append(inner_id)
                if isinstance(payload, OutputSchema):
                    state_outputs.append(payload)
                else:
                    state_outputs.append(
                        OutputSchema(
                            type=INTERACTION,
                            index=idx,
                            payload=InteractionOutput(
                                id=inner_id,
                                value=payload
                            )
                        )
                    )

        return {
            "result_type": "interrupt",
            "state": state_outputs,
            "interrupt_ids": interrupt_ids,
        }

    async def commit_interrupt(
            self,
            state: ToolInterruptionState,
            context: ModelContext,
            session: Optional[Session],
            invoke_inputs: InvokeInputs,
            sub_agent_outputs: list = None,
    ) -> Dict[str, object]:
        """Persist tool interruption state and return interrupt dict.

        Emit interaction chunks to the stream at commit time rather than after
        the agent returns, so they are not lost when close_stream runs.
        """
        await self._agent.context_engine.save_contexts(session)
        self.save(state, session)
        result = self.build_interrupt_result(sub_agent_outputs)
        schemas = result.get("state", [])
        if isinstance(schemas, list) and schemas and session is not None:
            try:
                for schema in schemas:
                    await session.write_stream(schema)
                result["_interaction_emitted"] = True
            except Exception as exc:
                logger.warning(
                    "[ToolInterruptHandler] emit interaction chunks failed, "
                    "will rely on later write_interrupt_to_stream: %s",
                    exc,
                )
        invoke_inputs.result = result
        return result

    @staticmethod
    async def write_interrupt_to_stream(
            result: Dict[str, Any],
            session: Session,
    ) -> None:
        """Write tool interrupt result to session stream.

        Skip when commit_interrupt has already emitted, to avoid duplicates.
        """
        if result.get("_interaction_emitted"):
            return

        schemas = result.get("state", [])
        if not isinstance(schemas, list):
            schemas = []

        for schema in schemas:
            await session.write_stream(schema)

    async def abandon_unmatched_confirm_interrupt(
            self,
            state: ToolInterruptionState,
            session: Optional[Session],
            context: Optional[ModelContext],
    ) -> None:
        """Close leftover permission HITL without reemitting the same ASK.

        Re-writing the original ``tool_call_id`` is swallowed by RelayClaw
        dedup after the card was dismissed. Write a cancelled ``ToolMessage``
        instead, then clear ``INTERRUPTION_KEY`` so the unmatched input can
        be admitted as a new query.
        """
        pending = _pending_confirm_tool_calls(state)
        try:
            await _append_cancelled_tool_results(context, pending)
        except Exception:
            logger.warning(
                "[ToolInterruptHandler] failed to write cancelled tool results; "
                "still clearing leftover confirm interrupt",
                exc_info=True,
            )
        self.clear(session)

    async def handle_resume(
            self,
            resume_ctx: ResumeContext,
    ) -> Optional[Dict[str, object]]:
        """Process resume step.

        Execute once per outer_id (tool/subagent), not per inner_id.
        Returns interrupt dict if still waiting, or None to continue ReAct loop.
        """
        state = resume_ctx.state
        user_input = resume_ctx.user_input
        ctx = resume_ctx.ctx
        context = resume_ctx.context
        session = resume_ctx.session
        invoke_inputs = resume_ctx.invoke_inputs

        resume_iteration = state.iteration
        logger.info(f"Resuming tool interrupt from iteration {resume_iteration + 1}")

        self._save_auto_confirm_from_state(state, user_input, session)

        resume_user_input_keys = self._resume_user_input_keys_for_state(state)
        ctx.extra.update({key: user_input for key in resume_user_input_keys})

        # Batch-scoped allow keys (P3-2 批次级授权): collect the batch-allow
        # keys (tool name + argument fingerprint) of sibling calls the user
        # already approved in this batch, so the replay skips re-asking only
        # for identical un-approved calls. Falls back to no keys on any parse
        # failure — fail-closed (no privilege expansion).
        batch_allow_keys = self._collect_batch_allow_keys(state, user_input)
        if batch_allow_keys:
            ctx.extra[RESUME_BATCH_ALLOW_KEYS] = batch_allow_keys
            logger.info(
                "[ToolInterruptHandler] resume batch allow keys: %s",
                sorted(batch_allow_keys),
            )

        tools_to_execute = []
        for outer_id, entry in state.interrupted_tools.items():
            tc = copy.deepcopy(entry.tool_call)
            if entry.is_sub_agent:
                tc = self._build_sub_agent_resume_tool_call(tc, user_input)
            tools_to_execute.append(tc)

        try:
            if tools_to_execute:
                # Unlike the input keys, ownership must not spread across a mixed batch.
                permission_call_ids = set()
                for call_id, entry in state.interrupted_tools.items():
                    if entry.is_sub_agent or call_id != entry.tool_call.id:
                        continue
                    request = entry.interrupt_requests.get(call_id)
                    if request is not None and request.metadata.get(APPROVAL_OWNER) == HOST_PERMISSION_OWNER:
                        permission_call_ids.add(call_id)
                ctx.extra[RESUME_PERMISSION_CALL_IDS] = frozenset(permission_call_ids)
                execute_tool_call = resume_ctx.execute_tool_call
                async with AbilityManager.tool_batch_scope(session):
                    results = await execute_tool_call(
                        ctx, tools_to_execute, session, context,
                    )
            else:
                results = []
        finally:
            for resume_user_input_key in resume_user_input_keys:
                ctx.extra.pop(resume_user_input_key, None)
            ctx.extra.pop(RESUME_BATCH_ALLOW_KEYS, None)
            ctx.extra.pop(RESUME_PERMISSION_CALL_IDS, None)

        new_interrupted_tools, sub_agent_outputs, auto_confirm_mapping = self._collect_interrupts(
            results, tools_to_execute
        )

        state.interrupted_tools = new_interrupted_tools
        state.auto_confirm_mapping = auto_confirm_mapping

        if new_interrupted_tools:
            return await self.commit_interrupt(state, context, session, invoke_inputs, sub_agent_outputs)

        ctx.extra[RESUME_START_ITERATION_KEY] = resume_iteration + 1
        return None

    @staticmethod
    def _resume_user_input_keys_for_state(state: ToolInterruptionState) -> set[str]:
        """Return all ctx.extra keys that should expose the current resume input."""
        resume_keys: set[str] = set()
        needs_generic_key = False
        for entry in state.interrupted_tools.values():
            for request in entry.interrupt_requests.values():
                metadata = request.metadata if isinstance(request.metadata, dict) else {}
                resume_user_input_key = metadata.get(_RESUME_USER_INPUT_KEY_METADATA)
                if not isinstance(resume_user_input_key, str) or not resume_user_input_key:
                    needs_generic_key = True
                    continue

                resume_keys.add(resume_user_input_key)

        if needs_generic_key or not resume_keys:
            resume_keys.add(RESUME_USER_INPUT_KEY)
        return resume_keys

    @staticmethod
    def _collect_batch_allow_keys(
            state: ToolInterruptionState,
            user_input: Any,
    ) -> set:
        """Collect batch-allow keys of sibling calls approved in this batch.

        Scans ``user_input.user_inputs`` (keyed by tool_call_id) for approved
        confirm payloads, maps each back to its interrupted tool call and
        computes its batch-allow key (tool name + argument fingerprint, see
        :func:`compute_batch_allow_key`). Only approved answers contribute —
        rejected and unanswered siblings keep asking. Returns an empty set on
        any structural mismatch — fail-closed (no privilege expansion).
        """
        if not isinstance(user_input, InteractiveInput):
            return set()
        user_inputs = getattr(user_input, "user_inputs", None)
        if not isinstance(user_inputs, dict) or not user_inputs:
            return set()

        # Deferred import: harness rail module depends on core interrupt
        # modules; importing at module level risks circular imports.
        from openjiuwen.harness.rails.security.tool_security_rail import (
            compute_batch_allow_key,
        )

        keys: set = set()
        for entry in state.interrupted_tools.values():
            tc = getattr(entry, "tool_call", None)
            tc_id = getattr(tc, "id", None)
            if not tc_id:
                continue
            value = user_inputs.get(tc_id)
            if value is None:
                continue
            approved = False
            if isinstance(value, dict):
                approved = bool(value.get("approved"))
            else:
                approved = bool(getattr(value, "approved", False))
            if not approved:
                continue
            try:
                key = compute_batch_allow_key(tc)
            except Exception:
                key = ""
            if key:
                keys.add(key)
        return keys

    @staticmethod
    def _save_auto_confirm_from_state(
            state: ToolInterruptionState,
            user_input: Any,
            session: Optional[Session],
    ) -> None:
        """Save auto-confirm config from user input to session state."""
        if session is None:
            return

        if not isinstance(user_input, InteractiveInput):
            return

        config = session.get_state(INTERRUPT_AUTO_CONFIRM_KEY) or {}
        if not isinstance(config, dict):
            config = {}

        for inner_id, user_value in user_input.user_inputs.items():
            if isinstance(user_value, dict) and user_value.get("auto_confirm"):
                auto_confirm_key = state.auto_confirm_mapping.get(inner_id)
                if auto_confirm_key:
                    config[auto_confirm_key] = True

        session.update_state({INTERRUPT_AUTO_CONFIRM_KEY: config})

    @staticmethod
    def _build_sub_agent_resume_tool_call(tool_call: ToolCall, user_input: Any) -> ToolCall:
        """Build tool call for sub-agent resume with proper user input.

        Keep a runtime dict (``query`` may be ``InteractiveInput``) on
        ``tool_call.arguments`` so ``AbilityManager`` can hand the object
        through ``preparsed_tool_args``. Do not ``serialize`` here:
        ``default=str`` would turn ``InteractiveInput`` into a dead repr
        and break sub-agent resume. Persistence stays on the ability /
        codec boundary, which writes only the JSON-safe subset.
        """
        try:
            args = json.loads(tool_call.arguments) if isinstance(tool_call.arguments, str) else tool_call.arguments
        except (json.JSONDecodeError, TypeError):
            args = {}

        if not isinstance(args, dict):
            args = {}
        else:
            args = dict(args)

        args["query"] = user_input
        tool_call.arguments = args
        return tool_call


def _pending_confirm_tool_calls(state: ToolInterruptionState) -> list[tuple[str, str]]:
    pending: list[tuple[str, str]] = []
    seen: set[str] = set()
    interrupted = getattr(state, "interrupted_tools", None)
    if not isinstance(interrupted, dict):
        return pending
    for outer_id, entry in interrupted.items():
        tool_call = getattr(entry, "tool_call", None)
        tool_call_id = str(getattr(tool_call, "id", "") or outer_id or "").strip()
        if not tool_call_id or tool_call_id in seen:
            continue
        seen.add(tool_call_id)
        pending.append((tool_call_id, str(getattr(tool_call, "name", "") or "tool")))
    return pending


async def _append_cancelled_tool_results(
        context: Optional[ModelContext],
        pending: list[tuple[str, str]],
) -> None:
    if context is None or not pending:
        return

    existing: set[str] = set()
    getter = getattr(context, "get_messages", None)
    if callable(getter):
        try:
            messages = list(getter() or [])
        except Exception:
            messages = []
        for message in messages:
            tool_call_id = ""
            if isinstance(message, ToolMessage):
                tool_call_id = str(message.tool_call_id or "")
            elif isinstance(message, dict):
                tool_call_id = str(message.get("tool_call_id") or "")
            if tool_call_id:
                existing.add(tool_call_id)

    to_add = [
        ToolMessage(
            content=(
                "[Tool execution interrupted] Tool "
                f"{tool_name} was interrupted, no result available."
            ),
            tool_call_id=tool_call_id,
        )
        for tool_call_id, tool_name in pending
        if tool_call_id and tool_call_id not in existing
    ]
    if not to_add:
        return

    adder = getattr(context, "add_messages", None)
    if not callable(adder):
        return
    result = adder(to_add)
    if hasattr(result, "__await__"):
        await result
