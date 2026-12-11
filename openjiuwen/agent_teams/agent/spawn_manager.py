# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Teammate process lifecycle management for TeamAgent."""

from __future__ import annotations

import asyncio
import contextlib
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Optional,
)

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.schema.status import ExecutionStatus, MemberStatus
from openjiuwen.agent_teams.schema.team import (
    ExternalCliAgentSpec,
    ExternalCliModelConfig,
    TeamRole,
    TeamRuntimeContext,
)
from openjiuwen.agent_teams.spawn.inprocess_handle import InProcessSpawnHandle
from openjiuwen.agent_teams.tools.member_options import (
    get_member_agent_template,
    get_member_builtin_model,
    get_member_fallback_model_ref,
    get_member_goal,
    get_member_model_ref,
)
from openjiuwen.agent_teams.worktree import TeammateWorktreeLifecycle
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.runner.runner import Runner
from openjiuwen.core.runner.spawn.process_manager import SpawnConfig

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.agent_configurator import AgentConfigurator
    from openjiuwen.agent_teams.agent.state import TeamAgentState
    from openjiuwen.agent_teams.fork import ForkContext
    from openjiuwen.agent_teams.harness.team_harness import _MemberApprovalCheckpoint
    from openjiuwen.core.runner.spawn.process_manager import SpawnedProcessHandle
    from openjiuwen.core.session.stream.base import OutputSchema


def _template_fields(record: object) -> tuple[dict | None, ExternalCliAgentSpec | None, dict | None]:
    """Read a member's capability snapshot, CLI config and template reference together."""
    template = get_member_agent_template(record)
    if template is None:
        return None, None, None
    external_cli = None
    if template.external_cli:
        external_cli = ExternalCliAgentSpec.model_validate(template.external_cli)
    return template.snapshot, external_cli, template.ref


class SpawnManager:
    """Manages teammate process lifecycle and health monitoring.

    Responsibilities:
    - Process spawning (subprocess and in-process)
    - Health check coordination
    - Process cleanup and restart
    - Spawn configuration building
    """

    def __init__(
        self,
        *,
        state: "TeamAgentState",
        configurator: AgentConfigurator,
        team_agent_getter: Callable[[], Any],
    ):
        self._state = state
        self._configurator = configurator
        self._get_team_agent = team_agent_getter

        self.spawned_handles: dict[str, SpawnedProcessHandle] = {}
        # Member names whose spawn is in flight (latched synchronously at the
        # top of ``spawn_teammate`` before its first await). Guards against a
        # duplicate spawn of the same member when several auto-start triggers
        # (e.g. repeated leader ``send_message`` calls firing ``startup()``)
        # land before the member's status flips — a second in-process shell
        # would re-bind the member's transport address and crash.
        self._spawning: set[str] = set()
        self.recovery_tasks: set[asyncio.Task] = set()
        self._approval_checkpoints: dict[str, _MemberApprovalCheckpoint] = {}
        self._approval_recovery_open = False
        self._approval_recovery_attempts: dict[str, asyncio.Task | None] = {}
        self.worktree_lifecycle = TeammateWorktreeLifecycle(configurator)

    async def spawn_teammate(
        self,
        ctx: TeamRuntimeContext,
        *,
        initial_message: Optional[str] = None,
        session: Optional[Any] = None,
        spawn_config: Optional[SpawnConfig] = None,
        fork_from: "ForkContext | None" = None,
        resume_external_backend: bool = False,
        _approval_checkpoint: _MemberApprovalCheckpoint | None = None,
    ) -> Optional[SpawnedProcessHandle]:
        member_name = ctx.member_name
        # Structural guard: a passive human member must never get a runtime,
        # no matter which code path asks (recovery sweeps, future auto-start
        # variants). It lives as a READY roster row only; its actions flow
        # through the interact channel (messages + tool-call passthrough).
        # The recovery loop also skips it explicitly (see
        # ``RecoveryManager.recover_team``) — one guard per layer, each
        # pointing at the other, so future drift is grep-able (F_14 lesson).
        if getattr(ctx, "role", None) in (TeamRole.PASSIVE_HUMAN, TeamRole.HOST_MANAGED):
            team_logger.warning(
                "[{}] refusing to spawn passive human {}; it has no runtime by design",
                self._configurator.member_name or "?",
                member_name,
            )
            return None
        # Idempotency: skip a duplicate spawn of an already-spawned or
        # in-flight member. ``startup()`` re-reads UNSTARTED rows on every
        # auto-start trigger, so the same member can be requested several
        # times before its status flips; spawning twice would create a second
        # shell that re-binds the member's transport address.
        existing = self.spawned_handles.get(member_name)
        if existing is not None:
            team_logger.debug(
                "[{}] teammate {} already spawned; skip duplicate",
                self._configurator.member_name or "?",
                member_name,
            )
            return existing
        if member_name in self._spawning:
            team_logger.debug(
                "[{}] teammate {} spawn already in flight; skip duplicate",
                self._configurator.member_name or "?",
                member_name,
            )
            return None
        self._spawning.add(member_name)
        try:
            return await self._spawn_teammate_inner(
                ctx,
                initial_message=initial_message,
                session=session,
                spawn_config=spawn_config,
                fork_from=fork_from,
                resume_external_backend=resume_external_backend,
                approval_checkpoint=_approval_checkpoint,
            )
        finally:
            self._spawning.discard(member_name)

    async def _spawn_teammate_inner(
        self,
        ctx: TeamRuntimeContext,
        *,
        initial_message: Optional[str] = None,
        session: Optional[Any] = None,
        spawn_config: Optional[SpawnConfig] = None,
        fork_from: "ForkContext | None" = None,
        resume_external_backend: bool = False,
        approval_checkpoint: _MemberApprovalCheckpoint | None = None,
    ) -> SpawnedProcessHandle:
        member_name = ctx.member_name
        team_logger.info("[{}] spawning teammate: {}", self._configurator.member_name or "?", member_name)

        spec = self._configurator.spec
        if approval_checkpoint is not None:
            owns_checkpoint = self._approval_recovery_open and (
                self._approval_checkpoints.get(member_name) is approval_checkpoint
            )
            native_spawn = not ctx.cli_agent and spec is not None and spec.spawn_mode == "inprocess"
            if not owns_checkpoint or not native_spawn:
                raise RuntimeError("Member approval recovery is no longer eligible")
        # Keep the original evidence through bounded handle creation retries.
        if approval_checkpoint is None:
            self._approval_checkpoints.pop(member_name, None)
        if ctx.cli_agent:
            # External CLI member: TeamAgent shell runs in-process while the
            # third-party CLI binary is the subprocess driven via stdin.
            from openjiuwen.agent_teams.spawn.external_cli_spawn import external_cli_spawn

            team_backend = self._configurator.team_backend
            if team_backend is not None:
                hitt_enabled = team_backend.hitt_enabled()
            else:
                hitt_enabled = False
            handle = await external_cli_spawn(
                team_agent=self._get_team_agent(),
                spec=spec,
                ctx=ctx,
                hitt_enabled=hitt_enabled,
                initial_message=initial_message,
                session_id=get_session_id() or session,
                resume_external_backend=resume_external_backend,
            )
            self._wire_inprocess_chunk_forward(handle)
        elif spec and spec.spawn_mode == "inprocess":
            from openjiuwen.agent_teams.spawn.inprocess_spawn import inprocess_spawn

            session_id = get_session_id() or session
            owner_session = self._state.team_session
            track_checkpoint = (
                self._configurator.role == TeamRole.LEADER
                and self._configurator.lifecycle == "persistent"
                and owner_session is not None
                and owner_session.get_session_id() == session_id
            )
            handle = await inprocess_spawn(
                team_agent=self._get_team_agent(),
                ctx=ctx,
                initial_message=initial_message,
                session_id=session_id,
                fork_from=fork_from,
                track_approval_checkpoint=track_checkpoint,
                approval_checkpoint=approval_checkpoint,
            )
            binding = getattr(handle, "approval_checkpoint", None)
            if binding is not None and owner_session is self._state.team_session:
                self._approval_checkpoints[member_name] = binding
            # Wire chunk fan-out so the teammate's stream chunks reach
            # the leader's stream_queue. Subprocess teammates skip this
            # because they live in a different process; their chunks
            # would need a messager-bus equivalent (future work).
            self._wire_inprocess_chunk_forward(handle)
        else:
            handle = await Runner.spawn_agent(
                self._configurator.build_spawn_config(ctx),
                self._configurator.build_spawn_payload(
                    ctx,
                    initial_message=initial_message,
                ),
                session=session,
                spawn_config=spawn_config,
            )

        self.spawned_handles[member_name] = handle

        def _trigger_unhealthy_recovery() -> asyncio.Task:
            return self._track_recovery_task(asyncio.create_task(self.on_teammate_unhealthy(member_name)))

        handle.on_unhealthy = _trigger_unhealthy_recovery
        return handle

    def _wire_inprocess_chunk_forward(self, handle: "InProcessSpawnHandle") -> None:
        """Forward an in-process teammate's stream chunks into leader's queue.

        Same event loop, same process — leader holds a direct reference
        to the teammate ``TeamAgent`` and can plug an observer onto its
        ``StreamController`` that re-publishes each tagged chunk into
        the leader's own ``stream_queue``. The forwarder reference is
        stashed on the handle so :meth:`cleanup_teammate` can detach it.
        """
        leader = self._get_team_agent()
        if leader is None or handle.agent_ref is None:
            return
        leader_sc = leader.stream_controller
        teammate_sc = handle.agent_ref.stream_controller

        async def _forward(chunk: "OutputSchema") -> None:
            # Drop silently if the leader's queue is not set up yet or
            # has already been torn down — buffering would invert the
            # data-flow ownership and leak chunks across rounds.
            queue = leader_sc.stream_queue
            if queue is None:
                return
            await queue.put(chunk)

        teammate_sc.add_chunk_observer(_forward)
        handle.chunk_forward = _forward

    def lookup_inprocess_agent(self, member_name: str) -> Optional[Any]:
        """Return the live ``TeamAgent`` for an inprocess-spawned member.

        Returns ``None`` for subprocess-spawned members (they live in a
        different process and cannot be addressed by direct method call)
        or when no handle is registered for ``member_name``.
        """
        handle = self.spawned_handles.get(member_name)
        if handle is None:
            return None
        return getattr(handle, "agent_ref", None)

    def has_live_handle(self, member_name: str) -> bool:
        """Return whether ``member_name`` already has a registered spawn handle.

        A present handle means the member was spawned in this runtime and has
        not been cleaned up; ``recover_team`` uses this to skip re-spawning a
        teammate that is already running (unhealthy members are restarted via
        the ``on_unhealthy`` callback, not by ``recover_team``).
        """
        return self.spawned_handles.get(member_name) is not None

    async def cleanup_teammate(self, member_name: str) -> None:
        handle = self.spawned_handles.pop(member_name, None)
        if handle is None:
            return
        # Detach chunk forwarder before tearing the task down so a
        # late-arriving chunk cannot land in the leader queue after we
        # have considered the teammate gone.
        forward = getattr(handle, "chunk_forward", None)
        agent_ref = getattr(handle, "agent_ref", None)
        if forward is not None and agent_ref is not None:
            with contextlib.suppress(Exception):
                agent_ref.stream_controller.remove_chunk_observer(forward)
            handle.chunk_forward = None
        try:
            await handle.stop_health_check()
            if handle.is_alive:
                await handle.force_kill()
        except Exception as e:
            team_logger.error("Error cleaning up teammate {}: {}", member_name, e)

    async def restart_teammate(
        self,
        member_name: str,
        max_retries: int = 3,
        *,
        on_failed: Callable[[Exception], Awaitable[None]] | None = None,
        approval_checkpoint: _MemberApprovalCheckpoint | None = None,
    ) -> bool:
        """Re-spawn a teammate, retrying spawn failures.

        ``on_failed`` receives the last spawn error once every attempt has
        failed; the error itself is still swallowed and ``False`` returned.
        """
        if approval_checkpoint is None:
            await self.cleanup_teammate(member_name)

        # After cleanup, the previous execution context is gone. Reset
        # execution_status back to IDLE so the new lifecycle starts from a
        # known state and we avoid illegal transitions such as
        # RUNNING -> STARTING on the next spawn (issue #4318).
        team_backend = self._configurator.team_backend
        team_name = self._configurator.team_name
        db = getattr(team_backend, "db", None) if team_backend is not None else None
        if db is not None and team_name is not None:
            await db.member.reset_member_execution_status(
                member_name,
                team_name,
                ExecutionStatus.IDLE.value,
            )

        ctx = await self.build_context_from_db(member_name)
        if ctx is None:
            team_logger.error("Cannot recover spawn config for {}", member_name)
            return False

        team_backend = self._configurator.team_backend
        if team_backend is None:
            return False

        # Restart / recover must not replay the member's first-start
        # instruction: ``initial_message`` stays None so no harness.send is
        # triggered. The member re-subscribes and recovers via its mailbox;
        # only real pending messages drive a round. The member's existence is
        # already validated by ``build_context_from_db`` above.
        initial_message = None
        spawn_config = SpawnConfig(health_check_timeout=30, health_check_interval=50)

        last_error: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                team_logger.info("Restarting teammate {} (attempt {}/{})", member_name, attempt, max_retries)
                handle = await self.spawn_teammate(
                    ctx,
                    initial_message=initial_message,
                    session=get_session_id() or None,
                    spawn_config=spawn_config,
                    resume_external_backend=True,
                    **({"_approval_checkpoint": approval_checkpoint} if approval_checkpoint is not None else {}),
                )
                if approval_checkpoint is None:
                    await self.publish_restart_event(member_name, attempt)
            except Exception as e:
                last_error = e
                team_logger.error("Restart attempt {} for {} failed: {}", attempt, member_name, e)
                if attempt < max_retries:
                    await asyncio.sleep(2**attempt)
                continue

            if approval_checkpoint is not None:
                if not isinstance(handle, InProcessSpawnHandle):
                    return False
                if not await handle.wait_for_approval_startup(member_name):
                    return False
            team_logger.info("Teammate {} restarted successfully", member_name)
            return True

        if team_backend and approval_checkpoint is None:
            team_name = self._configurator.team_name
            if team_name:
                await team_backend.db.member.update_member_status(member_name, team_name, MemberStatus.ERROR.value)
        if on_failed is not None and last_error is not None:
            await on_failed(last_error)
        return False

    def arm_approval_recovery(self) -> None:
        self._approval_recovery_attempts.clear()
        self._approval_recovery_open = True

    def disarm_approval_recovery(self) -> None:
        self._approval_recovery_open = False

    def clear_approval_checkpoints(self) -> None:
        self._approval_checkpoints.clear()

    def stopped_approval_checkpoints(self) -> list[_MemberApprovalCheckpoint]:
        if not self._approval_recovery_open or self._state.team_session is None:
            return []
        candidates = []
        for member, binding in self._approval_checkpoints.items():
            if not self._approval_recovery_available(member):
                continue
            if binding.exited and binding.saved_snapshot is not None:
                if binding.current_snapshot() is binding.saved_snapshot:
                    candidates.append(binding)
        return candidates

    def _approval_recovery_available(self, member: str) -> bool:
        return (
            member not in self._approval_recovery_attempts
            and member not in self._spawning
            and not self.has_live_handle(member)
        )

    def schedule_approval_recovery(
        self, checkpoint: _MemberApprovalCheckpoint, recover: Callable[[], Awaitable[bool]]
    ) -> None:
        member = checkpoint.member_name
        if (
            not self._approval_recovery_open
            or self._approval_checkpoints.get(member) is not checkpoint
            or not self._approval_recovery_available(member)
        ):
            return
        task = self._track_recovery_task(asyncio.create_task(recover()))
        self._approval_recovery_attempts[member] = task

        def _release_finished_task(done: asyncio.Task) -> None:
            if self._approval_recovery_attempts.get(member) is done:
                if not done.cancelled() and done.exception() is None and done.result() is False:
                    del self._approval_recovery_attempts[member]
                else:
                    self._approval_recovery_attempts[member] = None

        task.add_done_callback(_release_finished_task)

    async def cancel_approval_recovery_tasks(self) -> None:
        await self._cancel_tasks([task for task in self._approval_recovery_attempts.values() if task is not None])

    def _track_recovery_task(self, task: asyncio.Task) -> asyncio.Task:
        self.recovery_tasks.add(task)
        task.add_done_callback(self.recovery_tasks.discard)
        return task

    async def on_teammate_unhealthy(self, member_name: str) -> None:
        team_logger.warning("Teammate {} detected as unhealthy, initiating restart", member_name)
        await self.cleanup_teammate(member_name)
        team_backend = self._configurator.team_backend
        team_name = self._configurator.team_name
        if team_backend and team_name:
            member = await team_backend.db.member.get_member(member_name, team_name)
            status = MemberStatus.ERROR
            if member is not None:
                try:
                    status = MemberStatus(member.status)
                except ValueError:
                    status = MemberStatus.ERROR
                # A retired member's runtime exiting is the expected shape of
                # its retirement, not a failure: DORMANT wakes only when named
                # (F_118), never from the health monitor.
                if status in {MemberStatus.SHUTDOWN_REQUESTED, MemberStatus.SHUTDOWN, MemberStatus.DORMANT}:
                    team_logger.info(
                        "Teammate {} is {}; skip unhealthy restart",
                        member_name,
                        status.value,
                    )
                    return
            # READY/BUSY/UNSTARTED 等 active 状态不能直接迁移到 RESTARTING，需先经
            # ERROR 归一化（与 recovery_manager 的 session-switch 路径一致），否则
            # 会报 "Invalid state transition: ready -> restarting"（issue #4318）。
            if status not in {
                MemberStatus.PAUSED,
                MemberStatus.STOPPED,
                MemberStatus.ERROR,
                MemberStatus.SHUTDOWN,
            }:
                await team_backend.db.member.update_member_status(
                    member_name, team_name, MemberStatus.ERROR.value,
                )
            await team_backend.db.member.update_member_status(
                member_name,
                team_name,
                MemberStatus.RESTARTING.value,
            )
        await self.restart_teammate(member_name)

    async def build_context_from_db(self, member_name: str) -> Optional[TeamRuntimeContext]:
        from openjiuwen.agent_teams.models.allocator import resolve_member_model
        from openjiuwen.agent_teams.tools.member_options import get_member_permissions_override

        team_backend = self._configurator.team_backend
        if team_backend is None:
            return None

        teammate = await team_backend.get_member(member_name)
        if teammate is None:
            team_logger.error("Teammate {} not found in database", member_name)
            return None

        model_ref = get_member_model_ref(teammate)
        fallback_model_ref = get_member_fallback_model_ref(teammate)
        member_model = None
        fallback_member_model = None
        team_spec = self._configurator.team_spec
        if model_ref is not None:
            if team_spec is not None:
                member_model = resolve_member_model(
                    team_spec,
                    model_name=model_ref.model_name,
                    model_index=model_ref.model_index,
                )
        if fallback_model_ref is not None:
            if team_spec is not None:
                fallback_member_model = resolve_member_model(
                    team_spec,
                    model_name=fallback_model_ref.model_name,
                    model_index=fallback_model_ref.model_index,
                )

        persisted_model_missing = model_ref is not None and member_model is None
        has_model_pool = team_spec is not None and bool(team_spec.model_pool)
        if has_model_pool and persisted_model_missing:
            first_entry = team_spec.model_pool[0]
            member_model = resolve_member_model(
                team_spec,
                model_name=first_entry.model_name,
                model_index=0,
            )
            team_logger.warning(
                "[{}] persisted model for member {!r} is unavailable; "
                "falling back to pool model {!r}",
                team_spec.team_name,
                member_name,
                first_entry.model_name,
            )
        fallback_model_missing = fallback_model_ref is not None and fallback_member_model is None
        if has_model_pool and fallback_model_missing:
            first_entry = team_spec.model_pool[0]
            fallback_member_model = resolve_member_model(
                team_spec,
                model_name=first_entry.model_name,
                model_index=0,
            )
            team_logger.warning(
                "[{}] persisted fallback model for member {!r} is unavailable; "
                "falling back to pool model {!r}",
                team_spec.team_name,
                member_name,
                first_entry.model_name,
            )

        ctx = self._configurator.ctx
        # Role is persisted on the member row (``TeamMember.role``) so
        # cold recovery picks up dynamically-spawned avatars (human and
        # bridge) too — both spawn paths write their ``TeamRole`` through
        # ``spawn_member(role=...)``. Legacy DB files without the column
        # get a backfilled ``teammate`` default via
        # ``database.engine._ensure_team_member_role_column``.
        role = TeamRole(teammate.role)
        try:
            member_status = MemberStatus(teammate.status)
        except ValueError:
            member_status = MemberStatus.ERROR
        worktree_path = None
        if member_status not in {MemberStatus.SHUTDOWN_REQUESTED, MemberStatus.SHUTDOWN}:
            worktree_path = await self.worktree_lifecycle.ensure_member_worktree(teammate, role)
        # External-CLI members carry no DeepAgent: the backend registry says
        # which CLI adapter drives them, routing spawn to external_cli_spawn.
        cli_agent = team_backend.get_external_cli_agent(teammate.member_name)
        model_group_pool = (
            team_backend.is_model_group_pool()
            if hasattr(team_backend, "is_model_group_pool")
            else False
        )

        # A member row created by the legacy by-model-name strategy stores a
        # physical model name.  After the session switches to a compiler-driven
        # model group, ordinary Team members must use the group's sole logical
        # wildcard instead of falling through to their old per-agent model.
        # Keep physical deployment restoration exclusive to external CLI
        # members below.
        if model_group_pool and not cli_agent and team_spec is not None:
            member_model = resolve_member_model(
                team_spec,
                model_name="*",
                model_index=0,
                route_tag=model_ref.route_tag if model_ref is not None else None,
            )
            fallback_member_model = None

        # Compiler-driven model groups keep a single logical ``*`` pool entry.
        # External CLI members persist the real deployment model name, so cold
        # recovery must resolve that name against the current deployment
        # catalog instead of converting the logical IntelliRouter config into
        # CLI credentials.
        if cli_agent and model_group_pool and team_spec is not None:
            from openjiuwen.agent_teams.tools.tool_member import _provider_filter_for_cli

            provider_filter = _provider_filter_for_cli(cli_agent)
            if model_ref is not None and model_ref.model_name != "*":
                candidates = team_backend.resolve_cli_models(model_ref.model_name, provider_filter=provider_filter)
                if not candidates:
                    raise ValueError(
                        f"model group deployment '{model_ref.model_name}' is unavailable or incompatible "
                        f"with cli_agent '{cli_agent}' during recovery"
                    )
                member_model = candidates[0].to_team_model_config()
            if fallback_model_ref is not None and fallback_model_ref.model_name != "*":
                candidates = team_backend.resolve_cli_models(
                    fallback_model_ref.model_name,
                    provider_filter=provider_filter,
                )
                if not candidates:
                    raise ValueError(
                        f"fallback deployment '{fallback_model_ref.model_name}' is unavailable or incompatible "
                        f"with cli_agent '{cli_agent}' during recovery"
                    )
                fallback_member_model = candidates[0].to_team_model_config()

        permissions_override = get_member_permissions_override(teammate)
        agent_template_spec, template_external_cli, agent_template_ref = _template_fields(teammate)
        builtin = get_member_builtin_model(teammate)
        builtin_model = (
            ExternalCliModelConfig(model=builtin.model, effort=builtin.effort) if builtin is not None else None
        )

        # Team-level B-class values come from ``team_info``: they are
        # written to the DB when ``build_team`` succeeds and are carried
        # into assembly through the runtime context — never derived from
        # the spec. ``get_team_info`` already overlays evolved workspace
        # values, so the ctx mirrors what the read side would return.
        team = await team_backend.get_team_info()
        team_desc = team.desc if team is not None else None
        team_prompt = team.prompt if team is not None else None
        team_task_verification = bool(team.enable_task_verification) if team is not None else None

        return TeamRuntimeContext(
            role=role,
            member_name=teammate.member_name,
            display_name=teammate.display_name or "",
            desc=teammate.desc or "",
            prompt=teammate.prompt or "",
            team_spec=ctx.team_spec if ctx else None,
            team_desc=team_desc,
            team_prompt=team_prompt,
            team_task_verification=team_task_verification,
            messager_config=self._configurator.build_member_messager_config(teammate.member_name),
            db_config=ctx.db_config if ctx else None,
            member_model=member_model,
            fallback_member_model=fallback_member_model,
            builtin_model=builtin_model,
            worktree_path=worktree_path,
            cli_agent=cli_agent,
            goal_enabled=get_member_goal(teammate),
            permissions_override=permissions_override,
            agent_template_ref=agent_template_ref,
            agent_template_spec=agent_template_spec,
            template_external_cli=template_external_cli,
        )

    async def publish_restart_event(self, member_name: str, restart_count: int) -> None:
        messager = self._configurator.messager
        team_backend = self._configurator.team_backend
        if not messager or not team_backend:
            return
        from openjiuwen.agent_teams.schema.events import (
            EventMessage,
            MemberRestartedEvent,
            TeamTopic,
        )

        try:
            await messager.publish(
                topic_id=TeamTopic.TEAM.build(get_session_id(), team_backend.team_name),
                message=EventMessage.from_event(
                    MemberRestartedEvent(
                        team_name=team_backend.team_name,
                        member_name=member_name,
                        restart_count=restart_count,
                    )
                ),
            )
        except Exception as e:
            team_logger.error("Failed to publish restart event for {}: {}", member_name, e)

    async def shutdown_all_handles(self) -> None:
        # Route through cleanup_teammate concurrently so chunk forwarders are
        # detached the same way as the single-member teardown path without
        # serializing one teammate's teardown behind another.
        member_names = list(self.spawned_handles.keys())
        if member_names:
            results = await asyncio.gather(
                *(self.cleanup_teammate(name) for name in member_names),
                return_exceptions=True,
            )
            for member_name, result in zip(member_names, results):
                if isinstance(result, Exception):
                    team_logger.error("Error shutting down teammate {}: {}", member_name, result)
        self.spawned_handles.clear()

    async def cancel_recovery_tasks(self) -> None:
        await self._cancel_tasks(list(self.recovery_tasks))
        self.recovery_tasks.clear()

    @staticmethod
    async def _cancel_tasks(tasks: list[asyncio.Task]) -> None:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
