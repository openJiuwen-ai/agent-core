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

from pathlib import Path
from typing import ClassVar

from openjiuwen.agent_teams.agent.coordination.event_bus import (
    InnerEventMessage,
    InnerEventType,
)
from openjiuwen.agent_teams.agent.coordination.handlers.base import BaseCoordinationHandler
from openjiuwen.agent_teams.external.format import render_task_line
from openjiuwen.agent_teams.i18n import t
from openjiuwen.agent_teams.inbound_render import render_event
from openjiuwen.agent_teams.message_template import completion_summary, completion_summary_truncated
from openjiuwen.agent_teams.schema.events import EventMessage, TeamEvent
from openjiuwen.agent_teams.schema.status import TaskStatus
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.timefmt import format_time_context
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.agent_teams.tools.models import TeamTaskBase
from openjiuwen.core.common.logging import team_logger


class TaskBoardHandler(BaseCoordinationHandler):
    """Handle TASK_CLAIMED / TASK_REVOKED + 6 task-board state-transition events."""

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
        TeamEvent.TASK_ARTIFACTS_MISSING: "on_task_artifacts_missing",
        TeamEvent.TASK_RELEASED: "on_task_board_event",
        TeamEvent.WORKSPACE_ARTIFACT_UPDATED: "on_workspace_artifact_updated",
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

    # Board events that mean "a task just finished": the leader's nudge for
    # them leads with that task's completion summary (F_120).
    _LEADER_COMPLETION_EVENTS: ClassVar[frozenset[str]] = frozenset(
        {TeamEvent.TASK_COMPLETED, TeamEvent.TASK_VERIFIED}
    )

    # Board events that never need a leader decision (F_121), so they do not
    # wake it: a member claiming work or an assignment taking effect
    # (TASK_CLAIMED fall-through), a human assignee's task auto-starting
    # (TASK_STARTED), and the review back-and-forth between author and
    # reviewers (TASK_SUBMITTED_FOR_REVIEW / TASK_REVISION_REQUESTED
    # fall-through) — its outcome, a pass, still arrives as TASK_VERIFIED.
    # The leader's next wake shows the full board, so nothing is lost; a
    # stalled task still reaches it through the stale-task sweep.
    _LEADER_QUIET_EVENTS: ClassVar[frozenset[str]] = frozenset(
        {
            TeamEvent.TASK_CLAIMED,
            TeamEvent.TASK_STARTED,
            TeamEvent.TASK_SUBMITTED_FOR_REVIEW,
            TeamEvent.TASK_REVISION_REQUESTED,
        }
    )

    # i18n keys of the steers that move a member off a task it lost. They
    # point the member back at the claimable pool; a dispatch mode without
    # one overrides them.
    _REVOKED_FROM_SELF_KEY: ClassVar[str] = "dispatcher.task_revoked_from_self"
    _CANCELLED_TO_SELF_KEY: ClassVar[str] = "dispatcher.task_cancelled_to_self"

    def _is_announceable(self, task: TeamTaskBase | None, member_name: str) -> bool:
        """Whether this member is told about a claim addressed to it.

        ``pending``: told when it is the task's assignee. ``in_progress``:
        told when this dispatch mode announces such tasks. Nothing else is
        told.
        """
        if task is None:
            return False
        if task.status == TaskStatus.PENDING.value:
            # A row without an assignee is announced as before.
            return not task.assignee or task.assignee == member_name
        if task.status != TaskStatus.IN_PROGRESS.value:
            return False
        if not self._announces_entered_assignments():
            return False
        return task.assignee == member_name

    def _announces_entered_assignments(self) -> bool:
        """Whether a task that is already running is announced on assignment."""
        return True

    def _assignment_notice_body(self, task: TeamTaskBase) -> str:
        """Render the notice for an announceable directed assignment.

        A ``pending`` task gets the self-assignment prompt with its body. A
        running task gets the reminder wording instead, since its owner does
        not need to claim it again.
        """
        if task.status == TaskStatus.PENDING.value:
            return t(
                "dispatcher.task_assigned_to_self",
                task_id=task.task_id,
                title=task.title or "",
                content=task.content or "",
            )
        return t(
            "dispatcher.stale_claim_self",
            task_id=task.task_id,
            title=task.title or "",
            time_info=format_time_context(task.updated_at, get_current_time()),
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
        prompt, which carries the task title and body and says to claim it —
        only once the task is workable (``pending``); a blocked assignment is
        left to the board, which wakes the member when it unblocks. A task
        that already entered its working state (``in_progress`` — from
        ``assign()`` or a ``reassign()`` that kept it running) is announced
        with a reminder that does not ask it to claim the task again. A
        human_agent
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
            await self._notify_passive_assignment(payload)
            return
        await self._poll.resume_polls()

        if is_self_human:
            # Title lookup is best-effort: a glitch must not break the
            # dispatch loop. Same exception discipline as
            # ``MessageHandler._notify_human_agent_inbound``.
            title = ""
            task = None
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
            # The notice carries the task itself, so the member starts without
            # a view_task round-trip (pending) or is nudged as the owner of
            # already-entered work. Anything else — blocked, terminal, or
            # gone — is not announced: the member is woken by the board once
            # it unblocks. See ``_is_announceable``.
            task = await self._infra.task_manager.get(payload.task_id)
            if not self._is_announceable(task, member_name):
                team_logger.debug(
                    "[%s] assignment of %s not announced: task is %s",
                    member_name,
                    payload.task_id,
                    "gone" if task is None else task.status,
                )
                return
            content = render_event(
                kind="task-assigned",
                body=self._assignment_notice_body(task),
                task_id=payload.task_id,
            )

        team_logger.info(
            "[{}] received TASK_CLAIMED for self, task_id={}, human_agent={}",
            member_name,
            payload.task_id,
            is_self_human,
        )
        # A running task's owner is mid-round: queue the reminder behind that
        # round instead of interrupting it.
        entered = task is not None and task.status == TaskStatus.IN_PROGRESS.value
        await self._round.deliver_input(content, use_steer=not entered)
        if task is not None and (is_self_human or task.status == TaskStatus.PENDING.value):
            # The pending notice carried the task body (a human reads it on
            # its own screen): that revision is now seen (F_129). The owner
            # nudge names no body, so the member reads the task through
            # view_task as usual.
            await self._infra.task_manager.observe_revision(task.task_id, int(task.revision or 0))

    async def _notify_passive_assignment(self, payload) -> None:
        """Relay a foreign claim targeting a passive human member as a bus message.

        A passive member has no runtime polling the board, so a claim
        addressed to it would vanish silently. Only the leader writes the
        notification (every member's handler sees the same event — an
        unconditioned write would deliver one copy per coordination loop).
        The row is a framework template (F_63): empty ``content`` plus a
        ``passive_task_assigned`` meta, rendered at delivery time against
        the current task row. From there everything is the ordinary
        message pipeline — the leader's ``MessageHandler`` fires the
        member's inbound callback and marks the row read, so
        ``is_team_completed`` is never blocked by an unread assignment.

        Skipped under scheduled dispatch: the scheduler's own handoff
        (``_send_as_leader``) already wrote the assignee a templated
        start message, and a second copy here would double-deliver.
        """
        backend = self._infra.team_backend
        mm = self._infra.message_manager
        if backend is None or mm is None:
            return

        from openjiuwen.agent_teams.message_template import build_meta

        team_spec = self._blueprint.team_spec
        member_name = self._blueprint.member_name
        if not member_name or team_spec is None or member_name != team_spec.leader_member_name:
            return
        spec = self._blueprint.spec
        if spec is not None and spec.dispatch_mode == "scheduled":
            return
        if not await backend.is_passive_human(payload.member_name):
            return

        try:
            await mm.send_message(
                content="",
                to_member_name=payload.member_name,
                meta=build_meta(
                    "passive_task_assigned",
                    refs={"task": payload.task_id, "member": payload.member_name},
                ),
            )
        except Exception as exc:
            team_logger.warning(
                "passive assignment notification for {} / task {} failed: {}",
                payload.member_name,
                payload.task_id,
                exc,
            )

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
            body=t(self._REVOKED_FROM_SELF_KEY, task_id=payload.task_id),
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
            body=t(self._CANCELLED_TO_SELF_KEY, task_id=payload.task_id),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_CANCELLED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

    async def on_task_updated(self, event: EventMessage) -> None:
        """A task's content was edited; if it is mine, have my notice tracker speak now.

        ``member_name`` carries the current owner (the task keeps its owner on
        edit). When it targets self, the member is told through its task notice
        tracker — the one source of the edit notice (F_129), which renders the
        revision range and the edit notes and asks it to re-read the task. This
        event only asks for that notice early; it renders nothing itself, so
        the notice can never arrive twice. For any other member, fall through
        to the board handler (leader observes; an edit does not grow the
        claimable pool, so teammates are not nudged).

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
        team_logger.info(
            "[{}] received TASK_UPDATED for self, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.announce_task_revisions()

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
        await self._poll.resume_polls()
        content = render_event(
            kind="task-review-request",
            body=t(
                "dispatcher.task_submitted_for_review_to_reviewer",
                task_id=payload.task_id,
                author=payload.member_name or "?",
            ),
            task_id=payload.task_id,
        )
        team_logger.info(
            "[{}] received TASK_SUBMITTED_FOR_REVIEW as reviewer, task_id={}",
            member_name,
            payload.task_id,
        )
        await self._round.deliver_input(content)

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

    async def _consume_acceptance(self, event: EventMessage) -> None:
        if event.event_type not in self._LEADER_COMPLETION_EVENTS:
            return
        payload = event.get_payload()
        version = getattr(payload, "acceptance_version", None)
        if isinstance(version, str) and version and payload.member_name == self._blueprint.member_name:
            await self._infra.task_manager.notify_task_acceptance(payload.task_id, version)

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
        await self._consume_acceptance(event)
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
        round. The leader is woken only by events that may need its
        decision (F_121): ``_LEADER_QUIET_EVENTS`` and the unblocking of a
        task that already has an assignee are progress only, so they are
        skipped; its next wake surveys the full board anyway.
        ``resume_polls`` fires for every event regardless, so the nudge
        filter never stalls periodic polling.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        if event.event_type == TeamEvent.TASK_COMPLETED:
            await self._wake_waiting_on_task(event.get_payload().task_id)
        await self._consume_acceptance(event)
        await self._poll.resume_polls()
        if self._blueprint.role != TeamRole.LEADER and event.event_type not in self._TEAMMATE_NUDGE_EVENTS:
            team_logger.debug(
                "[{}] skip teammate nudge: event {} does not grow claimable set",
                member_name,
                event.event_type,
            )
            return
        if self._blueprint.role == TeamRole.LEADER and await self._leader_needs_no_decision(event):
            team_logger.debug(
                "[{}] skip leader nudge: event {} needs no leader decision",
                member_name,
                event.event_type,
            )
            return
        team_logger.debug("task trigger detected, nudging idle agent: member_name={}", member_name)
        just_completed = None
        if self._blueprint.role == TeamRole.LEADER and event.event_type in self._LEADER_COMPLETION_EVENTS:
            just_completed = event.get_payload().task_id
        await self._nudge_idle_agent(member_name, just_completed=just_completed)

    async def on_workspace_artifact_updated(self, event: EventMessage) -> None:
        """Wake members waiting on a just-written deliverable and recheck gated deps (#28)."""
        payload = event.get_payload()
        artifact_path = str(getattr(payload, "artifact_path", "") or "")
        task_manager = self._infra.task_manager
        if task_manager is None:
            return
        try:
            await task_manager.recheck_artifact_dependencies()
        except Exception as exc:  # noqa: BLE001 - event handling stays best effort
            team_logger.warning("artifact dependency recheck failed: %s", exc)
        member_name = self._blueprint.member_name
        if not member_name:
            return
        tasks = await task_manager.list_tasks()
        for task in tasks:
            waiting = (task.waiting_on or "").strip()
            if task.assignee != member_name or not waiting.startswith("artifact:"):
                continue
            target = waiting[len("artifact:"):].strip()
            if not target:
                continue
            if not (
                artifact_path == target
                or artifact_path.endswith("/" + target.lstrip("/"))
                or artifact_path.endswith("\\" + target)
                or Path(artifact_path).name == Path(target).name
            ):
                continue
            await task_manager.clear_waiting_on(task.task_id)
            body = (
                f"Artifact '{target}' is now available at {artifact_path}. "
                f"You were waiting on it for task #{task.task_id}; resume your work."
            )
            await self._round.deliver_input(
                render_event(kind="artifact-ready", body=body, task_id=task.task_id),
                use_steer=False,
            )
            team_logger.info(
                "[%s] woke task %s after artifact %s arrived",
                member_name,
                task.task_id,
                artifact_path,
            )

    async def _wake_waiting_on_task(self, completed_task_id: str) -> None:
        """Wake tasks that registered ``waiting_on=task:<completed_task_id>``."""
        task_manager = self._infra.task_manager
        member_name = self._blueprint.member_name
        if task_manager is None or not member_name:
            return
        target = f"task:{completed_task_id}"
        for task in await task_manager.list_tasks():
            if task.assignee != member_name or (task.waiting_on or "").strip() != target:
                continue
            await task_manager.clear_waiting_on(task.task_id)
            body = (
                f"Upstream task #{completed_task_id} has completed. "
                f"You were waiting on it for task #{task.task_id}; resume your work."
            )
            await self._round.deliver_input(
                render_event(kind="task-ready", body=body, task_id=task.task_id),
                use_steer=False,
            )

    async def on_task_artifacts_missing(self, event: EventMessage) -> None:
        """Explicitly tell the leader that a completed upstream lacks deliverables (#28)."""
        payload = event.get_payload()
        await self._poll.resume_polls()
        if self._blueprint.role != TeamRole.LEADER:
            return
        missing = ", ".join(payload.missing_artifacts or ()) or "-"
        body = (
            f"Upstream task #{payload.upstream_task_id} completed but required artifacts are missing "
            f"for downstream task #{payload.task_id}: {missing}. "
            f"Task #{payload.task_id} remains BLOCKED until the artifacts exist."
        )
        await self._round.deliver_input(
            render_event(kind="task-artifacts-missing", body=body, task_id=payload.task_id),
            use_steer=False,
        )
        team_logger.info(
            "leader notified: task %s blocked by missing artifacts %s from upstream %s",
            payload.task_id,
            missing,
            payload.upstream_task_id,
        )

    async def _leader_needs_no_decision(self, event: EventMessage) -> bool:
        """Whether a board event is progress only, from the leader's point of view (F_121).

        ``TASK_UNBLOCKED`` splits on the task's owner: an assigned task is
        picked up by its assignee, while an unowned one enters the claimable
        pool and may need the leader to assign it (e.g. to a human member).
        A task row that is already gone needs nothing either.
        """
        if event.event_type in self._LEADER_QUIET_EVENTS:
            return True
        if event.event_type != TeamEvent.TASK_UNBLOCKED:
            return False
        task = await self._infra.task_manager.get(event.get_payload().task_id)
        return task is None or bool(task.assignee)

    async def on_initial_task_poll(self, event: InnerEventMessage) -> None:
        """First board survey after this member's runtime comes up (F_69).

        The symmetric counterpart of the startup mailbox sweep: that one
        picks up messages sent while the member was down, this one picks up
        work assigned while it was down. A task assigned at creation time is
        announced only by a transient ``TASK_CLAIMED`` event, so a member
        that had not started yet never sees it and would otherwise sit idle
        until the stale-claim window elapses.

        Check for unfinished work owned by a rebuilt member before surveying
        pending assignments. An empty slice keeps startup silent.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        await self._resume_owned_task(member_name)
        await self._nudge_idle_agent(member_name)

    async def _resume_owned_task(self, member_name: str) -> None:
        """Wake an idle teammate to continue executing or preparing a plan."""
        task_manager = self._infra.task_manager
        if task_manager is None or self._blueprint.role != TeamRole.TEAMMATE:
            return
        tasks = await task_manager.get_tasks_by_assignee(member_name, status=TaskStatus.IN_PROGRESS.value)
        prompt = "dispatcher.resume_owned_task"
        if not tasks:
            tasks = await task_manager.get_tasks_by_assignee(member_name, status=TaskStatus.PLANNING.value)
            if not tasks or task_manager.is_plan_pending_approval(tasks[0].task_id, member_name):
                return
            prompt = "dispatcher.resume_owned_plan"
        if self._round.has_in_flight_round() or self._round.has_pending_interrupt():
            return

        task = tasks[0]
        await self._round.deliver_input(
            render_event(
                kind="task-resume",
                task_id=task.task_id,
                body=t(prompt, task_id=task.task_id, title=task.title or ""),
            ),
            use_steer=False,
        )
        team_logger.info("[{}] resumed work on task {} at startup", member_name, task.task_id)

    async def _nudge_idle_agent(
        self,
        member_name: str,
        from_poll: bool = False,
        just_completed: str | None = None,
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
            just_completed: The task whose completion triggered this leader
                nudge. Its completion summary is listed ahead of the board
                (and ahead of the all-done prompt): the board shows only
                incomplete work and would otherwise drop it (F_120).
        """
        all_tasks = await self._infra.task_manager.list_tasks()
        terminal = {"completed", "cancelled"}
        incomplete = [tk for tk in all_tasks if tk.status not in terminal]

        if from_poll and self._blueprint.role == TeamRole.LEADER and not incomplete:
            return

        team_logger.debug("[{}] nudge_idle_agent: {} incomplete tasks", member_name, len(incomplete))
        if self._blueprint.role == TeamRole.LEADER:
            completed_block = _just_completed_block(all_tasks, just_completed)
            if not incomplete:
                lifecycle = self._blueprint.lifecycle
                if lifecycle == "persistent":
                    prompt = t("dispatcher.all_done_persistent")
                else:
                    prompt = t("dispatcher.all_done_temporary")
                body = "\n\n".join([*completed_block, prompt])
                await self._round.deliver_input(render_event(kind="all-done", body=body))
                return
            lines = [*completed_block, t("dispatcher.leader_task_board")]
            # The leader authored every task body, so its board is one light
            # line per task (status, owner, what blocks it) instead of
            # re-sending each body on every nudge; view_task(get) has it.
            summaries = await self._infra.task_manager.list_tasks_with_deps()
            now_ms = get_current_time()
            lines.extend(
                render_task_line(task, now_ms=now_ms, with_content=False, blocked_by=task.blocked_by)
                for task in summaries.tasks
                if task.status not in terminal
            )
        else:
            # Teammate: surface only work it can start now — claimable tasks
            # (pending + unassigned) and pending tasks assigned to it. Assigned
            # pending tasks may have been created before this member started;
            # feeding them here makes the startup poll actionable without
            # exposing other members' work. Its own blocked or in-flight tasks
            # are left out: a blocked one wakes it when it unblocks, an
            # in-flight one is already in hand (and the stale-claim sweep
            # catches a stalled one), so listing them only wakes it for nothing.
            board_tasks = [
                task
                for task in incomplete
                if task.status == "pending" and (not task.assignee or task.assignee == member_name)
            ]
            if not board_tasks:
                return
            # A teammate keeps the bodies: it did not write them and picks
            # work by matching them against its own expertise.
            now_ms = get_current_time()
            lines = [t("dispatcher.teammate_task_list")]
            lines.extend(render_task_line(task, now_ms=now_ms) for task in board_tasks)

        # A board survey is a reminder, not a reason to drop what the member is
        # doing (decision dimension 3): it never says "the work you are on is
        # void", so it goes to the follow-up queue and is read when the current
        # round ends. Steering it in used to interrupt the member's reasoning
        # with a survey it had no reason to act on yet.
        await self._round.deliver_input(
            render_event(kind="task-board", body="\n".join(lines)),
            use_steer=False,
        )


def _just_completed_block(all_tasks: list, task_id: str | None) -> list[str]:
    """Render the "just completed" lines for the task behind a leader nudge (F_120).

    One headline, the task line with its completion summary, and — when there
    is more to read (a completion note, or a summary cut for length) — the
    ``view_task(action='note')`` hint. Empty when no completed task is named.
    """
    if task_id is None:
        return []
    task = next((row for row in all_tasks if row.task_id == task_id), None)
    if task is None or task.status != "completed":
        return []
    line = t(
        "dispatcher.leader_just_completed_line",
        task_id=task.task_id,
        title=task.title,
        assignee=task.assignee or "-",
    )
    summary = completion_summary(task)
    if summary:
        line += t("dispatcher.leader_just_completed_summary", summary=summary)
    lines = [t("dispatcher.leader_just_completed"), line]
    if (task.note or "").strip() or completion_summary_truncated(task):
        lines.append(t("dispatcher.leader_just_completed_note_hint", task_id=task.task_id))
    return ["\n".join(lines)]


class ScheduledTaskBoardHandler(TaskBoardHandler):
    """Task-board reactions of a scheduled-dispatch team instance (F_62).

    Under scheduled dispatch every task handoff — start, review request,
    rework, verified — arrives as a leader-identity mailbox message from the
    scheduler (``agent/scheduling/``), and the leader's board awareness comes
    from the scheduler's digests and escalations. What remains for the
    event-driven side is therefore only:

    * the targeted ownership steers inherited from the base class
      (``TASK_CLAIMED`` / ``TASK_REVOKED`` / ``TASK_CANCELLED`` — the
      leader's ``update_task`` works the same in both modes; an edit, in
      contrast, reaches the assignee as the scheduler's revision mail,
      F_129), and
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
        # An edited task reaches its assignee as the scheduler's revision mail
        # carrying the new content (F_129); a "re-read and continue" steer next
        # to it would double-deliver, and would send a suspended parent's
        # owner back to work on the parent.
        TeamEvent.TASK_UPDATED: "on_task_board_event",
    }

    # No claimable pool here: a member that loses a task waits for the next
    # assignment instead of surveying the board for work to claim.
    _REVOKED_FROM_SELF_KEY: ClassVar[str] = "dispatcher.task_revoked_from_self_scheduled"
    _CANCELLED_TO_SELF_KEY: ClassVar[str] = "dispatcher.task_cancelled_to_self_scheduled"

    def _announces_entered_assignments(self) -> bool:
        """Scheduled dispatch announces only ``pending`` assignments."""
        return False

    async def on_initial_task_poll(self, event: InnerEventMessage) -> None:
        """Reconcile owned work after the mailbox sweep, leaving pending work to the scheduler."""
        member_name = self._blueprint.member_name
        if member_name:
            await self._resume_owned_task(member_name)

    async def on_task_board_event(self, event: EventMessage) -> None:
        """Board churn in scheduled dispatch: keep polling alive, wake nobody.

        There is no claimable pool (every task is pre-assigned) and the
        scheduler owns both member handoffs and leader awareness — an
        event-driven survey here would only burn rounds.
        """
        member_name = self._blueprint.member_name
        if not member_name or self._infra.task_manager is None:
            return
        await self._consume_acceptance(event)
        await self._poll.resume_polls()
        team_logger.debug(
            "[{}] scheduled dispatch: board event {} observed, no nudge",
            member_name,
            event.event_type,
        )
