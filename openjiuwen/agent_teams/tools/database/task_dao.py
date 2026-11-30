# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Task and task-dependency data access object.

The module is organised in two layers:

* Top-level helpers — pure SQL primitives that take an explicit
  ``session`` and operate on the dynamic per-session task / dependency
  tables. They have no implicit state and serve as the building blocks
  for the higher-level ``TaskDao`` methods.
* ``TaskDao`` class — owns the session factory and exposes the public
  CRUD / state-machine / graph-mutation surface. Methods are thin
  transaction shells over the helpers above.
"""

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Dict, Iterable, List, Optional

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from openjiuwen.agent_teams.team_workspace.session_file_store import SessionFileStore

from openjiuwen.agent_teams.schema.status import (
    TASK_REASSIGNABLE_STATUSES,
    TASK_TRANSITIONS,
    TaskStatus,
    is_valid_transition,
)
from openjiuwen.agent_teams.schema.task import (
    REVISION_DIFF_MIN_CHARS,
    GraphMutationResult,
    NewTaskSpec,
)
from openjiuwen.agent_teams.tools.database.engine import (
    DbSessions,
    _is_transient_db_error,
    get_current_time,
    retry_on_transient,
)
from openjiuwen.agent_teams.tools.database.graph import (
    TASK_DEPENDENCY_REJECT_STATUSES,
    TASK_TERMINAL_STATUSES,
    TASK_WORKING_STATUSES,
    detect_cycle_in_adjacency,
)
from openjiuwen.agent_teams.tools.models import (
    Team,
    TeamTaskBase,
    TeamTaskDependencyBase,
    TeamTaskReviewVoteBase,
    _get_review_vote_model,
    _get_task_dependency_model,
    _get_task_model,
)
from openjiuwen.core.common.logging import team_logger

# ---------------------------------------------------------------------------
# Internal control-flow signal for graph-mutation step failures.
#
# Each helper in the mutation pipeline raises this on a business-rule
# rejection (duplicate id, missing endpoint, cycle, …). The single try
# block in ``mutate_dependency_graph`` catches it once and converts
# ``reason`` to a ``GraphMutationResult.fail``. Keeping this internal
# avoids tuple-typed ``(data, error)`` returns that obscure the
# step-by-step pipeline.
# ---------------------------------------------------------------------------


class _MutationFailure(Exception):
    """Internal signal: a graph-mutation step rejected the request."""

    def __init__(self, reason: str) -> None:
        """Store the human-readable failure reason."""
        super().__init__(reason)
        self.reason = reason


# The three owned non-terminal conditions a task can be reset from — the plan
# gate, execution, and the verify gate. All are valid predecessors of PENDING.
_RESETTABLE_STATUSES = (
    TaskStatus.PLANNING.value,
    TaskStatus.IN_PROGRESS.value,
    TaskStatus.IN_REVIEW.value,
)

# Predecessor statuses from which a task may legally move to a terminal status.
# Used by the CAS termination helper to ensure only the current holder/round can
# complete or cancel a task. Mirrors TASK_TRANSITIONS:
# - COMPLETED may only be reached from IN_PROGRESS and IN_REVIEW.
# - CANCELLED may be reached from any non-terminal active status.
_TERMINABLE_PREDECESSORS: Dict[TaskStatus, frozenset[str]] = {
    TaskStatus.COMPLETED: frozenset(
        (TaskStatus.IN_PROGRESS.value, TaskStatus.IN_REVIEW.value)
    ),
    TaskStatus.CANCELLED: frozenset(
        (
            TaskStatus.PENDING.value,
            TaskStatus.BLOCKED.value,
            TaskStatus.PLANNING.value,
            TaskStatus.IN_PROGRESS.value,
            TaskStatus.IN_REVIEW.value,
        )
    ),
}


# ---------------------------------------------------------------------------
# Pure SQL helpers (no instance state).
# ---------------------------------------------------------------------------


async def _refresh_status_in_session(
    session: AsyncSession,
    task_ids: Iterable[str],
    now: int,
) -> List[TeamTaskBase]:
    """Recompute PENDING/BLOCKED status for tasks based on unresolved deps.

    Uses ``SELECT ... FOR UPDATE`` on the candidate task rows so two
    upstreams completing concurrently against the same downstream serialise
    on the row lock. Without the lock, under ``READ COMMITTED`` each
    upstream's read-modify-write sees only its own resolved dependency (the
    other's is uncommitted), so each computes "1 unresolved" and both leave
    the downstream ``BLOCKED``; the terminal CAS in
    ``_terminate_task_in_session`` does not cover this dependent refresh.
    With the lock, the second upstream's read happens after the first's
    commit, so it sees all dependencies resolved and lifts ``BLOCKED``.
    On SQLite the dialect strips ``FOR UPDATE`` (the process-level write
    lock is the serialiser); on PostgreSQL / MySQL the row lock is the
    serialiser.

    The deps count query below is a plain (consistent) SELECT. The row
    lock on the candidate tasks is a current read, but under MySQL's
    default ``REPEATABLE READ`` the count query would reuse the read view
    established at the first consistent read earlier in the transaction
    (e.g. ``_terminate_task_in_session``'s plain SELECT), hiding the other
    upstream's committed dep resolutions and leaving the downstream
    ``BLOCKED``. ``engine.py`` therefore pins the PG/MySQL engines to
    ``READ COMMITTED`` so each statement — including the count query —
    sees a fresh snapshot and the FOR UPDATE lock's serialisation actually
    takes effect.

    The candidate rows are read as a scalar projection
    (``task_id, status``), not as an ORM entity, mirroring
    ``_apply_new_edges``'s upstream-endpoint read: the rows may already be
    loaded into this session's identity map (e.g. by
    ``_terminate_task_in_session``'s plain SELECT after its CAS), and an
    entity SELECT ``with_for_update()`` would return those cached objects
    with their stale attributes instead of the current DB value under the
    row lock. A scalar projection bypasses the identity map and reads the
    live committed value, so the FOR UPDATE lock's serialisation actually
    takes effect on the current state (not a cached snapshot). The status
    flip is then a scalar UPDATE — ``WHERE task_id = ? AND status = ?`` —
    so the lock's read-modify-write never goes through the identity map
    and never clobbers a concurrent terminal state (the ``status = ?``
    guard rejects a row that has since become ``IN_PROGRESS`` / terminal,
    so a stale IN_PROGRESS read can never be flipped back to BLOCKED).
    """
    unique_ids = list({tid for tid in task_ids if tid})
    if not unique_ids:
        return []

    team_task_model = _get_task_model()
    task_dependency_model = _get_task_dependency_model()

    # Scalar projection: bypass the identity map so the FOR UPDATE lock
    # sees the live committed status, not a cached object's stale attribute.
    # ``order_by(task_id)`` enforces a deterministic lock-acquisition order
    # across concurrent callers so two ``_refresh_status_in_session``
    # invocations with overlapping but differently-ordered task_ids cannot
    # deadlock (issue #115 review round 15). Without it, PG/MySQL acquire
    # row locks in the scan order, which depends on the query plan (index
    # scan vs. seq scan) and may differ across callers.
    tasks_result = await session.execute(
        select(team_task_model.task_id, team_task_model.status)
        .where(team_task_model.task_id.in_(unique_ids))
        .order_by(team_task_model.task_id)
        .with_for_update()
    )
    candidate_ids: List[str] = []
    current_status: Dict[str, str] = {}
    for tid, status in tasks_result.all():
        if status in (TaskStatus.PENDING.value, TaskStatus.BLOCKED.value):
            candidate_ids.append(tid)
            current_status[tid] = status
    if not candidate_ids:
        return []

    unresolved_result = await session.execute(
        select(
            task_dependency_model.task_id,
            func.count().label("unresolved"),
        )
        .where(
            task_dependency_model.task_id.in_(candidate_ids),
            task_dependency_model.resolved.is_(False),
        )
        .group_by(task_dependency_model.task_id)
    )
    unresolved_by_task: Dict[str, int] = {row[0]: row[1] for row in unresolved_result.all()}

    refreshed: List[TeamTaskBase] = []
    for tid in candidate_ids:
        unresolved = unresolved_by_task.get(tid, 0)
        old_status = current_status[tid]
        if old_status == TaskStatus.PENDING.value and unresolved > 0:
            new_status = TaskStatus.BLOCKED.value
            team_logger.info("Task %s blocked (%d unresolved deps)", tid, unresolved)
        elif old_status == TaskStatus.BLOCKED.value and unresolved == 0:
            new_status = TaskStatus.PENDING.value
            team_logger.info("Task %s unblocked (all deps resolved)", tid)
        else:
            continue
        # Scalar UPDATE guarded on the status we just read under the lock,
        # so a stale read can never flip a terminal / IN_PROGRESS row back.
        update_result = await session.execute(
            update(team_task_model)
            .where(
                team_task_model.task_id == tid,
                team_task_model.status == old_status,
            )
            .values(status=new_status, updated_at=now)
        )
        # ``(rowcount or 0)`` (mirrors claim_task / start_task / reassign_task
        # in this file): defends against a backend that returns None for
        # rowcount, where ``None == 1`` would be False and we'd silently drop
        # the refresh event.
        if (update_result.rowcount or 0) == 1:
            # Re-read the full row under the existing FOR UPDATE lock so the
            # returned entity satisfies the caller's contract — the HITT
            # auto-start path (_start_human_assigned_task_if_ready) reads
            # task.assignee, and the mutation-result consumer reads
            # task.status. A 3-field stub (task_id/status/updated_at) would
            # leave assignee as None and defeat the HITT auto-start (issue
            # #115 review round 14, blocked). The re-SELECT is a current
            # read under the row lock we already hold, so it sees the just-
            # committed status (and READ COMMITTED gives it a fresh snapshot
            # on PG/MySQL); the row is the only one matching the PK, so this
            # is one extra round-trip per refreshed task, not per scanned
            # candidate.
            reloaded = await session.execute(
                select(team_task_model).where(team_task_model.task_id == tid)
            )
            row = reloaded.scalar_one_or_none()
            if row is not None:
                refreshed.append(row)
    return refreshed


async def _terminate_task_in_session(
    session: AsyncSession,
    task_id: str,
    new_status: TaskStatus,
    now: int,
) -> Optional[tuple[TeamTaskBase, List[TeamTaskBase]]]:
    """Terminate a task and propagate dependency resolution downstream.

    Uses a CAS (compare-and-set) UPDATE so that only a task whose current
    status is a legal predecessor of ``new_status`` is moved. If another
    flow has already reset/reassigned the task, the update matches no rows;
    the helper returns ``None`` and the caller treats the operation as a
    no-op race. This prevents recovery / pause / reset flows from racing
    with an old completion/cancellation attempt (issue #4318).
    """
    if new_status not in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
        raise ValueError(f"_terminate_task_in_session expects a terminal status, got {new_status}")

    team_task_model = _get_task_model()
    task_dependency_model = _get_task_dependency_model()

    # First, attempt the CAS status flip. The set of valid predecessor
    # statuses depends on the target terminal status and mirrors
    # TASK_TRANSITIONS.
    terminable_predecessors = _TERMINABLE_PREDECESSORS[new_status]
    cas_result = await session.execute(
        update(team_task_model)
        .where(
            team_task_model.task_id == task_id,
            team_task_model.status.in_(terminable_predecessors),
        )
        .values(status=new_status.value, updated_at=now)
    )

    if cas_result.rowcount == 0:
        # The task is either missing, already in the target terminal status,
        # or its status changed concurrently (e.g. reset to PENDING). Refresh
        # to return an precise, informative outcome.
        result = await session.execute(
            select(team_task_model).where(team_task_model.task_id == task_id)
        )
        task = result.scalar_one_or_none()
        if task is None:
            team_logger.error("Task %s not found", task_id)
            return None
        if task.status == new_status.value:
            team_logger.debug("Task %s already %s", task_id, new_status.value)
            return task, []
        # Recovery / reset moved the task out from under us. This is an
        # expected race on pause/resume, not an error.
        if task.status == TaskStatus.PENDING.value:
            team_logger.debug(
                "Task %s is pending (released); ignoring terminal %s",
                task_id,
                new_status.value,
            )
        else:
            team_logger.warning(
                "Task %s status changed concurrently to %s; ignoring terminal %s",
                task_id,
                task.status,
                new_status.value,
            )
        return None

    # Row was updated; load it to run the dependency cascade in the same session.
    result = await session.execute(select(team_task_model).where(team_task_model.task_id == task_id))
    task = result.scalar_one()
    team_logger.info("Task %s %s at %s", task_id, new_status.value, now)

    dep_update_result = await session.execute(
        update(task_dependency_model)
        .where(
            task_dependency_model.depends_on_task_id == task_id,
            task_dependency_model.resolved.is_(False),
        )
        .values(resolved=True)
    )
    resolved_count = dep_update_result.rowcount or 0
    if resolved_count > 0:
        team_logger.info("Resolved %d dependencies for task %s", resolved_count, task_id)

    downstream_result = await session.execute(
        select(task_dependency_model.task_id).where(task_dependency_model.depends_on_task_id == task_id).distinct()
    )
    downstream_ids = {row[0] for row in downstream_result.all()}

    refreshed = await _refresh_status_in_session(session, downstream_ids, now)
    return task, refreshed


async def _stage_new_tasks(
    session: AsyncSession,
    team_name: str,
    new_tasks: List[NewTaskSpec],
    now: int,
) -> None:
    """Insert new task rows, raising ``_MutationFailure`` on duplicate id."""
    if not new_tasks:
        return

    team_task_model = _get_task_model()
    new_ids = [spec.task_id for spec in new_tasks]
    existing_result = await session.execute(
        select(team_task_model.task_id).where(team_task_model.task_id.in_(new_ids))
    )
    existing_ids = set(existing_result.scalars().all())
    if existing_ids:
        raise _MutationFailure(f"Task id already exists: {', '.join(sorted(existing_ids))}")

    seen_ids: set[str] = set()
    for spec in new_tasks:
        if spec.task_id in seen_ids:
            raise _MutationFailure(f"Duplicate task_id {spec.task_id} in new_tasks")
        seen_ids.add(spec.task_id)
        session.add(
            team_task_model(
                task_id=spec.task_id,
                team_name=team_name,
                title=spec.title,
                content=spec.content,
                status=spec.initial_status,
                assignee=spec.assignee,
                reviewer=spec.reviewer,
                max_review_rounds=spec.max_review_rounds,
                parent_task_id=spec.parent_task_id,
                created_by=spec.created_by,
                parent_revision=spec.parent_revision,
                updated_at=now,
            )
        )
    await session.flush()


def _load_change_notes(raw: Optional[str]) -> list[dict]:
    """Parse the ``change_notes`` column (F_129 / D8); malformed values read as empty."""
    if not raw:
        return []
    try:
        notes = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return [note for note in notes if isinstance(note, dict)] if isinstance(notes, list) else []


async def _suspend_parent_in_session(
    session: AsyncSession,
    parent_task_id: str,
    owner: str,
    now: int,
) -> None:
    """Park the subtask creator's executing task at ``BLOCKED`` (F_128).

    CAS on ``IN_PROGRESS`` + owner: a parent that was cancelled, reassigned or
    submitted since the tool read it no longer matches, and the whole batch
    rolls back with the real cause. Runs before the edges are validated —
    an executing task cannot take new dependencies, a blocked one can.
    """
    team_task_model = _get_task_model()
    result = await session.execute(
        update(team_task_model)
        .where(
            team_task_model.task_id == parent_task_id,
            team_task_model.status == TaskStatus.IN_PROGRESS.value,
            team_task_model.assignee == owner,
        )
        .values(status=TaskStatus.BLOCKED.value, resume_pending=True, updated_at=now)
    )
    if (result.rowcount or 0) == 0:
        raise _MutationFailure(
            f"Task {parent_task_id} is no longer in progress under {owner}; no subtasks were created"
        )
    team_logger.info("Task %s suspended by %s until its subtasks finish", parent_task_id, owner)


async def _load_endpoints_and_validate(
    session: AsyncSession,
    add_edges: List[tuple[str, str]],
) -> Dict[str, TeamTaskBase]:
    """Resolve every edge endpoint and reject invalid sources.

    Raises:
        _MutationFailure: when an endpoint is missing or the edge source
            is in a status that forbids new dependencies (terminal or
            already executing — see ``TASK_DEPENDENCY_REJECT_STATUSES``).
    """
    if not add_edges:
        return {}

    team_task_model = _get_task_model()
    edge_endpoints: set[str] = set()
    for tid, dep_id in add_edges:
        edge_endpoints.add(tid)
        edge_endpoints.add(dep_id)

    endpoint_result = await session.execute(
        select(team_task_model).where(team_task_model.task_id.in_(list(edge_endpoints)))
    )
    endpoint_tasks: Dict[str, TeamTaskBase] = {t.task_id: t for t in endpoint_result.scalars().all()}

    for tid, dep_id in add_edges:
        if tid not in endpoint_tasks:
            raise _MutationFailure(f"Task {tid} not found")
        if dep_id not in endpoint_tasks:
            raise _MutationFailure(f"Dependency target {dep_id} not found")
        src_status = endpoint_tasks[tid].status
        if src_status in TASK_DEPENDENCY_REJECT_STATUSES:
            raise _MutationFailure(
                f"Cannot add dependency to {tid} in terminal or executing status: {src_status}"
            )
    return endpoint_tasks


async def _check_cycle_and_compute_new_edges(
    session: AsyncSession,
    team_name: str,
    add_edges: List[tuple[str, str]],
) -> set[tuple[str, str]]:
    """Compute edges to insert, dropping duplicates and rejecting cycles.

    Builds the post-mutation adjacency from existing-edges + add_edges,
    then runs a single cycle check on the union.

    Raises:
        _MutationFailure: when applying ``add_edges`` would introduce a
            cycle.
    """
    # No new edges cannot introduce a new cycle — the existing graph is
    # kept acyclic by this very check on every prior edge insertion.
    if not add_edges:
        return set()

    task_dependency_model = _get_task_dependency_model()
    existing_edges_rows = (
        await session.execute(
            select(
                task_dependency_model.task_id,
                task_dependency_model.depends_on_task_id,
            ).where(task_dependency_model.team_name == team_name)
        )
    ).all()
    existing_edge_set: set[tuple[str, str]] = {(row[0], row[1]) for row in existing_edges_rows}
    adjacency: Dict[str, List[str]] = {}
    for src, dst in existing_edge_set:
        adjacency.setdefault(src, []).append(dst)

    new_edge_set: set[tuple[str, str]] = set()
    for tid, dep_id in add_edges:
        edge = (tid, dep_id)
        if edge in existing_edge_set or edge in new_edge_set:
            continue
        new_edge_set.add(edge)
        adjacency.setdefault(tid, []).append(dep_id)

    cycle = detect_cycle_in_adjacency(adjacency)
    if cycle is not None:
        raise _MutationFailure(f"Circular dependency detected: {' -> '.join(cycle)}")
    return new_edge_set


async def _apply_new_edges(
    session: AsyncSession,
    team_name: str,
    new_edge_set: set[tuple[str, str]],
    endpoint_tasks: Dict[str, TeamTaskBase],
) -> None:
    """Insert dependency rows for the freshly computed new edges.

    The ``resolved`` flag of each edge is decided from the upstream task's
    *current* status, re-read under a ``SELECT ... FOR UPDATE`` row lock on
    every endpoint (both upstream and downstream), rather than the
    plain-SELECT snapshot taken earlier in ``_load_endpoints_and_validate``.
    The lock closes two races:

    1. **Upstream / concurrent completion.** Without the lock the
       validation read may see the upstream still executing; the upstream
       then completes and commits — its dependency scan sees no edge yet,
       so it resolves nothing for this downstream — and this insert writes
       ``resolved=False`` from the stale read, leaving the downstream
       permanently ``BLOCKED`` (the completion event that should have
       unblocked it already fired). Locking the upstream current-read makes
       the two serialise: either the edge is inserted before the completion
       (the terminator's dep scan then finds and resolves it) or after it
       (the insert reads the terminal status and births the edge already
       resolved).

    2. **Downstream / concurrent claim.** The validation read may see the
       downstream still ``PENDING``; a member then claims it
       (``PENDING → IN_PROGRESS``) between the validation read and this
       locked read. Inserting the edge anyway would leave an executing task
       with an unsatisfied dependency: ``_refresh_status_in_session`` skips
       non-``PENDING``/``BLOCKED`` rows, so the just-inserted unresolved
       edge never flips the now-``IN_PROGRESS`` downstream to ``BLOCKED``,
       and the task runs without its prerequisite met. Re-validating the
       downstream status under the lock and raising ``_MutationFailure``
       when it has entered ``TASK_DEPENDENCY_REJECT_STATUSES`` makes the
       whole mutation roll back instead; the caller may retry, by which
       point the downstream is stably ``IN_PROGRESS`` and the validation
       read itself rejects it (issue #115 review round 16).

    The status is read as a scalar column projection
    (``task_id, status``), not as an ORM entity: the endpoint rows were
    already loaded into the session's identity map by
    ``_load_endpoints_and_validate``, and an entity SELECT would return
    those cached objects with their stale attributes instead of the
    current DB value. A scalar projection bypasses the identity map and
    reads the live committed value (under ``READ COMMITTED`` — see
    ``engine.py`` — each statement takes a fresh snapshot, so the FOR
    UPDATE read sees the concurrent completion / claim).

    Lock ordering stays compatible with ``_refresh_status_in_session``
    (the same ``order_by(task_id)`` uniform order, issue #115 review round
    15) and with ``_terminate_task_in_session`` in the common case: the
    new edges passed the cycle check, so no path from the upstream back to
    the downstream exists in the graph — ``_terminate(upstream)``'s
    downstream set (direct dependents of the upstream) cannot contain this
    downstream, and vice versa.

    A residual deadlock is possible when the endpoint set contains both an
    upstream ``X`` and a task that already depends on ``X`` (an existing
    edge, not in ``new_edge_set``): ``_terminate_task_in_session(X)`` locks
    ``X`` (CAS) then ``X``'s existing downstream (refresh ``FOR UPDATE
    ... order_by(task_id)``), while this path locks ``X`` and that
    existing downstream in one ``order_by(task_id)`` query. When
    ``order_by`` ranks the existing downstream before ``X``, the two lock
    orders are opposite and PostgreSQL / MySQL abort one transaction with
    a deadlock error. This is not preventable at the application layer
    without querying the existing dependency graph for a topological lock
    order on every mutation (the existing edges are dynamic and unknown to
    this helper). ``mutate_dependency_graph`` instead wraps the whole
    transaction in ``retry_on_transient``: the server backend detects the
    cycle and aborts the victim; the back-off lets the survivor commit and
    release its row locks, so the retried mutation acquires them cleanly.
    SQLite is unaffected — the process-level write lock serialises the two
    paths and never deadlocks. The ``team_info`` row lock taken earlier in
    ``mutate_dependency_graph`` is never touched by the terminator, so it
    adds no conflict.
    """
    if not new_edge_set:
        return

    team_task_model = _get_task_model()
    task_dependency_model = _get_task_dependency_model()

    # Current-read every endpoint's status under a row lock, as a scalar
    # projection so the identity map does not hand back the stale
    # validation snapshot. See the docstring for the two races.
    # ``order_by(task_id)`` enforces a deterministic lock-acquisition order
    # (same fix as ``_refresh_status_in_session``, issue #115 review round
    # 15); locking upstream ∪ downstream in one ordered query keeps the
    # order uniform with that path and with ``_terminate_task_in_session``'s
    # refresh phase.
    upstream_ids = {dep_id for _, dep_id in new_edge_set}
    downstream_ids = {tid for tid, _ in new_edge_set}
    endpoint_ids = upstream_ids | downstream_ids
    endpoint_status: Dict[str, str] = {}
    if endpoint_ids:
        endpoint_result = await session.execute(
            select(team_task_model.task_id, team_task_model.status)
            .where(team_task_model.task_id.in_(list(endpoint_ids)))
            .order_by(team_task_model.task_id)
            .with_for_update()
        )
        endpoint_status = {row[0]: row[1] for row in endpoint_result.all()}

    for tid, dep_id in new_edge_set:
        # Re-validate the downstream status under the lock: between the
        # validation read in ``_load_endpoints_and_validate`` and this
        # locked read, a member may have claimed the task
        # (PENDING → IN_PROGRESS). Inserting the edge anyway would leave an
        # executing task with an unsatisfied dependency, since the refresh
        # below skips non-PENDING/BLOCKED rows (issue #115 review round 16).
        src_status = endpoint_status.get(tid, endpoint_tasks[tid].status)
        if src_status in TASK_DEPENDENCY_REJECT_STATUSES:
            raise _MutationFailure(
                f"Cannot add dependency to {tid}: status changed concurrently "
                f"to {src_status}"
            )
        # Fall back to the validated status only if the upstream vanished
        # between the validation read and this locked read (a concurrent
        # hard delete) — existence was already validated, so this is a
        # defensive default, not the expected path.
        dep_status = endpoint_status.get(dep_id, endpoint_tasks[dep_id].status)
        initial_resolved = dep_status in TASK_TERMINAL_STATUSES
        session.add(
            task_dependency_model(
                task_id=tid,
                depends_on_task_id=dep_id,
                team_name=team_name,
                resolved=initial_resolved,
            )
        )
    await session.flush()


# ---------------------------------------------------------------------------
# TaskDao — public surface
# ---------------------------------------------------------------------------


class TaskDao:
    """Data access object for task and task-dependency tables."""

    def __init__(
        self,
        sessions: DbSessions,
        *,
        file_store: Optional["SessionFileStore"] = None,
    ) -> None:
        """Initialize task DAO with the shared read/write session provider.

        Args:
            file_store: Optional design-v5 content store. When set, task
                bodies are written to session files (DB keeps the ``#file#``
                placeholder; the path is derived from the row) and
                dereferenced on read; ``update_task`` rewrites the same file
                (task_id unchanged → overwrite in place). When ``None``
                (default) behaviour is unchanged (inline ``content``).
        """
        self._sessions = sessions
        self._file_store = file_store

    @staticmethod
    def _session_id() -> Optional[str]:
        from openjiuwen.agent_teams.context import get_session_id

        return get_session_id()

    def _to_stored(self, team_name: str, content: str, *, task_id: str) -> str:
        """Persist ``content`` to a session file; return the ``#file#`` placeholder.

        On IO failure the raw text is returned instead, so the caller stores
        it inline — the non-placeholder value keeps the degradation visible
        (and read-back correct) without any path stored in the DB. Empty
        content stays inline (no file created, no placeholder).
        """
        if not content:
            return content
        if self._file_store is None:
            return content
        session_id = self._session_id()
        if not session_id:
            return content
        from openjiuwen.agent_teams.team_workspace.session_file_store import CONTENT_IN_FILE, FileAddress

        try:
            self._file_store.put(
                content,
                FileAddress(
                    team_name=team_name,
                    session_id=session_id,
                    kind="task",
                    object_id=task_id,
                    to_member=None,
                ),
            )
            return CONTENT_IN_FILE
        except OSError as exc:
            team_logger.warning("task content spill failed for %s; keeping inline: %s", task_id, exc)
            return content

    @staticmethod
    def _is_placeholder(content: str) -> bool:
        """True when ``content`` marks a body stored in a session file.

        Imported lazily — a module-level import of the team_workspace
        package from the DAO layer triggers a circular import chain.
        """
        from openjiuwen.agent_teams.team_workspace.session_file_store import CONTENT_IN_FILE

        return content == CONTENT_IN_FILE

    def _deref_row(self, row: TeamTaskBase) -> str:
        """Read a placeholder row's body from its session file.

        The file path is derived from the row's own fields (kind ``task``,
        object id = ``task_id``), so the DB never stores a pointer. Any
        resolution/IO failure degrades back to the stored value (the
        placeholder) instead of raising.
        """
        session_id = self._session_id()
        if not session_id:
            return row.content
        from openjiuwen.agent_teams.team_workspace.session_file_store import FileAddress

        try:
            return self._file_store.get(
                FileAddress(
                    team_name=row.team_name,
                    session_id=session_id,
                    kind="task",
                    object_id=row.task_id,
                    to_member=None,
                )
            )
        except (ValueError, OSError) as exc:
            team_logger.warning("task content deref failed for %s: %s", row.task_id, exc)
            return row.content

    def _hydrate_row(self, row: Optional[TeamTaskBase]) -> Optional[TeamTaskBase]:
        """Dereference a task row's ``content`` in place."""
        if row is not None and self._is_placeholder(row.content):
            row.content = self._deref_row(row)
        return row

    def _hydrate_rows(self, rows: List[TeamTaskBase]) -> List[TeamTaskBase]:
        for row in rows:
            if self._is_placeholder(row.content):
                row.content = self._deref_row(row)
        return rows

    async def _hydrate_row_off_loop(self, row: Optional[TeamTaskBase]) -> Optional[TeamTaskBase]:
        """``_hydrate_row`` on a worker thread, after the read session closed.

        Dereferencing is synchronous file IO; doing it inside ``read()`` held
        a pooled reader connection and blocked the event loop that every
        in-process team member shares. ``to_thread`` copies the context, so
        the bound session id still resolves the file path.
        """
        if row is None or not self._is_placeholder(row.content):
            return row
        return await asyncio.to_thread(self._hydrate_row, row)

    async def _hydrate_rows_off_loop(self, rows: Iterable[TeamTaskBase]) -> List[TeamTaskBase]:
        """``_hydrate_rows`` on a worker thread; see ``_hydrate_row_off_loop``."""
        rows = list(rows)
        if not any(self._is_placeholder(row.content) for row in rows):
            return rows
        return await asyncio.to_thread(self._hydrate_rows, rows)

    async def create_task(
        self,
        task_id: str,
        team_name: str,
        title: str,
        content: str,
        status: str,
    ) -> bool:
        """Create a new team task."""
        team_task_model = _get_task_model()
        stored_content = self._to_stored(team_name, content, task_id=task_id)
        async with self._sessions.write() as session:
            try:
                task = team_task_model(
                    task_id=task_id,
                    team_name=team_name,
                    title=title,
                    content=stored_content,
                    status=status,
                    updated_at=get_current_time(),
                )
                session.add(task)
                await session.commit()
                team_logger.info("Task %s created", task_id)
                return True
            except IntegrityError as e:
                await session.rollback()
                team_logger.error("Task %s already exists: %s", task_id, e)
                return False

    async def get_task(self, task_id: str) -> Optional[TeamTaskBase]:
        """Get task information by ID."""
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(select(team_task_model).where(team_task_model.task_id == task_id))
            row = result.scalar_one_or_none()
        return await self._hydrate_row_off_loop(row)

    async def get_team_tasks(
        self,
        team_name: str,
        status: Optional[str] = None,
        *,
        hydrate: bool = True,
    ) -> List[TeamTaskBase]:
        """Get all tasks for a team, optionally filtered by status.

        Args:
            team_name: Team whose board to read.
            status: Optional status filter.
            hydrate: Read each spilled ``content`` body from its session file.
                ``False`` leaves the ``#file#`` placeholder in place, for
                callers that only look at ids / status / assignee.
        """
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            query = select(team_task_model).where(team_task_model.team_name == team_name)
            if status:
                query = query.where(team_task_model.status == status)
            result = await session.execute(query)
            rows = result.scalars().all()
        if not hydrate:
            return list(rows)
        return await self._hydrate_rows_off_loop(rows)

    async def count_tasks_terminality(self, team_name: str) -> tuple[int, int]:
        """Return ``(total_tasks, non_terminal_tasks)`` for a team in one query.

        Lets a caller decide "is the whole board drained?" (``total > 0 and
        non_terminal == 0``) with a single aggregate SELECT instead of loading
        every row and iterating in Python — the ``_maybe_publish_task_list_drained``
        check runs on every terminal task transition, so an O(N) full scan there
        is pure waste. ``func.sum`` over a 0/1 ``case`` is used (not the FILTER
        clause) to stay portable across the SQLite / PostgreSQL / MySQL backends.

        Returns:
            ``(total, non_terminal)`` — both 0 when the board is empty.
        """
        team_task_model = _get_task_model()
        non_terminal_flag = case(
            (team_task_model.status.in_(list(TASK_TERMINAL_STATUSES)), 0),
            else_=1,
        )
        async with self._sessions.read() as session:
            result = await session.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(non_terminal_flag), 0),
                ).where(team_task_model.team_name == team_name)
            )
            total, non_terminal = result.one()
            return int(total), int(non_terminal)

    async def get_tasks_by_ids(self, task_ids: list[str]) -> List[TeamTaskBase]:
        """Fetch several task rows in one ``IN`` query (order unspecified; missing ids skipped)."""
        if not task_ids:
            return []
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(select(team_task_model).where(team_task_model.task_id.in_(task_ids)))
            rows = result.scalars().all()
        return await self._hydrate_rows_off_loop(rows)

    async def open_task_counts_by_assignee(self, team_name: str) -> dict[str, int]:
        """Count non-terminal tasks per assignee in one grouped query.

        Non-terminal is everything outside ``TASK_TERMINAL_STATUSES`` —
        PENDING / BLOCKED / PLANNING / IN_PROGRESS / IN_REVIEW alike: a member
        whose task sits in review or in a dependency queue still has work on
        its board. Members with no open task are simply absent from the
        result. Feeds the scheduler's retirement scan (F_118).
        """
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(team_task_model.assignee, func.count())
                .where(
                    team_task_model.team_name == team_name,
                    team_task_model.assignee.is_not(None),
                    team_task_model.status.not_in(list(TASK_TERMINAL_STATUSES)),
                )
                .group_by(team_task_model.assignee)
            )
            return {assignee: int(count) for assignee, count in result.all()}

    async def get_subtask_statuses(self, team_name: str, parent_task_id: str) -> List[tuple[str, str]]:
        """Return ``(task_id, status)`` of every direct subtask of a task (F_128).

        Narrow projection: callers only decide "is it a parent / are its
        subtasks still open / which ones to cascade-cancel".
        """
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(team_task_model.task_id, team_task_model.status).where(
                    team_task_model.team_name == team_name,
                    team_task_model.parent_task_id == parent_task_id,
                )
            )
            return [(row[0], row[1]) for row in result.all()]

    async def get_unseen_revisions(self, team_name: str) -> List[tuple[str, str, str, bool, int]]:
        """``(task_id, status, assignee, resume_pending, revision)`` of every assigned,
        unfinished task whose assignee has not seen its current revision (F_129).

        Narrow projection for the scheduler's revision scan, which runs on
        every board wake: no bodies are read.
        """
        team_task_model = _get_task_model()
        terminal = [status for status in TASK_TERMINAL_STATUSES]
        async with self._sessions.read() as session:
            result = await session.execute(
                select(
                    team_task_model.task_id,
                    team_task_model.status,
                    team_task_model.assignee,
                    team_task_model.resume_pending,
                    team_task_model.revision,
                ).where(
                    team_task_model.team_name == team_name,
                    team_task_model.assignee.is_not(None),
                    team_task_model.status.not_in(terminal),
                    team_task_model.revision > team_task_model.observed_revision,
                )
            )
            return [(row[0], row[1], row[2], bool(row[3]), int(row[4])) for row in result.all()]

    async def get_task_revisions(self, team_name: str, task_ids: List[str]) -> dict[str, int]:
        """``task_id -> revision`` of the given tasks; missing ids are absent (F_129). No bodies are read."""
        if not task_ids:
            return {}
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(team_task_model.task_id, team_task_model.revision).where(
                    team_task_model.team_name == team_name,
                    team_task_model.task_id.in_(task_ids),
                )
            )
            return {row[0]: int(row[1] or 0) for row in result.all()}

    async def get_unseen_edits(self, team_name: str, assignee: str) -> List[TeamTaskBase]:
        """Rows of ``assignee``'s working tasks edited since it last saw them (F_129).

        Read on every admitted input of an autonomous member, so bodies are
        left unread: ``content`` may be a spill placeholder.
        """
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(team_task_model).where(
                    team_task_model.team_name == team_name,
                    team_task_model.assignee == assignee,
                    team_task_model.status.in_(list(TASK_WORKING_STATUSES)),
                    team_task_model.revision > team_task_model.observed_revision,
                )
            )
            return list(result.scalars().all())

    async def get_subtasks(self, team_name: str, parent_task_id: str) -> List[TeamTaskBase]:
        """Return a task's direct subtask rows (F_129), bodies left unread.

        For briefs that render id / title / assignee / status / revision only;
        ``content`` may be a spill placeholder.
        """
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(team_task_model).where(
                    team_task_model.team_name == team_name,
                    team_task_model.parent_task_id == parent_task_id,
                )
            )
            return list(result.scalars().all())

    async def get_parent_task_id(self, task_id: str) -> Optional[str]:
        """Return a task's ``parent_task_id`` alone (F_128), ``None`` for a top-level or missing task."""
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(team_task_model.parent_task_id).where(team_task_model.task_id == task_id)
            )
            return result.scalar_one_or_none()

    async def get_tasks_by_assignee(
        self, team_name: str, assignee_id: str, status: Optional[str] = None
    ) -> List[TeamTaskBase]:
        """Get tasks assigned to a specific member, optionally filtered by status."""
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            query = select(team_task_model).where(
                team_task_model.team_name == team_name,
                team_task_model.assignee == assignee_id,
            )
            if status:
                query = query.where(team_task_model.status == status)
            result = await session.execute(query)
            rows = result.scalars().all()
        return await self._hydrate_rows_off_loop(rows)

    async def get_other_active_task_id(
        self, team_name: str, member_name: str, exclude_task_id: str
    ) -> Optional[str]:
        """Return the task_id of one *active* task held by ``member_name``
        other than ``exclude_task_id``, or None.

        Existence-style probe for the one-active-task invariant: a member
        may hold at most one in-flight task at a time. "Active" spans the
        three non-terminal owned conditions — ``PLANNING`` (plan gate),
        ``IN_PROGRESS`` (executing), and ``IN_REVIEW`` (verify gate, author
        stays on the hook). Selects a single ``task_id`` column with
        ``LIMIT 1`` instead of materializing the member's whole active set.
        """
        team_task_model = _get_task_model()
        async with self._sessions.read() as session:
            query = (
                select(team_task_model.task_id)
                .where(
                    team_task_model.team_name == team_name,
                    team_task_model.assignee == member_name,
                    team_task_model.status.in_(
                        (
                            TaskStatus.PLANNING.value,
                            TaskStatus.IN_PROGRESS.value,
                            TaskStatus.IN_REVIEW.value,
                        )
                    ),
                    team_task_model.task_id != exclude_task_id,
                )
                .limit(1)
            )
            return (await session.execute(query)).scalar_one_or_none()

    async def start_task(
        self,
        task_id: str,
        member_name: str,
        *,
        to_status: TaskStatus = TaskStatus.IN_PROGRESS,
    ) -> bool:
        """Atomically move an assigned PENDING task into execution via a CAS.

        Scheduled-dispatch counterpart of ``claim_task``: the assignee was
        fixed at create time, so this only flips the status once execution
        begins. The predicate ``WHERE assignee = member AND status = pending``
        makes PENDING the sole valid predecessor and requires the task to
        already belong to ``member_name`` — the scheduler starts a task on
        behalf of its recorded owner, it does not (re)assign here. Mirrors
        ``claim_task``'s ``to_status`` parameterization: ``IN_PROGRESS`` for a
        build-mode owner, ``PLANNING`` when the owner runs in plan mode (the
        scheduled entry into the plan gate, F_59/F_62).

        Returns:
            True iff the row moved to ``to_status`` (``rowcount == 1``); False
            when the task is missing, not pending, or not owned by
            ``member_name``.
        """
        team_task_model = _get_task_model()
        now = get_current_time()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.assignee == member_name,
                    team_task_model.status == TaskStatus.PENDING.value,
                )
                # A resume is consumed by the start it marks (F_128).
                .values(status=to_status.value, resume_pending=False, updated_at=now)
            )
            await session.commit()
            started = result.rowcount == 1
            if started:
                team_logger.info("Task %s started by member %s", task_id, member_name)
            else:
                team_logger.debug(
                    "CAS start for task %s by %s did not apply (rowcount=%s): "
                    "missing / not pending / not owned by this member",
                    task_id,
                    member_name,
                    result.rowcount,
                )
            return started

    async def claim_task(
        self,
        task_id: str,
        member_name: str,
        *,
        to_status: TaskStatus = TaskStatus.IN_PROGRESS,
    ) -> bool:
        """Atomically claim a PENDING, unassigned task via a single CAS UPDATE.

        Shared persistence step for teammate self-claim (``to_status`` defaults
        to ``IN_PROGRESS``) and plan reservation (``TeamTaskManager.submit_plan``
        passes ``to_status=PLANNING``). Callers already validate existence,
        member, conflict, and the state transition with reads taken *outside*
        the write lock; this method is only the concurrency arbiter. Expressing
        the claim as one conditional ``UPDATE`` — ``WHERE assignee IS NULL AND
        status = pending`` (PENDING is the sole valid predecessor of both
        targets) — keeps the write-lock critical section to a single statement
        instead of the old SELECT-then-UPDATE, so the process-wide write lock is
        held for less time under contention. Only one racing caller can match
        the row, so exactly one wins.

        Args:
            task_id: Task to claim.
            member_name: Member taking ownership.
            to_status: Target condition — ``IN_PROGRESS`` for a build-mode
                claim, ``PLANNING`` to reserve for plan submission.

        Returns:
            True iff this call claimed the row (``rowcount == 1``); False
            when the task is missing, already assigned, not pending, or a
            concurrent claim won first.
        """
        team_task_model = _get_task_model()
        now = get_current_time()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.assignee.is_(None),
                    team_task_model.status == TaskStatus.PENDING.value,
                )
                .values(
                    status=to_status.value,
                    assignee=member_name,
                    # The claimant takes the task as it stands; the board it
                    # claimed from showed this revision (F_129).
                    observed_revision=team_task_model.revision,
                    updated_at=now,
                )
            )
            await session.commit()
            claimed = result.rowcount == 1
            if claimed:
                team_logger.info("Task %s claimed by member %s", task_id, member_name)
            else:
                team_logger.debug(
                    "CAS claim for task %s by %s did not apply (rowcount=%s): "
                    "missing / already assigned / not pending / lost the race",
                    task_id,
                    member_name,
                    result.rowcount,
                )
            return claimed

    async def reassign_task(self, task_id: str, from_assignee: str, to_assignee: str) -> bool:
        """Atomically hand an owned task from one member to another.

        Single conditional ``UPDATE`` — ``WHERE assignee = from_assignee AND
        status IN TASK_REASSIGNABLE_STATUSES`` — and the ``SET`` touches only
        the assignee, so **the status is preserved**: an executing task never
        bounces through PENDING (no spurious TASK_RELEASED, no claimable-pool
        window an idle teammate could race into), and an assigned-but-not-yet-
        started one stays exactly that. Mirrors ``claim_task``'s CAS
        discipline: existence / member validation is the caller's job outside
        the write lock; this method is only the concurrency arbiter.

        Returns:
            True iff the row was swapped (``rowcount == 1``); False when the
            task is missing, sits in a non-reassignable status, or is not
            held by ``from_assignee``.
        """
        team_task_model = _get_task_model()
        now = get_current_time()
        reassignable = [status.value for status in TASK_REASSIGNABLE_STATUSES]
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.assignee == from_assignee,
                    team_task_model.status.in_(reassignable),
                )
                # The completion text describes the former owner's delivery;
                # it is cleared atomically with the hand-over (F_119). So is a
                # pending resume: the new owner never suspended it (F_128).
                # The new owner's start handoff shows the current revision (F_129).
                .values(
                    assignee=to_assignee,
                    summary=None,
                    note=None,
                    resume_pending=False,
                    observed_revision=team_task_model.revision,
                    updated_at=now,
                )
            )
            await session.commit()
            swapped = result.rowcount == 1
            if swapped:
                team_logger.info("Task %s reassigned from %s to %s", task_id, from_assignee, to_assignee)
            else:
                team_logger.debug(
                    "CAS reassign for task %s (%s -> %s) did not apply (rowcount=%s)",
                    task_id,
                    from_assignee,
                    to_assignee,
                    result.rowcount,
                )
            return swapped

    async def redirect_working_task_to_pending(
        self,
        task_id: str,
        from_assignee: str,
        to_assignee: str,
    ) -> bool:
        """Hand a working task to a new owner as directed ``PENDING``.

        Used when the former owner is already gone (shutdown / departed): a
        status-preserving ``reassign`` would leave ``IN_PROGRESS`` on a member
        that never started the work, and a bare ``reset`` would open a
        claimable-pool window other idle teammates can race into. This CAS
        keeps an assignee the whole time (``to_assignee``) while bouncing the
        status to ``PENDING`` so the new owner's startup board survey can see
        it, and so others cannot ``claim`` it.

        Only ``IN_PROGRESS`` is accepted: the plan / verify gates bind an
        artifact to the current owner and stay non-reassignable.
        """
        team_task_model = _get_task_model()
        now = get_current_time()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.assignee == from_assignee,
                    team_task_model.status == TaskStatus.IN_PROGRESS.value,
                )
                .values(
                    status=TaskStatus.PENDING.value,
                    assignee=to_assignee,
                    summary=None,
                    note=None,
                    resume_pending=False,
                    observed_revision=team_task_model.revision,
                    updated_at=now,
                )
            )
            await session.commit()
            redirected = result.rowcount == 1
            if redirected:
                team_logger.info(
                    "Task %s redirected from %s to pending under %s",
                    task_id,
                    from_assignee,
                    to_assignee,
                )
            else:
                team_logger.debug(
                    "CAS redirect-to-pending for task %s (%s -> %s) did not apply (rowcount=%s)",
                    task_id,
                    from_assignee,
                    to_assignee,
                    result.rowcount,
                )
            return redirected

    async def reset_task(self, task_id: str) -> Optional[TeamTaskBase]:
        """Reset an in-flight task back to pending status and clear assignee.

        Accepts the three owned non-terminal conditions — ``PLANNING`` (plan
        gate), ``IN_PROGRESS`` (executing), and ``IN_REVIEW`` (verify gate);
        all are valid predecessors of PENDING.
        """
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                select(team_task_model)
                .where(team_task_model.task_id == task_id)
                .with_for_update()
            )
            task = result.scalar_one_or_none()
            if not task:
                team_logger.error("Task %s not found", task_id)
                return None

            if task.status not in _RESETTABLE_STATUSES:
                team_logger.error(
                    "Cannot reset task %s with status %s, only planning / in-progress / in-review tasks can be reset",
                    task_id,
                    task.status,
                )
                return None

            if not is_valid_transition(
                TaskStatus(task.status),
                TaskStatus.PENDING,
                TASK_TRANSITIONS,
            ):
                team_logger.error(
                    "Invalid state transition for task %s: %s -> %s",
                    task_id,
                    task.status,
                    TaskStatus.PENDING.value,
                )
                return None

            origin_task_status = task.status
            task.status = TaskStatus.PENDING.value
            task.assignee = None
            # The completion text belongs to the released owner's delivery (F_119).
            task.summary = None
            task.note = None
            # A reset task starts over; it is no longer a suspended owner's resume (F_128).
            task.resume_pending = False
            # Whoever starts it next is shown the current revision (F_129).
            task.observed_revision = task.revision
            task.updated_at = get_current_time()
            await session.commit()
            team_logger.info("Task %s reset from %s to PENDING", task_id, origin_task_status)

            return task

    async def submit_for_review(
        self,
        task_id: str,
        *,
        summary: str | None = None,
        note: str | None = None,
    ) -> TeamTaskBase | None:
        """Atomically move an IN_PROGRESS task to IN_REVIEW via a CAS UPDATE.

        The verify-gate entry: the author declared the work done and the task
        carries reviewers, so it enters review instead of completing. A plain
        status flip — dependencies are *not* resolved here (the task is not
        done until a reviewer passes it). The author (``assignee``) stays put.
        ``WHERE status='in_progress'`` makes IN_PROGRESS the sole predecessor.
        ``review_round`` is bumped in the same statement (F_62): opening a new
        round is atomic with the flip, so votes recorded against a superseded
        round can never be confused with the current one. ``summary`` /
        ``note`` overwrite the stored completion text only when given (F_119).

        Returns:
            The committed task row, or None if it was missing or not IN_PROGRESS.
        """
        team_task_model = _get_task_model()
        now = get_current_time()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.status == TaskStatus.IN_PROGRESS.value,
                )
                .values(
                    status=TaskStatus.IN_REVIEW.value,
                    review_round=team_task_model.review_round + 1,
                    updated_at=now,
                    **({"summary": summary} if summary is not None else {}),
                    **({"note": note} if note is not None else {}),
                )
            )
            if result.rowcount != 1:
                team_logger.debug(
                    "CAS submit-for-review for task %s did not apply (rowcount=%s): missing / not in_progress",
                    task_id,
                    result.rowcount,
                )
                return None
            row = await session.execute(select(team_task_model).where(team_task_model.task_id == task_id))
            submitted = row.scalar_one()
            await session.commit()
            team_logger.info("Task %s submitted for review", task_id)
            return submitted

    async def revise_task(self, task_id: str) -> bool:
        """Atomically move an IN_REVIEW task back to IN_PROGRESS (verify fail).

        The verify-gate rework edge: a reviewer failed the task, so it returns
        to execution for the (still-assigned) author to revise. Plain status
        flip; ``WHERE status='in_review'`` makes IN_REVIEW the sole predecessor.

        Returns:
            True iff the row moved to IN_PROGRESS (``rowcount == 1``); False when
            the task is missing or not IN_REVIEW.
        """
        team_task_model = _get_task_model()
        now = get_current_time()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.status == TaskStatus.IN_REVIEW.value,
                )
                .values(status=TaskStatus.IN_PROGRESS.value, updated_at=now)
            )
            await session.commit()
            revised = result.rowcount == 1
            if revised:
                team_logger.info("Task %s sent back for revision (IN_REVIEW -> IN_PROGRESS)", task_id)
            else:
                team_logger.debug(
                    "CAS revise for task %s did not apply (rowcount=%s): missing / not in_review",
                    task_id,
                    result.rowcount,
                )
            return revised

    async def set_reviewer(self, task_id: str, reviewer: Optional[str]) -> bool:
        """Set the ``reviewer`` column (JSON member-name list or NULL).

        Leader-driven reviewer (re)assignment via ``update_task``. Independent
        of status — reviewers can be attached while the task is still pending /
        in progress; the value is consulted only when the author completes.

        Returns:
            True iff the row exists and was updated; False when missing.
        """
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(team_task_model.task_id == task_id)
                .values(reviewer=reviewer)
            )
            await session.commit()
            return result.rowcount == 1

    async def set_max_review_rounds(self, task_id: str, max_review_rounds: Optional[int]) -> bool:
        """Set the per-task review-round ceiling (F_62; NULL means team default).

        Leader-driven via ``update_task``. Independent of status — the value
        is consulted by the scheduler's judge pass when a review round fails.

        Returns:
            True iff the row exists and was updated; False when missing.
        """
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(team_task_model.task_id == task_id)
                .values(max_review_rounds=max_review_rounds)
            )
            await session.commit()
            return result.rowcount == 1

    async def insert_review_vote(
        self,
        *,
        team_name: str,
        task_id: str,
        review_round: int,
        reviewer: str,
        decision: str,
        feedback: str | None = None,
    ) -> None:
        """Append one review-vote fact row (F_62).

        Append-only by design: a reviewer changing their mind inserts a new
        row and the tally takes each reviewer's latest row, so concurrent
        votes from different reviewers never contend on a shared row and the
        voting history stays auditable. No state validation here — the caller
        (``TeamTaskManager.verify_task``) guards status / reviewer membership
        outside the write lock.

        Keyword-only: four of the columns are strings, so naming them at the
        call site is what keeps a vote from being filed against the wrong task.
        """
        vote_model = _get_review_vote_model()
        async with self._sessions.write() as session:
            session.add(
                vote_model(
                    team_name=team_name,
                    task_id=task_id,
                    review_round=review_round,
                    reviewer=reviewer,
                    decision=decision,
                    feedback=feedback,
                    created_at=get_current_time(),
                )
            )
            await session.commit()
        team_logger.info(
            "Review vote recorded: task %s round %s reviewer %s decision %s",
            task_id,
            review_round,
            reviewer,
            decision,
        )

    async def get_review_votes(self, task_id: str, review_round: int) -> List[TeamTaskReviewVoteBase]:
        """Return all vote rows of one task's review round, oldest first.

        Ascending ``id`` order lets callers derive "latest vote per reviewer"
        with a simple dict overwrite pass. Rows of superseded rounds are
        never read — the round column partitions them out.
        """
        vote_model = _get_review_vote_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(vote_model)
                .where(
                    vote_model.task_id == task_id,
                    vote_model.review_round == review_round,
                )
                .order_by(vote_model.id.asc())
            )
            return list(result.scalars().all())

    async def approve_plan_task(self, task_id: str) -> Optional[TeamTaskBase]:
        """Approve a task plan for PLAN_MODE members (PLANNING -> IN_PROGRESS).

        "Plan approved" is exactly this ``PLANNING -> IN_PROGRESS`` edge — the
        task leaves the plan gate and starts executing.
        """
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                select(team_task_model)
                .where(team_task_model.task_id == task_id)
                .with_for_update()
            )
            task = result.scalar_one_or_none()
            if not task:
                team_logger.error("Task %s not found", task_id)
                return None

            if not is_valid_transition(
                TaskStatus(task.status),
                TaskStatus.IN_PROGRESS,
                TASK_TRANSITIONS,
            ):
                team_logger.error(
                    "Invalid state transition for task %s: %s -> %s",
                    task_id,
                    task.status,
                    TaskStatus.IN_PROGRESS.value,
                )
                return None

            task.status = TaskStatus.IN_PROGRESS.value
            task.updated_at = get_current_time()
            await session.commit()
            team_logger.info("Task %s plan approved (PLANNING -> IN_PROGRESS)", task_id)

            return task

    async def update_task_status(self, task_id: str, status: str) -> bool:
        """Update task status.

        Uses a conditional ``UPDATE ... WHERE task_id = ? AND status = ?``
        (CAS): the row is only moved if its current status matches the one
        we read, so a concurrent writer that flipped the status between our
        read and write causes ``rowcount == 0`` and we return ``False``
        instead of clobbering it (lost update). The transition validity is
        checked in Python first so an illegal transition still returns
        ``False`` without touching the row. ``is_valid_transition`` is a
        pure function over the status enum, so it is safe to run on the
        read-back status before the CAS.

        The initial SELECT is taken with ``FOR UPDATE`` so a concurrent
        ``update_task`` / ``update_task_status`` reading the same row
        serialises on the row lock rather than both reading the stale
        status and both paying the transition check (one then loses the
        CAS race and returns False — correct, but a spurious failure that
        the row lock avoids). Mirrors ``update_task``'s locked SELECT.
        On SQLite the dialect strips ``FOR UPDATE`` (the process-level
        write lock is the serialiser).
        """
        team_task_model = _get_task_model()
        task_dependency_model = _get_task_dependency_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                select(team_task_model)
                .where(team_task_model.task_id == task_id)
                .with_for_update()
            )
            task = result.scalar_one_or_none()
            if not task:
                team_logger.error("Task %s not found", task_id)
                return False

            if not is_valid_transition(
                TaskStatus(task.status),
                TaskStatus(status),
                TASK_TRANSITIONS,
            ):
                team_logger.error(
                    "Invalid state transition for task %s: %s -> %s",
                    task_id,
                    task.status,
                    status,
                )
                return False

            now = get_current_time()
            # CAS: only move the row if its status is still what we read.
            # A concurrent writer that flipped it between the SELECT above
            # and this UPDATE yields rowcount == 0 — treat as a lost race
            # rather than clobbering the new state.
            cas_result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.status == task.status,
                )
                .values(status=status, updated_at=now)
            )
            # ``(rowcount or 0)`` guards a backend that returns None for
            # rowcount (mirrors _refresh_status_in_session /
            # _terminate_task_in_session in this same batch): ``None == 0``
            # is False, so a None result would bypass the lost-race path and
            # read as "CAS applied", silently clobbering the concurrent write.
            if (cas_result.rowcount or 0) == 0:
                team_logger.warning(
                    "Task %s status changed concurrently; CAS update skipped",
                    task_id,
                )
                return False

            if status == TaskStatus.COMPLETED.value:
                team_logger.info("Task %s completed at %s", task_id, now)

                dep_update_result = await session.execute(
                    update(task_dependency_model)
                    .where(
                        task_dependency_model.depends_on_task_id == task_id,
                        task_dependency_model.resolved.is_(False),
                    )
                    .values(resolved=True)
                )
                resolved_count = dep_update_result.rowcount or 0
                if resolved_count > 0:
                    team_logger.info("Resolved %d dependencies for task %s", resolved_count, task_id)

            await session.commit()
            team_logger.info("Task %s status updated to %s", task_id, status)
            return True

    async def update_task(
        self,
        task_id: str,
        title: Optional[str] = None,
        content: Optional[str] = None,
        *,
        change_note: Optional[str] = None,
        changed_by: Optional[str] = None,
        parent_revision: Optional[int] = None,
    ) -> Optional[TeamTaskBase]:
        """Update a task's title / content, bumping its revision (F_129).

        A real change (title differs, or content differs from the current
        body) bumps ``revision`` in the same write, and appends
        ``change_note`` to ``change_notes`` against that revision. Before a
        long body is overwritten, the revision its assignee last saw is kept
        as a snapshot so a revision push can show a diff (D9); older
        snapshots are dropped. ``parent_revision`` re-aligns a subtask to its
        parent without touching its content (the subtask owner's confirm).

        Returns the post-write row — selected inside the same write
        transaction, so its ``status`` and ``revision`` are the committed
        state — or ``None`` when the task is missing or in-review locked.
        The row is not hydrated: ``content`` may still be a spill
        placeholder; use :meth:`get_task` to read the body.
        """
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                select(team_task_model)
                .where(team_task_model.task_id == task_id)
                .with_for_update()
            )
            task = result.scalar_one_or_none()
            if not task:
                team_logger.error("Task %s not found", task_id)
                return None

            # IN_REVIEW stays locked: a task submitted for verification is
            # frozen so the reviewer evaluates against stable content. PLANNING
            # and IN_PROGRESS are editable — the leader revises a live task and
            # its assignee learns of the new revision (F_129).
            if task.status == TaskStatus.IN_REVIEW.value:
                team_logger.error(
                    "Cannot update task %s because it is currently %s",
                    task_id,
                    task.status,
                )
                return None

            revised = False
            snapshot: Callable[[], None] | None = None
            if title is not None and task.title != title:
                task.title = title
                revised = True
            if content is not None:
                previous = self._deref_row(task) if self._is_placeholder(task.content) else task.content
                if previous != content:
                    snapshot = self._seen_revision_snapshot(task, previous, content)
                    # Spill overwrites the session file (task_id unchanged →
                    # same path). The DB row keeps the constant ``#file#`` on
                    # success; on IO failure ``_to_stored`` degrades to the raw
                    # text, which then must be persisted (design-v5 block B).
                    task.content = self._to_stored(task.team_name, content, task_id=task_id)
                    revised = True
            if revised:
                task.revision = (task.revision or 0) + 1
                if change_note:
                    notes = _load_change_notes(task.change_notes)
                    notes.append({"revision": task.revision, "note": change_note, "by": changed_by or ""})
                    task.change_notes = json.dumps(notes, ensure_ascii=False)
            realigned = parent_revision is not None and task.parent_revision != parent_revision
            if realigned:
                task.parent_revision = parent_revision

            if revised or realigned:
                await session.commit()
                team_logger.info("Task %s updated (revision %s)", task_id, task.revision)
            if snapshot is not None:
                await asyncio.to_thread(snapshot)

            return task

    def _seen_revision_snapshot(self, task: TeamTaskBase, previous: str, content: str) -> Callable[[], None] | None:
        """The file work that keeps the body the assignee last saw (F_129 / D9).

        Only the assignee's observed revision is a diff baseline, so only it
        is kept: it is written the first time it is about to be overwritten
        (when it is still the current body) and every older snapshot goes.
        Short bodies are not snapshotted. The work is returned rather than
        done, so the caller runs it off the event loop once the edit is
        committed; it reads only values captured here. IO failures only cost
        the diff.
        """
        file_store = self._file_store
        if not task.assignee or file_store is None:
            return None
        if max(len(previous), len(content)) < REVISION_DIFF_MIN_CHARS:
            return None
        session_id = self._session_id()
        if not session_id:
            return None
        from openjiuwen.agent_teams.team_workspace.session_file_store import KIND_TASK_REVISION, FileAddress

        team_name, task_id = task.team_name, task.task_id
        observed = task.observed_revision
        address = (
            FileAddress(
                team_name=team_name,
                session_id=session_id,
                kind=KIND_TASK_REVISION,
                object_id=task_id,
                revision=task.revision,
            )
            if observed == task.revision
            else None
        )

        def _write() -> None:
            try:
                if address is not None:
                    file_store.put(previous, address)
                file_store.remove_task_revisions(
                    team_name=team_name, session_id=session_id, task_id=task_id, below=observed
                )
            except (ValueError, OSError) as exc:
                team_logger.warning("revision snapshot of task %s failed: %s", task_id, exc)

        return _write

    async def get_revision_snapshot(self, team_name: str, task_id: str, revision: int) -> Optional[str]:
        """Return a task body snapshot at ``revision`` (F_129 / D9), ``None`` when absent."""
        session_id = self._session_id()
        file_store = self._file_store
        if file_store is None or not session_id:
            return None
        from openjiuwen.agent_teams.team_workspace.session_file_store import KIND_TASK_REVISION, FileAddress

        address = FileAddress(
            team_name=team_name,
            session_id=session_id,
            kind=KIND_TASK_REVISION,
            object_id=task_id,
            revision=revision,
        )
        try:
            return await asyncio.to_thread(file_store.get, address)
        except (ValueError, OSError):
            return None

    async def observe_revision(self, task_id: str, member_name: str, revision: int) -> bool:
        """Record that ``member_name``, the task's assignee, was shown ``revision`` (F_129).

        Monotonic (never moves back) and owner-bound: a delivery to someone
        who no longer holds the task records nothing.
        """
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                update(team_task_model)
                .where(
                    team_task_model.task_id == task_id,
                    team_task_model.assignee == member_name,
                    team_task_model.observed_revision < revision,
                )
                .values(observed_revision=revision)
            )
            await session.commit()
            return (result.rowcount or 0) == 1

    async def mutate_dependency_graph(
        self,
        team_name: str,
        *,
        new_tasks: Optional[List[NewTaskSpec]] = None,
        add_edges: Optional[List[tuple[str, str]]] = None,
        suspend_parent: Optional[tuple[str, str]] = None,
    ) -> GraphMutationResult:
        """Atomic dependency-graph mutation: insert nodes and/or edges.

        The body is a five-step pipeline kept inside one transaction;
        each step lives in a top-level helper. Business-rule rejections
        flow through ``_MutationFailure``, caught once at the bottom.

        ``suspend_parent`` is ``(task_id, owner)``: that ``IN_PROGRESS`` task
        is parked at ``BLOCKED`` in the same transaction, before its new
        edges are validated (member subtasks, F_128).

        When ``add_edges`` is non-empty, a ``SELECT ... FOR UPDATE`` on the
        ``team_info`` row serialises concurrent graph mutations on the same
        team (cycle-check / lock-ordering rationale documented at the lock
        site). This makes a present ``team_info`` row a hard precondition
        for adding edges: a missing team is rejected with
        ``_MutationFailure("Team ... not found")`` before any edge work,
        so no orphan edges are inserted.

        The whole write transaction is wrapped in ``retry_on_transient``
        because ``_apply_new_edges``'s endpoint FOR UPDATE can deadlock with
        a concurrent ``_terminate_task_in_session`` on the same endpoint set:
        the terminator locks an upstream task (CAS), then its downstream
        (refresh ``FOR UPDATE ... order_by(task_id)``), while
        ``_apply_new_edges`` locks its upstream ∪ downstream endpoints in
        one ``order_by(task_id)`` query. When the endpoint set contains both
        an upstream ``X`` and an existing downstream of ``X`` (a task that
        already depends on ``X``), and ``order_by`` ranks that downstream
        before ``X``, the two lock orders are opposite and the server backends
        abort one transaction with a deadlock error. Both PostgreSQL
        (``"deadlock detected"``) and MySQL (``"Deadlock found when trying to
        get lock"``) are now in ``_TRANSIENT_OPERATIONAL_MARKERS`` and are
        retried: the back-off lets the survivor commit and release its row
        locks, so the retried mutation acquires them cleanly. SQLite is
        unaffected — the process-level write lock serialises the two paths
        and never deadlocks. Business-rule rejections (``_MutationFailure``)
        and integrity errors are caught inside the op and returned, never
        surfaced to the retry layer. Transient ``OperationalError`` (contention
        / deadlock) is re-raised past the op's catch-all so
        ``retry_on_transient`` actually sees it; permanent
        ``OperationalError`` (disk I/O, no such table) is degraded to a
        ``fail`` result like the other non-transient branches.
        """
        new_tasks = list(new_tasks or [])
        add_edges = list(add_edges or [])
        if not new_tasks and not add_edges:
            return GraphMutationResult.success()

        # Spill task bodies before the write transaction — matches the message
        # DAO (create_message / create_direct_messages): synchronous file IO
        # must not hold the process-wide SQLite write lock. ``_to_stored``
        # writes the file and returns the ``#file#`` placeholder; on IO
        # failure (or no session / no file_store) it degrades to the raw
        # text, which then persists inline — read-back stays correct because
        # ``_hydrate_row`` only dereferences the placeholder. ``NewTaskSpec``
        # is frozen, so ``replace`` rebuilds it with the spilled content.
        if new_tasks:
            new_tasks = [
                replace(spec, content=self._to_stored(team_name, spec.content, task_id=spec.task_id))
                for spec in new_tasks
            ]

        async def _op() -> GraphMutationResult:
            async with self._sessions.write() as session:
                try:
                    now = get_current_time()
                    # Serialise all graph mutations on the same team by locking the
                    # team_info row. This prevents two concurrent
                    # mutate_dependency_graph calls from each reading a stale edge
                    # set, each passing the cycle check, and together forming a
                    # cycle. The dep SELECT itself is a plain SELECT (no FOR
                    # UPDATE): on an empty edge set a dep-row FOR UPDATE would
                    # acquire zero locks, and even on a non-empty set it would
                    # deadlock with _terminate_task_in_session (which locks task
                    # rows, then dep rows — the opposite order). The team_info
                    # row is a single short-lived lock and does not conflict with
                    # _terminate_task_in_session (which never locks team_info).
                    # Side effect: a present team_info row is a hard precondition
                    # for ANY graph mutation (new tasks or edges). The check runs
                    # whenever there is work to do — not only under ``add_edges``
                    # — so a new_tasks-only call against a missing team fails fast
                    # with _MutationFailure instead of staging rows that the
                    # commit-time FK would reject (or, on SQLite without FK
                    # enforcement, silently leave as orphans). New_tasks + edges
                    # for a missing team therefore rolls back together as one
                    # atomic unit, matching the caller's all-or-nothing contract.
                    if new_tasks or add_edges:
                        team_result = await session.execute(
                            select(Team).where(Team.team_name == team_name).with_for_update()
                        )
                        if team_result.scalar_one_or_none() is None:
                            raise _MutationFailure(f"Team {team_name} not found")
                    await _stage_new_tasks(session, team_name, new_tasks, now)
                    if suspend_parent is not None:
                        await _suspend_parent_in_session(session, *suspend_parent, now)
                    endpoint_tasks = await _load_endpoints_and_validate(session, add_edges)
                    new_edge_set = await _check_cycle_and_compute_new_edges(session, team_name, add_edges)
                    await _apply_new_edges(session, team_name, new_edge_set, endpoint_tasks)

                    affected_ids: set[str] = {spec.task_id for spec in new_tasks}
                    affected_ids.update(tid for tid, _ in new_edge_set)
                    refreshed = await _refresh_status_in_session(session, affected_ids, now)

                    await session.commit()

                    if new_tasks:
                        team_logger.info(
                            "Created %d task(s); added %d edge(s); refreshed %d task(s)",
                            len(new_tasks),
                            len(new_edge_set),
                            len(refreshed),
                        )
                    else:
                        team_logger.info(
                            "Added %d edge(s); refreshed %d task(s)",
                            len(new_edge_set),
                            len(refreshed),
                        )
                    return GraphMutationResult.success(refreshed_tasks=list(refreshed))

                except _MutationFailure as e:
                    await session.rollback()
                    return GraphMutationResult.fail(e.reason)
                except IntegrityError as e:
                    await session.rollback()
                    team_logger.error("mutate_dependency_graph integrity error: %s", e)
                    return GraphMutationResult.fail(f"Integrity error: {e}")
                except OperationalError as e:
                    # Transient contention / deadlock must escape to the
                    # ``retry_on_transient`` wrapper below so its back-off can
                    # let the survivor commit and release its row locks; the
                    # retried mutation then acquires them cleanly (issue #115
                    # review round 17). A permanent ``OperationalError`` (disk
                    # I/O, malformed image, no such table) is not transient —
                    # degrade to a ``fail`` result and keep the existing
                    # ``mutate_dependency_graph`` contract of never raising.
                    await session.rollback()
                    if _is_transient_db_error(e):
                        raise
                    team_logger.error("mutate_dependency_graph operational error: %s", e)
                    return GraphMutationResult.fail(f"Operational error: {e}")
                except Exception as e:
                    await session.rollback()
                    team_logger.error("mutate_dependency_graph unexpected error: %s", e)
                    return GraphMutationResult.fail(f"Unexpected error: {e}")

        return await retry_on_transient(_op, label=f"mutate_dependency_graph({team_name})")

    async def get_task_dependencies(self, task_id: str) -> List[TeamTaskDependencyBase]:
        """Get all dependencies for a task."""
        task_dependency_model = _get_task_dependency_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(task_dependency_model).where(task_dependency_model.task_id == task_id)
            )
            rows = result.scalars().all()
            return rows

    async def get_team_dependencies(self, team_name: str) -> List[TeamTaskDependencyBase]:
        """Get every dependency edge for a team in a single query.

        Batch counterpart to ``get_task_dependencies`` — lets callers that
        need dependencies for many tasks (e.g. ``list_tasks_with_deps``)
        fetch the whole edge set once and group in memory, instead of the
        N+1 pattern of one ``get_task_dependencies`` per task.
        """
        task_dependency_model = _get_task_dependency_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(task_dependency_model).where(task_dependency_model.team_name == team_name)
            )
            return result.scalars().all()

    async def get_unresolved_dependencies_count(self, task_id: str) -> int:
        """Get count of unresolved dependencies for a task."""
        task_dependency_model = _get_task_dependency_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(task_dependency_model).where(
                    task_dependency_model.task_id == task_id,
                    task_dependency_model.resolved.is_(False),
                )
            )
            return len(result.scalars().all())

    async def get_dependent_task_ids(self, depends_on_task_id: str) -> List[str]:
        """Return the ids of every task that depends on ``depends_on_task_id``.

        The downstream task id IS the ``task_id`` column of each dependency
        edge, so one ``SELECT task_id`` over the edge table answers this — the
        previous ``get_tasks_depending_on`` looped a per-edge task SELECT (an
        N+1 that also loaded whole task rows just to read their id). The sole
        caller (``get_task_detail``) only needs the ids for its ``blocks`` list.
        """
        task_dependency_model = _get_task_dependency_model()
        async with self._sessions.read() as session:
            result = await session.execute(
                select(task_dependency_model.task_id)
                .where(task_dependency_model.depends_on_task_id == depends_on_task_id)
                .distinct()
            )
            return [row[0] for row in result.all()]

    async def delete_task(self, task_id: str) -> bool:
        """Delete a task.

        Uses a single conditional ``DELETE ... WHERE task_id = ?`` and checks
        ``rowcount`` rather than a SELECT-then-``session.delete`` read-modify-
        write: the conditional DELETE is atomic at the row level on every
        backend, so a concurrent caller that already deleted (or moved) the
        row yields ``rowcount == 0`` and we return ``False`` instead of
        re-reading a stale row and re-issuing a delete.

        Before the DELETE, the ``team_info`` row is locked with
        ``SELECT ... FOR UPDATE`` so a concurrent ``mutate_dependency_graph``
        / ``_apply_new_edges`` — which also takes the team_info row lock
        before inserting a new edge — cannot slip a new edge in between our
        downstream SELECT and our DELETE. Without this lock, on PG/MySQL
        (where ``DbSessions.write()`` skips the process-level write lock)
        ``add_edges`` could read the upstream as PENDING, insert a new edge,
        then our DELETE cascades that edge away, and the new downstream is
        stranded in ``BLOCKED`` with no edge to refresh against. The
        team_info lock is chosen over a FOR UPDATE on the target task row
        because the latter would break the unified ascending-id lock
        ordering that ``_refresh_status_in_session`` uses (``order_by
        task_id``): locking an arbitrary-id target before locking the
        ordered downstream set can deadlock with a concurrent
        ``_refresh_status_in_session`` whose downstream set spans both.
        team_info is a single short-lived lock that
        ``_terminate_task_in_session`` never touches, so it adds no conflict
        with the task-row lock ordering. On SQLite the process-wide write
        lock already serialises the two, so the row lock is stripped by the
        dialect there.

        The dependency-edge table carries ``ondelete=CASCADE`` FKs on both
        ``task_id`` and ``depends_on_task_id``, so deleting the row removes
        its incoming and outgoing edges in the same statement. A downstream
        task that was ``BLOCKED`` solely by this task is not automatically
        refreshed, though — its status stays ``BLOCKED`` until
        ``_refresh_status_in_session`` runs. We capture the downstream ids
        before the delete (the edges are gone afterwards) and refresh them
        once the edges have been cascaded away, so a deleted dependency
        unblocks its dependents instead of stranding them in ``BLOCKED``
        forever (issue #115 review follow-up).
        """
        team_task_model = _get_task_model()
        task_dependency_model = _get_task_dependency_model()
        async with self._sessions.write() as session:
            # Read team_name (plain SELECT, no lock) to locate the
            # team_info row. The team_info FOR UPDATE that follows
            # serialises with add_edges; the plain read is safe because
            # the DELETE's rowcount check catches a concurrent delete
            # that removed the task between this read and the lock.
            probe = await session.execute(
                select(team_task_model.team_name).where(team_task_model.task_id == task_id)
            )
            team_name = probe.scalar_one_or_none()
            if team_name is None:
                team_logger.debug("Task %s not found for deletion", task_id)
                return False

            # Serialise with mutate_dependency_graph / _apply_new_edges,
            # which also FOR UPDATE team_info before inserting a new edge.
            await session.execute(
                select(Team).where(Team.team_name == team_name).with_for_update()
            )

            # Capture downstream ids before the FK cascade removes the
            # outgoing edges — after the delete we can no longer read them.
            # Safe because add_edges is blocked on the team_info lock.
            downstream_result = await session.execute(
                select(task_dependency_model.task_id)
                .where(task_dependency_model.depends_on_task_id == task_id)
                .distinct()
            )
            downstream_ids = {row[0] for row in downstream_result.all()}

            result = await session.execute(
                delete(team_task_model).where(team_task_model.task_id == task_id)
            )
            deleted = (result.rowcount or 0) == 1
            if not deleted:
                team_logger.debug("Task %s not found for deletion", task_id)
                return False

            if downstream_ids:
                refreshed = await _refresh_status_in_session(
                    session, downstream_ids, get_current_time()
                )
                if refreshed:
                    team_logger.info(
                        "Refreshed %d dependent task(s) after deleting %s",
                        len(refreshed),
                        task_id,
                    )
            await session.commit()
            team_logger.info("Task %s deleted", task_id)
            return True

    async def cancel_task(self, task_id: str) -> Optional[Dict]:
        """Cancel a task atomically and unblock dependent tasks.

        Wrapped in ``retry_on_transient`` so a deadlock between this path's
        ``_terminate_task_in_session`` (locks the target task CAS, then its
        downstream set ``order_by(task_id)`` for refresh) and a concurrent
        ``mutate_dependency_graph`` / ``_apply_new_edges`` (locks upstream ∪
        downstream endpoints ``order_by(task_id)`` in one query) is retried
        instead of bubbling: the server backend aborts the victim, the
        back-off lets the survivor commit and release its row locks, and the
        retried terminate acquires them cleanly. ``_terminate_task_in_session``
        is CAS-guarded (``status IN (terminable_predecessors)``) and idempotent
        across retries — a retry that follows a committed attempt matches zero
        rows and returns ``None``, so no events are double-fired. SQLite is
        unaffected: the process-level write lock serialises the two paths.
        """

        async def _op() -> Optional[Dict]:
            async with self._sessions.write() as session:
                now = get_current_time()
                outcome = await _terminate_task_in_session(
                    session,
                    task_id=task_id,
                    new_status=TaskStatus.CANCELLED,
                    now=now,
                )
                if outcome is None:
                    return None
                task, unblocked = outcome
                await session.commit()
                return {"task": task, "unblocked_tasks": unblocked}

        return await retry_on_transient(_op, label=f"cancel_task({task_id})")

    async def cancel_all_tasks(
        self,
        team_name: str,
        skip_assignees: Optional[set[str]] = None,
    ) -> Dict:
        """Cancel every active task for a team atomically."""
        team_task_model = _get_task_model()
        skip_assignees = skip_assignees or set()
        async with self._sessions.write() as session:
            skip_statuses = [
                TaskStatus.CANCELLED.value,
                TaskStatus.COMPLETED.value,
            ]
            result = await session.execute(
                select(team_task_model.task_id, team_task_model.assignee).where(
                    team_task_model.team_name == team_name,
                    ~team_task_model.status.in_(skip_statuses),
                )
            )
            candidates = [(row[0], row[1]) for row in result.all()]
            if not candidates:
                team_logger.info("No active tasks to cancel for team %s", team_name)
                return {"cancelled_tasks": [], "unblocked_tasks": []}

            now = get_current_time()
            cancelled_tasks: List[TeamTaskBase] = []
            unblocked_by_id: Dict[str, TeamTaskBase] = {}
            for task_id, assignee in candidates:
                if assignee in skip_assignees:
                    team_logger.debug(
                        "Skipping task %s: assignee '%s' in skip_assignees",
                        task_id,
                        assignee,
                    )
                    continue
                outcome = await _terminate_task_in_session(
                    session,
                    task_id=task_id,
                    new_status=TaskStatus.CANCELLED,
                    now=now,
                )
                if outcome is None:
                    continue
                cancelled, refreshed = outcome
                cancelled_tasks.append(cancelled)
                for t in refreshed:
                    unblocked_by_id[t.task_id] = t

            await session.commit()
            cancelled_ids = {t.task_id for t in cancelled_tasks}
            unblocked_tasks = [t for tid, t in unblocked_by_id.items() if tid not in cancelled_ids]
            team_logger.info(
                "Cancelled %d tasks for team %s; unblocked %d",
                len(cancelled_tasks),
                team_name,
                len(unblocked_tasks),
            )
            return {
                "cancelled_tasks": cancelled_tasks,
                "unblocked_tasks": unblocked_tasks,
            }

    async def complete_task(
        self,
        task_id: str,
        *,
        summary: str | None = None,
        note: str | None = None,
    ) -> Optional[Dict]:
        """Complete a task atomically and unblock dependent tasks.

        ``summary`` / ``note`` (the author's completion summary and detail,
        F_118 / F_119) land in the same transaction as the status flip, each
        only when given.

        Wrapped in ``retry_on_transient`` so a deadlock between this path's
        ``_terminate_task_in_session`` (locks the target task CAS, then its
        downstream set ``order_by(task_id)`` for refresh) and a concurrent
        ``mutate_dependency_graph`` / ``_apply_new_edges`` (locks upstream ∪
        downstream endpoints ``order_by(task_id)`` in one query) is retried
        instead of bubbling: the server backend aborts the victim, the
        back-off lets the survivor commit and release its row locks, and the
        retried terminate acquires them cleanly. ``_terminate_task_in_session``
        is CAS-guarded (``status IN (terminable_predecessors)``) and idempotent
        across retries — a retry that follows a committed attempt matches zero
        rows and returns ``None``, so no events are double-fired; ``summary``
        / ``note`` are closure values re-applied on each attempt, so they are
        not lost on retry. SQLite is unaffected: the process-level write lock
        serialises the two paths.
        """

        async def _op() -> Optional[Dict]:
            async with self._sessions.write() as session:
                now = get_current_time()
                outcome = await _terminate_task_in_session(
                    session,
                    task_id=task_id,
                    new_status=TaskStatus.COMPLETED,
                    now=now,
                )
                if outcome is None:
                    return None
                task, unblocked = outcome
                if summary is not None:
                    task.summary = summary
                if note is not None:
                    task.note = note
                if summary is not None or note is not None:
                    session.add(task)
                await session.commit()
                return {"task": task, "unblocked_tasks": unblocked}

        return await retry_on_transient(_op, label=f"complete_task({task_id})")

    async def _verify_and_fix_blocked_tasks(self, team_name: str) -> List[TeamTaskBase]:
        """Recovery sweep: re-evaluate every BLOCKED task in the team."""
        team_task_model = _get_task_model()
        async with self._sessions.write() as session:
            result = await session.execute(
                select(team_task_model.task_id).where(
                    team_task_model.team_name == team_name,
                    team_task_model.status == TaskStatus.BLOCKED.value,
                )
            )
            blocked_ids = [row[0] for row in result.all()]
            if not blocked_ids:
                return []

            now = get_current_time()
            refreshed = await _refresh_status_in_session(session, blocked_ids, now)
            await session.commit()
            return refreshed

    async def verify_and_fix_task_consistency(self, team_name: str) -> List[TeamTaskBase]:
        """Verify and fix task consistency for a team."""
        return await self._verify_and_fix_blocked_tasks(team_name)
