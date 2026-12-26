# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Skill-gated tool disclosure for ``SkillUseRail``.

Extracted from ``SkillUseRail`` so the disclosure mechanics — the governed
name computation, the session-authoritative disclosed-tools map, the
``tool_call`` relay execution, the direct-call interception and the
per-model-call visibility filter — live next to the state they manage,
while the rail keeps only the lifecycle hooks and thin delegations.

The disclosure model
====================

SKILL.md front matter ``metadata.include_tools`` is the single opt-in: a
governed tool never enters the static tools array (the array stays constant
across the conversation, prompt-cache friendly), its schema travels with the
skill activation result (AFTER_TOOL_CALL rewrite), and the model invokes it
through the ``tool_call`` relay. Session state is the only authority for
what has been disclosed; sessionless runs get invoke-scoped slots keyed by
the invoke's ModelContext.
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool.mcp.base import (
    mcp_model_tool_name,
    mcp_model_tool_prefix,
)
from openjiuwen.core.single_agent.interrupt.exception import ToolInterruptException
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.skills.skill_lifecycle_events import (
    ROOT_SKILL_FILE,
    _tool_call_succeeded,
    normalize_relative_file_path,
)
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.tools.tool_discovery.tool_call import RelayedToolOutput

# Interop constants with ProgressiveToolRail, read-only: when progressive tool
# is also active, its ``tool_call`` relay and session authorization state are
# shared surfaces. Importing the constants couples us to their names only —
# progressive is NOT required to be enabled for skill-gated disclosure.
try:
    from openjiuwen.harness.rails.progressive_tool_rail import (
        _DISCOVERED_TOOLS_KEY as _PROGRESSIVE_DISCOVERED_KEY,
        _NESTED_TOOL_CALL_KEY as _PROGRESSIVE_NESTED_KEY,
    )
except Exception:  # pragma: no cover - defensive: progressive module restructure
    _PROGRESSIVE_DISCOVERED_KEY = None
    _PROGRESSIVE_NESTED_KEY = None

# Marks a tool call dispatched by this rail's own ``tool_call`` relay, so the
# direct-call interception lets the nested execution through.
_SKILL_RELAY_NESTED_KEY = "__skill_relay_nested_tool_call__"

# Tool names the direct-call interception never applies to: the skill
# lifecycle tools themselves and the relay wrapper.
_INTERCEPT_EXEMPT_TOOL_NAMES = frozenset({"skill_tool", "skill_complete", "tool_call"})

# Session state key holding disclosed skill tools, as a JSON-encoded mapping
# ``{skill_name: [model-facing tool name, ...]}``. JSON keeps tool names that
# contain dots from being split into nested paths by session state.
_DISCLOSED_SKILL_TOOLS_KEY = "skill_disclosed_tools"


def _extract_ability_names(tools: Any) -> List[str]:
    """Model-facing names from resolver output (Tool / ToolCard / str items)."""
    if tools is None:
        return []
    items = tools if isinstance(tools, (list, tuple)) else [tools]
    names: List[str] = []
    for item in items:
        if isinstance(item, str):
            name = item.strip()
        else:
            name = str(getattr(getattr(item, "card", None), "name", "") or getattr(item, "name", "") or "").strip()
        if name:
            names.append(name)
    return names


def is_relay_dispatched(extra: Any) -> bool:
    """Whether this call was dispatched by this rail's own ``tool_call`` relay.

    Only the skill rail's nested flag is recognized: after governed cards are
    pinned DIRECT (excluded from ProgressiveToolRail's deferred catalog),
    progressive's relay can never legitimately dispatch a governed name, so
    accepting its nested flag would only open a bypass through progressive's
    ``tool_call``. A progressive-relayed call to a governed name is rejected
    by the direct-call interception instead (fail-closed).
    """
    if not isinstance(extra, dict):
        return False
    return _SKILL_RELAY_NESTED_KEY in extra


def reject_tool_call(ctx: AgentCallbackContext, message: str) -> None:
    """Prevent execution and provide a normal tool result to the model."""
    inputs = getattr(ctx, "inputs", None)
    tool_call = getattr(inputs, "tool_call", None)
    tool_call_id = str(getattr(tool_call, "id", "") or "")
    if not tool_call_id:
        tool_call_id = "unknown-tool-call"
    from openjiuwen.core.foundation.llm.schema.message import ToolMessage

    if hasattr(ctx, "extra"):
        ctx.extra["_skip_tool"] = True
    if inputs is not None:
        inputs.tool_result = {"error": message, "success": False}
        inputs.tool_msg = ToolMessage(content=message, tool_call_id=tool_call_id)


def parse_tool_args(inputs: Any) -> Optional[dict]:
    """Parse a tool call's arguments into a dict.

    ``ToolCall.arguments`` arrives as a raw JSON string; unparseable or
    non-dict arguments yield ``None``.
    """
    tool_args = getattr(inputs, "tool_args", None)
    if isinstance(tool_args, str):
        try:
            tool_args = json.loads(tool_args)
        except (TypeError, ValueError):
            return None
    return tool_args if isinstance(tool_args, dict) else None


def skill_name_from_tool_args(inputs: Any) -> str:
    """Read ``skill_name`` from a tool call's arguments ("" when absent)."""
    tool_args = parse_tool_args(inputs)
    if tool_args is None:
        return ""
    return str(tool_args.get("skill_name", "") or "").strip()


def completed_skill_name(inputs: Any) -> str:
    """Read the completed skill's name from a ``skill_complete`` call.

    Checks the call arguments first, then the tool message metadata —
    the two sources the framework's skill-lifecycle convention reads.
    """
    name = skill_name_from_tool_args(inputs)
    if name:
        return name
    tool_msg = getattr(inputs, "tool_msg", None)
    metadata = getattr(tool_msg, "metadata", None)
    meta_name = metadata.get("skill_name") if isinstance(metadata, dict) else None
    if isinstance(meta_name, str) and meta_name.strip():
        return meta_name.strip()
    return ""


def relayed_result(target_name: str, target_result: Any) -> Dict[str, Any]:
    """The wrapper's ``result`` and, when the target returned images, its
    ``multimodal`` payload hoisted to the top level.

    The agent hands a tool's images to the model from the tool's own
    ``data["multimodal"]``, so the images move up out of the nested
    result instead of being carried twice.
    """
    target_data = getattr(target_result, "data", None)
    has_multimodal = (
        isinstance(target_result, ToolOutput)
        and isinstance(target_data, dict)
        and bool(target_data.get("multimodal"))
    )
    if not has_multimodal:
        return {"name": target_name, "result": target_result}
    rest = {key: value for key, value in target_data.items() if key != "multimodal"}
    return {
        "name": target_name,
        "result": target_result.model_copy(update={"data": rest}),
        "multimodal": target_data["multimodal"],
    }


@dataclass(frozen=True)
class GovernedNames:
    """The governed-name sets shared by the filter, interception and relay."""

    exact_names: frozenset
    unknown_prefixes: Tuple[str, ...]
    instance_names: frozenset


def is_governed_tool_name(name: str, governed: GovernedNames) -> bool:
    """Whether a tool name is governed by this rail (relay-only access)."""
    return (
        name in governed.exact_names
        or (bool(governed.unknown_prefixes) and name.startswith(governed.unknown_prefixes))
        or (bool(governed.instance_names) and name in governed.instance_names)
    )


class SkillToolDisclosure:
    """Disclosure collaborator for one ``SkillUseRail``.

    Owns the sessionless disclosed-tools state and implements the
    disclosure / relay / interception / pruning mechanics. Reads the rail's
    governed sources (instance tools, resolver, owned MCP servers, live
    skill view) through the rail reference and is driven by the rail's
    lifecycle hooks.
    """

    def __init__(self, rail: Any, current_skill_name_fn: Callable[..., Any]):
        """Initialize the disclosure collaborator.

        Args:
            rail: The owning ``SkillUseRail`` — provides the governed tool
                sources (``skill_tool_instances`` / ``skill_tool_resolver``
                / ``owned_mcp_servers`` …) and the live skill view
                (``skills`` / ``skill_cache`` / ``get_skills_for_session``)
                through its public read-only properties.
            current_skill_name_fn: ``get_current_skill_name`` — passed in
                (not imported) because it lives in the rail's module, which
                imports this one.
        """
        self._rail = rail
        self._current_skill_name_fn = current_skill_name_fn
        # Sessionless fallback store for the disclosed-tools map, used when
        # the run has no session state to persist into.
        self.disclosed_without_session: Dict[str, List[str]] = {}
        # Per-invocation sessionless disclosure slots, keyed by the invoke's
        # ModelContext id with a strong reference kept alongside the slot
        # (a live entry can never be hit by id reuse). Popped at the invoke
        # boundaries; an invoke that skips both boundaries leaves a bounded
        # leak until the rail is dropped.
        self.disclosed_by_context: Dict[int, Tuple[Any, Dict[str, List[str]]]] = {}

    # ------------------------------------------------------------------
    # Direct-call interception (relay is the only path)
    # ------------------------------------------------------------------

    def intercept_direct_call(self, ctx: AgentCallbackContext) -> None:
        """Reject direct calls to governed tools; the relay is the only path.

        Governed tools stay out of the static tools array, but the model may
        still emit a direct call by name (hallucinated or remembered). The
        call is rejected with a message pointing at ``tool_call``, unless it
        was dispatched by this rail's relay (nested flag) or by
        ProgressiveToolRail's relay (its own nested flag).
        """
        if not self.governance_enabled():
            return
        if is_relay_dispatched(getattr(ctx, "extra", None)):
            return
        inputs = getattr(ctx, "inputs", None)
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if not tool_name or tool_name in _INTERCEPT_EXEMPT_TOOL_NAMES:
            return
        if is_governed_tool_name(tool_name, self.governed_tool_names()):
            reject_tool_call(
                ctx,
                f"Skill-gated tool '{tool_name}' is not directly callable. "
                "Activate the listing skill with skill_tool, then invoke it "
                "through tool_call with {\"name\": ..., \"args\": {...}}.",
            )

    # ------------------------------------------------------------------
    # Relay execution
    # ------------------------------------------------------------------

    async def relay_tool(
        self,
        name: str,
        args: Dict[str, Any],
        session: Any,
        callback_context: AgentCallbackContext,
    ) -> ToolOutput:
        """Execute one skill-gated tool through AbilityManager (relay mode).

        ``tool_call`` is a stable model-visible wrapper; the target name is
        resolved only after checking this session's skill disclosure (plus
        ProgressiveToolRail's discovered state for interop), then dispatched
        through the normal AbilityManager execution path so target tool
        rails, permissions, timeouts and error handling remain active.

        Unified-relay tradeoff (F3 plan A, option a): when this rail wins the
        ``tool_call`` binding, it serves BOTH the skill-gated channel
        (authorize via skill disclosure) and the ordinary progressive channel
        (authorize via ``_PROGRESSIVE_DISCOVERED_KEY``). The core invariant of
        the progressive channel — "a name must have been returned by
        ``tool_search`` before it can be called" — is preserved by the
        discovered-state union check below. Two progressive-relay integrity
        checks are NOT replicated here, by deliberate design tradeoff rather
        than oversight:

        - **Schema fingerprint validation**: ProgressiveToolRail's
          ``_call_discovered_tool`` stores each searched card's fingerprint at
          ``tool_search`` time and rejects a ``tool_call`` whose current card
          fingerprint differs (a schema-drift / TOCTOU guard). This relay does
          not recompute or compare fingerprints, so a tool whose schema
          changed between ``tool_search`` and ``tool_call`` is still
          dispatched. The skill-gated channel is unaffected (its schemas
          travel with the skill activation appendix, not via ``tool_search``).
        - **Discovery trace append**: ProgressiveToolRail records a
          search→call trace for observability; this relay does not append to
          it. Calls dispatched here are invisible to progressive's trace.

        Reintroducing these would mean duplicating progressive's private
        fingerprint/trace logic here (drift-prone, couples this module to
        progressive internals). If a future security requirement makes the
        fingerprint guard mandatory, prefer modifying ProgressiveToolRail to
        consult skill disclosure over duplicating its checks here.
        """
        target_name = str(name or "").strip()
        if not target_name:
            return ToolOutput(success=False, error="tool_call requires a non-empty tool name.")

        context = getattr(callback_context, "context", None)
        authorized = self.get_disclosed_tool_names(session, context)
        if _PROGRESSIVE_DISCOVERED_KEY is not None and session is not None:
            raw = None
            get_state = getattr(session, "get_state", None)
            if callable(get_state):
                try:
                    raw = get_state(_PROGRESSIVE_DISCOVERED_KEY)
                except Exception:
                    raw = None
            if isinstance(raw, list):
                authorized |= {str(item).strip() for item in raw if str(item).strip()}
        if target_name not in authorized:
            return ToolOutput(
                success=False,
                error=(
                    f"Skill-gated tool '{target_name}' is not authorized in this "
                    "session. Activate the skill that lists it (skill_tool) first."
                ),
            )

        ability_manager = getattr(getattr(callback_context, "agent", None), "ability_manager", None)
        card = ability_manager.get(target_name) if ability_manager is not None else None
        if card is None:
            return ToolOutput(
                success=False,
                error=f"Skill-gated tool '{target_name}' is no longer registered.",
            )

        outer_call = getattr(getattr(callback_context, "inputs", None), "tool_call", None)
        outer_call_id = str(getattr(outer_call, "id", "tool_call") or "tool_call")
        target_call = ToolCall(
            id=f"{outer_call_id}:target",
            type="function",
            name=target_name,
            arguments=json.dumps(args or {}, ensure_ascii=False),
        )

        extra = getattr(callback_context, "extra", None)
        if not isinstance(extra, dict):
            extra = {}
            callback_context.extra = extra
        # Set this rail's nested flag (our direct-call interception lets the
        # nested execution through) AND ProgressiveToolRail's nested flag, so
        # an ordinary DEFERRED tool dispatched through this unified relay
        # also passes ProgressiveToolRail's ``before_tool_call`` (which only
        # recognizes its own key). Governed tools are pinned DIRECT, so they
        # pass progressive's interception regardless; ordinary DEFERRED tools
        # need the progressive key. F3 plan A unified-relay contract.
        extra[_SKILL_RELAY_NESTED_KEY] = True
        if _PROGRESSIVE_NESTED_KEY is not None:
            extra[_PROGRESSIVE_NESTED_KEY] = True
        try:
            results = await ability_manager.execute(
                ctx=callback_context,
                tool_call=target_call,
                session=session,
                parallel_tool_calls=False,
            )
        except ToolInterruptException:
            raise
        except Exception as exc:
            return ToolOutput(success=False, error=str(exc))
        finally:
            extra.pop(_SKILL_RELAY_NESTED_KEY, None)
            if _PROGRESSIVE_NESTED_KEY is not None:
                extra.pop(_PROGRESSIVE_NESTED_KEY, None)

        if not results:
            return ToolOutput(
                success=False,
                error=f"Skill-gated tool '{target_name}' returned no execution result.",
            )
        target_result, target_message = results[0]
        if isinstance(target_result, ToolInterruptException):
            raise target_result

        # The target's message already holds its model-facing rendering (plus
        # any AFTER_TOOL_CALL rewrite). The wrapper relays that text to the
        # model out of band; the structured fields stay exactly what upper
        # layers stream as the tool result.
        target_message_content = str(getattr(target_message, "content", "") or "")
        # Failure detection mirrors ProgressiveToolRail._call_discovered_tool:
        # a ToolOutput marks failure on ``success is False``; a rail's
        # ``before_tool_call`` rejection arrives as a plain dict whose
        # ``success`` is read via ``get``; a ``None`` result with an
        # execution-error message prefix is the no-resilience-rail error path
        # of a tool that raised.
        target_success = getattr(target_result, "success", None)
        if isinstance(target_result, dict):
            target_success = target_result.get("success", None)
        if target_success is False:
            return RelayedToolOutput(
                success=False,
                error=str(
                    (target_result.get("error") if isinstance(target_result, dict) else None)
                    or getattr(target_result, "error", None)
                    or target_message_content
                ),
                rendered_text=target_message_content,
            )
        if target_result is None and target_message_content.startswith(
            ("Ability execution error:", "Tool execution error:", "[Interrupted]")
        ):
            return ToolOutput(success=False, error=target_message_content)
        return RelayedToolOutput(
            success=True,
            data=relayed_result(target_name, target_result),
            rendered_text=target_message_content,
        )

    # ------------------------------------------------------------------
    # Activation disclosure
    # ------------------------------------------------------------------

    def governance_enabled(self) -> bool:
        """Whether this rail owns tools that only a skill activation may reveal."""
        return (
            bool(self._rail.owned_mcp_servers)
            or self._rail.skill_tool_resolver is not None
            or bool(self._rail.skill_tool_instances)
        )

    def is_governable_skill_tool_name(self, name: str) -> bool:
        """Whether a resolver-returned name is a candidate this rail can gate.

        Mirrors the governed-name computation of
        ``filter_undisclosed_skill_tools`` exactly: instance names, the
        owned servers' *actually listed* model-facing names, and the
        conservative prefix fallback only while an owned server's names were
        never loaded. A name that merely shares the prefix — e.g. an
        agent-level ``mcp_srv_extra_*`` tool next to an owned ``srv`` — is
        not governable (the filter's exact set never hides it), so it is
        rejected here instead of entering the disclosure map as a no-op that
        only pretends the skill gated it.
        """
        if name in self._rail.skill_tool_instance_names:
            return True
        for mcp_config in self._rail.owned_mcp_servers:
            known = self._rail.owned_mcp_underlying_names.get(mcp_config.server_id)
            prefix = mcp_model_tool_prefix(mcp_config.server_name)
            if known is None:
                # Names never loaded: the same conservative prefix fallback
                # the filter uses (fail-closed window).
                if name.startswith(prefix):
                    return True
            elif name in {f"{prefix}{tool}" for tool in known}:
                return True
        return False

    def find_skill_for_disclosure(self, skill_name: str, session: Any) -> Optional[Any]:
        """Locate the activated skill's metadata, live view first.

        The live view (``rail.skills``, then the scan cache) is the same
        source ``_sync_governance_allowlist`` reads, so include_tools-driven
        disclosure and the allowlist cannot diverge when a SKILL.md is edited
        mid-session. The session baseline is a start-of-session snapshot and
        serves only as a last resort (a skill that is no longer on disk —
        whose tools the live allowlist has stopped admitting anyway).
        """
        for skill in self._rail.skills:
            if skill.name == skill_name:
                return skill
        for skill in self._rail.skill_cache.values():
            if skill.name == skill_name:
                return skill
        try:
            for skill in self._rail.get_skills_for_session(session):
                if skill.name == skill_name:
                    return skill
        except Exception:
            logger.debug("[SkillUseRail] session skill lookup failed", exc_info=True)
        return None

    async def disclose_on_activation(self, ctx: AgentCallbackContext, inputs: Any) -> None:
        """Disclose the activated skill's ``include_tools`` for this session."""
        if not self.governance_enabled():
            return
        # Success follows the framework's own convention (``_tool_call_succeeded``):
        # ``tool_result.success`` is authoritative when present, with a
        # fallback to the tool message content when the result object is
        # missing — strictly requiring ``success is True`` would leave a
        # successful read undisclosed on paths that fill only ``tool_msg``.
        if not _tool_call_succeeded(
            getattr(inputs, "tool_msg", None), getattr(inputs, "tool_result", None)
        ):
            return
        tool_args = parse_tool_args(inputs)
        if tool_args is None:
            return
        # Only the root SKILL.md read itself discloses; reading a helper file
        # inside the skill directory does not. The path is normalized with
        # the framework's own root-file determination so that e.g.
        # ``./SKILL.md`` or a backslash path is judged exactly like
        # ``is_root_skill_load`` judges it.
        if normalize_relative_file_path(tool_args.get("relative_file_path")) != ROOT_SKILL_FILE:
            return
        skill_name = str(tool_args.get("skill_name", "") or "").strip()
        if not skill_name:
            return

        session = getattr(ctx, "session", None)
        context = getattr(ctx, "context", None)
        skill = self.find_skill_for_disclosure(skill_name, session)
        include_names = list(getattr(skill, "include_tools", None) or []) if skill is not None else []
        if not include_names:
            return

        names = await self.resolve_disclosure_names(include_names, session)
        if not names:
            return
        disclosed = self.load_disclosed_map(session, context)
        merged = sorted(set(disclosed.get(skill_name, [])) | set(names))
        disclosed[skill_name] = merged
        self.save_disclosed_map(session, disclosed, context)
        logger.info(
            "[SkillUseRail] skill '%s' disclosed tools for this session: %s",
            skill_name,
            merged,
        )
        # Relay mode: the gated tools never enter the static tools array, so
        # their schemas travel with the skill activation result instead —
        # the model reads them together with the SKILL.md body and invokes
        # the tools through ``tool_call``.
        self.append_relayed_schemas(inputs, merged)

    def append_relayed_schemas(self, inputs: Any, disclosed_names: Sequence[str]) -> None:
        """Append the disclosed tools' schemas to the skill_tool result.

        AFTER_TOOL_CALL rewrites of ``tool_msg`` / ``tool_result`` are a
        supported channel, so the appendix reaches the model as part of the
        skill activation's normal tool message.
        """
        try:
            appendix = self.build_relayed_schema_appendix(disclosed_names)
            if not appendix:
                return
            tool_msg = getattr(inputs, "tool_msg", None)
            content = getattr(tool_msg, "content", None)
            if isinstance(content, str) and content:
                tool_msg.content = f"{content}\n\n{appendix}"
            tool_result = getattr(inputs, "tool_result", None)
            data = getattr(tool_result, "data", None)
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                data["content"] = f"{data['content']}\n\n{appendix}"
        except Exception:
            # Appendix is an enrichment, never a failure of the activation.
            logger.debug("[SkillUseRail] appending relayed schemas failed", exc_info=True)

    def build_relayed_schema_appendix(self, disclosed_names: Sequence[str]) -> str:
        """Render the authorized tools' schemas for the model."""
        if not disclosed_names:
            return ""
        blocks: List[str] = []
        for model_name in disclosed_names:
            schema = self.governed_tool_schema(model_name)
            if schema is None:
                continue
            parameters = schema.get("parameters") or {}
            try:
                parameters_json = json.dumps(parameters, ensure_ascii=False)
            except (TypeError, ValueError):
                parameters_json = str(parameters)
            blocks.append(
                f"### {model_name}\n{schema.get('description', '')}\n"
                f"parameters: {parameters_json}"
            )
        if not blocks:
            return ""
        return (
            "## Authorized tools (call via tool_call with {\"name\": ..., \"args\": {...}})\n"
            + "\n\n".join(blocks)
        )

    def governed_tool_schema(self, model_name: str) -> Optional[Dict[str, Any]]:
        """Schema of a governed model-facing name, or None if unavailable."""
        if model_name in self._rail.skill_tool_instance_names:
            for instance in self._rail.skill_tool_instances:
                card = getattr(instance, "card", None)
                if str(getattr(card, "name", "") or "") == model_name:
                    return {
                        "description": str(getattr(card, "description", "") or ""),
                        "parameters": getattr(card, "input_params", None) or {},
                    }
            return None
        for mcp_config in self._rail.owned_mcp_servers:
            prefix = mcp_model_tool_prefix(mcp_config.server_name)
            if model_name.startswith(prefix):
                underlying = model_name[len(prefix):]
                schema = self._rail.owned_mcp_tool_schemas.get(mcp_config.server_id, {}).get(underlying)
                if schema is not None:
                    return schema
        return None

    async def resolve_disclosure_names(
        self, include_names: Sequence[str], session: Any
    ) -> List[str]:
        """Map ``include_tools`` entries to model-facing tool names.

        With a ``skill_tools`` resolver each name is resolved through it (sync
        or async); the resolver is the candidate-pool cap — a name it answers
        with nothing stays undisclosed. With list-form ``skill_tools``:
        include entries matching an instance tool's registered name are
        disclosed under that name (the deepagents ``tools=[BaseTool, ...]``
        counterpart), and remaining names are matched against the owned MCP
        servers' underlying tool names, disclosed under their
        ``mcp_<server_name>_<tool>`` model-facing names.
        """
        if self._rail.skill_tool_resolver is not None:
            resolved_names: List[str] = []
            for tool_name in include_names:
                try:
                    resolved = self._rail.skill_tool_resolver(tool_name, session)
                    if inspect.isawaitable(resolved):
                        resolved = await resolved
                except Exception as exc:
                    # A failed resolution stays undisclosed (fail-closed).
                    logger.warning(
                        "[SkillUseRail] skill tool resolver failed for '%s': %s",
                        tool_name,
                        exc,
                    )
                    continue
                for name in self.normalize_resolver_tool_names(
                    _extract_ability_names(resolved)
                ):
                    # Contract check: the resolver may only return candidates
                    # this rail governs (owned MCP tools / instance-form skill
                    # tools). Anything else — an agent-level tool, another
                    # rail's server — is unconditionally visible by design and
                    # is dropped with a warning, so the disclosure map never
                    # records a name the per-call filter cannot gate (which
                    # would silently bypass the skill-gated disclosure).
                    if self.is_governable_skill_tool_name(name):
                        resolved_names.append(name)
                    else:
                        logger.warning(
                            "[SkillUseRail] skill tool resolver returned '%s' for '%s', "
                            "which is not an owned MCP tool or an instance-form skill "
                            "tool; dropping it (pass such tools as skill_tools "
                            "instances to gate them)",
                            name,
                            tool_name,
                        )
            return resolved_names

        names: List[str] = [
            tool_name
            for tool_name in include_names
            if tool_name in self._rail.skill_tool_instance_names
        ]
        for tool_name in include_names:
            for mcp_config in self._rail.owned_mcp_servers:
                if tool_name in self._rail.owned_mcp_underlying_names.get(mcp_config.server_id, set()):
                    names.append(mcp_model_tool_name(mcp_config.server_name, tool_name))
        return names

    def normalize_resolver_tool_names(self, names: List[str]) -> List[str]:
        """Map resolver-returned names onto the model-facing tool names.

        A resolver may answer with the MCP tool *instances* it picked from a
        pool (the deepagents resolver contract); those carry the underlying,
        unprefixed ``card.name``. Disclosure is compared against the
        model-facing ``mcp_<server_name>_<tool>`` names in the per-call
        filter, so an owned server's underlying name is prefixed here.
        Already-prefixed names and non-MCP (instance) names pass through.
        """
        prefixes = tuple(
            mcp_model_tool_prefix(mcp_config.server_name) for mcp_config in self._rail.owned_mcp_servers
        )
        normalized: List[str] = []
        for name in names:
            if prefixes and name.startswith(prefixes):
                normalized.append(name)
                continue
            for mcp_config in self._rail.owned_mcp_servers:
                if name in self._rail.owned_mcp_underlying_names.get(mcp_config.server_id, set()):
                    normalized.append(mcp_model_tool_name(mcp_config.server_name, name))
                    break
            else:
                normalized.append(name)
        return normalized

    # ------------------------------------------------------------------
    # Disclosure state (session-authoritative)
    # ------------------------------------------------------------------

    def revoke_disclosed_skill_tools(
        self, session: Any, skill_name: Optional[str] = None, context: Any = None
    ) -> None:
        """Drop the completed skill's disclosed tools (skill_complete).

        Args:
            session: Session whose disclosure map to update.
            skill_name: The completed skill, taken from the skill_complete
                call's ``skill_name`` argument when available; falls back to
                the current attribution (``current_skill_name``).
            context: The invoke's ModelContext — keys the sessionless slot.
        """
        if not skill_name:
            skill_name = self._current_skill_name_fn(session)
        if not skill_name:
            return
        disclosed = self.load_disclosed_map(session, context)
        if skill_name in disclosed:
            removed = disclosed.pop(skill_name)
            self.save_disclosed_map(session, disclosed, context)
            logger.info(
                "[SkillUseRail] skill '%s' complete; revoked disclosed tools: %s",
                skill_name,
                removed,
            )

    def sessionless_disclosed_slot(self, context: Any) -> Optional[Dict[str, List[str]]]:
        """The sessionless disclosed-tools store for one invocation.

        ``context`` is the callback context's ModelContext — the one object
        shared by every model call and tool call of a single invoke. When it
        is available the disclosure map is keyed by ``id(context)`` **with a
        strong reference to the context kept alongside**, so a live entry
        can never be hit by id reuse (the referenced object owns its id
        while the entry exists). Slots whose invoke skipped both boundary
        hooks (aborted invoke) linger until the rail is dropped — a bounded
        leak. ``None`` (no context reachable) falls back to the legacy
        instance-level table, which is serial-invokes-only.
        """
        if context is None:
            return None
        key = id(context)
        entry = self.disclosed_by_context.get(key)
        if entry is None or entry[0] is not context:
            # No entry, or a stale one left behind after a (theoretical)
            # id-reuse race: (re)bind to the live context.
            slot: Dict[str, List[str]] = {}
            self.disclosed_by_context[key] = (context, slot)
            return slot
        return entry[1]

    def drop_sessionless_disclosed_slot(self, context: Any) -> None:
        """Drop this invocation's sessionless disclosure slot (boundary)."""
        if context is not None:
            self.disclosed_by_context.pop(id(context), None)

    def load_disclosed_map(self, session: Any, context: Any = None) -> Dict[str, List[str]]:
        """Read ``{skill_name: [model-facing tool names]}`` for this session.

        A session that provides ``get_state`` is authoritative: an absent or
        unparsable value means nothing has been disclosed *for that session*,
        and the in-process fallback is deliberately not consulted —
        otherwise a fresh session on the same rail would inherit the tools an
        earlier session disclosed (a cross-session visibility leak). The
        fallback serves only sessionless runs (``session is None`` or no
        ``get_state``): keyed by the invoke's ModelContext when available
        (isolating concurrent invokes), else the legacy instance-level table
        — and either way invoke-scoped, so one invoke's model calls share a
        disclosure while the next sessionless invoke starts clean.
        """
        if session is not None and callable(getattr(session, "get_state", None)):
            try:
                raw = session.get_state(_DISCLOSED_SKILL_TOOLS_KEY)
            except Exception:
                logger.debug("[SkillUseRail] read disclosed tools failed", exc_info=True)
                return {}
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except (TypeError, ValueError):
                    raw = None
            if isinstance(raw, dict):
                return {
                    str(key): [str(v) for v in value if str(v).strip()]
                    for key, value in raw.items()
                    if isinstance(value, list)
                }
            return {}
        slot = self.sessionless_disclosed_slot(context)
        if slot is None:
            return {k: list(v) for k, v in self.disclosed_without_session.items()}
        return {k: list(v) for k, v in slot.items()}

    def save_disclosed_map(self, session: Any, disclosed: Dict[str, List[str]], context: Any = None) -> None:
        """Persist the disclosed-tools map for this session.

        Mirrors the authority rule of :meth:`load_disclosed_map`: a session
        that provides ``get_state`` owns its disclosure state, so the map is
        persisted through ``update_state`` and is **never** mirrored into the
        in-process fallback — otherwise a later sessionless run on the same
        rail would read the session's disclosures back (a cross-run
        visibility leak). The sessionless fallback is keyed by the invoke's
        ModelContext when available — concurrent sessionless invokes each
        get their own slot — and otherwise uses the instance-level table,
        which ``before_invoke`` / ``after_invoke`` clear so the next
        sessionless invoke starts clean.
        """
        if session is not None and callable(getattr(session, "get_state", None)):
            if callable(getattr(session, "update_state", None)):
                try:
                    session.update_state(
                        {
                            _DISCLOSED_SKILL_TOOLS_KEY: json.dumps(
                                disclosed, ensure_ascii=False, sort_keys=True
                            )
                        }
                    )
                except Exception:
                    logger.debug("[SkillUseRail] persist disclosed tools failed", exc_info=True)
            return
        slot = self.sessionless_disclosed_slot(context)
        if slot is None:
            self.disclosed_without_session = {k: list(v) for k, v in disclosed.items()}
        else:
            slot.clear()
            slot.update({k: list(v) for k, v in disclosed.items()})

    def get_disclosed_tool_names(self, session: Any, context: Any = None) -> Set[str]:
        """Union of every skill's disclosed names, pruned to the current view.

        A disclosure records what an activation revealed *at that moment*.
        When a later refresh shrinks ``metadata.include_tools`` or removes
        the granting skill, the stale names must stop counting — otherwise a
        deleted skill's tools stay visible (most concretely for instance
        tools, which no allowlist covers) and a re-added name would become
        visible again without a fresh activation. Pruning at read time keeps
        the session map untouched while making the filter follow the
        "edit the include_tools line, next invoke takes effect" semantics.

        With a ``skill_tools`` resolver the pruning is skipped: the resolver
        owns the name mapping, and its disclosed names cannot be re-derived
        from the include_tools union — pruning would misjudge them stale.
        (A resolver configuration excludes instance tools, so the
        allowlist-less instance leak does not apply there, and MCP listing
        is still capped by the allowlist.)
        """
        disclosed: Set[str] = set()
        for names in self.load_disclosed_map(session, context).values():
            disclosed.update(names)
        if not disclosed:
            return set()
        if self._rail.skill_tool_resolver is not None:
            return disclosed
        return disclosed & self.current_disclosable_names()

    def current_disclosable_names(self) -> Set[str]:
        """Model-facing names the current include_tools union still admits.

        Instance-governed names and owned-server MCP names derived from the
        live skill view — the same source the allowlist sync reads, so the
        filter and the ability cap cannot diverge on what a disclosure may
        still reveal.
        """
        union: Set[str] = set()
        for skill in self._rail.skills:
            union.update(skill.include_tools or [])
        names: Set[str] = set()
        for tool_name in union:
            if tool_name in self._rail.skill_tool_instance_names:
                names.add(tool_name)
            for mcp_config in self._rail.owned_mcp_servers:
                if tool_name in self._rail.owned_mcp_underlying_names.get(mcp_config.server_id, set()):
                    names.add(mcp_model_tool_name(mcp_config.server_name, tool_name))
        return names

    # ------------------------------------------------------------------
    # Per-model-call visibility filter
    # ------------------------------------------------------------------

    def filter_undisclosed_skill_tools(self, ctx: AgentCallbackContext) -> None:
        """Keep governed skill tools out of the static model-facing tools array.

        Relay mode: governed tools NEVER appear in the array — before or after
        disclosure — so the array content is constant across the conversation
        (prompt-cache friendly). The model receives their schemas with the
        skill activation result and invokes them through the ``tool_call``
        relay; per-session authorization is enforced by the relay and the
        direct-call interception, not by the array.

        Governed names are the model-facing tools of the owned MCP servers
        and the registered instance-form skill tools. MCP membership is
        decided exactly (``mcp_<server_name>_<tool>`` for a tool the owned
        server actually lists) so that a server whose name merely *extends*
        an owned server's name — e.g. an agent-level ``srv_extra`` next to an
        owned ``srv`` — is never caught by the prefix. A server whose tool
        names are *known to be empty* (listed, zero tools; or a failed
        listing) governs nothing. Only a server whose names were **never
        loaded** (no entry — task-loop paths that reach the model before
        ``before_invoke``) falls back to a conservative prefix match, which
        keeps gating fail-closed.
        """
        governed = self.governed_tool_names()
        if not governed.exact_names and not governed.unknown_prefixes and not governed.instance_names:
            return
        inputs = getattr(ctx, "inputs", None)
        tools = getattr(inputs, "tools", None)
        if not isinstance(tools, list) or not tools:
            return
        filtered = []
        for tool in tools:
            if is_governed_tool_name(str(getattr(tool, "name", "") or ""), governed):
                continue
            filtered.append(tool)
        if len(filtered) != len(tools):
            logger.debug(
                "[SkillUseRail] keeping %d governed skill tool(s) out of the model call",
                len(tools) - len(filtered),
            )
        inputs.tools = filtered

    def governed_tool_names(self) -> GovernedNames:
        """Compute the governed-name sets (exact MCP + instances + fallback)."""
        exact_mcp_names: Set[str] = set()
        unknown_prefixes: List[str] = []
        for mcp_config in self._rail.owned_mcp_servers:
            known = self._rail.owned_mcp_underlying_names.get(mcp_config.server_id)
            prefix = mcp_model_tool_prefix(mcp_config.server_name)
            if known is None:
                unknown_prefixes.append(prefix)
            else:
                exact_mcp_names.update(f"{prefix}{tool}" for tool in known)
        return GovernedNames(
            exact_names=frozenset(exact_mcp_names),
            unknown_prefixes=tuple(unknown_prefixes),
            instance_names=frozenset(self._rail.skill_tool_instance_names),
        )


__all__ = [
    "GovernedNames",
    "SkillToolDisclosure",
    "_DISCLOSED_SKILL_TOOLS_KEY",
    "_INTERCEPT_EXEMPT_TOOL_NAMES",
    "_PROGRESSIVE_DISCOVERED_KEY",
    "_PROGRESSIVE_NESTED_KEY",
    "_SKILL_RELAY_NESTED_KEY",
    "_extract_ability_names",
    "completed_skill_name",
    "is_governed_tool_name",
    "is_relay_dispatched",
    "parse_tool_args",
    "reject_tool_call",
    "relayed_result",
    "skill_name_from_tool_args",
]
