# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""Task-board coordination events.

Owns ``TASK_CLAIMED`` (targeted assignment to one member) and the
six board-state events (``TASK_CREATED`` / ``TASK_UPDATED`` /
``TASK_COMPLETED`` / ``TASK_CANCELLED`` / ``TASK_UNBLOCKED`` /
``TASK_RELEASED``) that nudge an idle agent to re-evaluate the board.
A leader is nudged on every one; a teammate only on the subset that
can grow the claimable pool (see ``_TEAMMATE_NUDGE_EVENTS``).
Stale-task sweeping on poll ticks lives in :class:`StaleTaskHandler`.
"""

from __future__ import annotations

import re
from typing import ClassVar

from openjiuwen.agent_teams.agent.coordination.event_bus import (
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.agent.coordination.handlers.base import BaseCoordinationHandler
from openjiuwen.agent_teams.external.format import render_task_line
from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.inbound_render import render_event
from openjiuwen.agent_teams.review_delivery import build_review_request_body
from openjiuwen.agent_teams.schema.events import EventMessage, TeamEvent
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.core.common.logging import team_logger


class TaskBoardHandler(BaseCoordinationHandler):
    """Handle TASK_CLAIMED / TASK_REVOKED + 6 task-board state-transition events.

    Busy teammates never receive a pre-rendered task-board snapshot (that
    produced stale "[pending]" text after long rounds). A deferred intent
    flag is set instead and flushed once the member returns to idle (F_85).
    """

    def __init__(self, host, blueprint, infra, poll_ctrl) -> None:
        super().__init__(host, blueprint, infra, poll_ctrl)
        self._pending_board_survey = False

    EVENT_METHOD_MAP: ClassVar[dict[str, str]] = {
        # One-shot startup board survey (F_69), enqueued by the kernel.
        InnerEventType.INITIAL_POLL_TASK.value: "on_initial_task_poll",
        # Targeted to the affected member (self-branch), else board fallback
        TeamEvent.TASK_CLAIMED: "on_task_claimed",
        TeamEvent.TASK_REVOKED: "on_task_revoked",
        TeamEvent.TASK_CANCELLED: "on_task_cancelled",
        TeamEvent.TASK_UPDATED: "on_task_updated",
        # Task board (nudge idle agent / leader observes)
        TeamEvent.TASK_CREATED: "on_task_board_event",
        TeamEvent.TASK_PLAN_REQUEST: "on_task_board_event",
        TeamEvent.TASK_PLAN_RESPONSE: "on_task_plan_decision",
        # A scheduled task begins execution — the leader observes it; a
        # teammate is not nudged (a started task is neither pending nor
        # claimable, so it never grows the claimable pool).
        TeamEvent.TASK_STARTED: "on_task_board_event",
        TeamEvent.TASK_COMPLETED: "on_task_board_event",
        TeamEvent.TASK_UNBLOCKED: "on_task_board_event",
        TeamEvent.TASK_RELEASED: "on_task_board_event",
        # Verify gate (F_59): submit targets reviewers, verdict targets the author
        TeamEvent.TASK_SUBMITTED_FOR_REVIEW: "on_task_submitted_for_review",
        TeamEvent.TASK_VERIFIED: "on_task_verified",
        TeamEvent.TASK_REVISION_REQUESTED: "on_task_revision_requested",
    }

    # Board events that can *grow* the set of claimable tasks a teammate
    # cares about: a brand-new pending task appears (TASK_CREATED), a
    # blocked task's dependencies clear so it flips to pending
    # (TASK_UNBLOCKED), or a claimed task is reset back to pending and
    # re-enters the pool (TASK_RELEASED). No other board transition adds
    # claimable work — TASK_UPDATED only edits an existing pending/blocked
    # task's title/content, TASK_COMPLETED / TASK_CANCELLED remove tasks,
    # and TASK_CLAIMED / a plan request shrink or reserve the pool. An
    # idle teammate is therefore woken only by these three; every other
    # board event would spend a wasted round re-scanning an unchanged
    # claimable set. The leader is exempt (see ``on_task_board_event``)
    # because it owns board-level decisions and must observe every
    # transition.
    _TEAMMATE_NUDGE_EVENTS: ClassVar[frozenset[str]] = frozenset(
        {TeamEvent.TASK_CREATED, TeamEvent.TASK_UNBLOCKED, TeamEvent.TASK_RELEASED}
    )

    def __init__(self, host, blueprint, infra, poll_ctrl) -> None:
        super().__init__(host, blueprint, infra, poll_ctrl)
        # Per-run-cycle dedup for review steers: live
        # ``TASK_SUBMITTED_FOR_REVIEW`` and the startup replay share one
        # key space so the same open ``(task_id, review_round, member)``
        # is not double-delivered between two ``INITIAL_POLL_TASK``
        # surveys (F_87 / F_90). Cleared at the start of each
        # ``on_initial_task_poll`` — the same run-cycle boundary as
        # ``team_completion.rearm()`` — so resume/recover that re-enqueues
        # the survey can still replay an open IN_REVIEW after a prior
        # live steer in this handler.
        self._delivered_review_keys: set[tuple[str, int, str]] = set()

    async def _lookup_review_round(self, task_id: str) -> int:
        """Best-effort ``review_round`` for dedup keys (F_87).

        Mirrors ``on_task_claimed`` title lookup: a DB glitch must not
        abort the reviewer wake. Missing / failed reads fall back to 0.
        """
        try:
            task = await self._infra.task_manager.get(task_id)
        except Exception as exc:
            team_logger.warning(
                "[{}] review_round lookup failed for {}: {}",
                self._blueprint.member_name,
                task_id,
                exc,
            )
            return 0
        if task is None:
            return 0
        return int(getattr(task, "review_round", 0) or 0)

    async def _lookup_task_content(self, task_id: str) -> str:
        """Best-effort task card. A DB glitch must not drop the review."""
        try:
            task = await self._infra.task_manager.get(task_id)
        except Exception as exc:
            team_logger.warning(
                "[{}] task content lookup failed for {}: {}",
                self._blueprint.member_name,
                task_id,
                exc,
            )
            return ""
        if task is None:
            return ""
        return str(getattr(task, "content", "") or "")

    async def _deliver_review_request(
        self,
        *,
        task_id: str,
        author: str | None,
        review_round: int = 0,
    ) -> bool:
        """Feed one ``task-review-request`` to the current member.

        Returns ``False`` when this ``(task_id, review_round, member)`` was
        already steered in the current run cycle (since the last
        ``INITIAL_POLL_TASK``). Callers that already know the member is a
        reviewer of ``task_id`` use this; identity checks stay at the call
        site so the live event can still fall through to the board survey
        for non-reviewers.
        """
        member_name = self._blueprint.member_name or ""
        key = (task_id, int(review_round or 0), member_name)
        if key in self._delivered_review_keys:
            team_logger.debug(
                "[{}] review request for {} round={} already delivered this run cycle",
                member_name,
                task_id,
                key[1],
            )
            return False
        self._delivered_review_keys.add(key)
        await self._poll.resume_polls()
        workspace = None
        version_control = None
        manager = getattr(self._infra, "workspace_manager", None)
        if manager is not None:
            workspace = getattr(manager, "workspace_path", None)
            config = getattr(manager, "config", None)
            if isinstance(config, dict):
                version_control = config.get("version_control")
            else:
                version_control = getattr(config, "version_control", None)
            if not isinstance(version_control, bool):
                version_control = None
        language = getattr(self._blueprint, "language", None) or "cn"
        content = render_event(
            kind="task-review-request",
            body=build_review_request_body(
                member_name=member_name,
                task_id=task_id,
                author=author,
                review_round=key[1],
                workspace_path=workspace,
                language=language,
                version_control=version_control,
                task_content=await self._lookup_task_content(task_id),
            ),
            task_id=task_id,
        )
        team_logger.info(
            "[{}] delivering review request for {} (round={})",
            self._blueprint.member_name,
            task_id,
            key[1],
        )
        await self._round.deliver_input(content)
        return True

    async def _replay_pending_reviews(self, member_name: str) -> None:
        """Re-steer open IN_REVIEW work this member must verify (F_87).

        ``TASK_SUBMITTED_FOR_REVIEW`` is a one-shot transport event. After
        cold_recover / remount it is gone, and ``_nudge_idle_agent`` only
        surfaces claimable pending work plus ``assignee == self`` — never
        "I am a reviewer of someone else's IN_REVIEW task". Without this
        replay a reviewer that was down (or whose event was lost) sits
        idle until a human催审 wakes it. Scheduled dispatch keeps its
        own handoff path and overrides ``on_initial_task_poll`` to no-op.
        """
        pending = await self._infra.task_manager.get_review_tasks(member_name)
        for task in pending:
            await self._deliver_review_request(
                task_id=task.task_id,
                author=task.assignee,
                review_round=int(getattr(task, "review_round", 0) or 0),
            )

    async def on_task_claimed(self, event: EventMessage) -> None:
        """Directed assignment from another node.

        Self-claims are filtered upstream via ``sender_id``. When the
        claim targets self, route through ``deliver_input`` (steer /
        queue / start, picked by round state) and skip the board nudge
        — the targeted message already names the task. When the claim
        targets someone else, fall through to ``on_task_board_event``.
        In practice only the leader is nudged there: a foreign claim
        shrinks the claimable pool, so ``on_task_board_event`` filters
        it out for a teammate (TASK_CLAIMED is not in
        ``_TEAMMATE_NUDGE_EVENTS``). Without this fallback an idle
        leader would miss the board change until the next stale-pending
        poll, which can be up to ``_STALE_PENDING_SECONDS`` away.

        Self-assignment rendering is role-aware: a teammate / leader
        sees the teammate-oriented ``dispatcher.task_assigned_to_self``
        prompt ("call view_task and start working"). A human_agent
        avatar sees the HITT-specific ``hitt.task_assigned_to_self_human``
        prompt, which frames the event as a notification for the
        controlling human and tells the avatar LLM not to autonomously
        call tools — the avatar's actions are driven only by Inbox
        instructions from its controller.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        backend = self._infra.team_backend
        is_self_human = backend is not None and await backend.is_human_agent(member_name)
        if payload.member_name != member_name:
            # A claim targeting someone else nudges idle teammates / the
            # leader with the refreshed board. A human-agent avatar never
            # autonomously surveys the board for claimable work, so it
            # ignores other members' claims — only a claim addressed to
            # the avatar itself (its controller's assignment notification,
            # rendered below) is delivered.
            if is_self_human:
                return
            await self.on_task_board_event(event)
            return
        await self._poll.resume_polls()

        if is_self_human:
            # Title lookup is best-effort: a glitch must not break the
            # dispatch loop. Same exception discipline as
            # ``MessageHandler._notify_human_agent_inbound``.
            title = ""
            try:
                task = await self._infra.task_manager.get(payload.task_id)
                if task is not None:
                    title = task.title or ""
            except Exception as exc:
                team_logger.warning(
                    "task_assigned_to_human_agent: title lookup failed for {}: {}",
                    payload.task_id,
                    exc,
                )
            content = render_event(
                kind="task-assigned",
                body=t("hitt.assigned_event", task_id=payload.task_id, title=title),
                task_id=payload.task_id,
                for_controller=True,
                note_kind="hitt-silence",
                note_text=t("hitt.silence_note"),
            )
        else:
            content = render_event(
                kind="task-assigned",
                body=t("dispatcher.task_assigned_to_self", task_id=payload.task_id),
                task_id=payload.task_id,
            )

        team_logger.info(
            "[{}] received TASK_CLAIMED for self, task_id={}, human_agent={}",
            member_name,
            payload.task_id,
            is_self_human,
        )
        await self._round.deliver_input(content)

    async def on_task_revoked(self, event: EventMessage) -> None:
        """A task this member held was reassigned away by the leader.

        Mirror of ``on_task_claimed`` for the *losing* side: the payload's
        ``member_name`` is the former assignee. When it targets self, steer
        the member off the now-foreign task (it may be mid-work on it) and
        point it back at the board. Events for other members are ignored —
        the reset already fired TASK_RELEASED to nudge the idle pool, and
        the leader drove the reassignment itself.

        A human-agent's claimed task is leader-immutable (reassign is
        refused upstream by ``UpdateTaskTool`` via ``_is_human_agent_locked``),
        so a revoke never targets a human avatar — no HITT rendering branch
        is needed here.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        if payload.member_name != member_name:
            return
        await self._poll.resume_polls()
        content = render_event(
            kind="task-revoked",
            body=t("dispatcher.task_revoked_from_self", task_id=payload.task_id),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_REVOKED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_cancelled(self, event: EventMessage) -> None:
        """A task was cancelled; steer its assignee off it if that's me.

        ``member_name`` carries the cancelled task's (former) assignee. When
        it targets self, deliver a stop-and-resurvey prompt (the member may be
        mid-work on the now-void task). For any other member, fall through to
        the board handler so an idle leader still observes the board change
        (TASK_CANCELLED removes a task — it never nudges teammates).

        A human-agent's claimed task is leader-immutable (cancel is refused
        upstream), so a cancel never targets a human avatar — no HITT branch.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        if payload.member_name != member_name:
            await self.on_task_board_event(event)
            return
        await self._poll.resume_polls()
        content = render_event(
            kind="task-cancelled",
            body=t("dispatcher.task_cancelled_to_self", task_id=payload.task_id),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_CANCELLED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_updated(self, event: EventMessage) -> None:
        """A task's content was edited; tell its assignee to re-read if me.

        ``member_name`` carries the current owner (the task stays CLAIMED on
        edit). When it targets self, steer the member to re-read the revised
        content via view_task and continue — it keeps the task. For any other
        member, fall through to the board handler (leader observes; an edit
        does not grow the claimable pool, so teammates are not nudged).

        A human-agent's claimed task is leader-immutable (edit is refused
        upstream), so an update never targets a human avatar — no HITT branch.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        if payload.member_name != member_name:
            await self.on_task_board_event(event)
            return
        await self._poll.resume_polls()
        content = render_event(
            kind="task-updated",
            body=t("dispatcher.task_content_updated_to_self", task_id=payload.task_id),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_UPDATED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_plan_decision(self, event: EventMessage) -> None:
        """Notify a member when the leader approves or rejects its plan."""
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        if payload.member_name != member_name:
            await self.on_task_board_event(event)
            return
        await self._poll.resume_polls()
        if getattr(payload, "tool_call_id", ""):
            team_logger.debug(
                "[{}] task plan decision resumes pending interrupt, skip extra deliver_input",
                member_name,
            )
            return
        key = "dispatcher.task_plan_approved_to_self" if payload.approved else "dispatcher.task_plan_rejected_to_self"
        kind = "plan-approved" if payload.approved else "plan-rejected"
        content = render_event(
            kind=kind,
            body=t(
                key,
                task_id=payload.task_id,
                feedback=getattr(payload, "feedback", "") or "",
            ),
            task_id=payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_submitted_for_review(self, event: EventMessage) -> None:
        """A task entered the verify gate; wake its reviewers to act.

        The payload's ``member_name`` is the author and ``reviewer`` lists the
        members who must verify. When *this* member is one of the reviewers,
        steer it to inspect the deliverable and call ``verify_task``. For any
        other member, fall through to the board handler so an idle leader still
        observes the transition (a submit does not grow the claimable pool, so
        non-reviewer teammates are not nudged).
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        reviewers = getattr(payload, "reviewer", None) or []
        if member_name not in reviewers:
            await self.on_task_board_event(event)
            return
        review_round = await self._lookup_review_round(payload.task_id)
        team_logger.info(
            "[{}] received TASK_SUBMITTED_FOR_REVIEW as reviewer, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._deliver_review_request(
            task_id=payload.task_id,
            author=payload.member_name,
            review_round=review_round,
        )

    async def on_task_revision_requested(self, event: EventMessage) -> None:
        """A reviewer failed the task; steer its author back to rework.

        ``member_name`` carries the author, who still holds the task (it moved
        IN_REVIEW -> IN_PROGRESS). When it targets self, deliver the reviewer's
        feedback and point the author at resubmission. For any other member,
        fall through to the board handler (leader observes).
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        if payload.member_name != member_name:
            await self.on_task_board_event(event)
            return
        await self._poll.resume_polls()
        content = render_event(
            kind="task-revision",
            body=t(
                "dispatcher.task_revision_requested_to_self",
                task_id=payload.task_id,
                feedback=getattr(payload, "feedback", "") or "",
            ),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_REVISION_REQUESTED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_verified(self, event: EventMessage) -> None:
        """A reviewer passed the task; free its author to pick up new work.

        ``member_name`` carries the author. The task completed while the author
        held it in review (the one-active invariant counts IN_REVIEW), so on a
        pass the author is unblocked — steer it back to the board. For any other
        member, fall through to the board handler (leader observes; downstream
        unblocks arrive separately via TASK_UNBLOCKED).
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        payload = event.get_payload()
        if payload.member_name != member_name:
            await self.on_task_board_event(event)
            return
        await self._poll.resume_polls()
        content = render_event(
            kind="task-verified",
            body=t("dispatcher.task_verified_to_self", task_id=payload.task_id),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_VERIFIED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_board_event(self, event: EventMessage) -> None:
        """Nudge idle agent on TASK_CREATED/UPDATED/COMPLETED/CANCELLED/UNBLOCKED/RELEASED.

        Gates on the task-level check, not ``is_agent_running``: nudging
        during the pre-stream or finalize window would call
        ``_start_agent`` and overwrite the still-live agent task.
        TASK_CLAIMED is routed separately to ``on_task_claimed``.

        A teammate is woken only when the claimable set may have grown
        (``_TEAMMATE_NUDGE_EVENTS`` = TASK_CREATED / TASK_UNBLOCKED /
        TASK_RELEASED).
        Any other board churn — a member editing / completing /
        cancelling a task, or someone else claiming one — never adds
        claimable work, so waking an idle teammate for it just burns a
        round. The leader stays exempt: it owns board-level decisions
        (re-plan / assign / conclude) and must see every transition.
        ``resume_polls`` fires for every event regardless, so the nudge
        filter never stalls periodic polling.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        await self._poll.resume_polls()
        if self._blueprint.role != TeamRole.LEADER and event.event_type not in self._TEAMMATE_NUDGE_EVENTS:
            team_logger.debug(
                "[{}] skip teammate nudge: event {} does not grow claimable set",
                member_name,
                event.event_type,
            )
            return
        team_logger.debug("task trigger detected, nudging idle agent: member_name={}", member_name)
        await self._nudge_idle_agent(member_name)

    async def on_initial_task_poll(self, event: InnerEventMessage) -> None:
        """First board survey after this member's runtime comes up (F_69 / F_87).

        The symmetric counterpart of the startup mailbox sweep: that one
        picks up messages sent while the member was down, this one picks up
        work assigned while it was down. A task assigned at creation time is
        announced only by a transient ``TASK_CLAIMED`` event, so a member
        that had not started yet never sees it and would otherwise sit idle
        until the stale-claim window elapses.

        Surfaces the same board slice as any other nudge — claimable work
        plus tasks assigned to this member — and inherits its silence on an
        empty slice, so a member starting into a board with nothing for it
        never burns a round.

        Deduplicated against the mailbox (the scheduled-mode F_69 posture):
        a task named by a message newer than the task's last mutation —
        addressed to this member, or broadcast — is already carried by that
        durable message, typically the very dispatch message that
        auto-started this member. Surveying it again would queue a second,
        staler copy behind the round that message drives: the follow-up
        queue defers board surveys until the current round ends, so the
        duplicate would arrive after the work and read as a lie. Tasks with
        no such message keep the survey as their only channel.

        The survey is delivered by steering (use_steer=True) rather than
        queuing (use_steer=False): it fires at member start, alongside the
        dispatch message's first round, so steering it in means the member
        sees it immediately and the content is always fresh. Queueing it
        behind a long work round is exactly how stale "[pending]" snapshots
        for completed work got delivered (2026-12-04/07/08 field sessions).

        After the assignee survey, also re-steers open ``IN_REVIEW`` tasks
        this member must verify (F_87). Reviewer identity is orthogonal to
        assignee, so the board nudge never covers it; without the replay a
        lost ``TASK_SUBMITTED_FOR_REVIEW`` leaves the reviewer idle forever.

        Clears ``_delivered_review_keys`` first so each start/resume/
        recover survey is a fresh run cycle (same boundary as
        ``team_completion.rearm()``): a prior live steer in this handler
        must not suppress the cold-recover replay while the task is still
        ``IN_REVIEW``.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        self._delivered_review_keys.clear()
        exclude = await self._mailbox_announced_task_ids(member_name)
        await self._nudge_idle_agent(member_name, exclude_task_ids=exclude, use_steer=True)
        await self._replay_pending_reviews(member_name)

    async def _mailbox_announced_task_ids(self, member_name: str) -> frozenset[str]:
        """Task ids the mailbox already announces more recently than the board.

        A message addressed to this member (or a broadcast) whose body names
        a task and whose timestamp is newer than that task's ``updated_at``
        is a durable notification the member reads through the mailbox — the
        startup survey has nothing to add for that task. Anything unexpected
        (no message manager, lookup failure, no match) fails open: the
        survey runs exactly as before, so the F_69 gap coverage never
        regresses.
        """
        message_manager = self._infra.message_manager
        if message_manager is None:
            return frozenset()
        try:
            tasks = await self._infra.task_manager.list_tasks()
            messages = await message_manager.get_team_messages(message_manager.team_name)
        except Exception as exc:  # noqa: BLE001 - the survey must not break on mailbox lookup
            team_logger.warning(
                "[{}] startup survey dedup lookup failed: {}",
                member_name,
                exc,
            )
            return frozenset()
        terminal = {"completed", "cancelled"}
        last_change: dict[str, float] = {}
        for task in tasks:
            if task.task_id in last_change or task.status in terminal:
                continue
            last_change[str(task.task_id)] = float(getattr(task, "updated_at", 0) or 0)
        announced: set[str] = set()
        for message in messages:
            is_broadcast = getattr(message, "broadcast", False) is True
            recipient = str(getattr(message, "to_member_name", "") or "")
            if not is_broadcast and recipient != member_name:
                continue
            content = str(getattr(message, "content", "") or "")
            sent_at = float(getattr(message, "timestamp", 0) or 0)
            if not content or not sent_at:
                continue
            for task_id, changed_at in last_change.items():
                # Word-boundary match: plain ``in`` lets short ids (T1) hit
                # longer ones (T10) and falsely drop a still-needed survey.
                if (
                    re.search(rf"(?<![A-Za-z0-9_-]){re.escape(task_id)}(?![A-Za-z0-9_-])", content)
                    and sent_at > changed_at
                ):
                    announced.add(task_id)
        return frozenset(announced)

    async def _nudge_idle_agent(
        self,
        member_name: str,
        from_poll: bool = False,
        exclude_task_ids: frozenset[str] | set[str] = frozenset(),
        use_steer: bool = False,
    ) -> None:
        """Feed task context to an idle agent.

        Leader: reviews the full task board (every incomplete task) to
        decide whether to re-plan, assign, or conclude.
        Teammate: sees claimable tasks (pending + unassigned) plus tasks
        explicitly assigned to itself. Tasks claimed / in-flight by others are
        not surfaced — a teammate is woken to take on work it can act on, not
        to survey what everyone else is doing.

        Args:
            member_name: The calling member's own name.
            from_poll: True when the nudge originates from a routine
                POLL_TASK tick. In that case an idle leader with no
                incomplete tasks (covers all-done / no-tasks /
                empty-team) returns silently — real task-completion
                prompts arrive via the TASK_EVENTS path so polling
                should not re-trigger them.
            exclude_task_ids: Task ids the startup survey must not surface
                because a newer mailbox message already announces them
                (``on_initial_task_poll`` dedup). Every other caller uses
                the default, so board-event nudges are unaffected.
            use_steer: Deliver the survey by steering into the current
                round instead of queuing it behind it. The startup poll
                uses True (the survey fires at member start — steering it
                into the first round alongside the dispatch message means
                the member sees it immediately, always fresh). Board-event
                and poll-tick surveys keep False (a mid-work reminder
                should not interrupt the member's reasoning).
        """
        all_tasks = await self._infra.task_manager.list_tasks()
        terminal = {"completed", "cancelled"}
        incomplete = [tk for tk in all_tasks if tk.status not in terminal]

        if from_poll and self._blueprint.role == TeamRole.LEADER and not incomplete:
            return

        team_logger.debug("[{}] nudge_idle_agent: {} incomplete tasks", member_name, len(incomplete))
        if self._blueprint.role == TeamRole.LEADER:
            if not incomplete:
                lifecycle = self._blueprint.lifecycle
                if lifecycle == "persistent":
                    prompt = t("dispatcher.all_done_persistent")
                else:
                    prompt = t("dispatcher.all_done_temporary")
                await self._round.deliver_input(render_event(kind="all-done", body=prompt))
                return
            lines = [t("dispatcher.leader_task_board")]
            board_tasks = incomplete
        else:
            # Teammate: surface claimable work (pending + unassigned) and
            # explicitly assigned self work. Assigned pending tasks may have
            # been created before this member started; feeding them here makes
            # the startup poll actionable without exposing other members' work.
            # A task blocked on dependencies is a wait, not actionable work —
            # the same F_69 decision-6 semantics the stale sweep uses. Without
            # this filter every TASK_UNBLOCKED / TASK_CREATED board event wakes
            # the holder of a blocked task to re-read something it cannot
            # start; with it, the slice falls back on the existing
            # empty-slice silence below.
            # Startup-survey dedup drops tasks a newer mailbox message already
            # announced.
            board_tasks = []
            for task in incomplete:
                if task.status == "blocked" or task.task_id in exclude_task_ids:
                    continue
                claimable = task.status == "pending" and not task.assignee
                if claimable or task.assignee == member_name:
                    board_tasks.append(task)
            if not board_tasks:
                return
            lines = [t("dispatcher.teammate_task_list")]

        now_ms = get_current_time()
        for task in board_tasks:
            lines.append(render_task_line(task, now_ms=now_ms))

        # Board surveys use two delivery modes, each fresh by construction:
        #
        # use_steer=True (startup poll): fires at member start, steers into
        # the dispatch message's first round — immediate, always fresh.
        #
        # use_steer=False (board events): only delivered when the member is
        # idle. If mid-round, set a deferred intent instead of queueing a
        # pre-rendered snapshot (stale "[pending]" after long work) or
        # dropping the signal entirely. Idle settle flushes a freshly
        # rendered survey (F_85).
        #
        # Teammates only: the leader's board review is a planning-decision
        # input with different staleness tolerances (it can view_task to
        # verify current state), and existing behavior expects the leader
        # to receive board changes even mid-round.
        if (
            not use_steer
            and self._blueprint.role != TeamRole.LEADER
            and self._round.is_agent_running()
        ):
            self._pending_board_survey = True
            team_logger.debug(
                "[{}] defer board survey until idle (pre-rendered queue would be stale)",
                member_name,
            )
            return

        await self._round.deliver_input(
            render_event(kind="task-board", body="\n".join(lines)),
            use_steer=use_steer,
        )

    async def flush_pending_board_survey(self) -> None:
        """Deliver one fresh board survey after a busy-deferred intent (F_85).

        Called from the member's IDLE settle edge. Re-lists the board so the
        snapshot is current; empty slices stay silent. If the member is busy
        again, keep the flag for the next idle edge.
        """
        if not self._pending_board_survey:
            return
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        if self._round.is_agent_running():
            return
        self._pending_board_survey = False
        team_logger.debug("[{}] flush pending board survey on idle", member_name)
        await self._nudge_idle_agent(member_name)


class ScheduledTaskBoardHandler(TaskBoardHandler):
    """Task-board reactions of a scheduled-dispatch team instance (F_62).

    Under scheduled dispatch every task handoff — start, review request,
    rework, verified — arrives as a leader-identity mailbox message from the
    scheduler (``agent/scheduling/``), and the leader's board awareness comes
    from the scheduler's digests and escalations. What remains for the
    event-driven side is therefore only:

    * the targeted ownership steers inherited from the base class
      (``TASK_CLAIMED`` / ``TASK_REVOKED`` / ``TASK_CANCELLED`` /
      ``TASK_UPDATED`` — the leader's ``update_task`` works the same in both
      modes), and
    * keeping periodic polling alive on board churn.

    The verify-gate self-steers and the idle-agent board surveys of the base
    class would double-deliver next to the scheduler's mails, so this class
    redefines what a board event *means* in this mode: resume polls, nothing
    else. Selection happens where handlers are assembled
    (``EventDispatcher``), never inside a handler method.
    """

    EVENT_METHOD_MAP: ClassVar[dict[str, str]] = {
        **TaskBoardHandler.EVENT_METHOD_MAP,
        # Review voting exists only under scheduled dispatch: votes are pure
        # board observability — the leader-side scheduler tallies them.
        TeamEvent.TASK_REVIEW_VOTE: "on_task_board_event",
        # The verify-gate handoffs are the scheduler's mails in this mode.
        TeamEvent.TASK_SUBMITTED_FOR_REVIEW: "on_task_board_event",
        TeamEvent.TASK_VERIFIED: "on_task_board_event",
        TeamEvent.TASK_REVISION_REQUESTED: "on_task_board_event",
    }

    async def on_initial_task_poll(self, event: InnerEventMessage) -> None:
        """No startup board survey under scheduled dispatch (F_69).

        The autonomous survey exists because a member that was down when
        work was assigned to it has no other way to learn of it. Under
        scheduled dispatch it does: the scheduler's start scan runs on every
        wake, and its handoff lands in the mailbox as a durable row that the
        startup mailbox sweep drains. Surveying the board here would deliver
        the same task a second time, next to the scheduler's mail.
        """
        team_logger.debug(
            "[{}] scheduled dispatch: startup board survey skipped",
            self._blueprint.member_name,
        )

    async def on_task_board_event(self, event: EventMessage) -> None:
        """Board churn in scheduled dispatch: keep polling alive, wake nobody.

        There is no claimable pool (every task is pre-assigned) and the
        scheduler owns both member handoffs and leader awareness — an
        event-driven survey here would only burn rounds.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        await self._poll.resume_polls()
        team_logger.debug(
            "[{}] scheduled dispatch: board event {} observed, no nudge",
            member_name,
            event.event_type,
        )
