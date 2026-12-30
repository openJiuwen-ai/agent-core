# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Skill-gated tool disclosure for ``SkillUseRail``.

Extracted from ``SkillUseRail`` so the disclosure mechanics — the claimed-name
computation, the session-authoritative disclosed-tools map and the activation
pre-activation routing — live next to the state they manage, while the rail
keeps only the lifecycle hooks and thin delegations.

The disclosure model
====================

SKILL.md front matter ``metadata.include_tools`` is the single opt-in: it
claims AGENT-LEVEL registered cards (``create_deep_agent(tools=[...])`` by
card name, ``mcps=[...]`` by bare underlying name — the framework maps the
prefix). A claimed card is flagged ``searchable: False`` (out of the
searchable catalog) and unlocked ONLY through the pre-activation protocol
rail (``ProgressiveToolRail``): an activation pre-activates the claimed
names on the session's native channel, and the model calls them through the
protocol rail's ``tool_call``.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

from openjiuwen.core.common.logging import logger
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.skills.skill_lifecycle_events import (
    ROOT_SKILL_FILE,
    _tool_call_succeeded,
    normalize_relative_file_path,
)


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


class SkillToolDisclosure:
    """Disclosure collaborator for one ``SkillUseRail``.

    Owns the sessionless disclosed-tools state and implements the
    disclosure / claimed-name resolution / revocation mechanics. Reads the
    live skill view (``skills`` / ``skill_cache`` /
    ``get_skills_for_session``) through the rail reference and is driven by
    the rail's lifecycle hooks.
    """

    def __init__(self, rail: Any, current_skill_name_fn: Callable[..., Any]):
        """Initialize the disclosure collaborator.

        Args:
            rail: The owning ``SkillUseRail`` — provides the live skill
                view (``skills`` / ``skill_cache`` /
                ``get_skills_for_session``) through its public read-only
                properties, and the agent-level card lookups.
            current_skill_name_fn: ``get_current_skill_name`` — passed in
                (not imported) because it lives in the rail's module, which
                imports this one.
        """
        self._rail = rail
        self._current_skill_name_fn = current_skill_name_fn

    # ------------------------------------------------------------------
    # Claimed names (agent-level governance)
    # ------------------------------------------------------------------

    def governance_enabled(self) -> bool:
        """Whether this rail governs tools that only a skill activation may
        reveal: the include_tools union claims agent-level cards.
        """
        return bool(self.agent_claimed_tool_names())

    def find_skill_for_disclosure(self, skill_name: str, session: Any) -> Optional[Any]:
        """Locate the activated skill's metadata, live view first.

        The live view (``rail.skills``, then the scan cache) is the same
        source the claimed-name computation reads, so include_tools-driven
        governance cannot diverge when a SKILL.md is edited mid-session. The
        session baseline is a start-of-session snapshot and serves only as a
        last resort (a skill that is no longer on disk).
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

    def agent_claimed_tool_names(self) -> Set[str]:
        """Agent-level card names the include_tools union claims.

        Every include_tools entry is a candidate claim (a bare MCP tool name
        resolves to the server's prefixed model name at flagging and
        pre-activation time). The protocol rail's guard (registered DEFERRED
        searchable-False card) is the final admission check (fail-closed).
        """
        union: Set[str] = set()
        for skill in self._rail.skills:
            union.update(skill.include_tools or [])
        return union

    async def resolve_disclosure_names(
        self,
        include_names: Sequence[str],
        session: Any,
        *,
        agent: Any = None,
    ) -> List[str]:
        """Map ``include_tools`` entries to their registered tool names.

        An include_tools entry claims an agent-level registered card: an
        ordinary tool keeps its bare card name, while an entry naming an
        agent-level MCP server's tool by its bare underlying name maps to
        that server's prefixed model-facing name. The protocol rail's guard
        (registered ToolCard ∧ DEFERRED ∧ searchable: False) is the actual
        admission check — a claimed name that is not registered or not
        flagged is skipped there (fail-closed).
        """
        names: List[str] = []
        for tool_name in include_names:
            if tool_name not in self.agent_claimed_tool_names():
                continue
            mapped = self._rail.resolve_tool_name(tool_name, agent)
            names.append(mapped if mapped is not None else tool_name)
        return names

    # ------------------------------------------------------------------
    # Activation disclosure
    # ------------------------------------------------------------------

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

        names = await self.resolve_disclosure_names(
            include_names, session, agent=getattr(ctx, "agent", None)
        )
        if not names:
            return
        # Pre-activation protocol (duck-typed rail): delegate the unlock to
        # the host rail's native channel — it records the authorization, the
        # current schema fingerprints (drift guard) and the discovery trace,
        # and its ``tool_call`` serves the calls. This rail's own disclosed
        # map is NOT written: the protocol rail's session state is the single
        # authority while it is mounted.
        disclosure_rail = self._rail.disclosure_rail
        if disclosure_rail is not None:
            agent = getattr(ctx, "agent", None)
            activated = disclosure_rail.pre_activate_tools(
                session, names, source=skill_name, agent=agent
            )
            if not activated:
                return
            logger.info(
                "[SkillUseRail] skill '%s' pre-activated tools via %s: %s",
                skill_name,
                type(disclosure_rail).__name__,
                activated,
            )
            # The gated cards never enter the static tools array (DEFERRED)
            # and never appear in tool_search results (searchable: False), so
            # their schemas travel with the skill activation result instead:
            # the model reads them together with the SKILL.md body and calls
            # them through the host rail's ``tool_call``.
            self.append_relayed_schemas(inputs, activated)
            return
        # No protocol rail (progressive_tool_enabled=False): the governed
        # tools degraded to ordinary directly-visible tools at resolve time,
        # so an activation has no unlock channel to drive — a disclosed-map
        # write would be dead state (no filter admits it, no relay consumes
        # it). No-op.
        return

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
        """Schema of a governed (claimed) model-facing name, or None.

        The governed cards are agent-level registrations
        (``create_deep_agent(tools=[...])`` / ``mcps=[...]``): the schema is
        resolved through the rail's ability-manager lookup hook, which also
        maps a bare MCP name onto the server's prefixed model name.
        """
        lookup = getattr(self._rail, "lookup_registered_tool_schema", None)
        if callable(lookup):
            return lookup(model_name)
        return None

    # ------------------------------------------------------------------
    # Disclosure state (session-authoritative)
    # ------------------------------------------------------------------

    def revoke_disclosed_skill_tools(
        self, session: Any, skill_name: Optional[str] = None, context: Any = None
    ) -> None:
        """Drop the completed skill's disclosed tools (skill_complete).

        Args:
            session: Session whose disclosure state to update.
            skill_name: The completed skill, taken from the skill_complete
                call's ``skill_name`` argument when available; falls back to
                the current attribution (``current_skill_name``).
            context: The invoke's ModelContext — keys the sessionless slot.
        """
        if not skill_name:
            skill_name = self._current_skill_name_fn(session)
        if not skill_name:
            return
        # Pre-activation protocol: revoke exactly this source's grants through
        # the host rail — its native channel also handles names still granted
        # by other sources and the user's own tool_search discoveries.
        disclosure_rail = self._rail.disclosure_rail
        if disclosure_rail is not None:
            revoked = disclosure_rail.revoke_pre_activated_tools(session, source=skill_name)
            if revoked:
                logger.info(
                    "[SkillUseRail] skill '%s' complete; revoked pre-activated tools: %s",
                    skill_name,
                    revoked,
                )




