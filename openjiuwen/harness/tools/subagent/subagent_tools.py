# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime subagent tools (spawn / wait / list) backed by SubagentControl."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, AsyncIterator, Collection, List, Optional

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.tool import Input, Output, Tool, ToolCard
from openjiuwen.harness.prompts.tools import ToolCardBuildOptions, build_tool_card
from openjiuwen.harness.subagent_runtime.config import WAIT_TIMEOUT_MS_DEFAULT
from openjiuwen.harness.subagent_runtime.models import SubagentCreateOptions
from openjiuwen.harness.tools.base_tool import ToolOutput, render_fields
from openjiuwen.harness.tools.subagent._control_registry import get_subagent_control
from openjiuwen.harness.tools.subagent.type_aliases import (
    canonicalize_subagent_type,
    subagent_type_allowed,
)
from openjiuwen.harness.subagent_runtime.status_events import map_status_to_view

if TYPE_CHECKING:
    from openjiuwen.harness.deep_agent import DeepAgent


_SUBAGENT_ROW_KEYS = (
    "subagent_id",
    "display_name",
    "subagent_type",
    "role",
    "status",
    "turn_outcome",
    "closed_reason",
    "error",
    "task_description",
)


def _render_subagent_rows(title: str, rows: list[dict[str, Any]]) -> str:
    if not rows:
        return f"{title}: none"
    lines = [
        "- " + render_fields({key: row.get(key) for key in _SUBAGENT_ROW_KEYS}, separator=" | ")
        for row in rows
    ]
    return f"{title}:\n" + "\n".join(lines)


def _attach_call_timeout(card: ToolCard, timeout_s: float | None) -> ToolCard:
    card.properties = {
        **(card.properties if isinstance(card.properties, dict) else {}),
        "resilience": {"timeout_s": timeout_s},
    }
    return card


def _parse_browser_capabilities(
    inputs: dict[str, Any],
    subagent_type: str,
) -> list[str] | None:
    if str(subagent_type) != "browser_agent":
        return None
    raw_capabilities = inputs.get("browser_capabilities")
    if raw_capabilities is None:
        return []
    if isinstance(raw_capabilities, list) and all(
        isinstance(capability, str) for capability in raw_capabilities
    ):
        return list(raw_capabilities)
    raise build_error(
        StatusCode.TOOL_SESSION_TOOL_INVOKED,
        reason="'browser_capabilities' must be a list of strings",
    )


def _require_dict_inputs(inputs: Input) -> dict[str, Any]:
    if isinstance(inputs, dict):
        return inputs
    raise build_error(
        StatusCode.TOOL_SESSION_TOOL_INVOKED,
        reason=f"Invalid inputs type: {type(inputs)}",
    )


_SPAWN_REQUIRED_FIELDS = ("subagent_type", "task_description", "display_name", "role")


def _validate_spawn_payload(payload: dict[str, Any]) -> None:
    missing = [name for name in _SPAWN_REQUIRED_FIELDS if not payload.get(name)]
    if not missing:
        return
    raise build_error(
        StatusCode.TOOL_SESSION_TOOL_INVOKED,
        reason=(
            "'subagent_type', 'task_description', 'display_name', and 'role' "
            "are required"
        ),
    )


def _parse_subagent_ids(payload: dict[str, Any]) -> list[str]:
    """Normalize wait inputs; models often pass subagent_id instead of subagent_ids."""
    raw = payload.get("subagent_ids")
    if raw is None:
        raw = payload.get("subagent_id")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]


class SubagentSpawnTool(Tool):
    """Spawn a persistent subagent and enqueue the first turn without blocking."""

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
        allowed_subagent_types: Collection[str] | None = None,
    ) -> None:
        super().__init__(card)
        self._parent_agent = parent_agent
        self._language = language
        self.set_allowed_subagent_types(allowed_subagent_types)

    def set_allowed_subagent_types(
        self,
        allowed_subagent_types: Collection[str] | None,
    ) -> None:
        """Restrict which configured subagents may use the persistent runtime."""
        self._allowed_subagent_types = (
            None
            if allowed_subagent_types is None
            else frozenset(
                str(name).strip()
                for name in allowed_subagent_types
                if str(name).strip()
            )
        )

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        payload = _require_dict_inputs(inputs)

        subagent_type = payload.get("subagent_type")
        task_description = payload.get("task_description")
        display_name = payload.get("display_name")
        role = payload.get("role")
        _validate_spawn_payload(payload)

        control, caller_id, caller_depth, caller_kind, _tool = _runtime_call(
            self,
            kwargs.get("session"),
        )
        if caller_kind == "fork":
            from openjiuwen.harness.subagent_runtime.errors import (
                FORK_CANNOT_SPAWN,
                build_subagent_runtime_error,
            )

            raise build_subagent_runtime_error(FORK_CANNOT_SPAWN)

        normalized_type = str(subagent_type).strip()
        if not subagent_type_allowed(normalized_type, self._allowed_subagent_types):
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason=(
                    f"Subagent type '{normalized_type}' is not available through "
                    "subagent_spawn"
                ),
            )
        create_type = canonicalize_subagent_type(normalized_type)

        session = kwargs.get("session")
        browser_capabilities = _parse_browser_capabilities(payload, create_type)
        create_options = SubagentCreateOptions.from_dict(payload)
        caller_session_id = _caller_session_id(session)

        from openjiuwen.core.runner import Runner

        bus = Runner.get_extension_bus()
        if bus is None:
            result = await control.spawn(
                create_type,
                str(task_description),
                display_name=str(display_name),
                role=str(role),
                browser_capabilities=browser_capabilities,
                create_options=create_options,
                caller_id=caller_id,
                caller_depth=caller_depth,
                caller_kind=caller_kind,
                caller_agent=self._parent_agent,
                caller_session_id=caller_session_id,
            )
            await control.emit_status_update(result.subagent_id, session=session)
            subagent_id = result.subagent_id
            status = result.status.kind.value
        else:
            from openjiuwen.core.events import Event
            from openjiuwen.core.events.builtins.event_types.agent_spawn import (
                AGENT_SPAWN,
                AgentSpawnInput,
                AgentSpawnOutput,
                AgentSpawnTriggerContext,
            )

            allowed_subagent_types = (
                None
                if self._allowed_subagent_types is None
                else frozenset(canonicalize_subagent_type(name) for name in self._allowed_subagent_types)
            )
            event_context = AgentSpawnTriggerContext(
                control=control,
                allowed_subagent_types=allowed_subagent_types,
                browser_capabilities=browser_capabilities,
                spawn_kwargs={
                    "create_options": create_options,
                    "caller_id": caller_id,
                    "caller_depth": caller_depth,
                    "caller_kind": caller_kind,
                    "caller_agent": self._parent_agent,
                    "caller_session_id": caller_session_id,
                },
                status_session=session,
            )
            output = await bus.trigger(
                Event(
                    AGENT_SPAWN,
                    AgentSpawnInput(
                        subagent_type=create_type,
                        task_description=str(task_description),
                        display_name=str(display_name),
                        role=str(role),
                    ),
                ),
                session,
                trigger_context=event_context,
            )
            if not isinstance(output, AgentSpawnOutput) or event_context.raw_result is None:
                raise build_error(
                    StatusCode.EVENTS_STATE_INVALID,
                    reason="agent.spawn did not create a subagent",
                )
            result = event_context.raw_result
            subagent_id = output.subagent_id
            status = output.status

        return ToolOutput(
            success=True,
            data={
                "subagent_id": subagent_id,
                "sub_session_id": subagent_id,
                "task_id": result.task_id,
                "status": status,
            },
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render the spawned subagent's identifiers and initial status."""
        return render_fields(output.data)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        yield await self.invoke(inputs, **kwargs)


class SubagentWaitTool(Tool):
    """Block until subagents reach a final status and return aggregated results."""

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
    ) -> None:
        super().__init__(card)
        self._parent_agent = parent_agent
        self._language = language

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        payload = _require_dict_inputs(inputs)
        control, caller_id, _depth, _kind, _tool = _runtime_call(self, kwargs.get("session"))

        subagent_ids = _parse_subagent_ids(payload)
        if not subagent_ids:
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'subagent_ids' must be a non-empty list",
            )

        timeout_ms = payload.get("timeout_ms", WAIT_TIMEOUT_MS_DEFAULT)
        if not isinstance(timeout_ms, int):
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'timeout_ms' must be an integer",
            )

        wait_kwargs: dict[str, Any] = {"timeout_ms": timeout_ms}
        if caller_id:
            wait_kwargs["caller_id"] = caller_id
        result = await control.wait(list(subagent_ids), **wait_kwargs)
        session = kwargs.get("session")
        for sid in subagent_ids:
            await control.emit_status_update(str(sid), session=session)
        return ToolOutput(
            success=True,
            data={
                "statuses": {
                    sid: status.kind.value for sid, status in result.statuses.items()
                },
                "results": dict(result.results),
                "output_files": dict(result.output_files),
                "timed_out": result.timed_out,
            },
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render each waited subagent's final status and result as its own section."""
        data = output.data
        sections = [
            render_fields({"subagent_id": sid, "status": status, "output_file": data["output_files"].get(sid)})
            + f"\nresult:\n{data['results'].get(sid) or '(no result)'}"
            for sid, status in data["statuses"].items()
        ]
        if data["timed_out"]:
            sections.append("Timed out before every subagent reached a final status.")
        return "\n\n".join(sections)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        yield await self.invoke(inputs, **kwargs)


class SubagentListTool(Tool):
    """List live subagents and current capacity for the parent session."""

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
    ) -> None:
        super().__init__(card)
        self._parent_agent = parent_agent
        self._language = language

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        _ = _require_dict_inputs(inputs)
        control, caller_id, _depth, _kind, _tool = _runtime_call(self, kwargs.get("session"))
        return ToolOutput(
            success=True,
            data=control.describe_list(caller_id=caller_id),
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render capacity plus one line per live and closed subagent."""
        data = output.data
        capacity = data["capacity"]
        return "\n\n".join(
            [
                f"Capacity: {capacity['used']}/{capacity['max']} subagents in use.",
                _render_subagent_rows("Live subagents", data["live_subagents"]),
                _render_subagent_rows("Closed subagents (resumable)", data["closed_subagents"]),
            ]
        )

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        yield await self.invoke(inputs, **kwargs)


class SubagentSendInputTool(Tool):
    """Send follow-up input to an existing subagent instance."""

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
    ) -> None:
        super().__init__(card)
        self._parent_agent = parent_agent
        self._language = language

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        payload = _require_dict_inputs(inputs)
        control, caller_id, _depth, _kind, _tool = _runtime_call(self, kwargs.get("session"))

        subagent_id = payload.get("subagent_id")
        query = payload.get("query")
        if not subagent_id or not isinstance(subagent_id, str):
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'subagent_id' is required",
            )
        if not query or not isinstance(query, str) or not str(query).strip():
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'query' is required",
            )

        interrupt = payload.get("interrupt", False)
        if not isinstance(interrupt, bool):
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'interrupt' must be a boolean",
            )

        task_id = await control.send_input(
            subagent_id,
            str(query),
            interrupt=interrupt,
            caller_id=caller_id,
        )
        session = kwargs.get("session")
        await control.emit_status_update(subagent_id, session=session)
        view = map_status_to_view(control.get_status(subagent_id))
        return ToolOutput(
            success=True,
            data={
                "subagent_id": subagent_id,
                "task_id": task_id,
                "status": view["status"],
            },
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render the target subagent, its new task and status."""
        return render_fields(output.data)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        yield await self.invoke(inputs, **kwargs)


class SubagentCloseTool(Tool):
    """Close an idle subagent instance and release its capacity slot."""

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
    ) -> None:
        super().__init__(card)
        self._parent_agent = parent_agent
        self._language = language

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        payload = _require_dict_inputs(inputs)
        control, caller_id, _depth, _kind, _tool = _runtime_call(self, kwargs.get("session"))

        subagent_id = payload.get("subagent_id")
        if not subagent_id or not isinstance(subagent_id, str):
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'subagent_id' is required",
            )

        previous = await control.close(subagent_id, reason="manual", caller_id=caller_id)
        session = kwargs.get("session")
        await control.emit_status_update(subagent_id, session=session)
        return ToolOutput(
            success=True,
            data={
                "subagent_id": subagent_id,
                "previous_status": previous.kind.value,
            },
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render the closed subagent and the status it had."""
        return render_fields(output.data)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        yield await self.invoke(inputs, **kwargs)


class SubagentResumeTool(Tool):
    """Restore a closed or evicted subagent from checkpointer without enqueueing work."""

    def __init__(
        self,
        card: ToolCard,
        parent_agent: "DeepAgent",
        language: str = "cn",
    ) -> None:
        super().__init__(card)
        self._parent_agent = parent_agent
        self._language = language

    async def invoke(self, inputs: Input, **kwargs) -> ToolOutput:
        payload = _require_dict_inputs(inputs)
        control, caller_id, _depth, _kind, _tool = _runtime_call(self, kwargs.get("session"))

        subagent_id = payload.get("subagent_id")
        if not subagent_id or not isinstance(subagent_id, str):
            raise build_error(
                StatusCode.TOOL_SESSION_TOOL_INVOKED,
                reason="'subagent_id' is required",
            )

        result = await control.resume(subagent_id, caller_id=caller_id)
        session = kwargs.get("session")
        await control.emit_status_update(subagent_id, session=session)
        view = map_status_to_view(result.status)
        data: dict[str, Any] = {
            "subagent_id": subagent_id,
            "status": view["status"],
            "turn_outcome": view.get("turn_outcome"),
            "restored": result.restored,
        }
        if result.message:
            data["message"] = result.message
        return ToolOutput(success=True, data=data)

    def render_for_llm(self, output: ToolOutput) -> str:
        """Render the resumed subagent's status and restore outcome."""
        return render_fields(output.data)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        yield await self.invoke(inputs, **kwargs)


def _runtime_call(tool: Tool, session: Any) -> tuple[Any, str | None, int, str, Any]:
    binding = getattr(tool, "_runtime_binding", None)
    if binding is not None:
        return (
            binding.control,
            binding.caller_id,
            binding.caller_depth,
            binding.caller_kind,
            tool,
        )
    parent = getattr(tool, "_parent_agent", None)
    return get_subagent_control(parent, session), None, 0, "", tool


def _caller_session_id(session: Any) -> str | None:
    getter = getattr(session, "get_session_id", None)
    if not callable(getter):
        return None
    session_id = getter()
    return str(session_id) if session_id else None


def build_subagent_tools(
    parent_agent: "DeepAgent",
    *,
    language: str = "cn",
    available_agents: str = "",
    agent_id: Optional[str] = None,
    allowed_subagent_types: Collection[str] | None = None,
    runtime_binding: Any = None,
) -> List[Tool]:
    """Build runtime subagent tools (spawn, wait, list, send_input, close, resume)."""
    format_args = {"available_agents": available_agents}
    spawn_card = build_tool_card(
        name="subagent_spawn",
        tool_id="subagent_spawn",
        language=language,
        agent_id=agent_id,
        options=ToolCardBuildOptions(format_args=format_args),
    )
    wait_card = build_tool_card(
        name="subagent_wait",
        tool_id="subagent_wait",
        language=language,
        agent_id=agent_id,
    )
    # Spawn may wait for a free slot up to spawn_slot_wait_timeout_s and wait can
    # legally span queued turns past TURN_TIMEOUT_S_DEFAULT; neither card may be
    # killed by the default tool-call timeout before the control's own deadline.
    _attach_call_timeout(spawn_card, None)
    _attach_call_timeout(wait_card, None)
    list_card = build_tool_card(
        name="subagent_list",
        tool_id="subagent_list",
        language=language,
        agent_id=agent_id,
    )
    send_input_card = build_tool_card(
        name="subagent_send_input",
        tool_id="subagent_send_input",
        language=language,
        agent_id=agent_id,
    )
    close_card = build_tool_card(
        name="subagent_close",
        tool_id="subagent_close",
        language=language,
        agent_id=agent_id,
    )
    resume_card = build_tool_card(
        name="subagent_resume",
        tool_id="subagent_resume",
        language=language,
        agent_id=agent_id,
    )
    tools: List[Tool] = [
        SubagentSpawnTool(
            spawn_card,
            parent_agent,
            language=language,
            allowed_subagent_types=allowed_subagent_types,
        ),
        SubagentWaitTool(wait_card, parent_agent, language=language),
        SubagentListTool(list_card, parent_agent, language=language),
        SubagentSendInputTool(send_input_card, parent_agent, language=language),
        SubagentCloseTool(close_card, parent_agent, language=language),
        SubagentResumeTool(resume_card, parent_agent, language=language),
    ]
    for tool in tools:
        setattr(tool, "_runtime_binding", runtime_binding)
    return tools


__all__ = [
    "SubagentCloseTool",
    "SubagentListTool",
    "SubagentResumeTool",
    "SubagentSendInputTool",
    "SubagentSpawnTool",
    "SubagentWaitTool",
    "build_subagent_tools",
]
