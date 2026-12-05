# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.
"""Stale-task sweep on POLL_TASK ticks.

Autonomous dispatch measures a stall from the member's **process-local
idle clock** (``TeamAgentState.idle_since``, read through
``AgentRoundController.idle_seconds()``), never from the database
``task.updated_at``: pausing a team freezes ``updated_at`` while the wall
clock keeps running, so an ``updated_at``-based measure reports a huge
fabricated stall right after a long pause -> resume. The idle clock also
makes "busy" unrepresentable as a stall — ``idle_seconds()`` is ``None``
mid-round, so a member actively working its task is never nudged. See F_65.

Two sweeps, both throttled per task:

- **stale claim (self-only)**: a member idle past the threshold while it
  still owes work on a task of its own feeds a nudge into its own agent
  loop to keep pushing. "Owes work" is the active PLANNING / IN_PROGRESS
  set, falling back to the assigned-but-unstarted PENDING backlog when the
  member holds no active task at all — see ``_own_stalled_tasks``.
  Consecutive fruitless windows escalate the stall to the leader, who can
  check in, reassign, or replace the assignee. The leader never reaches
  across processes to nudge a member directly (F_53) — the stalled member
  reports its own stall instead.
- **stale pending (leader-only)**: a leader idle past the threshold
  self-prompts about parked PENDING work — unassigned tasks (while the
  roster has free capacity, where UNSTARTED/STARTING members count as
  spawnable capacity since assignment launches them), plus assigned tasks
  whose assignee never started (spawn failed and rolled back — only the
  leader can retry the launch or reassign). While a member-exhaustion
  takeover nudge is armed, the sweep runs as soon as the leader is idle
  (not after the full threshold) and hands the repooled unassigned work
  to that prompt, so a single-member failure cannot leave the team
  waiting for the threshold or the takeover timer.
- **stale in-progress (leader-only)**: an IN_PROGRESS task that goes too
  long without new output (silence) — or runs too long at all (age) —
  self-prompts the leader to review it and, if warranted, send the
  assignee a convergence order. This covers the shape the idle-clock
  sweeps structurally cannot see: a member mid-round is "busy", and busy
  is unrepresentable as a stall. Durations accumulate per poll
  tick, never from wall-clock spans, so a paused team (polls frozen)
  cannot fabricate a stall either.

Scheduled dispatch keeps the legacy ``updated_at`` claim sweep — see
``ScheduledStaleTaskHandler``.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, ClassVar

from openjiuwen.agent_teams.agent.blueprint import TeamAgentBlueprint
from openjiuwen.agent_teams.agent.coordination.event_bus import (
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.agent.coordination.handlers.base import BaseCoordinationHandler
from openjiuwen.agent_teams.agent.infra import TeamInfra
from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.inbound_render import render_event
from openjiuwen.agent_teams.schema.status import MemberStatus, TaskStatus
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.timefmt import format_time_context
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.core.common.logging import team_logger

if TYPE_CHECKING:
    from openjiuwen.agent_teams.agent.coordination.dispatcher import DispatcherHost, PollController


class StaleTaskHandler(BaseCoordinationHandler):
    """Periodic stale-task sweep on POLL_TASK ticks."""

    EVENT_METHOD_MAP: ClassVar[dict[str, str]] = {
        InnerEventType.POLL_TASK.value: "on_poll_task",
    }

    _STALE_CLAIM_SECONDS: ClassVar[float] = 10 * 60.0
    _STALE_PENDING_SECONDS: ClassVar[float] = 10 * 60.0
    # Consecutive fruitless stale-claim windows before the stalled member
    # reports the stall to the leader. Self-nudging first keeps the common
    # case in-process (only the assignee can push its own task); escalating
    # after repeated windows surfaces the ones self-nudging cannot fix.
    _STALE_CLAIM_ESCALATE_STREAK: ClassVar[int] = 3
    # Roster states that count as free capacity for the stale-pending sweep.
    # UNSTARTED/STARTING qualify because assignment now launches the assignee
    # (``update_task`` -> ``autostart_member``): a roster parked at UNSTARTED
    # is spawnable capacity, not a busy team. Gating on READY alone would
    # silence the sweep exactly when spawn-on-delegation left every member
    # unstarted — the common shape of a fresh team.
    _FREE_CAPACITY_STATES: ClassVar[frozenset] = frozenset({
        MemberStatus.READY.value,
        MemberStatus.UNSTARTED.value,
        MemberStatus.STARTING.value,
    })
    # Cap on the silence-tolerance backoff: a witness refresh re-arms the
    # silence ladder, and every re-arm after a FIRED ladder doubles the
    # silence threshold, up to this multiple of the configured timeout —
    # recurring quiet episodes are still reported, but at an ever-thinning
    # cadence (alarm fatigue is worse than no alarm).
    _SILENCE_SCALE_CAP: ClassVar[int] = 8
    # Witness 结果窗口缓存：水位线秒级滞后对分钟级沉默判定
    # 无感（tick 本身 30s 一跳、tick_delta 分辨率 ±30s），缓存把稳态下
    # 的 GROUP BY 扫描摊薄到约每两 tick 一次。TTL 必须大于 POLL_TASK
    # 间隔（EventBus 默认 task_poll_interval=30s）否则稳态恒 miss——
    # 45s 在默认配置下 miss/hit 交替；部署侧把 poll 间隔调到 ≥45s 时
    # 缓存退化为永不命中（仅损失摊薄，正确性不变）。
    _WITNESS_CACHE_TTL_S: ClassVar[float] = 45.0

    def __init__(
            self,
            host: "DispatcherHost",
            blueprint: TeamAgentBlueprint,
            infra: TeamInfra,
            poll_ctrl: "PollController",
    ) -> None:
        super().__init__(host, blueprint, infra, poll_ctrl)
        spec = blueprint.spec
        self._idle_claim_seconds = float(spec.stale_claim_idle_timeout)
        self._idle_pending_seconds = float(spec.stale_pending_idle_timeout)
        self._inprogress_silence_seconds = float(spec.stale_inprogress_silence_timeout)
        self._inprogress_age_seconds = float(spec.stale_inprogress_age_timeout)
        # task_id -> wall-clock seconds when we last fired a stale-claim
        # nudge. Throttles follow-up nudges only; whether a task *is* stale
        # is decided by the member's idle clock (``idle_seconds()``), which
        # is process-local by design — see the module docstring.
        self._last_stale_nudge: dict[str, float] = {}
        # Same idea, but for stale PENDING tasks the leader observes —
        # throttles the leader's self-prompt about long-unclaimed work.
        self._last_pending_nudge: dict[str, float] = {}
        # task_id -> how many consecutive stale windows nudged this task
        # without it leaving the owned-active set, and the ids already
        # escalated so the leader hears about each stall once. Both are GC'd
        # when the task leaves the set.
        self._stale_claim_streak: dict[str, int] = {}
        self._escalated_claims: set[str] = set()
        # Stale-IN_PROGRESS watch, task_id -> {last_witness, silent_accum,
        # tenure_accum, silence_tier, age_tier, silence_scale}. Durations
        # accumulate the
        # wall-clock delta between consecutive poll ticks (capped), never a
        # bare ``now - since`` span: polls freeze while the team is paused,
        # so a pause window adds nothing — the F_65 pause defect cannot
        # reappear through this path. GC'd when the task leaves IN_PROGRESS.
        self._inprogress_watch: dict[str, dict[str, float]] = {}
        self._last_inprogress_tick_at: float | None = None
        # witness 水位缓存（expires_monotonic, witness_map）；见
        # _load_inprogress_sweep_inputs。仅缓存非空探针结果，handler 实例
        # 随 leader 运行时回收，无跨团队泄漏。
        self._witness_cache: tuple[float, dict[str, tuple[int, int]]] | None = None

    def _budget_exhausted(self) -> bool:
        """Whether the shared round budget is exhausted.

        After exhaustion the leader's wrap-up sequence ends member rounds
        and repools their tasks; nudging again only restarts rounds on a
        closed ledger. Fail-open: a host without the capability (older
        versions, test doubles) reports False.
        """
        probe = getattr(self._round, "is_round_budget_exhausted", None)
        if probe is None:
            return False
        try:
            # 严格取真值：一律按“未耗尽”放过，避免把自愈扫描整体静默关掉。
            return probe() is True
        except Exception:  # noqa: BLE001 - probe must not break the sweep
            team_logger.warning(
                "[{}] round budget probe failed in stale sweep",
                self._blueprint.member_name or "?",
                exc_info=True,
            )
            return False

    async def on_poll_task(self, event: InnerEventMessage) -> None:
        """Periodic task-board sweep: flag stale CLAIMED + leader stale PENDING."""
        member_name = self._blueprint.member_name
        team_logger.debug("poll task: member_name={}, agent_running={}", member_name, self._round.is_agent_running())
        if member_name and self._infra.task_manager:
            try:
                await self._check_stale_claimed_tasks()
                await self._check_stale_pending_tasks()
                await self._check_stale_inprogress_tasks()
            except Exception as exc:
                # 团队存储已被删除（session.delete 删表）→ 自我停轮，不再刷屏
                if await self._retire_polls_if_storage_gone(exc):
                    return
                raise
            # if not host.is_agent_running():
            #     await self._nudge_idle_agent(member_name, from_poll=True)

    async def _own_stalled_tasks(self, task_manager) -> list[Any]:
        """The tasks this member owes work on right now.

        Active work comes first: the PLANNING and IN_PROGRESS tasks assigned
        to *this* member — the two conditions the member itself is expected
        to push. IN_REVIEW is deliberately excluded: an author sitting idle
        while its reviewers decide is waiting by design, not stalling.

        With no active task the member's duty is its backlog instead — the
        PENDING tasks the leader put in its name but that were never started.
        A targeted assignment is announced by a single transient
        ``TASK_CLAIMED`` event; a member that was down or missed it would
        otherwise sit on that task forever, since the leader's stale-PENDING
        self-prompt only covers *unassigned* work. Only the earliest one is
        returned: ``claim_task`` enforces one active task per member, so
        nudging the whole queue would just produce refusals.

        The backlog is a fallback rather than an addition to the active set
        for the same reason — a member already pushing a task cannot start
        another, so its queued assignments are a normal queue, not a stall.
        """
        own_name = self._blueprint.member_name
        active: list[Any] = []
        for status in (
                TaskStatus.PLANNING.value,
                TaskStatus.IN_PROGRESS.value,
        ):
            active.extend(await task_manager.list_tasks(status=status))
        owned_active = [tk for tk in active if tk.assignee and tk.assignee == own_name]
        if owned_active:
            return owned_active

        pending = await task_manager.list_tasks(status=TaskStatus.PENDING.value)
        assigned = [tk for tk in pending if tk.assignee and tk.assignee == own_name]
        if not assigned:
            return []
        return [min(assigned, key=lambda tk: (tk.updated_at or 0, tk.task_id))]

    async def _check_stale_claimed_tasks(self) -> None:
        """Nudge self when idle too long while still owing work on a task.

        The swept set comes from ``_own_stalled_tasks`` — active work, or
        the earliest unstarted assignment when there is none.

        The stall is measured by the member's own idle clock rather than the
        task's ``updated_at``, which buys two things: a paused team cannot
        manufacture a stall (the clock is re-based on resume), and a member
        busy pushing the task is never nudged — ``idle_seconds()`` is
        ``None`` mid-round, so "busy" is simply unrepresentable as a stall.
        Only this member's own tasks are swept; the leader does not reach
        across processes to nudge a member (F_53). After
        ``_STALE_CLAIM_ESCALATE_STREAK`` fruitless windows the member reports
        the stall to the leader itself. A per-task throttle prevents
        re-nudging inside one stale window.
        """
        if self._budget_exhausted() or self._member_exhausted():
            return
        task_manager = self._infra.task_manager
        if task_manager is None:
            return

        relevant = await self._own_stalled_tasks(task_manager)

        # GC bookkeeping for tasks that left the swept set — completed,
        # reassigned, sent to review, cancelled, or a queued assignment
        # displaced by the task the member just started. A task that comes
        # back starts its streak over, which is what "consecutive" should mean.
        current_ids = {tk.task_id for tk in relevant}
        for tid in [k for k in self._last_stale_nudge if k not in current_ids]:
            self._last_stale_nudge.pop(tid, None)
        for tid in [k for k in self._stale_claim_streak if k not in current_ids]:
            self._stale_claim_streak.pop(tid, None)
        self._escalated_claims.intersection_update(current_ids)

        if not relevant:
            return

        idle = self._round.idle_seconds()
        if idle is None or idle < self._idle_claim_seconds:
            return

        now = time.time()
        for task in relevant:
            last_nudge = self._last_stale_nudge.get(task.task_id, 0.0)
            if now - last_nudge < self._idle_claim_seconds:
                continue
            self._last_stale_nudge[task.task_id] = now
            streak = self._stale_claim_streak.get(task.task_id, 0) + 1
            self._stale_claim_streak[task.task_id] = streak
            await self._self_nudge_idle_claim(task, idle)
            if streak >= self._STALE_CLAIM_ESCALATE_STREAK and task.task_id not in self._escalated_claims:
                self._escalated_claims.add(task.task_id)
                await self._escalate_stale_claim(task, idle)

    async def _self_nudge_idle_claim(self, task: Any, idle: float) -> None:
        """Feed an idle-stall nudge into this member's own agent loop.

        Rendered as a ``<team-event kind="stale-claim">`` and appended
        (``use_steer=False``) rather than steered: the nudge only tells the
        member to keep pushing a task it already owns, so it must not
        interrupt a round. The body carries just the task id + title + its
        current condition + how long the member has been idle; full details
        come from ``view_task``. The condition is what makes one wording
        cover both swept sets — an unstarted assignment needs claiming, an
        active one needs pushing, and the member reads which from the text
        instead of the handler branching on it.
        """
        content = t(
            "dispatcher.stale_idle_claim_self",
            task_id=task.task_id,
            title=task.title,
            status=task.status,
            minutes=int(idle // 60),
        )
        await self._round.deliver_input(
            render_event(kind="stale-claim", body=content, task_id=task.task_id),
            use_steer=False,
        )
        team_logger.info(
            "[{}] self-nudged idle-stalled task {} (idle {}s)",
            self._blueprint.member_name,
            task.task_id,
            int(idle),
        )

    async def _escalate_stale_claim(self, task: Any, idle: float) -> None:
        """Report a self-nudge-proof stall to the leader.

        Sent as an ordinary mailbox message *from the stalled member*, so the
        leader receives it through the same inbound path as any other member
        message and can check in, reassign, or replace the assignee. This is
        the member reporting itself — not the leader polling member state,
        and not the leader reaching across processes to nudge a member.
        Best-effort: a delivery failure only costs one escalation.
        """
        message_manager = self._infra.message_manager
        team_backend = self._infra.team_backend
        if message_manager is None or team_backend is None:
            return
        leader_name = await team_backend.resolve_leader_member_name()
        own_name = self._blueprint.member_name
        if not leader_name or leader_name == own_name:
            return
        content = t(
            "dispatcher.stale_idle_claim_escalate",
            task_id=task.task_id,
            title=task.title,
            status=task.status,
            minutes=int(idle // 60),
        )
        await message_manager.send_message(
            content=content,
            to_member_name=leader_name,
            from_member_name=own_name,
        )
        team_logger.info(
            "[{}] escalated idle-stalled task {} to leader {}",
            own_name,
            task.task_id,
            leader_name,
        )

    async def _check_stale_pending_tasks(self) -> None:
        """Leader-only: self-prompt about parked work nobody is pushing.

        Two slices of PENDING are swept:

        - **Unassigned** — claimable work sitting in the shared pool,
          prompted only while the roster has free capacity
          (``_FREE_CAPACITY_STATES``: READY, or UNSTARTED/STARTING members
          that assignment itself will launch). The capacity precondition
          keeps the prompt away from a team whose members are simply all
          busy — a normal queue, not a stall.
        - **Assigned-but-never-started** — the assignee is still UNSTARTED,
          meaning its spawn failed and rolled back (or predates the
          auto-start funnel). No member-side net can see it: the self-sweep
          and the initial task poll both require the member's runtime to be
          up, so the leader is the only one who can retry the launch
          (``send_message`` to the assignee) or reassign (``update_task``).
          Not capacity-gated — the stall is real regardless of who is free.

        Fires off the *leader's own* idle clock: how long the leader has sat
        idle is the run-time measure of "the team has been quiet this long",
        and unlike any ``updated_at``-based measure it cannot be inflated by
        a pause window.

        The list stays minimal (id + title); the model reads each task's
        details via ``view_task`` and picks the assignee off the roster
        itself — the dispatcher does not do the matching. A per-task throttle
        prevents follow-up polls from re-prompting inside one stale window.
        """
        if self._blueprint.role != TeamRole.LEADER:
            return
        if self._budget_exhausted():
            return
        task_manager = self._infra.task_manager
        team_backend = self._infra.team_backend
        if task_manager is None or team_backend is None:
            return

        idle = self._round.idle_seconds()
        if idle is None:
            return
        # 接管提示武装中（成员耗尽回池）：leader 一空闲就扫，不等 stale 阈值。
        if idle < self._idle_pending_seconds and not self._takeover_nudge_pending():
            return

        all_pending = await task_manager.list_tasks(status=TaskStatus.PENDING.value)

        # ``list_member_roster`` already drops the caller, so the leader's
        # own status never counts here.
        roster = await team_backend.list_member_roster()
        status_by_member = {entry.member_name: entry.status for entry in roster}

        unassigned = [tk for tk in all_pending if not tk.assignee]
        never_started = [
            tk
            for tk in all_pending
            if tk.assignee and status_by_member.get(tk.assignee) == MemberStatus.UNSTARTED.value
        ]
        swept = unassigned + never_started

        # GC throttle entries only for tasks that left PENDING entirely —
        # completed, cancelled, or claimed. A task that stays PENDING keeps
        # its throttle: the never-started slice drops out of the swept set
        # while its assignee is STARTING (a launch retry in flight), and
        # popping the entry there would let a spawn-failure rollback
        # (STARTING back to UNSTARTED) re-nudge the leader on the very next
        # poll — a ~30s nag loop under persistent spawn failures, exactly
        # what this throttle exists to prevent.
        pending_ids = {tk.task_id for tk in all_pending}
        for tid in [k for k in self._last_pending_nudge if k not in pending_ids]:
            self._last_pending_nudge.pop(tid, None)

        if not swept:
            return

        has_free_capacity = any(entry.status in self._FREE_CAPACITY_STATES for entry in roster)

        now = time.time()
        fresh_unassigned: list = []
        fresh_never_started: list = []
        for task in swept:
            last = self._last_pending_nudge.get(task.task_id, 0.0)
            if now - last < self._idle_pending_seconds:
                continue
            if not task.assignee and not has_free_capacity:
                # Everyone is genuinely busy — a normal queue, not a stall.
                # Left unthrottled so the task is re-evaluated next poll.
                continue
            self._last_pending_nudge[task.task_id] = now
            (fresh_never_started if task.assignee else fresh_unassigned).append(task)

        if fresh_unassigned and self._takeover_nudge_pending():
            # 成员耗尽回池的未指派任务已由接管提示接管：leader 空闲时提前
            # 注入，避免 weak 的 stale-pending 自唤醒与 300s 定时器各烧
            # 一轮。注入失败/竞态下仍回退到本巡检的原自提示。
            if await self._promote_takeover_nudge():
                team_logger.info(
                    "[leader] stale-pending escalated early: member-exhaustion "
                    "takeover nudge injected",
                )
                fresh_unassigned = []

        if not fresh_unassigned and not fresh_never_started:
            return

        now_ms = get_current_time()
        lines: list[str] = []
        if fresh_unassigned:
            lines.append(t("dispatcher.stale_pending_header"))
            for task in fresh_unassigned:
                time_info = format_time_context(task.updated_at, now_ms)
                lines.append(f"- [{task.task_id}] {task.title} ({time_info})")
        if fresh_never_started:
            lines.append(t("dispatcher.stale_never_started_header"))
            for task in fresh_never_started:
                time_info = format_time_context(task.updated_at, now_ms)
                lines.append(
                    f"- [{task.task_id}] {task.title} (assignee={task.assignee}, {time_info})"
                )
        content = "\n".join(lines)

        await self._round.deliver_input(render_event(kind="stale-pending", body=content), use_steer=False)
        team_logger.info(
            "[leader] self-prompted about {} unclaimed + {} assigned-never-started "
            "pending task(s) after {}s idle",
            len(fresh_unassigned),
            len(fresh_never_started),
            int(idle),
        )

    def _filter_watched_inprogress(self, tasks: list) -> list:
        """从任务行筛出本 sweep 的观察对象（守卫条件与历史口径一致）。"""
        return [
            tk
            for tk in tasks
            # Defensive guard
            if tk.assignee and tk.assignee != self._blueprint.member_name
        ]

    async def _load_inprogress_sweep_inputs(self) -> tuple[list, dict[str, tuple[int, int]]] | None:
        """IN_PROGRESS 任务行 + witness 水位。

        - 缓存命中（15s 窗口内）：只读任务行（1 checkout），witness 复用缓存；
        - 缓存未命中：走 ``TeamDatabase.fetch_stale_sweep_probe`` 单连接探针
          （任务 + 见证同一块，1 checkout）——原来每 tick 两次 checkout 降
          为稳态一次，GROUP BY 扫描摊薄到每窗口一次。探针返回的任务行已按
          status/assignee 过滤，此处再经 ``_filter_watched_inprogress`` 统一
          口径（幂等）。
        - witness 缓存只存非空结果：空板 tick 不填缓存（避免把"还没人说话"
          的零水位带到下一个有任务的 tick——虽然 TTL 也只有 15s）。

        Returns:
            ``(watched_tasks, witness_map)``；探针重试耗尽或读层异常返回
            None（调用方冻结本 tick）。无 DB 后端的退化形态返回 ``(tasks, {})``
            ——witness 恒空，回落到任务 updated_at 单见证（旧 message_manager
            缺失路径的同语义）。
        """
        team_backend = getattr(self._infra, "team_backend", None)
        team_db = getattr(team_backend, "db", None)
        if team_db is None:
            tasks = await self._infra.task_manager.list_tasks(status=TaskStatus.IN_PROGRESS.value)
            return self._filter_watched_inprogress(tasks), {}
        now_mono = time.monotonic()
        cache = self._witness_cache
        if cache is not None and cache[0] > now_mono:
            tasks = await self._infra.task_manager.list_tasks(status=TaskStatus.IN_PROGRESS.value)
            team_logger.info(
                "stale-inprogress: witness cache hit (senders=%d)", len(cache[1])
            )
            return self._filter_watched_inprogress(tasks), cache[1]
        started_mono = time.monotonic()
        try:
            probe = await team_db.fetch_stale_sweep_probe(
                team_backend.team_name,
                task_status=TaskStatus.IN_PROGRESS.value,
                exclude_assignee=self._blueprint.member_name,
            )
        except Exception as exc:
            # 与 team_context 活动探针对称的 fail-open：retry_on_locked 只吸收
            # OperationalError/SATimeoutError，其余读层异常（连接失效、表结构
            # 异常等）不得穿透 on_poll_task 打崩 POLL_TASK——冻结本 tick。
            # 团队存储已删除（"no such table" 经探针 passthrough 上抛）则
            # 走僵尸轮询自停，而非永久冻结。
            if await self._retire_polls_if_storage_gone(exc):
                return None
            team_logger.warning(
                "stale-inprogress: sweep probe read error, freezing this tick (team=%s): %s",
                getattr(team_backend, "team_name", "?"),
                exc,
            )
            return None
        elapsed_ms = (time.monotonic() - started_mono) * 1000.0
        if probe is None:
            team_logger.warning(
                "stale-inprogress: sweep probe read failed after retries, "
                "freezing this tick (team=%s)",
                getattr(team_backend, "team_name", "?"),
            )
            return None
        tasks, witness = probe
        if tasks:
            self._witness_cache = (now_mono + self._WITNESS_CACHE_TTL_S, witness)
        if elapsed_ms > 2000.0:
            team_logger.warning(
                "stale-inprogress: slow sweep probe %.0fms (tasks=%d senders=%d)",
                elapsed_ms, len(tasks), len(witness),
            )
        else:
            team_logger.info(
                "stale-inprogress: sweep probe %.0fms cache=miss tasks=%d senders=%d",
                elapsed_ms, len(tasks), len(witness),
            )
        return self._filter_watched_inprogress(tasks), witness

    async def _check_stale_inprogress_tasks(self) -> None:
        """Leader-only: review prompt for IN_PROGRESS tasks that stall or outrun their welcome.

        Two ladders per task, both tick-accumulated:

        - **Silence** — no new witness (assignee mailbox message or task
          ``updated_at`` bump) for ``stale_inprogress_silence_timeout``.
          A witness refresh resets the silence clock and re-arms the ladder
          (tier back to 0): each fresh quiet episode climbs from tier 0
          again, but every re-arm after a fired ladder doubles the
          tolerance (``silence_scale``, capped at ``_SILENCE_SCALE_CAP`` x),
          so a member who reports just often enough is re-reported per
          episode at an ever-thinning cadence instead of every window.
          A failed witness query freezes the silence clock for that tick —
          "no witness data" is never treated as "no output".
        - **Age** — the task has sat in IN_PROGRESS for
          ``stale_inprogress_age_timeout`` total, *regardless of output*.
          Catches "active but never converging", which silence cannot see;
          the framework hands the leader facts (age, output count) and the
          leader judges whether the output is progress or spinning.

        Tier 1 is a review prompt (send a customized convergence order);
        tier 2 appends the ready-made final notice. Within one quiet
        episode the ladder stops after tier 2 — the leader was told twice,
        and choosing to wait is a legitimate verdict, so no further nagging
        (alarm fatigue is worse than no alarm). The leader's own nudges
        never count as witness — only assignee output resets the silence
        clock.
        """
        if self._blueprint.role != TeamRole.LEADER:
            return
        if self._budget_exhausted():
            return
        task_manager = self._infra.task_manager
        if task_manager is None:
            return

        loaded = await self._load_inprogress_sweep_inputs()
        if loaded is None:
            # 探针重试耗尽：冻结本 tick——tick_delta 不消费
            # （_last_inprogress_tick_at 不动，span 下一 tick 续算）、沉默钟
            # 与 tenure 都不累计。读失败绝不误判成员停滞；
            # 合并探针下任务行同样不可得，连 age 钟也一并停走（双重保守）。
            return
        in_progress, latest_by_sender = loaded

        # GC watch entries for tasks that left IN_PROGRESS — completed,
        # sent to review, cancelled, or reassigned. Both ladders reset.
        current_ids = {tk.task_id for tk in in_progress}
        for tid in [k for k in self._inprogress_watch if k not in current_ids]:
            self._inprogress_watch.pop(tid, None)
        if not in_progress:
            # Next task starts its accumulation from its own first tick, not
            # from a span covering a taskless gap.
            self._last_inprogress_tick_at = None
            return

        now = time.time()
        if self._last_inprogress_tick_at is None:
            tick_delta = 0.0
        else:
            # Cap a single tick's contribution so event-loop congestion
            # cannot inject a huge fabricated span into one tick.
            tick_delta = min(now - self._last_inprogress_tick_at, 300.0)
        self._last_inprogress_tick_at = now

        # Witness source: per-sender mailbox high-water marks, loaded by
        # _load_inprogress_sweep_inputs（单连接探针 + 15s 窗口缓存）；
        # 探针重试耗尽已提前 return 冻结本 tick——"no witness
        # data" must never masquerade as "no output"。

        review_lines: list[str] = []
        final_lines: list[str] = []
        for task in in_progress:
            sender_latest, sender_msgs = latest_by_sender.get(task.assignee, (0, 0))
            witness_s = max(task.updated_at or 0, sender_latest) / 1000.0
            watch = self._inprogress_watch.setdefault(
                task.task_id,
                {
                    "last_witness": 0.0,
                    "silent_accum": 0.0,
                    "tenure_accum": 0.0,
                    "silence_tier": 0,
                    "age_tier": 0,
                    "silence_scale": 1,
                },
            )
            watch["tenure_accum"] += tick_delta
            if witness_s > watch["last_witness"]:
                if watch["last_witness"]:
                    team_logger.debug("stale-inprogress witness refresh: task=%s", task.task_id)
                watch["last_witness"] = witness_s
                watch["silent_accum"] = 0.0
                # The refresh re-arms the silence ladder (tier back to
                # 0), but re-arming after a FIRED ladder doubles the
                # tolerance (capped): a member who reports just often
                # enough still gets a fresh review per quiet episode,
                # yet the prompts thin out instead of nagging every
                # window. An unfired ladder keeps the base tolerance —
                # the backoff answers nagging, not mere output.
                if watch["silence_tier"] > 0:
                    watch["silence_scale"] = min(
                        watch["silence_scale"] * 2,
                        self._SILENCE_SCALE_CAP,
                    )
                    team_logger.debug(
                        "stale-inprogress silence re-armed with backoff: task=%s scale=%d",
                        task.task_id,
                        watch["silence_scale"],
                    )
                watch["silence_tier"] = 0
            else:
                watch["silent_accum"] += tick_delta

            silent_min = int(watch["silent_accum"] // 60)
            age_min = int(watch["tenure_accum"] // 60)
            silence_budget = self._inprogress_silence_seconds * watch["silence_scale"]
            review_due = (
                    (watch["silence_tier"] == 0 and watch["silent_accum"] >= silence_budget)
                    or (watch["age_tier"] == 0 and watch["tenure_accum"] >= self._inprogress_age_seconds)
            )
            final_due = (
                    (watch["silence_tier"] == 1 and watch["silent_accum"] >= 2 * silence_budget)
                    or (watch["age_tier"] == 1 and watch["tenure_accum"] >= 2 * self._inprogress_age_seconds)
            )
            if review_due:
                if watch["silence_tier"] == 0 and watch["silent_accum"] >= silence_budget:
                    watch["silence_tier"] = 1
                if watch["age_tier"] == 0 and watch["tenure_accum"] >= self._inprogress_age_seconds:
                    watch["age_tier"] = 1
                review_lines.append(
                    f"- [{task.task_id}] {task.title} (assignee={task.assignee}, "
                    + t(
                        "dispatcher.stale_inprogress_task_stats",
                        silent_min=silent_min,
                        age_min=age_min,
                        msg_count=sender_msgs,
                    )
                    + ")"
                )
                team_logger.info(
                    "[leader] stale-inprogress review: task=%s assignee=%s silent_min=%d age_min=%d witness_msgs=%d",
                    task.task_id,
                    task.assignee,
                    silent_min,
                    age_min,
                    sender_msgs,
                )
            elif final_due:
                if watch["silence_tier"] == 1 and watch["silent_accum"] >= 2 * silence_budget:
                    watch["silence_tier"] = 2
                if watch["age_tier"] == 1 and watch["tenure_accum"] >= 2 * self._inprogress_age_seconds:
                    watch["age_tier"] = 2
                final_lines.append(f"- [{task.task_id}] {task.title} (assignee={task.assignee})")
                team_logger.warning(
                    "[leader] stale-inprogress final-notice: task=%s assignee=%s silent_min=%d",
                    task.task_id,
                    task.assignee,
                    silent_min,
                )

        sections: list[str] = []
        if review_lines:
            sections.append(t("dispatcher.stale_inprogress_review_header"))
            sections.extend(review_lines)
        if final_lines:
            sections.append(t("dispatcher.stale_inprogress_final_header"))
            sections.extend(final_lines)
            sections.append(t("dispatcher.stale_inprogress_final_template"))
        if not sections:
            return
        await self._round.deliver_input(
            render_event(kind="stale-inprogress", body="\n".join(sections)),
            use_steer=False,
        )


class ScheduledStaleTaskHandler(StaleTaskHandler):
    """Stale-task sweep of a scheduled-dispatch team instance (F_62).

    The poll-tick composition is what differs by mode: the self-owned
    stale-claim sweep stays (it is the delivery safety net for a member that
    missed a scheduler handoff), but the leader's stale-PENDING self-prompt
    belongs to the autonomous claim pool only — under scheduled dispatch a
    long-PENDING task is normal (pre-assigned, queued behind its owner's
    one-active limit) and the scheduler starts it the moment the owner frees
    up. Selection happens in ``EventDispatcher``, never inside a handler.

    The claim sweep also keeps the legacy ``task.updated_at`` timing that the
    autonomous handler moved off of (F_65): re-basing scheduled dispatch onto
    the idle clock was deliberately left out of that change's scope. Note the
    pause defect that motivated F_65 applies here too — a scheduled member
    idle across a long pause still measures the pause as staleness. Migrating
    this sweep is tracked as known-residual in F_65.
    """

    async def on_poll_task(self, event: InnerEventMessage) -> None:
        """Periodic sweep: flag own stale active tasks only."""
        member_name = self._blueprint.member_name
        team_logger.debug(
            "poll task (scheduled): member_name={}, agent_running={}",
            member_name,
            self._round.is_agent_running(),
        )
        if member_name and self._infra.task_manager:
            await self._check_stale_claimed_tasks()

    async def _check_stale_claimed_tasks(self) -> None:
        """Find own active tasks that have been running past the stale threshold.

        Pins the pre-F_65 behaviour for scheduled dispatch. "Active" spans the
        three owned non-terminal conditions — PLANNING, IN_PROGRESS and
        IN_REVIEW. Measures how long a task has been active by reading the
        database ``updated_at`` column (bumped on every status transition).
        When the elapsed time exceeds ``_STALE_CLAIM_SECONDS`` the member
        feeds a nudge into its own agent loop. Only tasks assigned to *this*
        member are swept — the leader does not nudge another member about
        that member's stale work. A per-task throttle prevents follow-up
        polls from re-nudging inside the same stale window.
        """
        if self._budget_exhausted() or self._member_exhausted():
            return
        task_manager = self._infra.task_manager
        if task_manager is None:
            return

        own_name = self._blueprint.member_name
        active: list[Any] = []
        for status in (
                TaskStatus.PLANNING.value,
                TaskStatus.IN_PROGRESS.value,
                TaskStatus.IN_REVIEW.value,
        ):
            active.extend(await task_manager.list_tasks(status=status))
        relevant = [tk for tk in active if tk.assignee and tk.assignee == own_name]

        current_ids = {tk.task_id for tk in relevant}
        for tid in [k for k in self._last_stale_nudge if k not in current_ids]:
            self._last_stale_nudge.pop(tid, None)

        if not relevant:
            return

        # Throttle stays in seconds (time.time); the millisecond now is only
        # for rendering the relative-time string and is kept separate so the
        # two units never get mixed.
        now = time.time()
        now_ms = get_current_time()
        threshold_ms = self._STALE_CLAIM_SECONDS * 1000
        for task in relevant:
            if task.updated_at is None:
                continue
            elapsed_ms = now * 1000 - task.updated_at
            if elapsed_ms < threshold_ms:
                continue
            last_nudge = self._last_stale_nudge.get(task.task_id, 0.0)
            if now - last_nudge < self._STALE_CLAIM_SECONDS:
                continue
            self._last_stale_nudge[task.task_id] = now
            await self._self_nudge_stale_claim(task, now_ms)

    async def _self_nudge_stale_claim(self, task: Any, now_ms: int) -> None:
        """Feed a stale-claim nudge into this member's own agent loop.

        Rendered as a ``<team-event kind="stale-claim">`` and appended
        (``use_steer=False``) rather than steered: the nudge only tells
        the member to keep pushing a task it already owns, so it must not
        interrupt the very round doing that work. The body carries just
        the task id + title; the member reads full details via
        ``view_task`` if needed.
        """
        content = t(
            "dispatcher.stale_claim_self",
            task_id=task.task_id,
            title=task.title,
            time_info=format_time_context(task.updated_at, now_ms),
        )
        await self._round.deliver_input(
            render_event(kind="stale-claim", body=content, task_id=task.task_id),
            use_steer=False,
        )
        team_logger.info(
            "[{}] self-nudged stale claimed task {}",
            self._blueprint.member_name,
            task.task_id,
        )
