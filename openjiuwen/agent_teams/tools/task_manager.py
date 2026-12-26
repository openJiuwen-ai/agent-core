# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team Task Manager Module

This module provides task management functionality for agent teams.
"""

import json
import os
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
import re
import uuid
from typing import (
    Any,
    List,
    Optional,
)

from filelock import AsyncFileLock

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.paths import team_workspace_dir
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
    TaskAcceptedEvent,
    TaskCancelledEvent,
    TaskClaimedEvent,
    TaskCompletedEvent,
    TaskCreatedEvent,
    TaskListDrainedEvent,
    TaskPlanRequestEvent,
    TaskPlanResponseEvent,
    TaskReleasedEvent,
    TaskReviewVoteEvent,
    TaskRevisionRequestedEvent,
    TaskRevokedEvent,
    TaskStartedEvent,
    TaskSubmittedForReviewEvent,
    TaskUnblockedEvent,
    TaskUpdatedEvent,
    TaskVerifiedEvent,
    TeamTopic,
)
from openjiuwen.agent_teams.schema.status import (
    MEMBER_DEPARTED_STATUSES,
    TASK_TRANSITIONS,
    MemberMode,
    TaskStatus,
    is_valid_transition,
)
from openjiuwen.agent_teams.schema.task import (
    NewTaskSpec,
    TaskCreateResult,
    TaskDetail,
    TaskGraphResult,
    TaskGraphSpec,
    TaskListResult,
    TaskOpResult,
    TaskSummary,
)
from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.schema.team import TeamRole
from openjiuwen.agent_teams.tools.database import (
    TASK_TERMINAL_STATUSES,
    TeamDatabase,
    TeamTaskBase,
    TeamTaskDependencyBase,
)
from openjiuwen.agent_teams.tools.database.graph import TASK_TERMINAL_STATUSES, stale_against
from openjiuwen.agent_teams.tools.models import TeamTaskReviewVoteBase
from openjiuwen.agent_teams.tools.message_manager import TeamMessageManager
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.sys_operation.config import LocalWorkConfig
from openjiuwen.core.sys_operation.local.fs_operation import FsOperation


def _open_assignee_status(task: TeamTaskBase, member_statuses: dict[str, str]) -> str | None:
    """Status of the member holding an open task, or ``None``.

    Only an open task has an owner worth chasing: once the task is terminal
    the assignee is history, and reporting that member's current status next
    to it would read as a problem on a task that needs nothing.
    """
    if not task.assignee or task.status in TASK_TERMINAL_STATUSES:
        return None
    return member_statuses.get(task.assignee)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


#: Persisted values and names of ``MEMBER_DEPARTED_STATUSES``. Member rows
#: store the enum ``value``, and the same set drives the leader-side assignee
#: check (``tool_task._retired_assignee_error``) and the scheduler's
#: retired-owner skip, so every "may this member still take work" question
#: has one answer.
_DEPARTED_STATUS_VALUES = frozenset(status.value for status in MEMBER_DEPARTED_STATUSES)
_DEPARTED_STATUS_NAMES = frozenset(status.name for status in MEMBER_DEPARTED_STATUSES)


def _is_departed_member_status(status: str | None) -> bool:
    """Return whether a persisted member status represents a shut-down or departing member."""
    raw = str(status or "").strip()
    if not raw:
        return False
    return raw in _DEPARTED_STATUS_VALUES or raw.upper() in _DEPARTED_STATUS_NAMES


def _departed_member_error(member_name: str, status: str, *, action: str) -> str | None:
    """Refuse task ownership work by a member that has left or is leaving.

    ``SHUTDOWN`` is final: no startup path brings the member back, so a task
    handed to it would sit on the board with nobody to work it. A member
    still shutting down (``SHUTDOWN_REQUESTED``) is refused as well: it may
    settle into ``SHUTDOWN`` before the task is touched. ``DORMANT`` is not in
    ``MEMBER_DEPARTED_STATUSES`` — a dormant member is woken by the handoff
    and stays eligible.

    Args:
        member_name: The member the refused action would be attributed to.
        status: The member's current persisted status.
        action: What the member is refused, phrased for the caller's
            operation (``"claim"``, ``"be assigned"``).

    Returns:
        The failure reason naming the member and its status, or None when the
        member may proceed.
    """
    if not _is_departed_member_status(status):
        return None
    return f"Member {member_name} has status '{status}' and cannot {action} team tasks"


def _safe_token(value: str, fallback: str = "item") -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    normalized = normalized.strip("._-")
    return normalized[:96] or fallback


def _json_read(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception as exc:
        team_logger.warning("Failed to read team plan json %s: %s", path, exc)
        return {}


def _json_write(path: Path, data: dict[str, Any]) -> None:
    """Publish a complete plan index and clean up an unpublished copy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".plan-index-",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as index_file:
            temp_name = index_file.name
            json.dump(data, index_file, ensure_ascii=False, indent=2)
        # Close the staging file before replacing the index on Windows.
        os.replace(temp_name, path)
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


class TeamTaskManager:
    """Manager for team tasks

    This class provides methods to add, claim, complete, and manage tasks
    within a team.

    Attributes:
        db: Team database instance
        team_name: Team identifier
        member_name: Current member identifier
        messager: Messager instance for event publishing
    """

    def __init__(
        self,
        team_name: str,
        member_name: str,
        db: TeamDatabase,
        messager: Messager,
        *,
        plans_dir: str | Path | None = None,
        team_plan_id: str | None = None,
        leader_member_name: str | None = None,
        dispatch_mode: str = "autonomous",
    ):
        """Initialize task manager.

        Args:
            db: Team database instance.
            team_name: Team identifier.
            member_name: Current member identifier.
            messager: Messager instance for event publishing.
            plans_dir: Directory that stores plan-mode artifacts.
            team_plan_id: Current team-level plan identifier.
            leader_member_name: Leader member name used for member plan
                review notifications. Falls back to the team row when
                omitted.
            dispatch_mode: The team's dispatch mode ("autonomous" /
                "scheduled"), static from ``TeamAgentSpec.dispatch_mode``
                (F_62). ``verify_task`` selects its verdict policy by it,
                and human-assigned tasks are only eager-started outside
                scheduled dispatch.
        """
        self.db = db
        self.team_name = team_name
        self.member_name = member_name
        self.messager = messager
        self.plans_dir = Path(plans_dir) if plans_dir else team_workspace_dir(team_name) / "plans"
        self.team_plan_id = _safe_token(team_plan_id or get_session_id() or team_name, "team_plan")
        self.leader_member_name = str(leader_member_name or "").strip()
        self._dispatch_mode = dispatch_mode
        self._acceptance_listener: Callable[[TaskAcceptedEvent], Awaitable[None]] | None = None
        self._delivery_listener: Callable[[str, str], None] | None = None
        self._self_unblocked_listener: Callable[[List[TeamTaskBase]], Awaitable[None]] | None = None

    def set_task_acceptance_listener(
        self, listener: Callable[[TaskAcceptedEvent], Awaitable[None]],
        *, on_delivery: Callable[[str, str], None] | None = None,
    ) -> None:
        self._acceptance_listener = listener
        self._delivery_listener = on_delivery

    def set_self_unblocked_listener(self, listener: Callable[[List[TeamTaskBase]], Awaitable[None]]) -> None:
        """Register the direct-notice callback for self-assigned unblocked tasks.

        Fired by ``_handle_unblocked_tasks`` for tasks that just flipped to
        PENDING with this manager's member as their assignee: the member's
        own ``TASK_UNBLOCKED`` events are dropped by the kernel self-filter
        (B_20261203_1742), so a mailbox-free direct delivery is the only
        channel guaranteed to reach the completer itself. Best-effort —
        listener failures are logged, never raised.
        """
        self._self_unblocked_listener = listener

    @staticmethod
    def _acceptance_version(task: TeamTaskBase) -> str:
        return f"{task.revision}:{task.review_round}"

    def _notify_task_delivered(self, task_id: str, version: str) -> None:
        if self._delivery_listener is not None:
            try:
                self._delivery_listener(task_id, version)
            except Exception as exc:
                team_logger.warning("Task delivery listener failed: %s", type(exc).__name__)

    async def _notify_task_accepted(self, task: TeamTaskBase) -> None:
        listener = self._acceptance_listener
        if listener is None or task.assignee != self.member_name:
            return
        try:
            await listener(TaskAcceptedEvent(
                task.task_id, self._acceptance_version(task), task.content or "",
                task.summary or "", task.note or "",
            ))
        except Exception as exc:
            team_logger.warning("Task acceptance listener failed: %s", type(exc).__name__)

    async def notify_task_acceptance(self, task_id: str, version: str) -> None:
        """Load authored delivery from its committed record when a peer accepts it."""
        if self._acceptance_listener is None:
            return
        task = await self.db.task.get_task(task_id)
        if task is not None and task.team_name == self.team_name and task.status == TaskStatus.COMPLETED.value:
            if self._acceptance_version(task) == version:
                await self._notify_task_accepted(task)

    @property
    def dispatch_mode(self) -> str:
        """The team's dispatch mode ("autonomous" / "scheduled")."""
        return self._dispatch_mode

    def configure_plan_storage(
        self,
        *,
        plans_dir: str | Path | None = None,
        team_plan_id: str | None = None,
    ) -> None:
        """Configure where member plan files and approvals are persisted."""
        if plans_dir is not None:
            self.plans_dir = Path(plans_dir)
        if team_plan_id is not None:
            self.team_plan_id = _safe_token(team_plan_id, "team_plan")

    async def _validate_task_owner(self, member_name: str, *, check_departed: bool = True) -> TaskOpResult:
        """Validate that the named member can own a team task.

        The member must exist, must not be the leader or host-managed, and —
        unless ``check_departed`` is cleared — must not have left the team
        (``MEMBER_DEPARTED_STATUSES``). A task owned by a departed member has
        nobody to work it: ``SHUTDOWN`` is final and a ``SHUTDOWN_REQUESTED``
        member may settle into it before the task is touched. The row is
        already loaded for the role check, so the status check adds no read.

        Args:
            member_name: Member the task would be owned by.
            check_departed: Also refuse a departed member. ``assign`` clears
                it and applies the same gate itself after its idempotent
                no-op, so restating a task's current owner stays a no-op even
                when that owner has left.

        Returns:
            The failure result, or success when the member may own the task.
        """
        owner = str(member_name or "").strip()
        if not owner:
            return TaskOpResult.success()
        leader_member_name = await self._resolve_leader_member_name()
        if leader_member_name and owner == leader_member_name:
            return TaskOpResult.fail(
                f"Member {owner} is the team leader and cannot be assigned team tasks; "
                "assign the task to a non-leader member"
            )
        member = await self.db.member.get_member(owner, self.team_name)
        if not member:
            return TaskOpResult.fail(f"Member {owner} not found in team {self.team_name}")
        if member.role == TeamRole.HOST_MANAGED.value:
            return TaskOpResult.fail(f"Host-managed member {owner} cannot be assigned team tasks")
        if not check_departed:
            return TaskOpResult.success()
        departed_error = _departed_member_error(owner, member.status, action="be assigned")
        if departed_error:
            return TaskOpResult.fail(departed_error)
        return TaskOpResult.success()

    def _validate_claimer(self, member_name: str, member: Any) -> TaskOpResult | None:
        """Return a failure result when ``member`` is ineligible to claim tasks."""
        if not member:
            return TaskOpResult.fail(f"Member {member_name} not found in team {self.team_name}")
        if member.role == TeamRole.HOST_MANAGED.value:
            return TaskOpResult.fail(f"Host-managed member {member_name} cannot claim team tasks")
        if _is_departed_member_status(member.status):
            return TaskOpResult.fail(
                f"Member {member_name} has status '{member.status}' and cannot claim team tasks"
            )
        if member.mode == MemberMode.PLAN_MODE.value:
            return TaskOpResult.fail(
                "PLAN_MODE members must call submit_plan first; "
                "leader approval moves the task from planning to in_progress"
            )
        return None

    async def _departed_failure_result(self, member_name: str, action: str) -> TaskOpResult | None:
        """Re-check member status after a rejected CAS update to report a concurrent shutdown."""
        member = await self.db.member.get_member(member_name, self.team_name)
        if member is not None and _is_departed_member_status(member.status):
            return TaskOpResult.fail(
                f"Member {member_name} has status '{member.status}' and cannot {action} team tasks"
            )
        return None

    async def add_graph(self, specs: list[TaskGraphSpec], *, suspend_parent: str | None = None) -> TaskGraphResult:
        """Create a batch of tasks and their dependency edges atomically.

        ``suspend_parent`` names the caller's ``IN_PROGRESS`` task when a
        member splits it into subtasks (F_128): in the same transaction the
        parent gains a ``depends_on`` edge to every new task and parks at
        ``BLOCKED``, freeing its owner's active slot. The dependency refresh
        returns it to ``PENDING`` once every subtask is terminal, and the
        scheduler resumes it from there.

        The whole batch flows through a single ``mutate_dependency_graph``
        call, so ``depends_on`` edges may reference tasks created later in
        the same batch (forward references) and the batch either fully
        lands or fully rolls back with the real failure reason.

        ``depended_by`` edges wire *existing* tasks to depend on a new
        task (insert into an existing chain). The tool boundary rejects
        in-batch ``depended_by`` targets — see ``TaskGraphSpec``.

        ``spec.assignee`` pre-assigns a task (scheduled dispatch) inside the
        same transaction. Every task is seeded ``PENDING`` regardless of
        assignee — a scheduled task rests at ``PENDING`` *with an assignee*
        ("assigned, not yet started") until the scheduler calls
        ``start_task`` to move it to ``IN_PROGRESS``. Assignment and execution
        are separate events, so seeding an execution state here would conflate
        them. A task with unresolved ``depends_on`` is flipped to ``BLOCKED``
        by the refresh pass and carries its assignee through. ``depended_by``
        gates the tasks pointing at this one, not this task, so it is not
        consulted here.

        Args:
            specs: Task specs to create; missing ``task_id`` values are
                auto-generated.

        Returns:
            ``TaskGraphResult`` — created tasks with post-refresh statuses
            on success, the graph-mutation failure reason otherwise.
        """
        new_tasks: list[NewTaskSpec] = []
        edges: list[tuple[str, str]] = []
        for spec in specs:
            if spec.assignee:
                owner_result = await self._validate_task_owner(spec.assignee)
                if not owner_result.ok:
                    return TaskGraphResult.fail(owner_result.reason)
            task_id = spec.task_id or str(uuid.uuid4())
            # Always seed PENDING. A scheduled pre-assigned task rests at
            # PENDING(assignee) until the scheduler starts it; the refresh
            # pass flips it to BLOCKED if it has unresolved dependencies.
            new_tasks.append(
                NewTaskSpec(
                    task_id=task_id,
                    title=spec.title,
                    content=spec.content,
                    initial_status=TaskStatus.PENDING.value,
                    assignee=spec.assignee,
                    reviewer=json.dumps(list(spec.reviewer)) if spec.reviewer else None,
                    max_review_rounds=spec.max_review_rounds,
                    parent_task_id=spec.parent_task_id,
                    created_by=spec.created_by,
                    parent_revision=spec.parent_revision,
                )
            )
            edges.extend((task_id, dep_id) for dep_id in spec.depends_on)
            edges.extend((dependent_id, task_id) for dependent_id in spec.depended_by)
            if suspend_parent:
                edges.append((suspend_parent, task_id))

        mutation = await self.db.task.mutate_dependency_graph(
            team_name=self.team_name,
            new_tasks=new_tasks,
            add_edges=edges,
            suspend_parent=(suspend_parent, self.member_name) if suspend_parent else None,
        )
        if not mutation.ok:
            return TaskGraphResult.fail(mutation.reason)

        # The refresh pass may have flipped PENDING -> BLOCKED for tasks
        # with unresolved dependencies; reflect that in the returned tasks
        # and the task-created events.
        status_by_id = {t.task_id: t.status for t in mutation.refreshed_tasks}
        created: list[TeamTaskBase] = []
        for node in new_tasks:
            status = status_by_id.get(node.task_id, node.initial_status)
            await self._publish_task_created(
                node.task_id,
                status,
                member_name=node.assignee or None,
                parent_task_id=node.parent_task_id,
            )
            task = TeamTaskBase(
                task_id=node.task_id,
                team_name=self.team_name,
                title=node.title,
                content=node.content,
                status=status,
                assignee=node.assignee,
                parent_task_id=node.parent_task_id,
                created_by=node.created_by,
            )
            if await self._start_human_assigned_task_if_ready(task):
                task = await self.get(node.task_id) or task
            created.append(task)
        team_logger.debug(f"Added {len(created)} task(s) with {len(edges)} dependency edge(s)")
        return TaskGraphResult.success(created)

    async def add(
        self,
        title: str,
        content: str,
        task_id: Optional[str] = None,
        dependencies: Optional[List[str]] = None,
    ) -> TaskCreateResult:
        """Add a single task to the team.

        Thin wrapper over ``add_graph`` for single-task callers (external
        operator client, internal seeding).

        Args:
            title: Task title.
            content: Task content.
            task_id: Optional custom task ID (auto-generated if not provided).
            dependencies: List of task IDs this task depends on.

        Returns:
            ``TaskCreateResult`` — on success ``result.task`` carries the
            created task (and attribute access like ``result.task_id``
            / ``result.title`` transparently delegates to it); on
            failure ``result.reason`` holds the specific cause.
        """
        result = await self.add_graph(
            [
                TaskGraphSpec(
                    title=title,
                    content=content,
                    task_id=task_id,
                    depends_on=tuple(dependencies or ()),
                )
            ]
        )
        if not result.ok:
            return TaskCreateResult.fail(f"Failed to create task {task_id or title!r}: {result.reason}")
        return TaskCreateResult.success(result.tasks[0])

    async def _publish_task_created(
        self,
        task_id: str,
        status: str,
        *,
        member_name: Optional[str] = None,
        parent_task_id: Optional[str] = None,
    ) -> None:
        """Publish a task-created event; log-and-continue on failure.

        ``member_name`` carries the task's assignee at creation time (scheduled
        dispatch seeds every task ``PENDING`` with an assignee). Trajectory
        consumers read it to attribute a pending task to its owner before the
        scheduler starts it; unassigned tasks leave it ``None``.
        ``parent_task_id`` marks a member-split subtask (F_128); its creation
        suspends the parent, which emits no event of its own.
        """
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    TaskCreatedEvent(
                        team_name=self.team_name,
                        task_id=task_id,
                        status=status,
                        member_name=member_name,
                        parent_task_id=parent_task_id,
                    )
                ),
            )
            team_logger.debug(f"Task created event published: {task_id}")
        except Exception as e:
            team_logger.error(f"Failed to publish task created event for {task_id}: {e}")

    async def list_tasks_with_deps(self, status: Optional[str] = None) -> TaskListResult:
        """List tasks with blocked_by info (summary view, no content).

        Returns a lightweight task list where each entry includes unresolved
        dependency IDs. Suitable for list/claimable actions.

        Args:
            status: Optional status filter.

        Returns:
            TaskListResult containing task summaries with dependency info.
        """
        # Two queries, independent of task count: all tasks + all dependency
        # edges for the team, grouped in memory. Replaces the previous N+1
        # (one get_dependencies per task) that turned a large board into
        # hundreds of per-task queries / connection checkouts.
        tasks = await self.list_tasks(status=status)
        all_deps = await self.db.task.get_team_dependencies(self.team_name)
        member_statuses = await self._member_statuses()
        unresolved_by_task: dict[str, list[str]] = defaultdict(list)
        for dep in all_deps:
            if not dep.resolved:
                unresolved_by_task[dep.task_id].append(dep.depends_on_task_id)
        revisions = {task.task_id: task.revision or 0 for task in tasks}
        # A filtered list may leave a parent out; its revision still decides staleness.
        missing_parents = {task.parent_task_id for task in tasks if task.parent_task_id} - revisions.keys()
        if missing_parents:
            revisions.update(await self.db.task.get_task_revisions(self.team_name, list(missing_parents)))
        summaries = [
            TaskSummary(
                task_id=task.task_id,
                title=task.title,
                status=task.status,
                assignee=task.assignee,
                assignee_status=_open_assignee_status(task, member_statuses),
                blocked_by=unresolved_by_task.get(task.task_id, []),
                parent_task_id=task.parent_task_id,
                stale_against=stale_against(task, revisions.get(task.parent_task_id or "")),
                updated_at=task.updated_at,
            )
            for task in tasks
        ]
        return TaskListResult(tasks=summaries, count=len(summaries))

    async def get_task_detail(self, task_id: str) -> Optional[TaskDetail]:
        """Get single task with full detail including dependency info.

        Returns complete task information with both upstream (blocked_by)
        and downstream (blocks) dependency relationships.

        Args:
            task_id: Task identifier.

        Returns:
            TaskDetail if found, None otherwise.
        """
        task = await self.get(task_id=task_id)
        if not task:
            return None

        deps = await self.get_dependencies(task_id)
        blocked_by = [d.depends_on_task_id for d in deps if not d.resolved]

        blocks = await self.db.task.get_dependent_task_ids(task_id)
        subtask_rows = await self.db.task.get_subtasks(self.team_name, task_id)
        subtasks = [row.task_id for row in subtask_rows]
        stale_subtasks = [row.task_id for row in subtask_rows if stale_against(row, task.revision or 0) is not None]
        member_statuses = await self._member_statuses()

        return TaskDetail(
            task_id=task.task_id,
            title=task.title,
            content=task.content,
            status=task.status,
            assignee=task.assignee,
            assignee_status=_open_assignee_status(task, member_statuses),
            reviewer=task.reviewers(),
            review_round=task.review_round,
            max_review_rounds=task.max_review_rounds,
            summary=task.summary,
            note=task.note,
            blocked_by=blocked_by,
            blocks=blocks,
            parent_task_id=task.parent_task_id,
            subtasks=subtasks,
            stale_subtasks=stale_subtasks,
            revision=task.revision or 0,
            updated_at=task.updated_at,
        )

    async def _member_statuses(self) -> dict[str, str]:
        """Map every team member to its current status (one roster projection)."""
        rows = await self.db.member.get_member_roster(self.team_name)
        return {name: status for name, _display_name, status in rows}

    async def list_review_tasks(self, reviewer_name: str) -> TaskListResult:
        """List IN_REVIEW tasks awaiting ``reviewer_name`` (verify-gate view).

        Backs ``view_task(action=in_review)``: the tasks a reviewer is on the
        hook to verify. Summary shape mirrors the list view; dependency info is
        omitted (a task under review is past its prerequisites).
        """
        tasks = await self.get_review_tasks(reviewer_name)
        summaries = [
            TaskSummary(
                task_id=task.task_id,
                title=task.title,
                status=task.status,
                assignee=task.assignee,
                blocked_by=[],
                updated_at=task.updated_at,
            )
            for task in tasks
        ]
        return TaskListResult(tasks=summaries, count=len(summaries))

    async def get(self, task_id: str) -> Optional[TeamTaskBase]:
        """Get a task by ID

        Args:
            task_id: Task identifier

        Returns:
            TeamTask object if found, None otherwise
        """
        return await self.db.task.get_task(task_id)

    async def assign(self, task_id: str, assignee: str) -> TaskOpResult:
        """Assign a task to a member (Leader only).

        Atomically sets the assignee and enters the member's entry gate,
        symmetric with a member self-serve: a ``BUILD_MODE`` assignee starts
        executing (``IN_PROGRESS``), a ``PLAN_MODE`` assignee enters the plan
        gate (``PLANNING``) and must submit a plan for approval before
        executing. Idempotent when the task is already held by ``assignee`` in
        that gate. Fails when the task is currently held by a different member;
        the caller must reset the task first (see ``reset``) for true
        reassignment. Sends a notification message to the assigned member's
        mailbox on success.

        Args:
            task_id: Task identifier.
            assignee: Member ID to assign.

        Returns:
            ``TaskOpResult.success()`` on assign (or idempotent re-assign);
            ``TaskOpResult.fail(reason)`` with the specific failure cause
            otherwise.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")
        # The departed gate runs below, after the idempotent no-op.
        owner_result = await self._validate_task_owner(assignee, check_departed=False)
        if not owner_result.ok:
            return owner_result
        member = await self.db.member.get_member(assignee, self.team_name)
        if not member:
            return TaskOpResult.fail(f"Member {assignee} not found in team {self.team_name}")

        # Entry gate mirrors a member self-serve: plan-mode assignees land in
        # the plan gate (PLANNING) and must get approval; build-mode assignees
        # start executing (IN_PROGRESS).
        entry_status = (
            TaskStatus.PLANNING if member.mode == MemberMode.PLAN_MODE.value else TaskStatus.IN_PROGRESS
        )

        # Idempotent re-assign: same member, already at its entry gate -> no-op.
        if task.assignee == assignee and task.status == entry_status.value:
            team_logger.debug(f"Task {task_id} already assigned to {assignee}; no-op")
            return TaskOpResult.success()

        # Everything past the no-op hands the task to ``assignee`` — a fresh
        # assignment, or the start of a task the same owner still holds at
        # PENDING — so a member that has left or is leaving is refused here.
        departed_error = _departed_member_error(assignee, member.status, action="be assigned")
        if departed_error:
            return TaskOpResult.fail(departed_error)

        if task.assignee and task.assignee != assignee:
            return TaskOpResult.fail(
                f"Task {task_id} is already claimed by {task.assignee}; "
                f"reset the task before reassigning to {assignee}"
            )

        success = await self.db.task.claim_task(task_id, assignee, to_status=entry_status)
        if not success:
            return TaskOpResult.fail(
                f"Database rejected assign for task {task_id} (invalid state transition from {task.status})"
            )

        await self.messager.publish(
            topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
            message=EventMessage.from_event(
                TaskClaimedEvent(
                    team_name=self.team_name,
                    task_id=task_id,
                    member_name=assignee,
                )
            ),
        )
        team_logger.info(f"Task {task_id} assigned to {assignee}, notification sent")
        return TaskOpResult.success()

    async def add_dependencies(self, task_id: str, depends_on_ids: List[str]) -> TaskOpResult:
        """Add dependencies to an existing task atomically.

        Routes through ``mutate_dependency_graph`` so the operation
        carries the same guarantees as a graph-shaping create:
        - Cycle detection runs against the post-mutation graph; a
          rejected mutation surfaces the cycle path in the failure
          reason.
        - BLOCKED/PENDING is refreshed in the same transaction as the
          edge writes, so the on-disk state is always consistent with
          the dependency graph.

        Args:
            task_id: Task to add dependencies to.
            depends_on_ids: Task IDs that this task should depend on.

        Returns:
            ``TaskOpResult`` carrying the mutation reason on failure.
        """
        if not depends_on_ids:
            return TaskOpResult.success()

        mutation = await self.db.task.mutate_dependency_graph(
            team_name=self.team_name,
            add_edges=[(task_id, dep_id) for dep_id in depends_on_ids],
        )
        if not mutation.ok:
            return TaskOpResult.fail(mutation.reason)
        return TaskOpResult.success()

    async def claim(self, task_id: str) -> TaskOpResult:
        """Claim a task for the current member.

        Args:
            task_id: Task identifier.

        Returns:
            ``TaskOpResult`` carrying the specific failure reason on error
            so the caller (typically a team tool) can pass it through to
            the LLM instead of dropping it to the log sink.
        """
        member_name = self.member_name
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        member = await self.db.member.get_member(member_name, self.team_name)
        claimer_error = self._validate_claimer(member_name, member)
        if claimer_error is not None:
            return claimer_error

        # Idempotent re-claim: a task the caller already owns succeeds
        # silently whatever its current state. Late "go claim" instructions
        # (self-unblocked notice, stale sweep, board nudge) can reach the
        # member after it has already claimed — or finished — the task; a
        # success result lets the model continue instead of burning a round
        # reacting to a state-transition error. ``already`` carries the
        # task's real status so the tool layer renders what is true instead
        # of a pending→in_progress transition that never happened.
        if task.assignee == member_name and task.status in (
            TaskStatus.IN_PROGRESS.value,
            TaskStatus.COMPLETED.value,
            TaskStatus.IN_REVIEW.value,
        ):
            team_logger.debug(f"Task {task_id} already claimed by {member_name} (status {task.status}); no-op")
            return TaskOpResult.success(
                data={"already": True, "assignee": task.assignee, "status": task.status}
            )
        if task.assignee == member_name and task.status == TaskStatus.PENDING.value:
            started = await self.db.task.start_task(task_id, member_name, to_status=TaskStatus.IN_PROGRESS)
            if not started:
                departed = await self._departed_failure_result(member_name, "claim")
                if departed is not None:
                    return departed
                return TaskOpResult.fail(f"Task {task_id} could not be started for {member_name}")
            await self._publish_task_event(
                TaskClaimedEvent(
                    team_name=self.team_name,
                    task_id=task_id,
                    member_name=member_name,
                ),
                error_label=f"Task claimed event for assigned task {task_id}",
            )
            return TaskOpResult.success()

        # Claim conflict must be reported before the state-transition check —
        # otherwise a task held by someone else surfaces as the misleading
        # "invalid in_progress → in_progress transition" error.
        if task.assignee:
            return TaskOpResult.fail(
                f"Task {task_id} is already claimed by {task.assignee}, {member_name} cannot claim it"
            )

        # Validate state transition (blocks e.g. COMPLETED/CANCELLED/BLOCKED claims).
        if not is_valid_transition(
            TaskStatus(task.status),
            TaskStatus.IN_PROGRESS,
            TASK_TRANSITIONS,
        ):
            return TaskOpResult.fail(
                f"Task {task_id} cannot be claimed from status '{task.status}' (only pending tasks are claimable)"
            )

        # Claim task
        success = await self.db.task.claim_task(task_id, member_name)
        if not success:
            departed = await self._departed_failure_result(member_name, "claim")
            if departed is not None:
                return departed
            return TaskOpResult.fail(f"Database rejected claim for task {task_id} (likely a concurrent claim race)")

        team_logger.info(f"Task {task_id} claimed by member {member_name}")

        try:
            await self.messager.publish(
                topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    TaskClaimedEvent(
                        team_name=self.team_name,
                        task_id=task_id,
                        member_name=member_name,
                    )
                ),
            )
            team_logger.debug(f"Task claimed event published: {task_id}")
        except Exception as e:
            team_logger.error(f"Failed to publish task claimed event for {task_id}: {e}")

        return TaskOpResult.success()

    async def complete(
        self,
        task_id: str,
        *,
        summary: str | None = None,
        note: str | None = None,
    ) -> TaskOpResult:
        """Complete a task.

        Updates task status to 'completed' and unblocks dependent tasks.
        This operation is atomic to prevent race conditions.

        Args:
            task_id: Task identifier.
            summary: Author's one-line completion summary (what was delivered
                and where), rendered in leader digests and upstream briefs
                (F_119). Stored in full; ``None`` keeps the stored value.
            note: Author's full completion detail (artifact paths, key
                decisions). Persisted on the task row — read by reviewers and
                ``view_task``, never carried by events (F_118). ``None`` keeps
                the stored value.

        Returns:
            ``TaskOpResult`` describing the outcome. On success with unblocked
            dependents, ``data["unblocked"]`` carries lightweight projections
            (task_id / title / assignee) of the tasks this completion
            unblocked, for the tool layer to render to the completing member.
        """
        # Get member to check mode (drives the plan-index write below).
        member = await self.db.member.get_member(self.member_name, self.team_name)
        if not member:
            return TaskOpResult.fail(f"Member {self.member_name} not found in team {self.team_name}")
        task = await self.db.task.get_task(task_id)
        if task is not None and task.assignee != self.member_name:
            return TaskOpResult.fail(
                f"Task {task_id} is assigned to {task.assignee or '<unassigned>'}, "
                f"{self.member_name} cannot complete it"
            )

        # Verify gate: when the task carries reviewers, "done" means "ready for
        # review" — route IN_PROGRESS -> IN_REVIEW instead of completing. The
        # member's mental model is unchanged ("I finished"); whether it enters
        # review is driven by the task's reviewer list, not the member.
        gated = await self.db.task.get_task(task_id)
        if gated is not None and gated.reviewers():
            return await self._submit_for_review(gated, summary=summary, note=note)

        # No plan-mode-specific gate is needed: the transition table forbids
        # PLANNING -> COMPLETED, so a plan-mode member cannot complete a task
        # that has not been approved (PLANNING -> IN_PROGRESS). Completion is
        # uniformly valid only from IN_PROGRESS.

        # Complete task atomically - this handles state validation, dependency resolution,
        # and unblocking dependent tasks in a single transaction to prevent race conditions
        result = await self.db.task.complete_task(task_id, summary=summary, note=note)
        if not result:
            current = await self.db.task.get_task(task_id)
            if current is None:
                return TaskOpResult.fail(f"Task {task_id} not found")
            return TaskOpResult.fail(
                f"Task {task_id} cannot be completed from status '{current.status}' "
                f"(must be in_progress)"
            )

        # Extract completed task info and unblocked tasks
        completed_task = result.get("task")
        unblocked_tasks = result.get("unblocked_tasks", [])

        team_logger.info(f"Task {task_id} completed")

        self._notify_task_delivered(task_id, self._acceptance_version(completed_task))
        await self._notify_task_accepted(completed_task)

        await self._publish_task_event(
            TaskCompletedEvent(
                team_name=self.team_name,
                task_id=task_id,
                member_name=completed_task.assignee,
                acceptance_version=self._acceptance_version(completed_task),
            ),
            error_label=f"Task completed event for {task_id}",
        )
        if member.mode == MemberMode.PLAN_MODE.value:
            plan_index = self._read_task_plan_index(task_id)
            latest_plan_id = str(plan_index.get("latest_plan_id") or "")
            await self._update_task_plan_index(
                task_id,
                {
                    "task_id": task_id,
                    "plan_id": latest_plan_id,
                    "team_plan_id": self.team_plan_id,
                    "member_name": completed_task.assignee,
                    "status": TaskStatus.COMPLETED.value,
                    "completed_at": _now_iso(),
                    "updated_at": _now_iso(),
                },
            )
        await self._handle_unblocked_tasks(unblocked_tasks)
        await self._maybe_publish_task_list_drained()
        # The unblocked dependents ride the result so the completing member
        # learns them from the tool text itself: the TASK_UNBLOCKED events it
        # just published are dropped by its own kernel self-filter, so the
        # tool result is the only channel that reaches it.
        data = None
        if unblocked_tasks:
            data = {
                "unblocked": [
                    {"task_id": t.task_id, "title": t.title, "assignee": t.assignee}
                    for t in unblocked_tasks
                ]
            }
        return TaskOpResult.success(data=data)

    async def _submit_for_review(
        self,
        task,
        *,
        summary: str | None = None,
        note: str | None = None,
    ) -> TaskOpResult:
        """Route a completed-by-author task into the verify gate (IN_REVIEW).

        Called from ``complete`` when the task carries reviewers. Plain
        IN_PROGRESS -> IN_REVIEW flip (no dependency resolution — the task is
        not done yet); the author stays assigned. Publishes
        ``TASK_SUBMITTED_FOR_REVIEW`` carrying the reviewer list for the
        framework to dispatch/notify.
        """
        submitted = await self.db.task.submit_for_review(task.task_id, summary=summary, note=note)
        if submitted is None:
            return TaskOpResult.fail(
                f"Task {task.task_id} cannot be submitted for review from status "
                f"'{task.status}' (must be in_progress)"
            )
        team_logger.info("Task %s submitted for review", task.task_id)
        self._notify_task_delivered(task.task_id, self._acceptance_version(submitted))
        await self._publish_task_event(
            TaskSubmittedForReviewEvent(
                team_name=self.team_name,
                task_id=task.task_id,
                member_name=task.assignee,
                reviewer=task.reviewers(),
            ),
            error_label=f"Task submitted-for-review event for {task.task_id}",
        )
        return TaskOpResult.success()

    async def verify_task(self, task_id: str, decision: str, feedback: str = "") -> TaskOpResult:
        """Reviewer verdict on a task in the verify gate (reviewer only).

        The verdict policy depends on the team's effective dispatch mode:

        * **autonomous** — first verdict wins: ``pass`` completes the task
          (IN_REVIEW -> COMPLETED, unblocks dependents), ``fail`` sends it back
          to the author (IN_REVIEW -> IN_PROGRESS, rework loop) — there is no
          judge component to tally votes.
        * **scheduled** (F_62) — the call only records a vote fact (append-only
          row) and publishes ``TASK_REVIEW_VOTE``; the task stays ``IN_REVIEW``
          and the leader-side scheduler tallies votes and settles the verdict
          via ``settle_review``. A repeated call by the same reviewer replaces
          their previous vote (latest row wins).

        Guards are identical in both modes: the task is ``IN_REVIEW`` and the
        caller is one of its reviewers (not the author).

        Args:
            task_id: Task under review.
            decision: ``pass`` or ``fail``.
            feedback: Reviewer guidance (carried to the author on ``fail``).

        Returns:
            ``TaskOpResult`` carrying the failure reason on error; under
            scheduled dispatch ``data`` snapshots the vote tally.
        """
        normalized = decision.strip().lower()

        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")
        if task.status != TaskStatus.IN_REVIEW.value:
            return TaskOpResult.fail(
                f"Task {task_id} is not under review (status '{task.status}'); nothing to verify"
            )
        reviewers = task.reviewers()
        if self.member_name not in reviewers:
            return TaskOpResult.fail(
                f"{self.member_name} is not a reviewer of task {task_id}; cannot verify it"
            )
        if self.member_name == task.assignee:
            return TaskOpResult.fail(f"{self.member_name} cannot verify their own task {task_id}")

        # Determine the caller's reviewer type from the task's structured
        # reviewer list so inspector votes are validated as floats.
        rt = self._resolve_reviewer_type(task, self.member_name)
        if rt == "inspector":
            try:
                score = float(normalized)
                if not (0.0 <= score <= 1.0):
                    return TaskOpResult.fail(
                        f"verify_task decision must be a number in [0.0, 1.0], got '{decision}'"
                    )
                normalized = f"{score:.2f}"
            except ValueError:
                return TaskOpResult.fail(
                    f"verify_task decision must be a number for inspector reviewer, got '{decision}'"
                )
        elif normalized not in ("pass", "fail"):
            return TaskOpResult.fail(f"verify_task decision must be 'pass' or 'fail', got '{decision}'")

        team_logger.info("[verify_task] reviewer=%s task=%s decision=%s", self.member_name, task_id, normalized) 

        if self._dispatch_mode == "scheduled":
            return await self._record_review_vote(task, normalized, feedback)

        if normalized == "pass":
            return await self._verify_pass(task)
        return await self._verify_fail(task, feedback)

    async def _record_review_vote(self, task, decision: str, feedback: str) -> TaskOpResult:
        """Persist one reviewer vote and publish the tally (scheduled dispatch).

        Vote facts are append-only rows keyed by the task's current
        ``review_round``; the tally counts each reviewer's latest row, so
        concurrent reviewers never contend and a re-vote is a plain insert.
        No transition happens here — the scheduler settles once the tally
        decides (see ``settle_review``).
        """
        await self.db.task.insert_review_vote(
            team_name=self.team_name,
            task_id=task.task_id,
            review_round=task.review_round,
            reviewer=self.member_name,
            decision=decision,
            feedback=feedback or None,
        )
        tally = await self.get_review_tally(task)
        await self._publish_task_event(
            TaskReviewVoteEvent(
                team_name=self.team_name,
                task_id=task.task_id,
                member_name=task.assignee,
                reviewer=self.member_name,
                decision=decision,
                review_round=task.review_round,
                pass_count=tally["pass_count"],
                fail_count=tally["fail_count"],
                reviewer_count=tally["reviewer_count"],
            ),
            error_label=f"Task review vote event for {task.task_id}",
        )
        team_logger.info("[verify_vote] reviewer=%s task=%s decision=%s round=%d tally(pass=%d fail=%d of %d)", 
                         self.member_name, task.task_id, decision, task.review_round,  
                         tally["pass_count"], tally["fail_count"], tally["reviewer_count"]) 
        return TaskOpResult.success(data=tally)

    @staticmethod
    def _resolve_reviewer_type(task, reviewer_name: str) -> str:
        """Look up one reviewer's type from the task's structured reviewer list."""
        for detail in task.reviewer_details():
            if detail.get("reviewer_id") == reviewer_name:
                return detail.get("type", "verifier")
        return "verifier"

    async def get_previous_round_vote(self, task, reviewer: str) -> TeamTaskReviewVoteBase | None:
        """Return one reviewer's latest vote in the round before the current one.

        A temp reviewer runs with a fresh context every round, so this vote is
        the only memory it gets of what it asked the assignee to rework.

        Args:
            task: The task row whose ``review_round`` names the current round.
            reviewer: Reviewer whose vote to look up.

        Returns:
            The reviewer's latest vote of round ``review_round - 1``, or None
            on the first round or when the reviewer did not vote then.
        """
        if task.review_round <= 1:
            return None
        votes = await self.db.task.get_review_votes(task.task_id, task.review_round - 1)
        latest = None
        for vote in votes:
            if vote.reviewer == reviewer:
                latest = vote
        return latest

    async def get_review_tally(self, task) -> dict[str, Any]:
        """Snapshot the current-round vote tally of one IN_REVIEW task.

        Groups reviewers by type: verifier and challenger form the binary
        (pass/fail) pool; inspector votes are scored floats (0~1) that carry
        their feedback bodies alongside the scores. Latest vote per reviewer
        wins; votes from members no longer on the task's reviewer list are
        ignored.
        """
        votes = await self.db.task.get_review_votes(task.task_id, task.review_round)
        reviewers = task.reviewers()
        # Build reviewer_id → type map from the structured reviewer list.
        type_map: dict[str, str] = {}
        for detail in task.reviewer_details():
            rid = detail.get("reviewer_id", "")
            if rid:
                type_map[rid] = detail.get("type", "verifier")

        latest_decision: dict[str, str] = {}
        latest_feedback: dict[str, str] = {}
        for vote in votes:
            if vote.reviewer not in reviewers:
                continue
            latest_decision[vote.reviewer] = vote.decision
            latest_feedback[vote.reviewer] = vote.feedback or ""

        # Binary pool: verifier + challenger (pass/fail votes)
        verdict_pass = 0
        verdict_fail = 0
        verdict_total = 0
        verdict_voted = 0
        fail_feedback: dict[str, str] = {}

        # Inspector pool: scored votes
        inspector_scores: dict[str, float] = {}
        inspector_feedback: dict[str, str] = {}
        inspector_count = 0
        inspector_voted = 0

        for name in reviewers:
            rt = type_map.get(name, "verifier")
            if rt == "inspector":
                inspector_count += 1
                if name in latest_decision:
                    inspector_voted += 1
                    try:
                        inspector_scores[name] = float(latest_decision[name])
                    except (ValueError, TypeError):
                        pass
                    feedback = latest_feedback[name]
                    if feedback:
                        inspector_feedback[name] = feedback
            else:
                # verifier or challenger
                verdict_total += 1
                if name in latest_decision:
                    verdict_voted += 1
                    d = latest_decision[name]
                    if d == "pass":
                        verdict_pass += 1
                    elif d == "fail":
                        verdict_fail += 1
                        feedback = latest_feedback[name]
                        if feedback:
                            fail_feedback[name] = feedback

        inspector_avg = (
            sum(inspector_scores.values()) / len(inspector_scores)
            if inspector_scores else None
        )

        return {
            "task_id": task.task_id,
            "review_round": task.review_round,
            # Legacy fields — kept for backwards compatibility with render
            # and event publishing; they reflect the binary pool only.
            "pass_count": verdict_pass,
            "fail_count": verdict_fail,
            "reviewer_count": len(reviewers),
            "voted": sorted(latest_decision),
            "fail_feedback": fail_feedback,
            # New structured fields for settle_review_tally.
            "verdict_pass_count": verdict_pass,
            "verdict_fail_count": verdict_fail,
            "verdict_total": verdict_total,
            "verdict_voted": verdict_voted,
            "inspector_count": inspector_count,
            "inspector_voted": inspector_voted,
            "inspector_scores": inspector_scores,
            "inspector_feedback": inspector_feedback,
            "inspector_avg": inspector_avg,
        }

    async def settle_review(self, task_id: str, decision: str, feedback: str = "") -> TaskOpResult:
        """Framework-side settlement of a tallied review round (F_62).

        Called by the leader-side scheduler once the vote tally decides:
        ``pass`` completes the task (IN_REVIEW -> COMPLETED, unblocks
        dependents, publishes ``TASK_VERIFIED``), ``fail`` sends it back for
        rework (IN_REVIEW -> IN_PROGRESS, publishes
        ``TASK_REVISION_REQUESTED`` with the aggregated feedback). Unlike
        ``verify_task`` there is no reviewer-membership guard — the caller is
        the scheduling runtime, not a member. The DAO status CAS keeps a
        duplicate settlement from applying twice.
        """
        normalized = decision.strip().lower()
        if normalized not in ("pass", "fail"):
            return TaskOpResult.fail(f"settle_review decision must be 'pass' or 'fail', got '{decision}'")

        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")
        if task.status != TaskStatus.IN_REVIEW.value:
            return TaskOpResult.fail(
                f"Task {task_id} is not under review (status '{task.status}'); nothing to settle"
            )

        if normalized == "pass":
            return await self._verify_pass(task)
        return await self._verify_fail(task, feedback)

    async def _verify_pass(self, task) -> TaskOpResult:
        """Pass verdict: IN_REVIEW -> COMPLETED, unblocking dependents.

        Reuses ``complete_task`` (which resolves dependencies + cascades) —
        ``IN_REVIEW -> COMPLETED`` is a valid terminal transition, and the
        source was already guarded as IN_REVIEW by ``verify_task``.
        """
        result = await self.db.task.complete_task(task.task_id)
        if not result:
            return TaskOpResult.fail(f"Task {task.task_id} could not be completed from review")
        completed_task = result.get("task")
        unblocked_tasks = result.get("unblocked_tasks", [])
        team_logger.info("Task %s verified (passed) and completed", task.task_id)
        await self._notify_task_accepted(completed_task)
        await self._publish_task_event(
            TaskVerifiedEvent(
                team_name=self.team_name,
                task_id=task.task_id,
                member_name=completed_task.assignee,
                acceptance_version=self._acceptance_version(completed_task),
            ),
            error_label=f"Task verified event for {task.task_id}",
        )
        await self._handle_unblocked_tasks(unblocked_tasks)
        await self._maybe_publish_task_list_drained()
        return TaskOpResult.success()

    async def _verify_fail(self, task, feedback: str) -> TaskOpResult:
        """Fail verdict: IN_REVIEW -> IN_PROGRESS, rework loop to the author."""
        revised = await self.db.task.revise_task(task.task_id)
        if not revised:
            return TaskOpResult.fail(f"Task {task.task_id} could not be sent back for revision")
        team_logger.info("Task %s verification failed; sent back to %s for revision", task.task_id, task.assignee)
        await self._publish_task_event(
            TaskRevisionRequestedEvent(
                team_name=self.team_name,
                task_id=task.task_id,
                member_name=task.assignee,
                feedback=feedback,
            ),
            error_label=f"Task revision-requested event for {task.task_id}",
        )
        return TaskOpResult.success()

    async def get_review_tasks(self, reviewer_name: str) -> List[TeamTaskBase]:
        """Return IN_REVIEW tasks whose reviewer list contains ``reviewer_name``.

        Fetches the status-indexed IN_REVIEW rows and filters the reviewer
        membership in memory — v1 verification is team-scale, so a normalized
        reviewer join table is premature (see F_59). The author of a task is
        never returned to itself as a review target.
        """
        in_review = await self.list_tasks(status=TaskStatus.IN_REVIEW.value)
        return [
            task
            for task in in_review
            if reviewer_name in task.reviewers() and task.assignee != reviewer_name
        ]

    def _task_plan_dir(self, task_id: str) -> Path:
        return self.plans_dir / self.team_plan_id / "tasks" / _safe_token(task_id, "task")

    @staticmethod
    def _new_plan_id() -> str:
        return uuid.uuid4().hex

    def _task_plan_path(self, task_id: str, plan_id: str) -> Path:
        safe_plan_id = _safe_token(plan_id, "plan")
        return self._task_plan_dir(task_id) / "plans" / f"{safe_plan_id}.md"

    @staticmethod
    def _plan_source_roots(plans_dir: Path, work_config: LocalWorkConfig | None) -> list[Path]:
        """Return roots allowed by the member's file policy and managed storage."""
        from openjiuwen.core.sys_operation.cwd import get_initialized_cwd, get_team_workspace

        raw_roots = []
        try:
            if work_config is not None and get_initialized_cwd() is not None:
                if work_config.restrict_to_sandbox:
                    raw_roots = FsOperation.sandbox_roots(work_config)
                else:
                    raw_roots = FsOperation.sandbox_roots(LocalWorkConfig())
                    raw_roots.append(get_team_workspace())
        except Exception as exc:
            team_logger.warning("submit_plan file policy unavailable (%s)", type(exc).__name__)
            raw_roots = []

        roots: list[Path] = []
        for root in raw_roots + [plans_dir]:
            if not root:
                continue
            try:
                resolved = Path(root).expanduser().resolve()
            except (RuntimeError, OSError):
                # A root that cannot be resolved grants nothing; skipping it
                # keeps the remaining roots fail-closed.
                continue
            if resolved not in roots:
                roots.append(resolved)
        return roots

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _resolve_submitted_plan_path(
        self,
        plan_path: str,
        work_config: LocalWorkConfig | None,
    ) -> Path:
        raw_path = str(plan_path or "").strip()
        if not raw_path:
            raise ValueError("submit_plan requires plan_path")

        try:
            submitted_path = Path(raw_path).expanduser()
        except (RuntimeError, OSError) as exc:
            raise ValueError(f"submit_plan plan_path cannot be resolved: {raw_path}") from exc
        if not submitted_path.is_absolute():
            from openjiuwen.core.sys_operation.cwd import get_initialized_cwd

            base_dir = Path(get_initialized_cwd() or self.plans_dir)
            submitted_path = base_dir / submitted_path
        try:
            submitted_path = submitted_path.resolve()
        except (RuntimeError, OSError) as exc:
            raise ValueError(f"submit_plan plan_path cannot be resolved: {raw_path}") from exc
        # Check the root boundary before touching the filesystem so an outside
        # path always reports "outside" rather than becoming an existence
        # oracle for host files.
        roots = self._plan_source_roots(self.plans_dir, work_config)
        if not any(self._is_within(submitted_path, root) for root in roots):
            raise ValueError(f"submit_plan plan_path is outside the allowed plan roots: {submitted_path}")
        if not submitted_path.is_file():
            raise FileNotFoundError(f"submit_plan plan_path does not exist or is not a file: {submitted_path}")
        return submitted_path

    def _discard_snapshot(self, target: Path) -> None:
        """Best-effort removal of a partially written plan snapshot.

        The removal only happens when the target still sits in the managed
        plan directory; a redirected parent must not turn cleanup into an
        outside-file unlink.
        """
        try:
            plans_root = self.plans_dir.expanduser().resolve()
            expected_target = plans_root / target.relative_to(self.plans_dir)
            if target.parent.resolve() != expected_target.parent:
                return
            expected_target.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError):
            team_logger.warning("submit_plan failed to remove partial snapshot %s", target)

    def _snapshot_plan_source(self, source: Path, target: Path) -> bool:
        """Copy the plan source into managed storage without following links.

        The write goes to a temp file in the resolved plan directory and is
        then atomically renamed over the target, so a symlink pre-created at
        the target path is replaced rather than followed. The target parent
        must resolve inside the managed plan directory; a redirected directory
        is rejected before anything is written. ``OSError`` propagates so the
        caller can return ``success=False`` before task state changes. Return
        whether this submission wrote the snapshot and may clean it up.
        """
        plans_root = self.plans_dir.expanduser().resolve()
        expected_target = plans_root / target.relative_to(self.plans_dir)
        plans_root.mkdir(parents=True, exist_ok=True)
        # Walk the directory chain without following links: an existing
        # symlink/junction must not redirect the snapshot outside the managed
        # plan directory, and missing components are created one level at a
        # time so nothing is created through a link.
        expected_parent = plans_root
        for part in expected_target.parent.relative_to(plans_root).parts:
            expected_parent = expected_parent / part
            if expected_parent.is_symlink() or expected_parent.resolve() != expected_parent:
                raise PermissionError(f"plan storage directory was redirected: {expected_parent}")
            if expected_parent.exists():
                if not expected_parent.is_dir():
                    raise PermissionError(f"plan storage path is not a directory: {expected_parent}")
            else:
                expected_parent.mkdir()
        if target.parent.resolve() != expected_parent:
            raise PermissionError(f"plan storage directory was redirected: {target.parent}")
        if source == expected_target:
            return False
        fd, temp_name = tempfile.mkstemp(prefix=".plan-", suffix=".tmp", dir=str(expected_parent))
        try:
            with os.fdopen(fd, "wb") as target_file, open(source, "rb") as source_file:
                shutil.copyfileobj(source_file, target_file)
            os.replace(temp_name, expected_target)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return True

    async def _resolve_leader_member_name(self) -> str:
        if self.leader_member_name:
            return self.leader_member_name
        team = await self.db.team.get_team(self.team_name)
        leader_member_name = str(getattr(team, "leader_member_name", "") or "").strip() if team else ""
        self.leader_member_name = leader_member_name
        return leader_member_name

    @staticmethod
    def _render_plan_review_message(plan_record: dict[str, Any]) -> str:
        lines = [
            "Member task plan approval request.",
            f"Member: {plan_record.get('member_name')}",
            f"Task ID: {plan_record.get('task_id')}",
            f"Plan ID: {plan_record.get('plan_id')}",
            f"Plan file: {plan_record.get('member_plan_md')}",
        ]
        tool_call_id = str(plan_record.get("tool_call_id") or "").strip()
        if tool_call_id:
            lines.append(f"Tool Call ID: {tool_call_id}")
        lines.extend(
            [
                "",
                "Please review the plan file and call approve_plan with this plan_id.",
            ]
        )
        return "\n".join(lines)

    async def _notify_leader_of_plan(self, plan_record: dict[str, Any]) -> str | None:
        leader_member_name = await self._resolve_leader_member_name()
        if not leader_member_name:
            team_logger.warning(
                "submit_plan could not notify leader: team={} task_id={} plan_id={} has no leader_member_name",
                self.team_name,
                plan_record.get("task_id"),
                plan_record.get("plan_id"),
            )
            return None
        if leader_member_name == self.member_name:
            return None

        try:
            message_manager = TeamMessageManager(
                team_name=self.team_name,
                member_name=self.member_name,
                db=self.db,
                messager=self.messager,
            )
            return await message_manager.send_message(
                content=self._render_plan_review_message(plan_record),
                to_member_name=leader_member_name,
                meta={"delivery_source": "system"},
            )
        except Exception as exc:
            team_logger.warning(
                "submit_plan failed to notify leader {} for task {} plan {}: {}",
                leader_member_name,
                plan_record.get("task_id"),
                plan_record.get("plan_id"),
                exc,
            )
            return None

    def _plan_index_lock(self) -> AsyncFileLock:
        """Serialize plan publication and index updates across member processes."""
        self.plans_dir.mkdir(parents=True, exist_ok=True)
        return AsyncFileLock(str(self.plans_dir.resolve() / ".index.lock"), timeout=30)

    async def _update_task_plan_index(self, task_id: str, update: dict[str, Any]) -> None:
        async with self._plan_index_lock():
            self._write_task_plan_index(task_id, update)

    def _write_task_plan_index(self, task_id: str, update: dict[str, Any]) -> None:
        index_path = self.plans_dir / "index.json"
        index = _json_read(index_path)
        tasks = index.get("tasks") if isinstance(index.get("tasks"), dict) else {}
        current = tasks.get(task_id) if isinstance(tasks.get(task_id), dict) else {}
        plan_id = str(update.get("plan_id") or "").strip()
        if plan_id:
            known_ids = current.get("plan_ids")
            if not isinstance(known_ids, list):
                known_ids = []
            if plan_id not in known_ids:
                known_ids.append(plan_id)
            current = {**current, "plan_ids": known_ids}
        if not plan_id or "latest_plan_id" in update or plan_id == current.get("latest_plan_id"):
            tasks[task_id] = {**current, **update}
        else:
            tasks[task_id] = current

        task_plans = index.get("task_plans") if isinstance(index.get("task_plans"), dict) else {}
        if plan_id:
            current_plan = task_plans.get(plan_id)
            if not isinstance(current_plan, dict):
                current_plan = {}
            task_plans[plan_id] = {**current_plan, **update, "task_id": task_id}

        index.update(
            {
                "team_name": self.team_name,
                "team_plan_id": self.team_plan_id,
                "plans_dir": str(self.plans_dir),
                "updated_at": _now_iso(),
                "tasks": tasks,
                "task_plans": task_plans,
            }
        )
        _json_write(index_path, index)

    def _read_task_plan_index(self, task_id: str) -> dict[str, Any]:
        index = _json_read(self.plans_dir / "index.json")
        tasks = index.get("tasks") if isinstance(index.get("tasks"), dict) else {}
        current = tasks.get(task_id) if isinstance(tasks.get(task_id), dict) else {}
        return dict(current)

    def _read_plan_index(self, plan_id: str) -> dict[str, Any]:
        index = _json_read(self.plans_dir / "index.json")
        task_plans = index.get("task_plans") if isinstance(index.get("task_plans"), dict) else {}
        current = task_plans.get(plan_id) if isinstance(task_plans.get(plan_id), dict) else {}
        return dict(current)

    def get_plan_record(self, plan_id: str) -> dict[str, Any]:
        """Return persisted metadata for one member plan submission."""
        return self._read_plan_index(plan_id)

    def is_plan_pending_approval(self, task_id: str, member_name: str) -> bool:
        """Return whether this member's latest plan for the task awaits approval."""
        record = self._read_task_plan_index(task_id)
        return record.get("member_name") == member_name and record.get("decision") == "pending"

    async def submit_plan(
        self,
        task_id: str,
        plan_path: str,
        plan_id: str | None = None,
        tool_call_id: str = "",
        *,
        work_config: LocalWorkConfig | None = None,
    ) -> dict[str, Any]:
        """Snapshot a member execution plan file and reserve the task as PLANNING.

        Without an effective local file policy, only managed sources are allowed.
        """
        member_name = self.member_name
        member = await self.db.member.get_member(member_name, self.team_name)
        if not member:
            return {"success": False, "task_id": task_id, "message": f"Member {member_name} not found"}
        if member.mode != MemberMode.PLAN_MODE.value:
            return {"success": False, "task_id": task_id, "message": "submit_plan is only for PLAN_MODE"}

        task = await self.get(task_id)
        if not task:
            return {"success": False, "task_id": task_id, "message": f"Task {task_id} not found"}
        if task.assignee and task.assignee != member_name:
            return {
                "success": False,
                "task_id": task_id,
                "message": f"Task {task_id} is assigned to {task.assignee}, not {member_name}",
            }
        # PENDING (first submission, reserved into PLANNING below) and PLANNING
        # (re-submit after a reject, stays PLANNING) are the only states a
        # member plan can be recorded from. IN_PROGRESS is rejected: the plan
        # gate is closed once execution starts, so a new plan could never be
        # approved and recording it would only mislead the member.
        if task.status == TaskStatus.IN_PROGRESS.value:
            return {
                "success": False,
                "task_id": task_id,
                "status": task.status,
                "message": (
                    f"Task {task_id} is already in progress; its plan was approved before "
                    "execution and cannot be submitted again"
                ),
            }
        if task.status not in (
            TaskStatus.PENDING.value,
            TaskStatus.PLANNING.value,
        ):
            return {
                "success": False,
                "task_id": task_id,
                "status": task.status,
                "message": f"Task {task_id} cannot accept a member plan from status '{task.status}'",
            }

        plan_id = _safe_token(plan_id or self._new_plan_id(), "plan")
        try:
            submitted_plan_path = self._resolve_submitted_plan_path(plan_path, work_config)
        except (FileNotFoundError, ValueError) as exc:
            return {
                "success": False,
                "task_id": task_id,
                "plan_id": plan_id,
                "message": str(exc),
            }

        if task.status == TaskStatus.PENDING.value and self._dispatch_mode == "scheduled":
            # Scheduled dispatch owns every start, including the unassigned
            # case: a member must not self-claim a task the leader has not
            # assigned. The scheduler's scan only starts PENDING(assignee).
            if task.assignee == member_name:
                # The scheduler's scan takes PENDING(assignee) to
                # PLANNING/IN_PROGRESS and sends the matching start
                # handoff; starting it here would race that scan and leave
                # the task without a handoff.
                return {
                    "success": True,
                    "task_id": task_id,
                    "status": TaskStatus.PENDING.value,
                    "pending_dispatch": True,
                    "message": (
                        f"Task {task_id} is waiting for the scheduler to start it; "
                        "no plan was recorded. Submit the plan again after the start notice."
                    ),
                }
            return {
                "success": False,
                "task_id": task_id,
                "status": TaskStatus.PENDING.value,
                "message": (
                    f"Task {task_id} has no assignee; the scheduler starts only assigned "
                    "tasks. Wait for the leader to assign an owner before submitting a plan."
                ),
            }

        if task.status == TaskStatus.PLANNING.value and task.assignee != member_name:
            return {
                "success": False,
                "task_id": task_id,
                "message": f"Task {task_id} is assigned to {task.assignee}, not {member_name}",
            }

        async with self._plan_index_lock():
            if self._read_plan_index(plan_id):
                return {
                    "success": False,
                    "task_id": task_id,
                    "plan_id": plan_id,
                    "message": f"Plan ID {plan_id} already exists; use a new plan_id",
                }
            if task.status == TaskStatus.PLANNING.value:
                latest_task = await self.get(task_id)
                if (
                    latest_task is None or latest_task.status != TaskStatus.PLANNING.value
                    or latest_task.assignee != member_name
                ):
                    return {"success": False, "task_id": task_id, "message": "Task is no longer awaiting your plan"}
            # The index lock and duplicate check grant exclusive publication
            # rights. Finish the copy before task reservation so a write
            # failure leaves the task unchanged.
            member_plan_path = self._task_plan_path(task_id, plan_id)
            try:
                snapshot_created = self._snapshot_plan_source(submitted_plan_path, member_plan_path)
            except (OSError, RuntimeError) as exc:
                # The helper removes its own temp file and never writes through a
                # redirected parent, so no target cleanup is needed here.
                return {
                    "success": False,
                    "task_id": task_id,
                    "plan_id": plan_id,
                    "message": f"submit_plan failed to snapshot plan: {exc}",
                }

            if task.status == TaskStatus.PENDING.value:
                # Autonomous dispatch has no scheduler: the owner starts its own
                # pre-assigned task into the plan gate, while an unassigned task is
                # claimed by the first submitter. claim_task only accepts rows
                # whose assignee is still NULL.
                if task.assignee == member_name:
                    moved = await self.db.task.start_task(
                        task_id,
                        member_name,
                        to_status=TaskStatus.PLANNING,
                    )
                else:
                    moved = await self.db.task.claim_task(
                        task_id,
                        member_name,
                        to_status=TaskStatus.PLANNING,
                    )
                if not moved:
                    if snapshot_created:
                        self._discard_snapshot(member_plan_path)
                    return {"success": False, "task_id": task_id, "message": "Failed to reserve task for planning"}
                active_status = TaskStatus.PLANNING.value
            else:
                # Already owned by this member in PLANNING (re-plan after a
                # reject). The plan gate records against it without a status
                # change.
                active_status = task.status

            plan_record = {
                "task_id": task_id,
                "plan_id": plan_id,
                "team_plan_id": self.team_plan_id,
                "latest_plan_id": plan_id,
                "member_name": member_name,
                "status": active_status,
                "member_plan_md": str(member_plan_path),
                "source_plan_path": str(submitted_plan_path),
                "tool_call_id": tool_call_id,
                "decision": "pending",
                "submitted_at": _now_iso(),
            }
            self._write_task_plan_index(task_id, {**plan_record, "updated_at": _now_iso()})

        await self._publish_task_event(
            TaskPlanRequestEvent(
                team_name=self.team_name,
                task_id=task_id,
                member_name=member_name,
                status=active_status,
                plan_id=plan_id,
                member_plan_md=str(member_plan_path),
                tool_call_id=tool_call_id,
            ),
            error_label=f"Task plan request event for {task_id}",
        )
        leader_message_id = await self._notify_leader_of_plan(plan_record)
        if leader_message_id:
            await self._update_task_plan_index(
                task_id,
                {
                    "plan_id": plan_id,
                    "leader_message_id": leader_message_id,
                    "updated_at": _now_iso(),
                },
            )
        return {
            "success": True,
            "task_id": task_id,
            "plan_id": plan_id,
            "status": active_status,
            "member_plan_md": str(member_plan_path),
            "leader_message_id": leader_message_id,
            "message": "Member plan submitted. Wait for leader approval before execution.",
        }

    async def cancel(self, task_id: str) -> Optional[TeamTaskBase]:
        """Cancel a task, and its unfinished subtasks after it (F_128).

        Notifies any tasks unblocked as a side effect. The drained check runs
        once, after the whole cascade, so cancelling the last parent on the
        board publishes ``TASK_LIST_DRAINED`` a single time.

        Args:
            task_id: Task identifier.

        Returns:
            The cancelled task, or ``None`` if the task is missing or
            the transition is invalid.
        """
        task = await self._cancel_with_subtasks(task_id)
        if task is not None:
            await self._maybe_publish_task_list_drained()
        return task

    async def _cancel_with_subtasks(self, task_id: str) -> Optional[TeamTaskBase]:
        """Cancel one task, then recurse into its unfinished subtasks; no drained check."""
        result = await self.db.task.cancel_task(task_id)
        if result is None:
            return None

        task = result["task"]
        unblocked_tasks = result.get("unblocked_tasks") or []
        team_logger.info(f"Task {task_id} cancelled")

        # Carry the (former) assignee so its dispatcher steers it off the
        # cancelled task via on_task_cancelled, instead of a member-wide cancel.
        await self._publish_task_event(
            TaskCancelledEvent(team_name=self.team_name, task_id=task_id, member_name=task.assignee),
            error_label=f"Task cancelled event for {task_id}",
        )
        await self._handle_unblocked_tasks(unblocked_tasks)
        # Subtasks only exist to feed their parent (F_128). Cancelling the
        # parent first matters: a subtask cancelled first would resolve the
        # parent's last edge and let the scheduler resume a task that is
        # about to be cancelled.
        for subtask_id in await self.open_subtask_ids(task_id):
            await self._cancel_with_subtasks(subtask_id)
        return task

    async def cancel_all_tasks(
        self,
        skip_assignees: Optional[set[str]] = None,
    ) -> List[TeamTaskBase]:
        """Cancel every active task in the team in a single transaction.

        Args:
            skip_assignees: Member names whose claimed tasks must be
                preserved. Any task assigned to one of these members is
                left untouched.

        Returns:
            The cancelled tasks. Side effect: publishes a CANCELLED
            event for each cancelled task and an UNBLOCKED event for
            each task that flipped from BLOCKED to PENDING during the
            cascade.
        """
        result = await self.db.task.cancel_all_tasks(
            self.team_name,
            skip_assignees=skip_assignees,
        )
        cancelled_tasks: List[TeamTaskBase] = result.get("cancelled_tasks") or []
        unblocked_tasks: List[TeamTaskBase] = result.get("unblocked_tasks") or []

        if not cancelled_tasks:
            team_logger.info(f"No tasks to cancel in team {self.team_name}")
            return []

        for task in cancelled_tasks:
            await self._publish_task_event(
                TaskCancelledEvent(
                    team_name=self.team_name,
                    task_id=task.task_id,
                    member_name=task.assignee,
                ),
                error_label=f"Task cancelled event for {task.task_id}",
            )
        await self._handle_unblocked_tasks(unblocked_tasks)
        await self._maybe_publish_task_list_drained()
        return cancelled_tasks

    async def _publish_task_event(self, event, *, error_label: str) -> None:
        """Publish a task event on the team task topic; log on failure."""
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(event),
            )
            team_logger.debug(f"Published: {error_label}")
        except Exception as e:
            team_logger.error(f"Failed to publish {error_label}: {e}")

    async def _start_human_assigned_task_if_ready(self, task: TeamTaskBase) -> bool:
        """Start a ready task already assigned to a live human member.

        Skipped under scheduled dispatch: the scheduler owns every start there
        and pairs it with the templated handoff message that reaches the human
        member's inbound callback. Starting the task here would win the CAS
        race against the scheduler, leaving the task IN_PROGRESS with no
        handoff ever sent, so the human controller would never be notified.
        """
        if self._dispatch_mode == "scheduled":
            return False
        if task.status != TaskStatus.PENDING.value or not task.assignee:
            return False
        if not await self.db.member.is_live_human_agent(self.team_name, task.assignee):
            return False

        result = await self.start_task(task.task_id)
        if not result.ok:
            team_logger.debug(
                "Human-assigned task %s was not auto-started: %s",
                task.task_id,
                result.reason,
            )
            return False
        return True

    async def _handle_unblocked_tasks(self, unblocked_tasks: List[TeamTaskBase]) -> None:
        """Handle tasks whose dependencies were just satisfied.

        A task that stays PENDING with this member as its assignee also gets
        a direct listener notice: the member's own ``TASK_UNBLOCKED`` events
        are dropped by the kernel self-filter, and the unblocked-facts text
        in the tool result proved not to drive every model (B_20261215).
        """
        for task in unblocked_tasks:
            await self._start_human_assigned_task_if_ready(task)
        await self._publish_unblocked_events(unblocked_tasks)
        await self._notify_self_unblocked_tasks(unblocked_tasks)

    async def _notify_self_unblocked_tasks(self, unblocked_tasks: List[TeamTaskBase]) -> None:
        """Directly notify this member about unblocked tasks assigned to it.

        The listener is injected by the hosting TeamAgent (autonomous
        teammate only); when absent this is a no-op. A task that was just
        auto-started for a live human assignee is skipped by the PENDING
        filter — its owner is notified through the HITT channel instead.

        Rows are re-fetched before rendering: the snapshot list was taken
        inside the same tool call that fired the listener, so the only way a
        task moved on since is a concurrent writer (leader reassign / cancel
        racing the completion); a task no longer PENDING-and-mine is not the
        member's to start, and delivering a stale "go claim" notice would
        cost a wasted confirmation round.
        """
        if self._self_unblocked_listener is None:
            return
        # The whole notice — re-fetch included — is best-effort: it runs on the
        # committed side of complete()/verify_task(), so a failing read must
        # degrade to "no notice" (the TASK_UNBLOCKED events are already out)
        # rather than surface as a tool error over an operation that succeeded.
        try:
            still_pending: List[TeamTaskBase] = []
            for task in unblocked_tasks:
                if task.assignee != self.member_name or task.status != TaskStatus.PENDING.value:
                    continue
                current = await self.get(task.task_id)
                if (
                    current is not None
                    and current.status == TaskStatus.PENDING.value
                    and current.assignee == self.member_name
                ):
                    still_pending.append(current)
            if not still_pending:
                return
            await self._self_unblocked_listener(still_pending)
        except Exception as exc:
            team_logger.warning(
                "Self-unblocked notice for member {} ({} task(s)) failed: {}",
                self.member_name,
                len(unblocked_tasks),
                exc,
            )

    async def _publish_unblocked_events(self, unblocked_tasks: List[TeamTaskBase]) -> None:
        """Notify the team about tasks that just transitioned to PENDING."""
        if not unblocked_tasks:
            return
        for task in unblocked_tasks:
            await self._publish_task_event(
                TaskUnblockedEvent(team_name=self.team_name, task_id=task.task_id),
                error_label=f"Task unblocked event for {task.task_id}",
            )
        team_logger.info(f"Unblocked {len(unblocked_tasks)} tasks")

    async def _maybe_publish_task_list_drained(self) -> None:
        """Publish TASK_LIST_DRAINED if every task on the board is now terminal.

        Uses one aggregate COUNT query (total + non-terminal) instead of
        loading the whole task list and iterating — this fires on every
        terminal transition, so a full scan here is pure waste. No-op when the
        board is empty (an empty board is not "drained"). Idempotency across
        repeated terminal transitions is the consumer's concern — the manager
        just reports the fact each time it observes it.
        """
        total, non_terminal = await self.db.task.count_tasks_terminality(self.team_name)
        if total == 0 or non_terminal > 0:
            return
        await self._publish_task_event(
            TaskListDrainedEvent(team_name=self.team_name, task_count=total),
            error_label=f"Task list drained event for team {self.team_name}",
        )

    async def list_tasks(self, status: Optional[str] = None, *, with_content: bool = True) -> List[TeamTaskBase]:
        """List all tasks for the team

        Args:
            status: Optional status filter
            with_content: Load each task body. ``False`` skips the session-file
                reads and leaves ``content`` as the stored placeholder; for
                board scans that only need ids / status / assignee.

        Returns:
            List of TeamTask objects

        Example:
            # Get all pending tasks
            pending_tasks = task_manager.list_tasks(status="pending")

            # Get all tasks
            all_tasks = task_manager.list_tasks()
        """
        return await self.db.task.get_team_tasks(self.team_name, status, hydrate=with_content)

    async def get_dependencies(self, task_id: str) -> List[TeamTaskDependencyBase]:
        """Get task dependencies

        Args:
            task_id: Task identifier

        Returns:
            List of TeamTaskDependency objects
        """
        return await self.db.task.get_task_dependencies(task_id)

    async def get_claimable_tasks(self) -> List[TeamTaskBase]:
        """Get tasks that can be claimed

        Returns tasks that are in 'pending' status.

        Returns:
            List of claimable Task objects
        """
        return await self.list_tasks(status=TaskStatus.PENDING.value)

    async def open_task_counts_by_assignee(self) -> dict[str, int]:
        """Non-terminal task count per assignee (absent = none open). See F_118."""
        return await self.db.task.open_task_counts_by_assignee(self.team_name)

    async def board_counts(self) -> tuple[int, int]:
        """``(total, non_terminal)`` task counts for the board, in one aggregate query. See B_09."""
        return await self.db.task.count_tasks_terminality(self.team_name)

    async def has_open_tasks(self) -> bool:
        """Whether any task on the board is non-terminal. See B_09."""
        _, non_terminal = await self.board_counts()
        return non_terminal > 0

    async def get_tasks_by_assignee(self, member_name: str, status: Optional[str] = None) -> List[TeamTaskBase]:
        """Get tasks assigned to a specific member

        Args:
            member_name: Member identifier who is assigned tasks
            status: Optional status filter

        Returns:
            List of Task objects assigned to the member
        """
        return await self.db.task.get_tasks_by_assignee(self.team_name, member_name, status)

    async def update_task(
        self,
        task_id: str,
        title: Optional[str] = None,
        content: Optional[str] = None,
        *,
        change_note: Optional[str] = None,
        parent_revision: Optional[int] = None,
    ) -> TaskOpResult:
        """Update task title / content, bumping its revision (F_129).

        Publishes ``TASK_UPDATED`` when the edit actually changed the task,
        carrying the post-write status and revision so a consumer whose view
        missed a transition can resync from the event itself. Does not bump
        the task's ``updated_at`` column — that timestamp tracks status
        transitions only.

        Args:
            task_id: Task identifier.
            title: Optional new title.
            content: Optional new content.
            change_note: What changed and why, stored against the new
                revision and shown to the assignee with the revision (D8).
            parent_revision: Re-align a subtask with its parent's revision
                (the subtask owner's review, D5).

        Returns:
            ``TaskOpResult``; ``data`` carries ``revision`` and ``revised``.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        updated = await self.db.task.update_task(
            task_id,
            title=title,
            content=content,
            change_note=change_note,
            changed_by=self.member_name,
            parent_revision=parent_revision,
        )
        if updated is None:
            return TaskOpResult.fail(
                f"Task {task_id} cannot be edited while in status '{task.status}'; "
                f"content updates are allowed on pending / blocked / planning / in-progress tasks "
                f"(in-review tasks are locked)"
            )

        revised = (updated.revision or 0) != (task.revision or 0)
        if not revised:
            return TaskOpResult.success({"revision": updated.revision, "revised": False})
        team_logger.info(f"Task {task_id} updated to revision {updated.revision}")

        # Carry the assignee and the post-write status / revision. The status
        # rides the post-write row read inside the DAO's write transaction, so
        # it is the committed state at update time rather than a re-query.
        # Whether and how the assignee is told is the consumer's: under
        # scheduled dispatch the scheduler pushes the revision (F_129).
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    TaskUpdatedEvent(
                        team_name=self.team_name,
                        task_id=task_id,
                        member_name=updated.assignee,
                        status=updated.status,
                        revision=updated.revision,
                    )
                ),
            )
            team_logger.debug(f"Task updated event published: {task_id}")
        except Exception as e:
            team_logger.error(f"Failed to publish task updated event for {task_id}: {e}")

        return TaskOpResult.success({"revision": updated.revision, "revised": True})

    async def set_reviewer(self, task_id: str, reviewer_entries: list[dict]) -> TaskOpResult:
        """Set a task's verify-gate reviewers (Leader only).

        Persists the structured reviewer list (type + reviewer_id + description)
        as JSON. An empty list clears the gate. Caller (the tool boundary)
        validates that reviewers are real members and none is the task's author.
        Independent of status — reviewers may be attached before or during
        execution; the list is consulted at completion time.

        Args:
            task_id: Task to (re)assign reviewers on.
            reviewer_entries: Structured reviewer dicts; empty list clears.

        Returns:
            ``TaskOpResult`` describing the outcome.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        reviewer_json = json.dumps(reviewer_entries) if reviewer_entries else None
        ok = await self.db.task.set_reviewer(task_id, reviewer_json)
        if not ok:
            return TaskOpResult.fail(f"Task {task_id} reviewer could not be set")
        team_logger.info("Task %s reviewers set to %s", task_id, reviewer_entries or "[]")
        return TaskOpResult.success()

    async def set_max_review_rounds(self, task_id: str, max_review_rounds: int) -> TaskOpResult:
        """Set a task's review-round ceiling (Leader only, F_62).

        Caller (the tool boundary) validates the value and that the task
        carries reviewers. Consulted by the scheduler's judge pass — a failing
        round at or beyond the ceiling escalates to the leader instead of
        looping rework.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        ok = await self.db.task.set_max_review_rounds(task_id, max_review_rounds)
        if not ok:
            return TaskOpResult.fail(f"Task {task_id} max_review_rounds could not be set")
        team_logger.info("Task %s max_review_rounds set to %s", task_id, max_review_rounds)
        return TaskOpResult.success()

    async def reset(self, task_id: str) -> TaskOpResult:
        """Reset a claimed task back to PENDING and clear assignee.

        Useful for re-assigning a task to another member, or for
        releasing a leaving member's claims back into the claimable pool.
        Publishes ``TASK_RELEASED`` on success so idle teammates learn
        the task is claimable again (same downstream nudge as
        ``TASK_UNBLOCKED``).

        Args:
            task_id: Task identifier.

        Returns:
            ``TaskOpResult`` describing the outcome.
        """
        existing = await self.db.task.get_task(task_id)
        if not existing:
            return TaskOpResult.fail(f"Task {task_id} not found")

        result = await self.db.task.reset_task(task_id)
        if not result:
            return TaskOpResult.fail(
                f"Task {task_id} cannot be reset from status '{existing.status}'; "
                f"only planning / in-progress / in-review tasks can be reset"
            )
        team_logger.info(f"Task {task_id} reset successfully")
        await self._publish_task_event(
            TaskReleasedEvent(team_name=self.team_name, task_id=task_id),
            error_label=f"Task released event for {task_id}",
        )
        return TaskOpResult.success()

    async def observe_revision(self, task_id: str, revision: int) -> None:
        """Record that this member, the task's assignee, was shown ``revision`` (F_129).

        Called where the framework hands the assignee the task content: a
        templated handoff delivery, the self claim notice, the assignee's own
        ``view_task(get)``. Best-effort: a failure only means the assignee is
        told about the revision once more.
        """
        try:
            await self.db.task.observe_revision(task_id, self.member_name, revision)
        except Exception as e:
            team_logger.error(f"Failed to record observed revision {revision} of task {task_id}: {e}")

    async def unseen_revisions(self) -> list[tuple[str, str, str, bool, int]]:
        """Assigned, unfinished tasks whose assignee has not seen the current revision (F_129)."""
        return await self.db.task.get_unseen_revisions(self.team_name)

    async def unseen_edits(self, member_name: str) -> list[TeamTaskBase]:
        """``member_name``'s working tasks edited since it last saw them, bodies unread (F_129)."""
        return await self.db.task.get_unseen_edits(self.team_name, member_name)

    async def open_subtask_ids(self, task_id: str) -> list[str]:
        """Return the non-terminal direct subtasks of a task (F_128)."""
        rows = await self.db.task.get_subtask_statuses(self.team_name, task_id)
        return [sub_id for sub_id, status in rows if status not in TASK_TERMINAL_STATUSES]

    async def task_depth(self, task: TeamTaskBase) -> int:
        """Subtask nesting depth: 0 for a top-level task, parent's + 1 otherwise (F_128)."""
        depth = 0
        seen: set[str] = {task.task_id}
        parent_id = task.parent_task_id
        while parent_id and parent_id not in seen:
            depth += 1
            seen.add(parent_id)
            parent_id = await self.db.task.get_parent_task_id(parent_id)
        return depth

    async def get_other_active_task_id(self, member_name: str, exclude_task_id: str) -> str | None:
        """Return the task_id of a member's active task other than
        ``exclude_task_id``, or None.

        Backs the one-active-task-per-member invariant enforced at the tool
        boundary: a claim / leader assignment / scheduler start is rejected
        when this returns a task id. "Active" spans the three owned non-terminal
        conditions — ``PLANNING`` / ``IN_PROGRESS`` / ``IN_REVIEW``. ``exclude_task_id``
        keeps an idempotent re-claim / re-assign / re-start of the same task
        from being flagged as a conflict. Probes a single ``task_id`` column
        (``LIMIT 1``) at the DB layer rather than reading the member's full
        active set.

        Args:
            member_name: Member whose active tasks to inspect.
            exclude_task_id: Task id to ignore (the one being acted on).

        Returns:
            The task_id of one other active task, or ``None`` when the member
            holds none besides ``exclude_task_id``.
        """
        return await self.db.task.get_other_active_task_id(self.team_name, member_name, exclude_task_id)

    async def start_task(self, task_id: str) -> TaskOpResult:
        """Move a scheduled task from PENDING(assignee) into execution.

        Called by the scheduler when it dispatches an already-assigned task to
        its owner and execution begins — assignment (at create time) and
        execution-start are separate events in scheduled dispatch. The entry
        gate mirrors ``assign``: a ``BUILD_MODE`` owner starts executing
        (``IN_PROGRESS``), a ``PLAN_MODE`` owner enters the plan gate
        (``PLANNING``, F_59 scheduled·plan edge). Enforces the one-active-task
        invariant before the CAS: the owner must not already hold another
        active (PLANNING / IN_PROGRESS / IN_REVIEW) task.

        Args:
            task_id: The assigned task to start. Its ``assignee`` names the
                owner; there is no separate member argument.

        Returns:
            ``TaskOpResult`` carrying the failure reason on error.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")
        member_name = task.assignee
        if not member_name:
            return TaskOpResult.fail(f"Task {task_id} has no assignee; cannot start an unassigned task")
        # Defensive guard for stale/manual rows; normal create/assign paths validate owners earlier.
        owner_result = await self._validate_task_owner(member_name)
        if not owner_result.ok:
            return owner_result

        # Entry gate mirrors ``assign``: plan-mode owners land in the plan
        # gate and must get approval before executing. A parent resuming
        # after its subtasks (F_128) had its plan approved on first start.
        member = await self.db.member.get_member(member_name, self.team_name)
        if member is not None and _is_departed_member_status(member.status):
            return TaskOpResult.fail(
                f"Member {member_name} has status '{member.status}' and cannot start team tasks"
            )
        plan_gate = member is not None and member.mode == MemberMode.PLAN_MODE.value and not task.resume_pending
        entry_status = TaskStatus.PLANNING if plan_gate else TaskStatus.IN_PROGRESS

        # Idempotent re-start: already at its entry gate for its owner -> no-op.
        if task.status == entry_status.value:
            team_logger.debug("Task %s already started by %s; no-op", task_id, member_name)
            return TaskOpResult.success()

        # One active task per member (PLANNING / IN_PROGRESS / IN_REVIEW).
        busy_task_id = await self.get_other_active_task_id(member_name, task_id)
        if busy_task_id:
            return TaskOpResult.fail(
                f"Member {member_name} already has an active task {busy_task_id}; "
                f"finish it before starting {task_id}"
            )

        started = await self.db.task.start_task(task_id, member_name, to_status=entry_status)
        if not started:
            departed = await self._departed_failure_result(member_name, "start")
            if departed is not None:
                return departed
            return TaskOpResult.fail(
                f"Task {task_id} cannot be started from status '{task.status}' "
                f"(only a pending task assigned to {member_name} can start)"
            )

        await self._publish_task_event(
            TaskStartedEvent(
                team_name=self.team_name,
                task_id=task_id,
                member_name=member_name,
                resumed=bool(task.resume_pending),
            ),
            error_label=f"Task started event for {task_id}",
        )
        return TaskOpResult.success()

    async def reassign(self, task_id: str, new_assignee: str) -> TaskOpResult:
        """Hand an owned task from its current owner to another member.

        Redirect an executing task to directed PENDING so the new owner can
        start it even if the assignment notification was sent before startup.
        Preserve the status of other reassignable tasks. Both paths swap the
        owner atomically, without opening the task to the public claim pool.

        Works across ``TASK_REASSIGNABLE_STATUSES``. Fires exactly two
        targeted events: ``TASK_REVOKED`` for the former owner,
        ``TASK_CLAIMED`` for the new owner (never ``TASK_RELEASED`` on either
        path — the task stays owned throughout).

        The new member is validated *before* the swap so a bad target never
        disturbs the task.

        Args:
            task_id: Task to reassign (status must be in
                ``TASK_REASSIGNABLE_STATUSES``).
            new_assignee: Member to hand the task to.

        Returns:
            ``TaskOpResult`` describing the outcome.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        owner_result = await self._validate_task_owner(new_assignee)
        if not owner_result.ok:
            return owner_result

        old_assignee = task.assignee
        if not old_assignee:
            return TaskOpResult.fail(f"Task {task_id} has no current assignee to reassign from")

        # A BLOCKED parent waiting on its subtasks is half done, its work in
        # the current owner's hands (F_128) — the same reason the two gates
        # are not reassignable (F_82). An ordinary BLOCKED task never started.
        if task.status == TaskStatus.BLOCKED.value and await self.open_subtask_ids(task_id):
            return TaskOpResult.fail(
                f"Task {task_id} is suspended while its subtasks run under {old_assignee}; "
                "wait for the subtasks to finish, or cancel them first"
            )

        if old_assignee == new_assignee and task.status == TaskStatus.IN_PROGRESS.value:
            return TaskOpResult.success()

        if task.status == TaskStatus.IN_PROGRESS.value:
            redirected = await self.db.task.redirect_working_task_to_pending(
                task_id, old_assignee, new_assignee
            )
            if not redirected:
                return TaskOpResult.fail(
                    f"Task {task_id} could not be redirected to pending under {new_assignee}; "
                    f"it is either no longer held by {old_assignee}, or not in_progress"
                )
            team_logger.info(
                "Task %s handed from %s to %s as directed pending",
                task_id,
                old_assignee,
                new_assignee,
            )
        else:
            swapped = await self.db.task.reassign_task(task_id, old_assignee, new_assignee)
            if not swapped:
                return TaskOpResult.fail(
                    f"Task {task_id} could not be reassigned; it is either no longer held by "
                    f"{old_assignee}, or its status ({task.status}) does not allow handing it over"
                )

        await self._publish_task_event(
            TaskRevokedEvent(team_name=self.team_name, task_id=task_id, member_name=old_assignee),
            error_label=f"Task revoked event for {task_id} (from {old_assignee})",
        )
        if task.status == TaskStatus.IN_PROGRESS.value and self._dispatch_mode != "scheduled":
            current = await self.get(task_id)
            if current is not None and current.assignee == new_assignee:
                await self._start_human_assigned_task_if_ready(current)
        await self._publish_task_event(
            TaskClaimedEvent(team_name=self.team_name, task_id=task_id, member_name=new_assignee),
            error_label=f"Task claimed event for {task_id} (to {new_assignee})",
        )
        return TaskOpResult.success()

    async def approve_plan(
        self,
        plan_id: str,
        approved: bool = True,
        feedback: str = "",
        leader_name: str | None = None,
    ) -> TaskOpResult:
        """Approve or reject a member plan submission for PLAN_MODE members.

        Plan mode drives the plan gate:
        PENDING -> PLANNING when a member submits a plan, then
        PLANNING -> IN_PROGRESS when the leader approves it. A rejection
        keeps the task in PLANNING so the member can revise and resubmit a
        new plan id.

        Args:
            plan_id: Exact member plan submission identifier to review.

        Returns:
            ``TaskOpResult`` describing the outcome.
        """
        if not plan_id:
            return TaskOpResult.fail("approve_plan requires plan_id")

        async with self._plan_index_lock():
            plan_index = self._read_plan_index(plan_id)
            if not plan_index:
                return TaskOpResult.fail(f"Plan {plan_id} not found")

            indexed_task_id = str(plan_index.get("task_id") or "").strip()
            if not indexed_task_id:
                return TaskOpResult.fail(f"Plan {plan_id} has no task_id")
            task_id = indexed_task_id

            existing = await self.db.task.get_task(task_id)
            if not existing:
                return TaskOpResult.fail(f"Task {task_id} not found")
            # PLANNING is the plan-gate state a plan is decided from.
            if existing.status != TaskStatus.PLANNING.value:
                return TaskOpResult.fail(
                    f"Task {task_id} cannot be plan-approved from status "
                    f"'{existing.status}'; only a task in planning can be approved or rejected"
                )
            if not existing.assignee:
                return TaskOpResult.fail(f"Task {task_id} has no assignee")

            task_plan_index = self._read_task_plan_index(task_id)
            latest_plan_id = str(task_plan_index.get("latest_plan_id") or "")
            if latest_plan_id and plan_id != latest_plan_id:
                return TaskOpResult.fail(
                    f"Plan {plan_id} is stale; review latest plan_id {latest_plan_id}"
                )

            if plan_index.get("decision") != "pending":
                return TaskOpResult.fail(
                    f"Plan {plan_id} was already {plan_index.get('decision')}; "
                    "the member must call submit_plan again before another approval decision"
                )

            plan_path_raw = str(plan_index.get("member_plan_md") or "").strip()
            plan_path = Path(plan_path_raw) if plan_path_raw else self._task_plan_path(task_id, plan_id)
            if not plan_path.is_file():
                return TaskOpResult.fail(
                    f"Plan {plan_id} for task {task_id} has no submitted plan file; "
                    "the member must call submit_plan first"
                )

            tool_call_id = str(plan_index.get("tool_call_id") or "")

            # Rejection keeps the task in PLANNING so the member can revise and
            # resubmit; approval advances the plan gate to IN_PROGRESS.
            next_status = TaskStatus.IN_PROGRESS.value if approved else existing.status
            plan_path.parent.mkdir(parents=True, exist_ok=True)
            approval = {
                "task_id": task_id,
                "plan_id": plan_id,
                "team_plan_id": self.team_plan_id,
                "latest_plan_id": plan_id,
                "decision": "approve" if approved else "reject",
                "status": next_status,
                "feedback": feedback,
                "leader_name": leader_name or self.member_name or "leader",
                "member_name": existing.assignee,
                "member_plan_md": str(plan_path),
                "decided_at": _now_iso(),
            }

            if approved:
                task = await self.db.task.approve_plan_task(task_id)
                if not task:
                    return TaskOpResult.fail(f"Task {task_id} could not transition to plan_approved")
            self._write_task_plan_index(
                task_id,
                {**approval, "tool_call_id": tool_call_id, "updated_at": _now_iso()},
            )

        await self._publish_task_event(
            TaskPlanResponseEvent(
                team_name=self.team_name,
                task_id=task_id,
                member_name=existing.assignee,
                approved=approved,
                status=next_status,
                plan_id=plan_id,
                feedback=feedback,
                tool_call_id=tool_call_id,
            ),
            error_label=f"Task plan response event for {task_id}",
        )
        team_logger.info("Task %s plan decision %s recorded", task_id, approval["decision"])
        return TaskOpResult.success()
