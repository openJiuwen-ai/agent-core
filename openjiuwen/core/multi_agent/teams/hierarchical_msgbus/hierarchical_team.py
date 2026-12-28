# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""HierarchicalTeam -- messagebus-driven hierarchical multi-agent team."""
from __future__ import annotations

import inspect
from typing import Any, AsyncIterator, Optional, TYPE_CHECKING

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import multi_agent_logger as logger
from openjiuwen.core.multi_agent.team import BaseTeam
from openjiuwen.core.multi_agent.teams.hierarchical_msgbus import (
    HierarchicalTeamConfig,
)
from openjiuwen.core.multi_agent.teams.utils import (
    standalone_invoke_context,
    standalone_stream_context,
)
from openjiuwen.core.multi_agent.schema.team_card import TeamCard
from openjiuwen.core.session.agent_team import Session
from openjiuwen.core.single_agent.schema.agent_card import AgentCard

if TYPE_CHECKING:
    from openjiuwen.core.runner.resources_manager.base import AgentProvider

# Attribute stamped on a provider *function object* once it has been wrapped by
# ``HierarchicalTeam._wrap_supervisor_provider``.  Marking the wrapper (rather
# than an instance-level boolean) keeps the guard tied to the exact provider
# object that was actually registered: a failed-and-retried add_agent re-wraps
# the original provider, a removed-then-re-added supervisor re-wraps when the
# caller passes the original provider again, and an already-wrapped provider is
# never double-wrapped.
_DYNAMIC_WRAPPED_FLAG = "_hierarchical_dynamic_wrapped"


class HierarchicalTeam(BaseTeam):
    """Hierarchical multi-agent team driven by a supervisor agent."""

    def __init__(
        self,
        card: TeamCard,
        config: HierarchicalTeamConfig,
    ):
        super().__init__(card=card, config=config)
        self._supervisor_id: Optional[str] = self.config.supervisor_agent.id
        self._supervisor_instance: Optional[Any] = None
        # Direct parent of each sub-agent registered through add_agent.
        # Unparented sub-agents default to the configured top supervisor for
        # flat-team compatibility; nested supervisors pass parent_agent_id.
        self._agent_parents: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Agent registration
    # ------------------------------------------------------------------

    def add_agent(
        self,
        card: AgentCard,
        provider: "AgentProvider",
        parent_agent_id: Optional[str] = None,
    ) -> "HierarchicalTeam":
        """Register an agent (supervisor or sub-agent) into the team runtime.

        When the supervisor is registered, its provider is wrapped so every
        instance created through ``Runner.resource_mgr.get_agent()`` rebuilds
        its sub-agent ability surface from the runtime's *current* member
        list.  Sub-agents added/removed via :meth:`add_agent` / :meth:`remove_agent`
        therefore take effect on the next supervisor instantiation (i.e. the
        next invoke), not on an already-running instance.

        Args:
            card:            AgentCard for the agent.
            provider:        Callable that returns a BaseAgent instance.
            parent_agent_id: Direct supervisor of this sub-agent.  When omitted,
                             a non-supervisor agent defaults to the configured
                             top supervisor (preserving flat-team calls).  For
                             multi-level teams, pass the owning supervisor id
                             explicitly so grandchildren are not exposed to the
                             top supervisor.

        Returns:
            self (supports method chaining)
        """
        if card.id == self._supervisor_id and not getattr(
            provider, _DYNAMIC_WRAPPED_FLAG, False
        ):
            provider = self._wrap_supervisor_provider(provider)
        super().add_agent(card, provider)
        if card.id == self._supervisor_id:
            self._agent_parents.pop(card.id, None)
            logger.info(
                f"[{self.__class__.__name__}] Registered supervisor '{card.id}' "
                f"in team '{self.team_id}'"
            )
            if self.config.timeout is not None:
                self.runtime.set_p2p_timeout(self.config.timeout)
        elif parent_agent_id is not None:
            self._agent_parents[card.id] = parent_agent_id
        elif self._supervisor_id is not None:
            # Flat-team default: unparented sub-agents belong to the top
            # supervisor.  Multi-level callers should pass parent_agent_id.
            self._agent_parents.setdefault(card.id, self._supervisor_id)
        return self

    def remove_agent(self, agent: Any) -> "HierarchicalTeam":
        """Remove an agent and reparent its direct children.

        Children of a removed nested supervisor are attached to the removed
        agent's parent (or the top supervisor) so they are not orphaned when
        the intermediate supervisor disappears.
        """
        agent_id = getattr(agent, "id", agent)
        parent_id = self._agent_parents.pop(agent_id, None)
        super().remove_agent(agent)
        fallback = parent_id or self._supervisor_id
        # If the recorded parent was already removed (or never registered),
        # reparent to the active top supervisor instead of a stale id -- a
        # stale parent has no supervisor instance and would hide the children.
        if fallback and self.runtime.get_agent_card(fallback) is None:
            fallback = self._supervisor_id
        if fallback and self.runtime.get_agent_card(fallback) is None:
            fallback = None
        if fallback and fallback != agent_id:
            for child_id, child_parent in list(self._agent_parents.items()):
                if child_parent == agent_id:
                    self._agent_parents[child_id] = fallback
        return self

    def _sync_supervisor_abilities(self, agent: Any) -> Any:
        """Reconcile one supervisor instance's direct sub-agent surface.

        Shared by the sync and async provider wrappers.  ``Runner.resource_mgr``
        creates a fresh agent on every ``get_agent()`` call.  The provider's
        declared initial AgentCards are the starting point; each declared card
        is kept only if that same member id is still registered in the runtime
        (using the runtime's latest card content), and only members whose
        recorded parent is this supervisor (or the top supervisor by default
        for unrecorded runtime members) are added.  Unrelated runtime members --
        including grandchildren owned by a nested supervisor -- are never
        adopted, even when they live in the same flat runtime registry.

        Sync operations touch AgentCards only: :meth:`AbilityManager.remove_agent_card`
        removes a stale/replaced AgentCard without disturbing a same-named
        ToolCard, WorkflowCard or MCP server.

        On failure the exception is logged and re-raised rather than falling
        back to a stale or partial surface: a wrong ability surface would
        silently mis-route the supervisor, so failing fast is preferred.

        Note:
            For multi-level teams, nested supervisors registered via
            ``add_agent(..., parent_agent_id=...)`` must also be built by a
            provider wrapped with :meth:`_wrap_supervisor_provider` if their
            sub-agent surface should refresh dynamically.

        Args:
            agent: The freshly built supervisor instance to sync.

        Returns:
            The same (synced) instance.
        """
        ability_manager = getattr(agent, "_ability_manager", None)
        if ability_manager is None or not hasattr(agent, "register_sub_agent_card"):
            # Not a sub-agent-capable supervisor (or a mock in tests):
            # nothing to sync, return the instance unchanged.
            return agent

        runtime = self.runtime
        supervisor_id = self._supervisor_id
        try:
            current_cards = {
                ability.name: ability
                for ability in ability_manager.list()
                if isinstance(ability, AgentCard)
            }

            # Start from the provider's declared initial AgentCards.  Keep only
            # members still registered in the runtime, refreshing content from
            # the runtime card so same-id description updates take effect.
            desired_cards: dict[str, AgentCard] = {}
            for card in current_cards.values():
                if card.id == supervisor_id:
                    continue
                # Provider declarations are historical too: if add_agent
                # explicitly attached this member to another supervisor, do
                # not also expose it here (prevents top-level leaking a
                # grandchild that an older provider declared).
                if self._agent_parents.get(card.id, supervisor_id) != supervisor_id:
                    continue
                runtime_card = runtime.get_agent_card(card.id)
                if runtime_card is not None:
                    desired_cards[runtime_card.name] = runtime_card

            # Add only members explicitly attached to this supervisor.  Members
            # attached to another supervisor (nested teams) are excluded.
            for member_id in runtime.list_agents():
                if member_id == supervisor_id:
                    continue
                parent_id = self._agent_parents.get(member_id, supervisor_id)
                if parent_id != supervisor_id:
                    continue
                member_card = runtime.get_agent_card(member_id)
                if member_card is not None:
                    desired_cards[member_card.name] = member_card

            # Remove stale or replaced AgentCards only (never same-named tools).
            for name, existing in current_cards.items():
                target = desired_cards.get(name)
                if target is None or existing != target:
                    ability_manager.remove_agent_card(name)
                    logger.debug(
                        f"[{self.__class__.__name__}] supervisor '{supervisor_id}' "
                        f"removed stale/replaced sub-agent ability '{name}'"
                    )

            # Add missing or replaced direct sub-agents.
            for name, target in desired_cards.items():
                existing = current_cards.get(name)
                if existing is not None and existing == target:
                    continue
                agent.register_sub_agent_card(target)
                logger.debug(
                    f"[{self.__class__.__name__}] supervisor '{supervisor_id}' "
                    f"added sub-agent ability '{target.name}' "
                    f"(id={target.id}) from runtime state"
                )
        except Exception as exc:
            logger.error(
                f"[{self.__class__.__name__}] failed to sync supervisor "
                f"'{supervisor_id}' sub-agent ability surface: {exc}",
                exc_info=True,
            )
            raise
        return agent

    def _wrap_supervisor_provider(self, provider: "AgentProvider") -> "AgentProvider":
        """Wrap a supervisor provider to sync its sub-agent surface per instance.

        ``Runner.resource_mgr`` creates a fresh agent on every ``get_agent()``
        call via ``AbstractManager._get_resource``, which awaits the provider
        when ``inspect.iscoroutinefunction(provider)`` is true.  A plain sync
        wrapper would therefore drop the coroutine-ness and hand back an
        un-awaited coroutine for an async provider.  This method preserves the
        original provider's sync/async character:

        - sync provider -> sync wrapper (``agent = provider()`` then sync).
        - async provider -> async wrapper (``agent = await provider()`` then
          sync), so ``_get_resource`` still sees a coroutine function and awaits it.

        Both wrappers share :meth:`_sync_supervisor_abilities` for the actual
        differential sync, so the sync logic is not duplicated.  No smoke
        instantiation happens at registration -- the wrapper is only exercised
        on the first real ``get_agent()``.

        The returned wrapper is stamped with ``_DYNAMIC_WRAPPED_FLAG`` on the
        *function object* (not an instance flag), so :meth:`add_agent`'s
        double-wrap guard follows the provider's real lifecycle:

        - first ``super().add_agent()`` fails and the caller retries -> the
          failed wrapper was never registered, the retry re-wraps the original;
        - supervisor removed then re-added -> re-wraps if the caller passes the
          original provider, stays single-wrapped if it passes the wrapper;
        - duplicate ``add_agent`` for the same supervisor -> BaseTeam skips the
          registration and the flag check prevents stacking.

        Args:
            provider: Original supervisor provider factory (sync or async).

        Returns:
            Wrapped provider factory with matching sync/async character,
            stamped with ``_DYNAMIC_WRAPPED_FLAG``.
        """
        sync_helper = self._sync_supervisor_abilities

        if inspect.iscoroutinefunction(provider):
            async def dynamic_provider() -> Any:
                agent = await provider()
                return sync_helper(agent)

        else:
            def dynamic_provider() -> Any:
                agent = provider()
                return sync_helper(agent)

        setattr(dynamic_provider, _DYNAMIC_WRAPPED_FLAG, True)
        return dynamic_provider

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _assert_ready(self) -> None:
        """Raise if the team is not properly configured."""
        if self._supervisor_id is None:
            raise build_error(
                StatusCode.AGENT_TEAM_EXECUTION_ERROR,
                error_msg="No supervisor configured in HierarchicalTeamConfig.",
            )
        if not self.runtime.has_agent(self._supervisor_id):
            raise build_error(
                StatusCode.AGENT_TEAM_EXECUTION_ERROR,
                error_msg=(
                    f"Supervisor '{self._supervisor_id}' is not registered in runtime. "
                    "Call add_agent(supervisor_card, supervisor_provider) before invoke()/stream()."
                ),
            )

    async def invoke(
        self,
        message: Any,
        session: Optional[Session] = None,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> Any:
        """Run the supervisor and return the final result.

        Args:
            message: User input (dict or str).
            session: Session from Runner, or ``None`` to create a fresh one.
            timeout: Per-call P2P timeout in seconds. Overrides the
                ``HierarchicalTeamConfig.timeout`` / ``RuntimeConfig.p2p_timeout``
                defaults for this invocation only. Defaults to ``None``
                (uses the configured timeout).

        Returns:
            Final result returned by the supervisor agent.
        """
        self._assert_ready()
        # Use config timeout if not provided
        if timeout is None:
            timeout = self.config.timeout
        async with standalone_invoke_context(
            self.runtime, self.card, message, session
        ) as (team_session, session_id):
            logger.debug(
                f"[{self.__class__.__name__}] invoke start "
                f"session_id={session_id} supervisor={self._supervisor_id}"
            )
            result = await self.runtime.send(
                message=message,
                recipient=self._supervisor_id,
                sender=self.card.id,
                session_id=session_id,
                timeout=timeout,
            )
            logger.debug(
                f"[{self.__class__.__name__}] invoke end session_id={session_id}"
            )
            return result

    async def stream(
        self,
        message: Any,
        session: Optional[Session] = None,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        """Run the supervisor and stream output chunks.

        Args:
            message: User input (dict or str).
            session: Session from Runner, or ``None`` to create a fresh one.
            timeout: Per-call P2P timeout in seconds. Overrides the
                ``HierarchicalTeamConfig.timeout`` / ``RuntimeConfig.p2p_timeout``
                defaults for this invocation only. Defaults to ``None``
                (uses the configured timeout).

        Yields:
            Chunks emitted by the supervisor or sub-agents.
        """
        self._assert_ready()
        # Use config timeout if not provided
        if timeout is None:
            timeout = self.config.timeout
        logger.debug(
            f"[{self.__class__.__name__}] stream start supervisor={self._supervisor_id}"
        )

        async def _run(team_session: Session, session_id: str) -> None:
            result = await self.runtime.send(
                message=message,
                recipient=self._supervisor_id,
                sender=self.card.id,
                session_id=session_id,
                timeout=timeout,
            )
            if result is not None:
                try:
                    await team_session.write_stream({"output": result})
                except Exception as write_exc:
                    logger.warning(
                        f"[{self.__class__.__name__}] failed to write final "
                        f"result to stream: {write_exc}"
                    )
            logger.debug(
                f"[{self.__class__.__name__}] stream end "
                f"session_id={session_id}"
            )

        async for chunk in standalone_stream_context(
            self.runtime, self.card, message, _run, session
        ):
            yield chunk
