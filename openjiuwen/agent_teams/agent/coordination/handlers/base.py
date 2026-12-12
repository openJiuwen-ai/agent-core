# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Base class for scenario-scoped coordination handlers.

Each subclass declares its own ``EVENT_METHOD_MAP`` and exposes bound
callbacks via ``get_callbacks()``. Mirrors the rails convention from
``core/single_agent/rail/base.py:AgentRail``: a declarative
``event_key -> method_name`` table plus a ``get_callbacks()`` helper
that returns the bound-method dict for framework registration.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Awaitable, Callable, ClassVar

from openjiuwen.agent_teams.agent.blueprint import TeamAgentBlueprint
from openjiuwen.agent_teams.agent.coordination.event_bus import CoordinationEvent
from openjiuwen.agent_teams.agent.infra import TeamInfra
from openjiuwen.agent_teams.tools.database.engine import team_storage_gone
from openjiuwen.core.common.logging import team_logger

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.coordination.dispatcher import (
        AgentRoundController,
        DispatcherHost,
        PollController,
        TeamLifecycleController,
    )

EventCallback = Callable[[CoordinationEvent], Awaitable[None]]


class BaseCoordinationHandler:
    """Base class for scenario-scoped coordination event handlers.

    Subclasses:
        - declare ``EVENT_METHOD_MAP`` mapping ``event_key -> method_name``
        - implement the corresponding ``async`` methods
        - read static config / per-process infra directly via
          ``self._blueprint`` / ``self._infra``
        - drive the round through ``self._round``, trigger lifecycle
          effects through ``self._lifecycle``, and toggle the
          coordination poll timers through ``self._poll``

    Multiple handlers may register the same ``event_key`` — the
    framework fans out callbacks in registration order, so handlers
    stay decoupled and never call each other directly.
    """

    EVENT_METHOD_MAP: ClassVar[dict[str, str]] = {}

    def __init__(
            self,
            host: "DispatcherHost",
            blueprint: TeamAgentBlueprint,
            infra: TeamInfra,
            poll_ctrl: "PollController",
    ) -> None:
        # ``host`` satisfies both AgentRoundController and
        # TeamLifecycleController (it is the owning TeamAgent);
        # ``poll_ctrl`` is the coordination event bus. Aliasing under
        # narrower protocol-typed fields documents which surface each
        # call site actually depends on — handlers must not reach for
        # ``host`` directly.
        self._round: "AgentRoundController" = host
        self._lifecycle: "TeamLifecycleController" = host
        self._poll = poll_ctrl
        self._blueprint = blueprint
        self._infra = infra

    def get_callbacks(self) -> dict[str, EventCallback]:
        """Return ``event_key -> bound method`` for framework registration."""
        return {event_key: getattr(self, method_name) for event_key, method_name in self.EVENT_METHOD_MAP.items()}

    def _member_exhausted(self) -> bool:
        """Whether this member's dispatch cycle is exhausted.

        Self-healing sweeps use this to avoid waking an exhausted member
        again (its backlog may still carry a PENDING-with-assignee task).
        Fail-open: a host without the capability reports False, keeping the
        sweep's previous behavior for older wiring / test doubles.
        """
        probe = getattr(self._round, "is_member_exhausted", None)
        if probe is None:
            return False
        try:
            return probe() is True
        except Exception:  # noqa: BLE001 - probe must not break the sweep
            team_logger.warning(
                "[{}] member exhaustion probe failed in stale sweep",
                self._blueprint.member_name or "?",
                exc_info=True,
            )
            return False

    async def _deliver_unless_exhausted(self, content: Any) -> bool:
        """Deliver a board-driven self wake-up unless this member exhausted.

        An exhausted member is out of dispatch for the rest of the cycle
        (its tasks are repooled and the dispatch gate rejects new ones).
        Its own board notifications — assigned / revoked / cancelled /
        updated / review — would otherwise start a fresh round on a dead
        slot, the log-observed loop where a failed member restarts on
        every board change. Leader / unwired hosts report not-exhausted,
        so their deliveries are unchanged.

        Args:
            content: Rendered inbound prompt for this member.

        Returns:
            True when the content was delivered, False when suppressed.
        """
        if self._member_exhausted():
            team_logger.info(
                "[{}] skip self wake-up: member exhausted this dispatch cycle",
                self._blueprint.member_name or "?",
            )
            return False
        await self._round.deliver_input(content)
        return True

    def _takeover_nudge_pending(self) -> bool:
        """Whether the leader's member-exhaustion takeover nudge is armed.

        While the timer is pending, the takeover prompt already owns the
        repooled unassigned work; the stale-pending sweep should defer to it
        instead of waking the leader with a weaker duplicate. Fail-open: a
        host without the probe reports False, keeping the old behavior.
        """
        probe = getattr(self._round, "has_pending_takeover_nudge", None)
        if probe is None:
            return False
        try:
            return probe() is True
        except Exception:  # noqa: BLE001 - probe must not break the sweep
            team_logger.warning(
                "[{}] takeover nudge probe failed in stale sweep",
                self._blueprint.member_name or "?",
                exc_info=True,
            )
            return False

    async def _promote_takeover_nudge(self) -> bool:
        """Inject an armed takeover nudge now (fail-open False)."""
        probe = getattr(
            self._round, "promote_member_exhausted_takeover", None,
        )
        if probe is None:
            return False
        try:
            return await probe() is True
        except Exception:  # noqa: BLE001 - probe must not break the sweep
            team_logger.warning(
                "[{}] early takeover nudge failed in stale sweep",
                self._blueprint.member_name or "?",
                exc_info=True,
            )
            return False

    async def _retire_polls_if_storage_gone(self, exc: BaseException) -> bool:
        """团队存储已删除（session.delete 删表）时自我停轮，返回是否已处理。

        kernel teardown 中段失败会留下僵尸 EventBus（池条目已被移除、无人再
        停它），周期轮询会持续查询已删除的表刷屏报错——poll handler 查到
        "no such table" 即证明团队存储已不存在，主动 pause_polls 自我了断。
        僵尸内核无人 resume_polls，等效永久停轮；若属误判（理论上限），下一轮
        kernel.start/resume 会重建轮询，代价可控。
        """
        if not team_storage_gone(exc):
            return False

        team_logger.warning(
            "[{}] team storage gone (deleted?), retiring periodic polls: {}",
            self._blueprint.member_name or "?",
            exc,
        )
        try:
            await self._poll.pause_polls()
        except Exception as e:  # 停轮失败不掩盖原异常判定，下一轮还会再来
            team_logger.warning(
                "[{}] pause_polls failed while retiring polls: {}",
                self._blueprint.member_name or "?",
                e,
                exc_info=True,
            )
        return True
