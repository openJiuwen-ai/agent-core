# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Spawn a teammate as an in-process coroutine (asyncio.Task)."""

from __future__ import annotations

import asyncio
import contextvars
from typing import (
    TYPE_CHECKING,
    Any,
    Optional,
)

from openjiuwen.agent_teams._member_io import MemberPreparationCancelled
from openjiuwen.agent_teams.spawn.inprocess_handle import InProcessSpawnHandle
from openjiuwen.core.common.logging import team_logger
from openjiuwen.harness.schema.deep_agent_spec import supports_member_preparation

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent
    from openjiuwen.agent_teams.fork import ForkContext
    from openjiuwen.agent_teams.harness.team_harness import _MemberApprovalCheckpoint
    from openjiuwen.agent_teams.schema.team import TeamRuntimeContext


async def inprocess_spawn(
    team_agent: "TeamAgent",
    ctx: "TeamRuntimeContext",
    *,
    initial_message: Optional[str] = None,
    session_id: Optional[str] = None,
    fork_from: "ForkContext | None" = None,
    track_approval_checkpoint: bool = False,
    approval_checkpoint: "_MemberApprovalCheckpoint | None" = None,
) -> InProcessSpawnHandle:
    """Spawn a teammate TeamAgent as a coroutine in the current process.

    Mirrors the subprocess path (Runner.spawn_agent -> child_process) but
    runs everything within the same event loop.

    Args:
        team_agent: The leader TeamAgent that owns the team spec.
        ctx: Runtime context for the teammate.
        initial_message: First query to send to the teammate.
        session_id: Session id to propagate via contextvars.

    Returns:
        An InProcessSpawnHandle wrapping the teammate's asyncio.Task.
    """
    from openjiuwen.agent_teams.agent.team_agent import TeamAgent as _TeamAgent
    from openjiuwen.agent_teams.context import set_session_id
    from openjiuwen.agent_teams.harness.team_harness import TeamHarness, _MemberApprovalCheckpoint
    from openjiuwen.agent_teams.schema.team import TeamRole
    from openjiuwen.core.session.checkpointer import CheckpointerFactory
    from openjiuwen.core.session.checkpointer.inmemory import InMemoryCheckpointer
    from openjiuwen.core.runner.runner import Runner
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

    # The leader's very spec object: everything the manager seeded into
    # ``spec.build_context.extras`` (the extension bus among them) reaches
    # this teammate's rail and tool factories through the configurator's
    # per-member derive — that is the in-process wiring channel. Rebuilding
    # a fresh spec here would silently drop it.
    spec = team_agent.spec

    agent_spec = spec.agents.get(ctx.role.value) or spec.agents["leader"]
    team_name = (ctx.team_spec.team_name if ctx.team_spec else None) or spec.team_name
    card_id = f"{team_name}_{ctx.member_name}" if ctx.member_name else "unknown"
    card = agent_spec.card or AgentCard(
        id=card_id,
        name=ctx.member_name or "unknown",
        description=f"Teammate: {ctx.desc}" if ctx.desc else "Teammate",
    )

    teammate = _TeamAgent(card)
    # Share the leader's team-level workspace manager BEFORE configure: the
    # teammate's setup_infra must not create its own manager, and its
    # _assemble_member_workspace reuse check then hits the leader's already
    # built cache — no re-scan of the team-workspace md files.
    # Injected at TeamAgent construction time so it cannot race configure.
    team_agent.share_workspace_cache_with(teammate)
    # Same injection slot for the team-level swarmflow handles: the
    # teammate's setup_agent must wire the leader's governor / budget /
    # resolver instances (one L1/L3 authority and one token pool per team),
    # and it must precede configure for the same reason as above.
    team_agent.share_swarmflow_with(teammate)
    if supports_member_preparation(getattr(spec, "build_context", None)):
        try:
            await teammate.configure_async(spec, ctx)
        except asyncio.CancelledError as exc:
            raise MemberPreparationCancelled() from exc
    else:
        teammate.configure(spec, ctx)
    harness = teammate.resources.harness
    binding = None
    track_checkpoint = track_approval_checkpoint or approval_checkpoint is not None
    if track_checkpoint and ctx.role == TeamRole.TEAMMATE and isinstance(harness, TeamHarness):
        # Checkpoint provenance relies on the two built-in implementations.
        harness_class = type(harness)
        unique_member_card = agent_spec.card is None and team_agent.card.id != card_id
        if unique_member_card:
            unique_member_card = not any(
                agent.card is not None and agent.card.id == card_id
                for agent in spec.agents.values()
            )
        if harness_class is TeamHarness and unique_member_card:
            if session_id and ctx.member_name:
                checkpointer = (
                    approval_checkpoint.checkpointer
                    if approval_checkpoint is not None
                    else CheckpointerFactory.get_checkpointer()
                )
                checkpointer_class = type(checkpointer)
                if isinstance(checkpointer, InMemoryCheckpointer) and checkpointer_class is InMemoryCheckpointer:
                    binding = _MemberApprovalCheckpoint(
                        team_name, ctx.member_name, session_id, card_id, checkpointer
                    )

    if approval_checkpoint is not None:
        if binding is None or (
            binding.team_name, binding.member_name, binding.session_id, binding.agent_id
        ) != (
            approval_checkpoint.team_name, approval_checkpoint.member_name,
            approval_checkpoint.session_id, approval_checkpoint.agent_id,
        ):
            raise RuntimeError("Cannot rebind the original member approval checkpoint")
        binding.restore_snapshot = approval_checkpoint.saved_snapshot
        binding.startup = asyncio.get_running_loop().create_future()
        if binding.restore_snapshot is None or binding.current_snapshot() is not binding.restore_snapshot:
            raise RuntimeError("Original member approval checkpoint is unavailable")
    if binding is not None:
        harness.bind_approval_checkpoint(binding)
    # Attach the leader's session-level background task controller AFTER
    # configure (before it the teammate has no harness, so the call would be
    # a no-op): the teammate's swarmflow tool then registers its runs in the
    # SAME session registry, so the embedder's pause/stop and the harness
    # teardown's stop_by_owner reach them exactly like the leader's runs. A
    # leader without a controller (embedder holds none) attaches nothing.
    controller = team_agent.background_task_controller
    if controller is not None:
        teammate.set_background_task_controller(controller)

    # Share the leader's checkpoint dict so this teammate's
    # ``checkpoint()`` tool writes into the leader-visible namespace.
    # The store callback routes through the *leader's* ``set_checkpoint``:
    # the dict is shared by reference, so the teammate sees the write
    # immediately, while the leader is the single writer that mirrors it
    # into the session per-team namespace (avoiding independent State
    # objects clobbering each other at ``post_run``).
    team_agent.share_checkpoints_with(teammate)
    if teammate.team_backend is not None:
        teammate.team_backend.set_store_checkpoint_fn(
            team_agent.set_checkpoint
        )

    # Fork context injection: seed the teammate's context engine with the
    # fork source's conversation history so it inherits prior understanding.
    if fork_from and not fork_from.is_empty():
        native = teammate.resources.harness.get_deep_agent()
        await native.create_new_context_engine(
            session_id=session_id,
            messages=fork_from.to_messages(),
        )
        team_logger.debug(
            "[fork] inprocess_spawn: injected %d messages into %s compact_split=%s",
            len(fork_from.messages), ctx.member_name, fork_from.compact_split,
        )
        team_logger.info(
            "[fork] %d messages injected into %s",
            len(fork_from.messages), ctx.member_name,
        )
        # Compaction: compress the side opposite ``compact_direction`` at the
        # split point.
        if fork_from.compact_split is not None:
            from openjiuwen.agent_teams.fork_compact import compact_context

            await compact_context(
                native, split_at=fork_from.compact_split,
                session_id=session_id,
                direction=fork_from.compact_direction,
            )
    else:
        team_logger.debug(
            "[fork] inprocess_spawn: NO fork injection for %s (fork_from=%s)",
            ctx.member_name, "present" if fork_from else "None",
        )

    # Empty query means "no first round": the teammate comes up, subscribes,
    # and idles until a real mailbox message arrives. Only a genuine
    # first-start instruction drives an initial harness.send (gated in
    # ``TeamAgent.invoke`` / ``stream``).
    inputs: dict[str, Any] = {"query": initial_message or ""}

    member_name = ctx.member_name

    # Copy current context so session_id propagates into the new task.
    run_ctx = contextvars.copy_context()

    async def _run() -> Any:
        if session_id:
            set_session_id(session_id)

        team_logger.info("[inprocess] teammate {} started", member_name)
        try:
            # Spawned teammates are not leaders and never enter the pool —
            # ``member=True`` skips activate/dispatch (leader-only pool invariant).
            return await Runner.run_agent_team(teammate, inputs, member=True, session=session_id)
        except asyncio.CancelledError:
            team_logger.info("[inprocess] teammate {} cancelled", member_name)
            raise
        except Exception:
            team_logger.error(
                "[inprocess] teammate {} crashed",
                member_name,
                exc_info=True,
            )
            raise

    task = run_ctx.run(asyncio.get_running_loop().create_task, _run())
    if binding is not None:
        task.add_done_callback(lambda _: setattr(binding, "exited", True))

    handle = InProcessSpawnHandle(
        process_id=f"inproc-{member_name}",
        _task=task,
        agent_ref=teammate,
        approval_checkpoint=binding,
    )
    team_logger.info(
        "[inprocess] spawned teammate {} as task {}",
        member_name,
        handle.process_id,
    )
    return handle
