# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team contributions to the agent-tier span.

The agent span itself — opening it, nesting it, closing it, draining orphans —
belongs to :class:`openjiuwen.harness.observability.rail.AgentObservabilityRail`
and is identical whether the agent runs alone or as a team member. This rail
adds only what is genuinely about teams, and does it **without subclassing or
re-opening the span**: it runs first in the hook chain (higher priority) and

* parks the ``agentteam.*`` identity block as an
  :class:`AgentSpanDecoration`, which the agent rail applies to the span it
  opens (and mirrors the redacted output into when it closes), together with
  the member round's ``openjiuwen.turn.*`` identity — one Team trace holds
  many member turns, so the turn is stated per member span, not on the root —
  and
* stamps the leader's round result as the Team trace's top-level output.

Both rails are mounted side by side (``core.observability`` +
``core.team.observability``); neither knows the other's internals, and the
handoff is the callback context they already share.

Span tree (the team.{name} root is opened by the Team runner, not here)::

  team.{name}
  ├── agent.{member}.task_iteration.1    [AGENT]   <- agent rail
  │     ├── llm.call                     [GENERATION]
  │     └── tool.xxx                     [TOOL]
  └── task.{id}                          [SPAN]    <- team monitor handler
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from openjiuwen.agent_teams.observability.span_context import (
    get_active_team_route,
    get_team_span,
    resolve_team_request_identity,
    set_active_team_route,
)
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.extensions.observability.output_text import extract_output_text
from openjiuwen.extensions.observability.redaction import redact_completion
from openjiuwen.extensions.observability.semconv import (
    AT_AGENT_ID,
    AT_AGENT_ROLE,
    AT_MEMBER_NAME,
    AT_TEAM_ID,
    ENDUSER_ID,
    GEN_AI_CONVERSATION_ID,
    OJ_GATEWAY_REQUEST_ID,
    OJ_REQUEST_ID,
    OJ_RUN_ID,
    OJ_SPAN_INPUT,
    OJ_SPAN_OUTPUT,
    OJ_TURN_ID,
    OJ_TURN_NUMBER,
)
from openjiuwen.harness.execution_subject import current_execution_subject
from openjiuwen.harness.observability.rail import (
    AgentObservabilityRail,
    AgentSpanDecoration,
)
from openjiuwen.harness.observability.span_context import current_session_id
from openjiuwen.harness.rails.base import DeepAgentRail


class TeamObservabilityRail(DeepAgentRail):
    """Contribute team identity to the agent span, and the trace's output."""

    # Above ``AgentObservabilityRail.priority`` (10) on purpose: higher runs
    # first in every hook chain, so the decoration is parked before the agent
    # rail opens the span, and the trace output is stamped while the round's
    # result is still the one in hand.
    priority: int = 12

    async def before_task_iteration(self, ctx: AgentCallbackContext) -> None:
        try:
            session_id = self._resolve_session_id(ctx)
            self._ensure_team_root(ctx, session_id)
            run_context = getattr(getattr(ctx, "inputs", None), "run_context", None)
            self._build_decoration(
                ctx.agent,
                session_id=session_id,
                run_context=run_context,
            ).park(ctx)
        except Exception as exc:
            team_logger.warning("otel team rail before_task_iteration failed: {}", exc)

    async def before_invoke(self, ctx: AgentCallbackContext) -> None:
        try:
            session_id = self._resolve_session_id(ctx)
            self._ensure_team_root(ctx, session_id)
            run_context = getattr(getattr(ctx, "inputs", None), "run_context", None)
            self._build_decoration(
                ctx.agent,
                session_id=session_id,
                run_context=run_context,
            ).park(ctx)
        except Exception as exc:
            team_logger.warning("otel team rail before_invoke failed: {}", exc)

    async def after_task_iteration(self, ctx: AgentCallbackContext) -> None:
        """Stamp the leader's round result as the Team trace's output.

        Only the leader answers for the team, so only its result belongs on the
        ``team.{name}`` root — a teammate's round output stays on its own agent
        span. Runs before the agent rail closes the agent span, which is
        harmless: this touches the team root only.
        """
        try:
            agent = getattr(ctx, "agent", None)
            if agent is None or self._resolve_role(agent) != TeamRole.LEADER.value:
                return
            if not self._resolve_team_name(agent):
                return

            inputs = getattr(ctx, "inputs", None)
            output = getattr(inputs, "result", None) if inputs is not None else None
            if not output:
                return

            team_span = get_team_span(session_id=self._resolve_session_id(ctx) or None)
            if team_span is None or not team_span.is_recording():
                return

            from openjiuwen.agent_teams.observability.setup import get_config

            config = get_config()
            output_str = extract_output_text(output)
            redacted = redact_completion(output_str, config) if config else output_str
            team_span.set_attribute(OJ_SPAN_OUTPUT, redacted)
        except Exception as exc:
            team_logger.warning("otel team rail after_task_iteration failed: {}", exc)

    @staticmethod
    def _resolve_session_id(ctx: AgentCallbackContext) -> str:
        """Resolve the Team session this callback belongs to."""
        session = getattr(ctx, "session", None)
        if session is not None:
            try:
                session_id = str(session.get_session_id() or "")
            except Exception:
                session_id = ""
            if session_id:
                return session_id
        session_id = current_session_id()
        if session_id:
            return session_id
        subject = current_execution_subject()
        return subject.session_id if subject is not None else ""

    @staticmethod
    def _resolve_team_name(agent: Any) -> str:
        """Resolve the Team name for a callback agent.

        A TeamAgent exposes ``team_name`` directly, while the NativeHarness a
        member actually runs as carries it only in its build context backend,
        the execution subject, or the live Team root.
        """
        direct = getattr(agent, "team_name", None)
        if isinstance(direct, str) and direct:
            return direct
        build_ctx = getattr(agent, "build_context", None)
        extras = getattr(build_ctx, "extras", None) if build_ctx is not None else None
        if isinstance(extras, Mapping):
            backend = extras.get("team.team_backend")
            name = getattr(backend, "team_name", None)
            if isinstance(name, str) and name:
                return name
        subject = current_execution_subject()
        if subject is not None:
            parts = subject.subject_id.split(":")
            if len(parts) >= 4 and parts[0] in ("team-member", "team-reviewer"):
                if parts[2]:
                    return parts[2]
        team_span = get_team_span()
        if team_span is not None:
            name = team_span.attributes.get(AT_TEAM_ID)
            if isinstance(name, str) and name:
                return name
        return ""

    def _ensure_team_root(self, ctx: AgentCallbackContext, session_id: str) -> None:
        """Open a real root for background work that outlived its previous turn."""
        team_name = self._resolve_team_name(getattr(ctx, "agent", None))
        if not team_name or not session_id:
            return
        from openjiuwen.agent_teams.observability.setup import ensure_team_root, is_initialized

        if not is_initialized():
            return
        run_context = getattr(getattr(ctx, "inputs", None), "run_context", None)
        root = get_team_span(session_id=session_id)
        # Turn rotation happens on explicit runner boundaries; the rail only
        # opens a root for background work that outlived its previous turn.
        ensure_team_root(
            team_name,
            session_id=session_id,
            run_context=run_context,
            isolated=root is None,
        )

    @staticmethod
    def _resolve_role(agent: Any) -> str:
        """Return the role string for the ``AT_AGENT_ROLE`` attribute.

        Source priority (symmetric with ``AgentObservabilityRail.resolve_agent_name``):
          1. ``agent.role`` — ``TeamAgent`` property, returns a ``TeamRole``
             enum whose ``.value`` is the authoritative role string.
          2. ``agent.build_context.role`` — ``NativeHarness`` / ``DeepAgent``
             shells expose the build context set by the configurator from
             ``ctx.role.value`` (a plain role string such as ``"leader"`` or
             ``"human_agent"``).
          3. The current execution subject for a Team member round.
          4. Falls back to ``""`` (caller substitutes member_name).
        """
        role_attr = getattr(agent, "role", None)
        if isinstance(role_attr, TeamRole):
            return role_attr.value
        if isinstance(role_attr, str) and role_attr:
            try:
                return TeamRole(role_attr).value
            except ValueError:
                pass
        build_ctx = getattr(agent, "build_context", None)
        bc_role = getattr(build_ctx, "role", None) if build_ctx else None
        if isinstance(bc_role, str) and bc_role:
            try:
                return TeamRole(bc_role).value
            except ValueError:
                pass
        subject = current_execution_subject()
        if subject is not None:
            if subject.kind == "team_leader":
                return TeamRole.LEADER.value
            if subject.kind == "team_member":
                return TeamRole.TEAMMATE.value
        return ""

    @staticmethod
    def _member_turn_attributes(agent: Any) -> dict[str, Any]:
        """Return the turn identity of the round this member is running.

        One ``team.{name}`` trace carries every member's rounds, so the Team
        root states no turn; each member round does. The agent rail copies the
        identity from the span it opens down to its Step, model and tool spans.

        Args:
            agent: The agent whose span is about to be opened. Only a harness
                with a live round (``active_round``) has a turn to state.

        Returns:
            ``openjiuwen.turn.id`` / ``openjiuwen.turn.number``, or empty when
            the agent runs no round.
        """
        # Imported lazily: the harness package pulls in the whole DeepAgent
        # runtime, which this rail module must not load at import time.
        from openjiuwen.agent_teams.harness.turn import MemberTurn

        active_round = getattr(agent, "active_round", None)
        turn = getattr(active_round, "turn", None)
        if not isinstance(turn, MemberTurn):
            return {}
        return {
            OJ_TURN_ID: turn.turn_id,
            OJ_TURN_NUMBER: turn.turn_number,
        }

    @staticmethod
    def _build_decoration(
        agent: Any,
        *,
        session_id: str | None = None,
        run_context: Any = None,
    ) -> AgentSpanDecoration:
        """Build the ``agentteam.*`` block for the span this agent is about to open.

        The span name and generic attributes are the agent rail's; this is the
        team identity layered on top. ``member_name`` resolution is shared with
        the agent rail so the identity block can never disagree with the span
        name it annotates.

        Args:
            agent: The agent whose span is about to be opened.
            session_id: Session resolved from the callback context, when known.
            run_context: Request context of the round; its route identity
                overrides the shared root identity when a new turn overlaps an
                older still-running turn.

        Returns:
            The contribution to park on the callback context. Every field is
            optional — a sub-agent with no team still gets its member/agent
            names, and an agent outside any session simply carries no session id.
        """
        member_name = AgentObservabilityRail.resolve_agent_name(agent)
        team_name = TeamObservabilityRail._resolve_team_name(agent)
        resolved_session = session_id or current_session_id()

        attributes: dict[str, Any] = {}
        if team_name and member_name:
            attributes[AT_AGENT_ID] = f"{team_name}_{member_name}"
        elif member_name:
            attributes[AT_AGENT_ID] = member_name
        if member_name:
            # ``gen_ai.agent.name`` is stamped by the agent rail from the same
            # resolver; this block only adds the team-membership identity.
            attributes[AT_MEMBER_NAME] = member_name
        # AT_AGENT_ROLE carries the resolved role value (leader / teammate /
        # human_agent / ...) when the agent exposes one; sub-agents and shells
        # that expose neither ``agent.role`` nor a ``build_context.role`` fall
        # back to the member name so the attribute is never empty.
        role = TeamObservabilityRail._resolve_role(agent)
        attributes[AT_AGENT_ROLE] = role or member_name or ""
        if team_name:
            attributes[AT_TEAM_ID] = team_name
        if resolved_session:
            attributes[GEN_AI_CONVERSATION_ID] = resolved_session
        _, route_request_id, route_user_id = resolve_team_request_identity(run_context)
        has_team_session = bool(team_name and resolved_session)
        if route_request_id and has_team_session and role == TeamRole.LEADER.value:
            set_active_team_route(team_name, resolved_session, route_request_id, route_user_id)
        if not route_request_id and has_team_session:
            route_request_id, route_user_id = get_active_team_route(team_name, resolved_session)
        if route_request_id:
            attributes[OJ_GATEWAY_REQUEST_ID] = route_request_id
            attributes[OJ_REQUEST_ID] = route_request_id
            attributes[OJ_RUN_ID] = route_request_id
        if route_user_id:
            attributes[ENDUSER_ID] = route_user_id
        attributes.update(TeamObservabilityRail._member_turn_attributes(agent))

        return AgentSpanDecoration(
            attributes=attributes,
            input_attribute_keys=(OJ_SPAN_INPUT,),
            output_attribute_keys=(OJ_SPAN_OUTPUT,),
        )


def maybe_team_observability_rail() -> TeamObservabilityRail | None:
    """Return a ``TeamObservabilityRail`` when observability is on, else None."""
    from openjiuwen.agent_teams.observability.setup import is_initialized

    if not is_initialized():
        return None
    return TeamObservabilityRail()


def maybe_observability_rails() -> list[DeepAgentRail]:
    """Return both rails a team *member* needs, in mount order, or an empty list.

    The agent tier and the team contribution are separate rails; mounting only
    one of them yields either a trace with no agent spans or agent spans with
    no team identity. This is the single source of truth for "mount team
    observability", so no call site has to remember the pair.

    Sub-agents are deliberately not covered by this: they are dispatched work,
    not members, so they mount the agent rail alone
    (``maybe_agent_observability_rail``) and inherit team attribution
    structurally, from the member span they nest under.
    """
    from openjiuwen.harness.observability.rail import maybe_agent_observability_rail

    team_rail = maybe_team_observability_rail()
    if team_rail is None:
        return []
    agent_rail = maybe_agent_observability_rail()
    if agent_rail is None:
        return []
    return [team_rail, agent_rail]


__all__ = [
    "TeamObservabilityRail",
    "maybe_observability_rails",
    "maybe_team_observability_rail",
]
