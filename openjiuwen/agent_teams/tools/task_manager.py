# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team Task Manager Module

This module provides task management functionality for agent teams.
"""

import asyncio
import csv
import json
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import re
from threading import RLock
import uuid
from typing import (
    Any,
    List,
    Optional,
)
import weakref

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.paths import team_home
from openjiuwen.agent_teams.schema.events import (
    EventMessage,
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
    DeliveryProgressEvent,
    DeliveryResultEvent,
    TeamTopic,
)
from openjiuwen.agent_teams.schema.status import (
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
from openjiuwen.agent_teams.delivery.models import (
    DeliveryOutcome,
    DeliveryRegistration,
    DeliveryStatus,
)
from openjiuwen.agent_teams.delivery.runtime import DeliveryHardeningService
from openjiuwen.agent_teams.delivery.store import DeliveryStore, DeliveryStoreError
from openjiuwen.agent_teams.skill.request_scope import (
    DELIBERATIVE_DELIVERY_SKILL,
    get_active_scope,
)
from openjiuwen.agent_teams.tools.database import (
    TeamDatabase,
    TeamTaskBase,
    TeamTaskDependencyBase,
)
from openjiuwen.agent_teams.tools.message_manager import TeamMessageManager
from openjiuwen.core.common.logging import team_logger


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_token(value: str, fallback: str = "item") -> str:
    normalized = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "").strip())
    normalized = normalized.strip("._-")
    return normalized[:96] or fallback


def _normalize_delivery_paths(
    values: list[str] | tuple[str, ...] | None,
) -> tuple[list[str], str | None]:
    """Normalize required deliverable paths; reject absolute / traversal."""
    normalized: list[str] = []
    for raw in values or []:
        text = str(raw or "").strip().replace("\\", "/")
        path = PurePosixPath(text)
        if not text or path.is_absolute() or ".." in path.parts:
            return [], f"'required_paths' contains an invalid relative path: {raw!r}"
        normalized.append(path.as_posix())
    if not normalized:
        return [], "'required_paths' must contain at least one relative path"
    return normalized, None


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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# Protected-delivery registrations are shared by every TeamTaskManager in this
# process that talks to the same database (leader + inprocess teammates), so
# the author's submit path and the reviewer's verdict path can find them
# without reading delivery records. A WeakKeyDictionary keeps ordinary teams
# cheap and lets a closed database release its entries.
_registry_lock = RLock()
_delivery_registrations: "weakref.WeakKeyDictionary[Any, dict[tuple[str, str, str], DeliveryRegistration]]" = (
    weakref.WeakKeyDictionary()
)
# ``request_token -> task_id`` for every request that already registered a
# final delivery task. Kept process-wide (keyed by database) rather than on one
# manager instance: leader / inprocess teammate managers may be different
# objects, but they must still agree that a request can register only once.
_delivery_request_tasks: "weakref.WeakKeyDictionary[Any, dict[str, str]]" = (
    weakref.WeakKeyDictionary()
)


def _register_delivery_task(db: Any, registration: DeliveryRegistration) -> None:
    with _registry_lock:
        table = _delivery_registrations.get(db)
        if table is None:
            table = {}
            _delivery_registrations[db] = table
        table[(registration.team_name, registration.session_id, registration.task_id)] = registration


def _register_delivery_request_task(db: Any, request_token: str, task_id: str) -> None:
    with _registry_lock:
        table = _delivery_request_tasks.get(db)
        if table is None:
            table = {}
            _delivery_request_tasks[db] = table
        table[str(request_token)] = str(task_id)


def _delivery_task_for_request(db: Any, request_token: str) -> str | None:
    with _registry_lock:
        table = _delivery_request_tasks.get(db)
        return table.get(str(request_token)) if table else None


def registered_delivery_task(db: Any, team: str, session: str, task_id: str) -> DeliveryRegistration | None:
    """Return the in-process registration for ``task_id`` (dict lookup only)."""
    with _registry_lock:
        table = _delivery_registrations.get(db)
        return table.get((team, session, task_id)) if table else None


def delivery_task_for_request(db: Any, request_token: str) -> str | None:
    """Return the final delivery task already registered by this request."""
    return _delivery_task_for_request(db, request_token)


def clear_delivery_registry(db: Any | None = None) -> None:
    """Drop process-local delivery registrations (test / teardown helper)."""
    with _registry_lock:
        if db is None:
            _delivery_registrations.clear()
            _delivery_request_tasks.clear()
        else:
            _delivery_registrations.pop(db, None)
            _delivery_request_tasks.pop(db, None)


def _submission_error(manifest, staging: Path, inherited=None) -> str:
    """Read only frozen data. Never run author code or record reviewer evidence."""
    if not manifest.safe:
        return "unsafe candidate"
    if manifest.missing_required or manifest.empty_required:
        return f"missing/empty: {manifest.missing_required + manifest.empty_required}"
    paths = {entry.relative_path for entry in manifest.files}
    for entry in manifest.files:
        if inherited and inherited.get(entry.relative_path) == entry.sha256:
            continue
        path = staging / "payload" / entry.relative_path
        try:
            if path.suffix.lower() in (".md", ".mdx"):
                # Only explicit file references to non-shipped working files.
                text = path.read_text(encoding="utf-8-sig", errors="replace")
                for match in re.finditer(
                    r"(?:`|\]\()((?:_deliberation|_modules|inputs)/[^`\n)]+\.\w+)(?:`|\))", text
                ):
                    if match[1] not in paths:
                        return f"{entry.relative_path}: reference to unpublished file {match[1]}"
            elif path.suffix.lower() == ".json":
                json.loads(path.read_text(encoding="utf-8-sig"))
            elif path.suffix.lower() == ".csv":
                with path.open(encoding="utf-8-sig", newline="") as stream:
                    rows = csv.reader(stream, strict=True)
                    width = len(next(rows, []))
                    for row in rows:
                        if row and len(row) != width:
                            return f"{entry.relative_path}:{rows.line_num} expected {width} columns, got {len(row)}"
        except (OSError, ValueError, csv.Error, RecursionError) as exc:
            return f"{entry.relative_path}: {exc}"
    return ""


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
                (F_62). ``verify_task`` selects its verdict policy by it.
        """
        self.db = db
        self.team_name = team_name
        self.member_name = member_name
        self.messager = messager
        self.plans_dir = Path(plans_dir) if plans_dir else team_home(team_name) / "team-workspace" / "plans"
        self.team_plan_id = _safe_token(team_plan_id or get_session_id() or team_name, "team_plan")
        self.leader_member_name = str(leader_member_name or "").strip()
        self._dispatch_mode = dispatch_mode
        # Delivery hardening is entirely lazy: no store root is resolved and
        # no directory exists until this manager actually registers a
        # protected final task.
        self._delivery_service: DeliveryHardeningService | None = None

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

    def _ensure_delivery_service(
        self,
        registration: DeliveryRegistration | None = None,
    ) -> DeliveryHardeningService:
        """Resolve the delivery service rooted at the registration's store."""
        if registration is not None:
            root = Path(registration.delivery_root)
        else:
            root = DeliveryStore.for_plans_dir(self.plans_dir).root
        if self._delivery_service is None or self._delivery_service.store.root != root:
            self._delivery_service = DeliveryHardeningService(DeliveryStore(root))
        return self._delivery_service

    def get_delivery_registration(self, task_id: str) -> DeliveryRegistration | None:
        """Return the protected-delivery registration for ``task_id``, if any."""
        session = get_session_id()
        record = registered_delivery_task(self.db, self.team_name, session, task_id)
        if record is not None and not self._matches_delivery(record, task_id):
            return None
        return record

    def _matches_delivery(self, record: DeliveryRegistration, task_id: str) -> bool:
        session = get_session_id()
        scope = get_active_scope(self.team_name, session)
        return (
            record.team_name == self.team_name and record.session_id == session
            and record.task_id == task_id
            and Path(record.delivery_root).resolve() == DeliveryStore.for_plans_dir(self.plans_dir).root.resolve()
            and (scope is None or record.request_token == scope.request_token)
        )

    async def restore_delivery_registration(self, task_id: str) -> DeliveryRegistration | None:
        """Restore a previously registered task before choosing the verdict path."""
        registration = self.get_delivery_registration(task_id)
        if registration is not None:
            return registration
        store = DeliveryStore.for_plans_dir(self.plans_dir)

        def read_existing() -> DeliveryRegistration | None:
            path = store.registration_path(task_id)
            try:
                path.stat()
            except FileNotFoundError:
                return None
            record = store.read_registration(task_id)
            if record is None or not self._matches_delivery(record, task_id):
                raise DeliveryStoreError(f"Invalid protected delivery registration for {task_id}")
            return record

        registration = await asyncio.to_thread(read_existing)
        if registration is not None:
            _register_delivery_task(self.db, registration)
            _register_delivery_request_task(self.db, registration.request_token, task_id)
        return registration

    def get_delivery_service(self, task_id: str) -> DeliveryHardeningService | None:
        """Return the service bound to a protected task (``None`` otherwise)."""
        registration = self.get_delivery_registration(task_id)
        if registration is None:
            return None
        return self._ensure_delivery_service(registration)

    async def register_delivery_task(
        self,
        task_id: str,
        *,
        decision_ref: str,
        output_root: str | Path,
        publish_target_dir: str | Path,
        required_paths: list[str] | tuple[str, ...],
        protected_paths: list[str] | tuple[str, ...] | None = None,
        input_digests: dict[str, str] | None = None,
        max_review_rounds: int = 2,
        preserve_draft: bool = False,
        inherit_from: str = "",
        deleted_paths: tuple[str, ...] = (),
        publish_scope: str = "all",
        extra_publish_paths: list[str] | tuple[str, ...] | None = None,
    ) -> TaskOpResult:
        """Bind one final delivery task to this explicit Skill request.

        Guards: the request must have selected ``deliberative-delivery`` and
        the ``skill_tool`` must have loaded it; one final task per request;
        the task must have a distinct author and reviewer; and no downstream
        task may depend on it (cancel releases dependents, so a protected
        terminal failure must not start downstream work).

        Only autonomous dispatch is supported: scheduled teams settle reviews
        through a separate vote/settlement path that is not hardened yet.
        """
        if self._dispatch_mode == "scheduled":
            return TaskOpResult.fail(
                "delivery hardening is only available for autonomous dispatch; "
                "scheduled review settlement is not integrated"
            )
        scope = get_active_scope(self.team_name, get_session_id())
        if scope is None or DELIBERATIVE_DELIVERY_SKILL not in scope.selected:
            return TaskOpResult.fail(
                f"{DELIBERATIVE_DELIVERY_SKILL} was not explicitly selected for this request; "
                "delivery hardening is unavailable"
            )
        evidence = scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL)
        if evidence is None or not str(evidence.get("digest") or ""):
            return TaskOpResult.fail(
                f"{DELIBERATIVE_DELIVERY_SKILL} was selected but not loaded by skill_tool; "
                "delivery hardening is unavailable"
            )
        if _delivery_task_for_request(self.db, scope.request_token) is not None:
            return TaskOpResult.fail(
                "this request already registered its final delivery task; "
                "at most one final delivery task is allowed per request"
            )

        if not str(decision_ref or "").strip():
            return TaskOpResult.fail("'decision_ref' is required")
        if not str(output_root or "").strip():
            return TaskOpResult.fail("'output_root' is required")
        if not str(publish_target_dir or "").strip():
            return TaskOpResult.fail("'publish_target_dir' is required")

        normalized_required, required_error = _normalize_delivery_paths(required_paths)
        if required_error:
            return TaskOpResult.fail(required_error)
        if publish_scope not in ("all", "declared_only"):
            return TaskOpResult.fail("'publish_scope' must be 'all' or 'declared_only'")
        normalized_extra: list[str] = []
        if extra_publish_paths:
            normalized_extra, extra_error = _normalize_delivery_paths(extra_publish_paths)
            if extra_error:
                return TaskOpResult.fail(extra_error.replace("'required_paths'", "'extra_publish_paths'"))
        normalized_protected = [str(item) for item in (protected_paths or []) if str(item).strip()]
        normalized_inputs = {
            str(key): str(value)
            for key, value in (input_digests or {}).items()
            if str(key).strip()
        }
        try:
            ceiling = int(max_review_rounds)
        except (TypeError, ValueError):
            return TaskOpResult.fail("'max_review_rounds' must be an integer >= 1")
        if ceiling < 1:
            return TaskOpResult.fail("'max_review_rounds' must be an integer >= 1")

        task = await self.get(task_id)
        if task is None:
            return TaskOpResult.fail(f"Task {task_id} not found")
        if registered_delivery_task(self.db, self.team_name, get_session_id(), task_id) is not None:
            return TaskOpResult.fail(f"Task {task_id} is already a protected delivery task")
        if task.status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value):
            return TaskOpResult.fail(
                f"Task {task_id} is already in terminal status '{task.status}'"
            )
        if not str(task.assignee or "").strip():
            return TaskOpResult.fail(
                f"Task {task_id} must be assigned to an author before delivery registration"
            )
        reviewers = task.reviewers()
        if not reviewers:
            return TaskOpResult.fail(
                f"Task {task_id} must have at least one reviewer before delivery registration"
            )
        if any(reviewer == task.assignee for reviewer in reviewers):
            return TaskOpResult.fail(
                f"Task {task_id} reviewer must be different from the author '{task.assignee}'"
            )

        dependents = await self.db.task.get_dependent_task_ids(task_id)
        if dependents:
            return TaskOpResult.fail(
                f"Task {task_id} cannot be a protected delivery task while downstream tasks "
                f"depend on it: {', '.join(sorted(dependents))}"
            )

        plan = {}
        validator_spec: dict[str, Any] = {}
        validator_version = 0
        if evidence.get("independent_review"):
            from openjiuwen.agent_teams.delivery.acceptance import (
                ACCEPTANCE_FORMAT_HINT, EVIDENCE_FORMAT_HINT,
                parse_plan,
                requires_independent_validator,
            )
            hint = EVIDENCE_FORMAT_HINT if evidence.get("evidence_review") else ACCEPTANCE_FORMAT_HINT
            if len(reviewers) != 1 or reviewers[0] not in scope.plans:
                return TaskOpResult.fail(
                    "Protected delivery is enabled for this request; do NOT bypass registration "
                    "or write directly to the project root. Assign one independent reviewer. "
                    f"Before registration they must send_message to Leader: {hint} "
                    "Then retry view_task."
                )
            plan = parse_plan(scope.plans[reviewers[0]])
            if evidence.get("evidence_review") and any(not isinstance(v, str) for v in plan.values()):
                return TaskOpResult.fail("Only text criteria may be frozen for evidence review")
        store = DeliveryStore.for_plans_dir(self.plans_dir)
        pending_validator = scope.validators.get(reviewers[0]) if reviewers else None
        needs_validator = evidence.get("independent_review") and not evidence.get("evidence_review")
        if needs_validator and not pending_validator and requires_independent_validator(normalized_required):
            return TaskOpResult.fail(
                "Protected delivery is enabled for this request; do NOT bypass registration "
                "or write directly to the project root. Structured/code deliverables "
                f"({', '.join(normalized_required)}) require an independent property validator "
                f"with positive/negative fixture selftest. Ask reviewer '{reviewers[0]}' to "
                f"resend {ACCEPTANCE_FORMAT_HINT} Then retry view_task."
            )
        if pending_validator:
            try:
                validator_spec = await asyncio.to_thread(
                    store.promote_validator_snapshot, pending_validator, task_id, 1
                )
                validator_version = 1
            except (OSError, DeliveryStoreError) as exc:
                return TaskOpResult.fail(f"Failed to freeze independent validator: {exc}")
        baseline_root, baseline_hashes = "", {}
        if inherit_from:
            from openjiuwen.agent_teams.delivery.incremental import baseline
            from uuid import uuid4
            if publish_scope != "declared_only":
                return TaskOpResult.fail("Incremental delivery requires declared_only")
            try:
                baseline_root, baseline_hashes = await asyncio.to_thread(
                    baseline, publish_target_dir, inherit_from, deleted_paths, normalized_required + normalized_extra
                )
                publish_target_dir = Path(publish_target_dir).resolve() / ("verified-" + uuid4().hex[:12])
            except (ValueError, RuntimeError, OSError) as exc:
                return TaskOpResult.fail(f"Invalid baseline: {exc}")
        elif deleted_paths:
            return TaskOpResult.fail("Explicit deletion requires inherit_from")
        delivery_root = str(store.root)
        registration = DeliveryRegistration(
            task_id=task_id,
            team_name=self.team_name,
            session_id=get_session_id(),
            request_token=scope.request_token,
            skill_name=DELIBERATIVE_DELIVERY_SKILL,
            skill_digest=str(evidence.get("digest")),
            skill_directory=str(evidence.get("skill_directory") or ""),
            decision_ref=str(decision_ref).strip(),
            output_root=str(output_root),
            publish_target_dir=str(publish_target_dir),
            delivery_root=delivery_root,
            required_paths=normalized_required,
            protected_paths=normalized_protected,
            input_digests=normalized_inputs,
            max_review_rounds=ceiling,
            assignee=str(task.assignee),
            reviewers=list(reviewers),
            acceptance_plan=plan,
            evidence_review=bool(evidence.get("evidence_review")),
            publish_scope=publish_scope,
            extra_publish_paths=normalized_extra,
            baseline_root=baseline_root,
            baseline_hashes=baseline_hashes,
            deleted_paths=list(deleted_paths),
            validator_spec=validator_spec,
            validator_version=validator_version,
            registered_at=_now_iso(),
        )
        service = self._ensure_delivery_service(registration)
        # Reserve across managers before the first persistence await. A losing
        # coroutine must not create a second receipt or overwrite the winner.
        with _registry_lock:
            owner = _delivery_task_for_request(self.db, scope.request_token)
            if owner is not None:
                return TaskOpResult.fail(f"Final delivery already reserved by {owner}")
            _register_delivery_request_task(self.db, scope.request_token, task_id)
        committed = False
        try:
            if store.registration_path(task_id).exists():
                existing = await service.read_registration(task_id)
                if existing is None or existing != registration.model_copy(
                    update={"registered_at": existing.registered_at}
                ):
                    return TaskOpResult.fail("Persisted registration differs; use a new delivery ID")
                registration = existing
            else:
                if plan and preserve_draft:
                    await service.freeze_initial_draft(registration)
                await service.register(registration)
            _register_delivery_task(self.db, registration)
            committed = True
        except (OSError, DeliveryStoreError) as exc:
            return TaskOpResult.fail(f"Task {task_id} delivery registration could not be persisted: {exc}")
        finally:
            if not committed:
                with _registry_lock:
                    if _delivery_task_for_request(self.db, scope.request_token) == task_id:
                        _delivery_request_tasks[self.db].pop(scope.request_token, None)
        await self.notify_delivery_progress(task_id)
        team_logger.info(
            "Task %s registered as a protected final delivery task (skill digest %s)",
            task_id,
            registration.skill_digest[:12],
        )
        return TaskOpResult.success(
            data={
                "task_id": task_id,
                "request_token": registration.request_token,
                "skill_digest": registration.skill_digest,
                "max_review_rounds": registration.max_review_rounds,
            }
        )

    async def _validate_task_owner(self, member_name: str) -> TaskOpResult:
        """Validate that a task owner exists and is not the team leader."""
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
        return TaskOpResult.success()

    async def add_graph(self, specs: list[TaskGraphSpec]) -> TaskGraphResult:
        """Create a batch of tasks and their dependency edges atomically.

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
        # Team row must exist before task inserts (FK on team_name). Without
        # this gate, create_task-before-build_team surfaces a raw sqlite
        # IntegrityError that pushes the Leader into a confusing recovery
        # loop (2026-12-07 research-insight session).
        team = await self.db.team.get_team(self.team_name)
        if team is None:
            return TaskGraphResult.fail(
                f"Team '{self.team_name}' is not built yet. "
                "Call build_team before create_task."
            )
        for spec in specs:
            for dependency in spec.depends_on:
                try:
                    protected = await self.restore_delivery_registration(dependency)
                except (OSError, DeliveryStoreError) as exc:
                    return TaskGraphResult.fail(str(exc))
                if protected is not None:
                    return TaskGraphResult.fail(
                        f"Task {spec.task_id or spec.title!r} cannot depend on protected "
                        f"delivery task {dependency!r}"
                    )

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
                )
            )
            edges.extend((task_id, dep_id) for dep_id in spec.depends_on)
            edges.extend((dependent_id, task_id) for dependent_id in spec.depended_by)

        mutation = await self.db.task.mutate_dependency_graph(
            team_name=self.team_name,
            new_tasks=new_tasks,
            add_edges=edges,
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
            await self._publish_task_created(node.task_id, status)
            task = TeamTaskBase(
                task_id=node.task_id,
                team_name=self.team_name,
                title=node.title,
                content=node.content,
                status=status,
                assignee=node.assignee,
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

    async def _publish_task_created(self, task_id: str, status: str) -> None:
        """Publish a task-created event; log-and-continue on failure."""
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    TaskCreatedEvent(
                        team_name=self.team_name,
                        task_id=task_id,
                        status=status,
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
        unresolved_by_task: dict[str, list[str]] = defaultdict(list)
        for dep in all_deps:
            if not dep.resolved:
                unresolved_by_task[dep.task_id].append(dep.depends_on_task_id)
        summaries = [
            TaskSummary(
                task_id=task.task_id,
                title=task.title,
                status=task.status,
                assignee=task.assignee,
                blocked_by=unresolved_by_task.get(task.task_id, []),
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

        return TaskDetail(
            task_id=task.task_id,
            title=task.title,
            content=task.content,
            status=task.status,
            assignee=task.assignee,
            reviewer=task.reviewers(),
            review_round=task.review_round,
            max_review_rounds=task.max_review_rounds,
            blocked_by=blocked_by,
            blocks=blocks,
            updated_at=task.updated_at,
        )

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

        owner_result = await self._validate_task_owner(assignee)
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

        try:
            protected_deps = [
                dep_id for dep_id in depends_on_ids
                if await self.restore_delivery_registration(dep_id) is not None
            ]
        except (OSError, DeliveryStoreError) as exc:
            return TaskOpResult.fail(str(exc))
        if protected_deps:
            return TaskOpResult.fail(
                f"Task {task_id} cannot depend on protected delivery task(s) "
                f"{', '.join(sorted(protected_deps))}; protected final delivery tasks may "
                "not release downstream work"
            )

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
        if not member:
            return TaskOpResult.fail(f"Member {member_name} not found in team {self.team_name}")
        if member.mode == MemberMode.PLAN_MODE.value:
            return TaskOpResult.fail(
                "PLAN_MODE members must call submit_plan first; "
                "leader approval moves the task from planning to in_progress"
            )

        # Idempotent re-claim: if the caller already owns this task, succeed silently.
        if task.assignee == member_name and task.status == TaskStatus.IN_PROGRESS.value:
            team_logger.debug(f"Task {task_id} already claimed by {member_name}; no-op")
            return TaskOpResult.success()
        if task.assignee == member_name and task.status == TaskStatus.PENDING.value:
            started = await self.db.task.start_task(task_id, member_name, to_status=TaskStatus.IN_PROGRESS)
            if not started:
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

        # Non-claimable states checked first, each with a message that says
        # WHY the task can't be claimed — a generic "already claimed" pushed
        # members holding stale snapshots into re-executing finished work
        # (2026-12-08 field sessions).
        if task.status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value):
            return TaskOpResult.fail(
                f"Task {task_id} is already {task.status} (by {task.assignee or 'unassigned'}); "
                f"nothing to claim"
            )
        if task.status == TaskStatus.IN_REVIEW.value:
            return TaskOpResult.fail(
                f"Task {task_id} is in review (submitted by {task.assignee or 'unassigned'}); "
                f"wait for the reviewer to pass or fail it"
            )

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

    async def complete(self, task_id: str) -> TaskOpResult:
        """Complete a task.

        Updates task status to 'completed' and unblocks dependent tasks.
        This operation is atomic to prevent race conditions.

        Args:
            task_id: Task identifier.

        Returns:
            ``TaskOpResult`` describing the outcome.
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

        # Terminal-and-review-state gate: completing an already-terminal or
        # in-review task is an idempotent no-op — return success without
        # re-publishing TASK_COMPLETED, re-firing unblock events, or
        # re-submitting for review. Re-announcing completed work wakes the
        # leader again for a round it doesn't need (2026-12-07/08). Reason
        # and noop data tell the model *why* nothing changed (symmetric
        # with the claim-path messaging).
        if task is not None and task.status in (
            TaskStatus.COMPLETED.value,
            TaskStatus.CANCELLED.value,
            TaskStatus.IN_REVIEW.value,
        ):
            if task.status == TaskStatus.IN_REVIEW.value:
                message = (
                    f"Task {task_id} is already in review; wait for the reviewer "
                    f"to pass or fail it — nothing to complete"
                )
            elif task.status == TaskStatus.CANCELLED.value:
                # A cancelled protected delivery must never acknowledge a new submission.
                try:
                    registration = await self.restore_delivery_registration(task_id)
                except (OSError, DeliveryStoreError) as exc:
                    return TaskOpResult.fail(str(exc))
                if registration is not None:
                    return TaskOpResult.fail(f"Protected delivery {task_id} is cancelled; cannot resubmit")
                message = f"Task {task_id} is already cancelled; nothing to complete"
            else:
                message = f"Task {task_id} is already completed; nothing to complete"
            return TaskOpResult(
                ok=True,
                reason=message,
                data={"noop": True, "status": task.status, "message": message},
            )

        # Verify gate: when the task carries reviewers, "done" means "ready for
        # review" — route IN_PROGRESS -> IN_REVIEW instead of completing. The
        # member's mental model is unchanged ("I finished"); whether it enters
        # review is driven by the task's reviewer list, not the member.
        gated = await self.db.task.get_task(task_id)
        if gated and str(gated.title).startswith("[FINAL]") and not gated.reviewers():
            scope = get_active_scope(self.team_name, get_session_id())
            if (scope and scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL)) or self.get_delivery_registration(task_id):
                return TaskOpResult.fail("Final delivery requires independent review")
        if gated and str(gated.title).startswith("[FINAL]") and not self.get_delivery_registration(task_id):
            scope = get_active_scope(self.team_name, get_session_id())
            if scope and scope.loaded_skill(DELIBERATIVE_DELIVERY_SKILL):
                try:
                    restored = await self.restore_delivery_registration(task_id)
                except (OSError, DeliveryStoreError) as exc:
                    return TaskOpResult.fail(str(exc))
                if restored is None:
                    return TaskOpResult.fail(
                        "Delivery pending. Leader must retry update_task with reviewer before submission."
                    )
        if gated is not None and gated.reviewers():
            return await self._submit_for_review(gated)

        # No plan-mode-specific gate is needed: the transition table forbids
        # PLANNING -> COMPLETED, so a plan-mode member cannot complete a task
        # that has not been approved (PLANNING -> IN_PROGRESS). Completion is
        # uniformly valid only from IN_PROGRESS.

        # Complete task atomically - this handles state validation, dependency resolution,
        # and unblocking dependent tasks in a single transaction to prevent race conditions
        result = await self.db.task.complete_task(task_id)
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

        await self._publish_task_event(
            TaskCompletedEvent(
                team_name=self.team_name,
                task_id=task_id,
                member_name=completed_task.assignee,
            ),
            error_label=f"Task completed event for {task_id}",
        )
        if member.mode == MemberMode.PLAN_MODE.value:
            plan_index = self._read_task_plan_index(task_id)
            latest_plan_id = str(plan_index.get("latest_plan_id") or "")
            self._write_task_plan_index(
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
        return TaskOpResult.success()

    async def _submit_for_review(self, task) -> TaskOpResult:
        """Route a completed-by-author task into the verify gate (IN_REVIEW).

        Called from ``complete`` when the task carries reviewers. Plain
        IN_PROGRESS -> IN_REVIEW flip (no dependency resolution — the task is
        not done yet); the author stays assigned. Publishes
        ``TASK_SUBMITTED_FOR_REVIEW`` carrying the reviewer list for the
        framework to dispatch/notify.
        """
        try:
            registration = await self.restore_delivery_registration(task.task_id)
        except (OSError, DeliveryStoreError) as exc:
            return TaskOpResult.fail(str(exc))
        if registration is not None:
            return await self._submit_delivery_for_review(task, registration)

        submitted = await self.db.task.submit_for_review(task.task_id)
        if not submitted:
            return TaskOpResult.fail(
                f"Task {task.task_id} cannot be submitted for review from status "
                f"'{task.status}' (must be in_progress)"
            )
        team_logger.info("Task %s submitted for review", task.task_id)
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

    async def approve_delivery_files(self, task_id: str, paths: list[str], token: str) -> TaskOpResult:
        """Approve additive paths before first review without changing frozen criteria."""
        if not self.member_name or self.member_name != await self._resolve_leader_member_name():
            return TaskOpResult.fail("Only the team leader can approve files")
        reg = self.get_delivery_registration(task_id)
        wrong_request = not reg or not token
        if wrong_request or reg.request_token != token or reg.publish_scope != "declared_only":
            return TaskOpResult.fail("No matching protected delivery")
        if not isinstance(paths, list) or not all(isinstance(x, str) for x in paths):
            return TaskOpResult.fail("Expected a list of file paths")
        names, error = _normalize_delivery_paths(paths)
        if error or "." in names:
            return TaskOpResult.fail(error or "Expected relative file paths")
        service = self._ensure_delivery_service(reg)
        async with service.task_lock(task_id):
            task = await self.get(task_id)
            current = await service.read_registration(task_id)
            missing_context = not current or current.request_token != token or not task
            if missing_context or task.review_round or task.status != TaskStatus.IN_PROGRESS.value:
                return TaskOpResult.fail("Files must be approved before the first review")
            if set(names).intersection(current.deleted_paths):
                return TaskOpResult.fail("Cannot add a path marked for deletion")
            approved = sorted(set(current.extra_publish_paths).union(names) - set(current.required_paths))
            updated = current.model_copy(update={"extra_publish_paths": approved})
            await service.register(updated)
            _register_delivery_task(self.db, updated)
            return TaskOpResult.success(data={"approved": names})

    async def _submit_delivery_for_review(
        self,
        task,
        registration: DeliveryRegistration,
    ) -> TaskOpResult:
        """Freeze the candidate, open the review round, then persist it.

        Ordering matters: the freeze is pure (staging only) and a failure
        leaves the task IN_PROGRESS; the native CAS opens the round; only then
        is the staging snapshot atomically renamed into ``candidates/``. A CAS
        loss (duplicate submit / concurrent author) leaves the staging
        directory unreferenced and does not touch task state.
        """
        service = self._ensure_delivery_service(registration)
        async with service.task_lock(task.task_id):
            latest = await service.read_registration(task.task_id)
            if latest and latest.request_token == registration.request_token:
                registration = latest
            next_round = int(task.review_round or 0) + 1
            if next_round > int(registration.max_review_rounds):
                return TaskOpResult.fail(
                    f"Task {task.task_id} reached its delivery review-round ceiling "
                    f"({registration.max_review_rounds}); a new review round cannot be opened"
                )
            try:
                manifest, staging = await service.freeze_to_staging(
                    registration, next_round
                )
            except Exception as exc:
                team_logger.error(
                    "Failed to freeze delivery candidate for task %s: %s", task.task_id, exc
                )
                return TaskOpResult.fail(
                    f"Task {task.task_id} delivery candidate could not be frozen: {exc}"
                )

            notice = ""
            if manifest.ignored_staging_files:
                ignored = manifest.ignored_staging_files
                notice = f"未列入交付清单，已过滤 {len(ignored)} 件：{ignored[:30]!r}"
            if str(task.title).startswith("[FINAL]"):
                issue = await asyncio.to_thread(_submission_error, manifest, staging, registration.baseline_hashes)
                if notice and not registration.baseline_root:
                    project = Path(registration.publish_target_dir)
                    originals = [name for name in manifest.ignored_staging_files if (project / name).is_file()]
                    if originals:
                        issue = (f"{notice}。其中原项目已有文件：{originals[:30]!r}。"
                                 "必要文件请 Leader 通过 [APPROVE_FILES] 明确批准，"
                                 "其余移出暂存区。")
                if issue:
                    await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
                    return TaskOpResult.fail(f"Preflight failed (review round unchanged): {issue}")

            submitted = await self.db.task.submit_for_review(task.task_id)
            if not submitted:
                # This freeze lost the CAS race. Its staging snapshot carries
                # this round's manifest but was never referenced by the task
                # database; leaving it behind would confuse crash recovery.
                await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
                return TaskOpResult.fail(
                    f"Task {task.task_id} cannot be submitted for review from status "
                    f"'{task.status}' (must be in_progress)"
                )

            current = await self.db.task.get_task(task.task_id)
            actual_round = int(current.review_round) if current else next_round
            if actual_round != manifest.review_round:
                manifest = manifest.model_copy(update={"review_round": actual_round})
            try:
                await service.persist_candidate(manifest, staging)
            except (OSError, DeliveryStoreError) as exc:
                team_logger.error(
                    "Task %s entered review but its candidate could not be persisted: %s",
                    task.task_id,
                    exc,
                )
                return TaskOpResult.fail(
                    f"Task {task.task_id} entered review but delivery candidate "
                    f"persistence failed: {exc}"
                )

            team_logger.info(
                "Task %s submitted for review with frozen candidate r%s (%s)",
                task.task_id,
                actual_round,
                manifest.candidate_digest[:12],
            )
            await self.notify_delivery_progress(task.task_id)
            await self._publish_task_event(
                TaskSubmittedForReviewEvent(
                    team_name=self.team_name,
                    task_id=task.task_id,
                    member_name=task.assignee,
                    reviewer=task.reviewers(),
                ),
                error_label=f"Task submitted-for-review event for {task.task_id}",
            )
            return TaskOpResult.success(
                data={
                    "review_round": actual_round,
                    "candidate_digest": manifest.candidate_digest,
                    "safe": manifest.safe,
                    "missing_required": list(manifest.missing_required),
                    "filter_notice": notice,
                }
            )

    async def verify_task(
        self,
        task_id: str,
        decision: str,
        feedback: str = "",
        *,
        candidate_digest: str | None = None,
        review_round: int | None = None,
    ) -> TaskOpResult:
        """Reviewer verdict on a task in the verify gate (reviewer only).

        Protected delivery tasks (registered after an explicit
        ``deliberative-delivery`` load) take the hardening path; every other
        task calls the native implementation unchanged. ``candidate_digest``
        and ``review_round`` are optional stale-verdict guards: a verdict for
        a superseded candidate or round is rejected.
        """
        try:
            registration = await self.restore_delivery_registration(task_id)
        except (OSError, DeliveryStoreError) as exc:
            return TaskOpResult.fail(str(exc))
        if registration is not None:
            return await self._verify_delivery_task(
                registration,
                decision,
                feedback,
                candidate_digest=candidate_digest,
                review_round=review_round,
            )
        return await self._verify_task_native(task_id, decision, feedback)

    async def _verify_task_native(
        self,
        task_id: str,
        decision: str,
        feedback: str = "",
    ) -> TaskOpResult:
        """Native reviewer verdict (byte-for-byte behavior of the base path).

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
        if normalized not in ("pass", "fail"):
            return TaskOpResult.fail(f"verify_task decision must be 'pass' or 'fail', got '{decision}'")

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

    async def get_review_tally(self, task) -> dict[str, Any]:
        """Snapshot the current-round vote tally of one IN_REVIEW task.

        Latest vote per reviewer wins; votes from members no longer on the
        task's reviewer list are ignored. Feedback strings of the effective
        ``fail`` votes are collected for the rework message. Shared by the
        vote-recording path (event snapshot) and the scheduler's judge pass.
        """
        votes = await self.db.task.get_review_votes(task.task_id, task.review_round)
        reviewers = task.reviewers()
        latest_decision: dict[str, str] = {}
        latest_feedback: dict[str, str] = {}
        for vote in votes:
            if vote.reviewer not in reviewers:
                continue
            latest_decision[vote.reviewer] = vote.decision
            latest_feedback[vote.reviewer] = vote.feedback or ""
        fail_feedback = {
            reviewer: latest_feedback[reviewer]
            for reviewer, verdict in latest_decision.items()
            if verdict == "fail" and latest_feedback[reviewer]
        }
        pass_count = sum(1 for verdict in latest_decision.values() if verdict == "pass")
        return {
            "task_id": task.task_id,
            "review_round": task.review_round,
            "pass_count": pass_count,
            "fail_count": len(latest_decision) - pass_count,
            "reviewer_count": len(reviewers),
            "voted": sorted(latest_decision),
            "fail_feedback": fail_feedback,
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

    async def _verify_pass(self, task, *, emit_drained: bool = True) -> TaskOpResult:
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
        await self._publish_task_event(
            TaskVerifiedEvent(
                team_name=self.team_name,
                task_id=task.task_id,
                member_name=completed_task.assignee,
            ),
            error_label=f"Task verified event for {task.task_id}",
        )
        await self._handle_unblocked_tasks(unblocked_tasks)
        if emit_drained:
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

    async def _verify_delivery_task(
        self,
        registration: DeliveryRegistration,
        decision: str,
        feedback: str,
        *,
        candidate_digest: str | None,
        review_round: int | None,
    ) -> TaskOpResult:
        """Hardened verdict path for a registered final delivery task."""
        normalized = decision.strip().lower()
        if normalized not in ("pass", "fail"):
            return TaskOpResult.fail(
                f"verify_task decision must be 'pass' or 'fail', got '{decision}'"
            )

        task = await self.get(registration.task_id)
        if not task:
            return TaskOpResult.fail(f"Task {registration.task_id} not found")
        if task.status != TaskStatus.IN_REVIEW.value:
            return TaskOpResult.fail(
                f"Task {task.task_id} is not under review (status '{task.status}'); "
                "nothing to verify"
            )
        reviewers = task.reviewers()
        if self.member_name not in reviewers:
            return TaskOpResult.fail(
                f"{self.member_name} is not a reviewer of task {task.task_id}; cannot verify it"
            )
        if self.member_name == task.assignee:
            return TaskOpResult.fail(
                f"{self.member_name} cannot verify their own task {task.task_id}"
            )

        service = self._ensure_delivery_service(registration)
        async with service.task_lock(task.task_id):
            manifest = await service.current_manifest(task.task_id, int(task.review_round))
            if manifest is None:
                # A submit that won the review-round CAS but died before the
                # atomic rename leaves a complete staging snapshot behind.
                manifest = await service.recover_staged_candidate(
                    task.task_id, int(task.review_round)
                )
            if manifest is None:
                return TaskOpResult.fail(
                    f"Task {task.task_id} has no frozen candidate for review round "
                    f"{task.review_round}; the verdict cannot be applied"
                )
            if review_round is not None and int(review_round) != int(task.review_round):
                return TaskOpResult.fail(
                    f"Stale verdict: task {task.task_id} is in review round "
                    f"{task.review_round}, not round {review_round}"
                )
            if candidate_digest is not None and str(candidate_digest) != manifest.candidate_digest:
                return TaskOpResult.fail(
                    f"Stale verdict: candidate {str(candidate_digest)[:12]} is not the "
                    f"current candidate {manifest.candidate_digest[:12]}"
                )

            if registration.acceptance_plan:
                from openjiuwen.agent_teams.delivery.acceptance import (
                    evidence_version, parse_evidence, parse_findings,
                )
                if self.member_name not in registration.reviewers:
                    return TaskOpResult.fail("Reviewer does not own the frozen plan")
                try:
                    if registration.evidence_review:
                        findings = parse_evidence(registration, manifest, feedback, normalized)
                        token = evidence_version(registration, manifest)
                        prior = await asyncio.to_thread(service.store.read_findings, manifest, self.member_name)
                        previous = prior.get("checks", {}) if prior.get("version") == token else {}
                        for key, value in previous.items():
                            if value.startswith("METHOD ") and findings[key].startswith("PASS "):
                                if value.partition("|")[0][7:].strip() == findings[key].partition("|")[0][5:].strip():
                                    return TaskOpResult.fail(f"{key}: use an independent replacement method")
                        await asyncio.to_thread(
                            service.store.save_findings, manifest, self.member_name, findings,
                            evidence_version=token,
                        )
                        await self.notify_delivery_progress(task.task_id)
                        if normalized == "fail" and not any(v.startswith("FAIL ") for v in findings.values()):
                            category = ("environment_unavailable" if any(
                                v.startswith("ENV ") for v in findings.values()
                            ) else "method_unavailable")
                            if not any(v.startswith(("METHOD ", "ENV ")) for v in previous.values()):
                                return TaskOpResult.success(data={
                                    "retry_review": category, "review_round": manifest.review_round,
                                })
                            return await self._finish_unverified(
                                task, registration, manifest, service, feedback, category
                            )
                    else:
                        findings = parse_findings(registration.acceptance_plan, manifest, feedback, normalized)
                        await asyncio.to_thread(service.store.save_findings, manifest, self.member_name, findings)
                except (ValueError, OSError, RecursionError) as exc:
                    return TaskOpResult.fail(f"Independent review incomplete: {exc}")

            if normalized == "pass":
                return await self._delivery_verify_pass(task, registration, manifest, service, feedback)
            return await self._delivery_verify_fail(
                task, registration, manifest, service, feedback,
                findings if registration.acceptance_plan else {},
            )

    async def _delivery_verify_pass(
        self,
        task,
        registration: DeliveryRegistration,
        manifest,
        service: DeliveryHardeningService,
        feedback: str = "",
    ) -> TaskOpResult:
        """Publish a verified candidate, then complete the task natively."""
        blockers = await service.pass_blockers(
            registration, manifest, reviewer=self.member_name
        )
        if blockers:
            return TaskOpResult.fail(
                f"Task {task.task_id} delivery pass refused: " + "; ".join(blockers)
            )

        already = await service.already_published(task.task_id, manifest.candidate_digest)
        if already is not None:
            # A duplicate / late verdict for an already published candidate
            # must never trigger a second publish.
            published_paths = list(already.published_paths)
        else:
            publish_result = await service.publish(registration, manifest)
            if not publish_result.ok:
                return TaskOpResult.fail(
                    f"Task {task.task_id} delivery publish refused: {publish_result.reason}"
                )
            published_paths = list(publish_result.published_paths)

        result = await self._verify_pass(task, emit_drained=False)
        if not result.ok:
            return result

        manifest_summary = service.store.format_publish_manifest(
            manifest,
            published_paths,
            validator_version=registration.validator_version,
        )
        is_p1 = bool(feedback and feedback.strip().startswith("[P1]"))
        outcome_detail = (
            feedback.strip()
            if is_p1
            else f"candidate published after verified acceptance checks | {manifest_summary}"
        )
        outcome = DeliveryOutcome(
            task_id=task.task_id,
            status=DeliveryStatus.PUBLISHED.value,
            review_round=manifest.review_round,
            candidate_digest=manifest.candidate_digest,
            detail=outcome_detail,
            published_paths=published_paths,
            validator_version=registration.validator_version,
            validator_erratum_used=registration.validator_erratum_used,
            validator_erratum_reason=str(
                (registration.validator_spec or {}).get("erratum_reason") or ""
            ),
            publish_manifest=manifest_summary,
            created_at=_now_iso(),
        )
        try:
            await service.write_outcome(outcome)
        except OSError as exc:
            team_logger.error(
                "Task %s published but its delivery outcome could not be written: %s",
                task.task_id,
                exc,
            )
        await self._publish_delivery_result(
            task_id=task.task_id,
            outcome=DeliveryStatus.PUBLISHED.value,
            review_round=manifest.review_round,
            candidate_digest=manifest.candidate_digest,
            safe_candidate_path=str(
                service.store.candidate_dir(
                    task.task_id,
                    manifest.review_round,
                    manifest.candidate_digest,
                )
            ),
            published_paths=published_paths,
            missing_required=list(manifest.missing_required),
            blocking_reasons=list(manifest.blocking_reasons()),
            detail=outcome.detail,
        )
        await self._maybe_publish_task_list_drained()
        return result

    async def _delivery_verify_fail(
        self,
        task,
        registration: DeliveryRegistration,
        manifest,
        service: DeliveryHardeningService,
        feedback: str,
        findings: dict[str, str],
    ) -> TaskOpResult:
        """Allow a targeted second repair only on explicit reviewer request."""
        review_round = int(task.review_round or 0)
        ceiling = max(1, int(registration.max_review_rounds or 1))

        local_patch = (feedback or "").strip().startswith("[PATCH] ")
        if str(task.title).startswith("[FINAL]") and review_round == 2 and not local_patch:
            ceiling = min(ceiling, 2)
        repeated = await asyncio.to_thread(
            service.store.repeated_failed_checks,
            task.task_id,
            review_round,
            self.member_name,
        )
        effective_feedback = feedback or ""
        if repeated:
            escalation = (
                f"[ESCALATION: REPEATED_CHECK_FAILURE] Check IDs failed consecutively across rounds: "
                f"{', '.join(repeated)}. Leader should inspect disputed evidence and "
                "issue [RULING] if validator is over-strict."
            )
            effective_feedback = f"{effective_feedback}\n{escalation}".strip()

        if review_round < ceiling:
            result = await self._verify_fail(task, effective_feedback)
            if result.ok:
                try:
                    await service.write_rework_baseline(manifest)
                    next_round = review_round + 1
                    if next_round > int(registration.active_staging_round or 1):
                        updated_reg = registration.model_copy(
                            update={"active_staging_round": next_round}
                        )
                        await service.register(updated_reg)
                        _register_delivery_task(self.db, updated_reg)
                    blockers = await service.pass_blockers(registration, manifest)
                    await service.write_outcome(
                        DeliveryOutcome(
                            task_id=task.task_id,
                            status=DeliveryStatus.NEEDS_REWORK.value,
                            review_round=review_round,
                            candidate_digest=manifest.candidate_digest,
                            detail=effective_feedback or "rework requested",
                            repair_checks={
                                k: v[:240]
                                for k, v in findings.items()
                                if v.startswith("FAIL [REPAIR] ")
                                or (registration.evidence_review and v.startswith("FAIL "))
                            },
                            repair_contract_version=registration.contract_version,
                            validator_version=registration.validator_version,
                            blocking_reasons=blockers,
                            created_at=_now_iso(),
                        )
                    )
                    await self.notify_delivery_progress(task.task_id)
                except OSError as exc:
                    team_logger.error(
                        "Task %s rework baseline could not be recorded: %s",
                        task.task_id,
                        exc,
                    )
            return result

        return await self._finish_unverified(task, registration, manifest, service, feedback)

    async def finish_unavailable_audit(self, verification, feedback: str):
        """Only an authorized current verdict may end a review after the sandbox retry."""
        from openjiuwen.agent_teams.delivery.acceptance import parse_evidence

        task_id = verification.task_id
        service = self.get_delivery_service(task_id)
        async with service.task_lock(task_id):
            reg = self.get_delivery_registration(task_id)
            task = await self.get(task_id)
            invalid_registration = not reg or not reg.evidence_review or reg != verification.registration
            invalid_review = invalid_registration or not task or task.status != TaskStatus.IN_REVIEW.value
            unauthorized = invalid_review or self.member_name not in reg.reviewers
            if unauthorized or self.member_name not in task.reviewers() or task.assignee == self.member_name:
                return TaskOpResult.fail("Inactive or unauthorized review")
            current = await service.current_manifest(task_id, int(task.review_round))
            if (not current or current.review_round != verification.manifest.review_round
                    or current.candidate_digest != verification.manifest.candidate_digest):
                return TaskOpResult.fail("Stale candidate")
            try:
                parse_evidence(reg, current, feedback, "pass")
            except (ValueError, RecursionError) as exc:
                return TaskOpResult.fail(str(exc))
            return await self._finish_unverified(
                task, reg, current, service, "Verification sandbox unavailable after retry",
                "environment_unavailable",
            )

    async def _finish_unverified(self, task, registration, manifest, service, feedback, category=""):
        """Preserve without publication. An unavailable test is not a writer failure."""
        review_round = manifest.review_round
        preserved_manifest = manifest
        preserved_path: str | None = None
        found = await service.preserve_latest_safe_candidate(
            task.task_id, label="delivery"
        )
        if found is not None:
            preserved_manifest, path = found
            preserved_path = str(path)

        checks = await service.load_checks(
            task.task_id,
            preserved_manifest.review_round,
            preserved_manifest.candidate_digest,
        )
        eligible_reviewers = {
            str(name) for name in registration.reviewers if str(name).strip()
        }
        eligible_reviewers.discard(str(registration.assignee or ""))
        has_valid_check = any(
            check.successful and check.reviewer in eligible_reviewers
            for check in checks
        )
        if not manifest.safe:
            status_value = DeliveryStatus.REJECTED_UNSAFE.value
            failure_category = "artifact_defective"
        elif category:
            status_value = DeliveryStatus.UNVERIFIED_PRESERVED.value
            failure_category = category
        elif has_valid_check:
            status_value = DeliveryStatus.PARTIAL_PRESERVED.value
            failure_category = "budget_exhausted"
        else:
            status_value = DeliveryStatus.UNVERIFIED_PRESERVED.value
            failure_category = "validator_fault"

        blockers = await service.pass_blockers(registration, manifest)
        if category:
            blockers.append(category)
        try:
            await service.write_outcome(
                DeliveryOutcome(
                    task_id=task.task_id,
                    status=status_value,
                    review_round=review_round,
                    candidate_digest=manifest.candidate_digest,
                    detail=feedback or "delivery review round ceiling reached",
                    preserved_path=preserved_path,
                    blocking_reasons=blockers,
                    failure_category=failure_category,
                    created_at=_now_iso(),
                )
            )
        except OSError as exc:
            team_logger.error(
                "Task %s delivery outcome could not be written: %s", task.task_id, exc
            )

        cancelled = await self.db.task.cancel_task(task.task_id)
        if cancelled is None:
            return TaskOpResult.fail(
                f"Task {task.task_id} could not be cancelled after its delivery "
                "review-round ceiling was reached"
            )
        cancelled_task = cancelled.get("task") or task
        unblocked_tasks = cancelled.get("unblocked_tasks") or []
        await self._publish_task_event(
            TaskCancelledEvent(
                team_name=self.team_name,
                task_id=task.task_id,
                member_name=getattr(cancelled_task, "assignee", task.assignee),
            ),
            error_label=f"Task cancelled event for protected delivery {task.task_id}",
        )
        await self._handle_unblocked_tasks(unblocked_tasks)
        await self._publish_delivery_result(
            task_id=task.task_id,
            outcome=status_value,
            review_round=review_round,
            candidate_digest=manifest.candidate_digest,
            safe_candidate_path=preserved_path
            or (
                str(
                    service.store.candidate_dir(
                        task.task_id,
                        manifest.review_round,
                        manifest.candidate_digest,
                    )
                )
                if manifest.safe
                else None
            ),
            published_paths=[],
            missing_required=list(manifest.missing_required),
            blocking_reasons=blockers,
            detail=feedback or "delivery review round ceiling reached",
        )
        await self._maybe_publish_task_list_drained()
        team_logger.info(
            "Task %s delivery terminated as %s after review round %s",
            task.task_id,
            status_value,
            review_round,
        )
        return TaskOpResult.success(
            data={
                "outcome": status_value,
                "candidate_digest": manifest.candidate_digest,
                "preserved_path": preserved_path,
            }
        )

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
    def _resolve_submitted_plan_path(plan_path: str) -> Path:
        raw_path = str(plan_path or "").strip()
        if not raw_path:
            raise ValueError("submit_plan requires plan_path")

        submitted_path = Path(raw_path).expanduser()
        if not submitted_path.is_absolute():
            try:
                from openjiuwen.core.sys_operation.cwd import get_cwd

                base_dir = Path(get_cwd()).expanduser()
            except Exception:
                base_dir = Path.cwd()
            submitted_path = base_dir / submitted_path
        submitted_path = submitted_path.resolve()
        if not submitted_path.is_file():
            raise FileNotFoundError(f"submit_plan plan_path does not exist or is not a file: {submitted_path}")
        return submitted_path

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
        task_record = {**current, **update}
        tasks[task_id] = task_record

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

    async def submit_plan(
        self,
        task_id: str,
        plan_path: str,
        plan_id: str | None = None,
        tool_call_id: str = "",
    ) -> dict[str, Any]:
        """Snapshot a member execution plan file and reserve the task as PLANNING."""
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
        # PENDING (first submission, reserved into PLANNING below), PLANNING
        # (re-submit after a reject, stays PLANNING), and IN_PROGRESS (scheduled
        # owner submits a plan against an already-started task without
        # re-claiming) are the states a member plan can be recorded from.
        if task.status not in (
            TaskStatus.PENDING.value,
            TaskStatus.PLANNING.value,
            TaskStatus.IN_PROGRESS.value,
        ):
            return {
                "success": False,
                "task_id": task_id,
                "status": task.status,
                "message": f"Task {task_id} cannot accept a member plan from status '{task.status}'",
            }

        plan_id = _safe_token(plan_id or self._new_plan_id(), "plan")
        if self._read_plan_index(plan_id):
            return {
                "success": False,
                "task_id": task_id,
                "plan_id": plan_id,
                "message": f"Plan ID {plan_id} already exists; use a new plan_id",
            }
        try:
            submitted_plan_path = self._resolve_submitted_plan_path(plan_path)
        except (FileNotFoundError, ValueError) as exc:
            return {
                "success": False,
                "task_id": task_id,
                "plan_id": plan_id,
                "message": str(exc),
            }

        if task.status == TaskStatus.PENDING.value:
            # A PENDING task with no owner is reserved into the plan gate
            # (PENDING -> PLANNING) by the first submission. Scheduled tasks
            # never reach here as PENDING with a free assignee.
            claimed = await self.db.task.claim_task(task_id, member_name, to_status=TaskStatus.PLANNING)
            if not claimed:
                return {"success": False, "task_id": task_id, "message": "Failed to reserve task for planning"}
            active_status = TaskStatus.PLANNING.value
        elif task.assignee != member_name:
            return {
                "success": False,
                "task_id": task_id,
                "message": f"Task {task_id} is assigned to {task.assignee}, not {member_name}",
            }
        else:
            # Already owned by this member: PLANNING (re-plan after reject) or
            # IN_PROGRESS (scheduled). Planning records against it without a
            # status change.
            active_status = task.status

        member_plan_path = self._task_plan_path(task_id, plan_id)
        member_plan_path.parent.mkdir(parents=True, exist_ok=True)
        if submitted_plan_path != member_plan_path.resolve():
            shutil.copyfile(submitted_plan_path, member_plan_path)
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
            self._write_task_plan_index(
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
        """Cancel a task and notify any tasks unblocked as a side effect.

        Args:
            task_id: Task identifier.

        Returns:
            The cancelled task, or ``None`` if the task is missing or
            the transition is invalid.
        """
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
        await self._maybe_publish_task_list_drained()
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

    async def notify_delivery_progress(self, task_id: str) -> None:
        """Announce a durable delivery change without exposing internal paths."""
        await self._publish_task_event(
            DeliveryProgressEvent(team_name=self.team_name, task_id=task_id),
            error_label=f"Delivery progress for {task_id}",
        )

    async def _publish_delivery_result(
        self,
        *,
        task_id: str,
        outcome: str,
        review_round: int,
        candidate_digest: str,
        safe_candidate_path: str | None,
        published_paths: list[str],
        missing_required: list[str],
        blocking_reasons: list[str],
        detail: str,
    ) -> None:
        """Publish the terminal delivery result for a protected task.

        Only the delivery verdict paths call this; an ordinary task can never
        reach it, so the native event stream stays unchanged.
        """
        await self._publish_task_event(
            DeliveryResultEvent(
                team_name=self.team_name,
                task_id=task_id,
                outcome=outcome,
                review_round=int(review_round),
                candidate_digest=str(candidate_digest),
                safe_candidate_path=safe_candidate_path,
                published_paths=list(published_paths),
                missing_required=list(missing_required),
                blocking_reasons=list(blocking_reasons),
                detail=str(detail or ""),
            ),
            error_label=f"Delivery result event for {task_id}",
        )

    async def _start_human_assigned_task_if_ready(self, task: TeamTaskBase) -> bool:
        """Start a ready task already assigned to a live human member."""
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
        """Handle tasks whose dependencies were just satisfied."""
        for task in unblocked_tasks:
            await self._start_human_assigned_task_if_ready(task)
        await self._publish_unblocked_events(unblocked_tasks)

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

    async def list_tasks(self, status: Optional[str] = None) -> List[TeamTaskBase]:
        """List all tasks for the team

        Args:
            status: Optional status filter

        Returns:
            List of TeamTask objects

        Example:
            # Get all pending tasks
            pending_tasks = task_manager.list_tasks(status="pending")

            # Get all tasks
            all_tasks = task_manager.list_tasks()
        """
        return await self.db.task.get_team_tasks(self.team_name, status)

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
    ) -> TaskOpResult:
        """Update task title / content.

        Publishes ``TASK_UPDATED`` on success. Does not bump the task's
        ``updated_at`` column — that timestamp tracks status transitions
        only.

        Args:
            task_id: Task identifier.
            title: Optional new title.
            content: Optional new content.

        Returns:
            ``TaskOpResult`` describing the outcome.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        success = await self.db.task.update_task(task_id, title=title, content=content)
        if not success:
            return TaskOpResult.fail(
                f"Task {task_id} cannot be edited while in status '{task.status}'; "
                f"content updates are allowed on pending / blocked / planning / in-progress tasks "
                f"(in-review tasks are locked)"
            )

        team_logger.info(f"Task {task_id} updated")

        # A claimed task stays claimed on edit; carry the assignee so its
        # dispatcher tells it to re-read the revised content (on_task_updated)
        # instead of the old reset-to-pending + cancel_member.
        try:
            await self.messager.publish(
                topic_id=TeamTopic.TASK.build(get_session_id(), self.team_name),
                message=EventMessage.from_event(
                    TaskUpdatedEvent(team_name=self.team_name, task_id=task_id, member_name=task.assignee)
                ),
            )
            team_logger.debug(f"Task updated event published: {task_id}")
        except Exception as e:
            team_logger.error(f"Failed to publish task updated event for {task_id}: {e}")

        return TaskOpResult.success()

    async def set_reviewer(self, task_id: str, reviewer_names: list[str]) -> TaskOpResult:
        """Set a task's verify-gate reviewers (Leader only).

        Persists the reviewer member-name list (empty clears the gate). Caller
        (the tool boundary) validates that reviewers are real members and none
        is the task's author. Independent of status — reviewers may be attached
        before or during execution; the list is consulted at completion time.

        Args:
            task_id: Task to (re)assign reviewers on.
            reviewer_names: Reviewer member names; empty list clears reviewers.

        Returns:
            ``TaskOpResult`` describing the outcome.
        """
        task = await self.get(task_id)
        if not task:
            return TaskOpResult.fail(f"Task {task_id} not found")

        if self.get_delivery_registration(task_id) or str(task.title).startswith("[FINAL]"):
            try:
                bound = await self.restore_delivery_registration(task_id)
            except (OSError, DeliveryStoreError) as exc:
                return TaskOpResult.fail(str(exc))
            if bound and set(reviewer_names) != set(bound.reviewers):
                return TaskOpResult.fail("Registered delivery reviewers cannot be removed or replaced")
        reviewer_json = json.dumps(list(reviewer_names)) if reviewer_names else None
        ok = await self.db.task.set_reviewer(task_id, reviewer_json)
        if not ok:
            return TaskOpResult.fail(f"Task {task_id} reviewer could not be set")
        team_logger.info("Task %s reviewers set to %s", task_id, reviewer_names or "[]")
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
        # gate and must get approval before executing.
        member = await self.db.member.get_member(member_name, self.team_name)
        entry_status = (
            TaskStatus.PLANNING
            if member is not None and member.mode == MemberMode.PLAN_MODE.value
            else TaskStatus.IN_PROGRESS
        )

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
            return TaskOpResult.fail(
                f"Task {task_id} cannot be started from status '{task.status}' "
                f"(only a pending task assigned to {member_name} can start)"
            )

        await self._publish_task_event(
            TaskStartedEvent(
                team_name=self.team_name,
                task_id=task_id,
                member_name=member_name,
            ),
            error_label=f"Task started event for {task_id}",
        )
        return TaskOpResult.success()

    async def reassign(self, task_id: str, new_assignee: str) -> TaskOpResult:
        """Hand an in-progress task from its current owner to another member.

        Atomic assignee swap — the task stays IN_PROGRESS throughout and never
        bounces through PENDING, so no spurious ``TASK_RELEASED`` wakes idle
        teammates and there is no claimable-pool window to race into. Fires
        exactly two targeted events: ``TASK_REVOKED`` tells the former owner
        to steer off the now-foreign task, ``TASK_CLAIMED`` tells the new
        owner to pick it up. The former owner's other claims and in-flight
        round stay intact — this touches only the one task.

        The new member is validated *before* the swap so a bad target never
        disturbs the task.

        Args:
            task_id: Task to reassign (must be IN_PROGRESS).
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

        swapped = await self.db.task.reassign_task(task_id, old_assignee, new_assignee)
        if not swapped:
            return TaskOpResult.fail(
                f"Task {task_id} could not be reassigned; it is no longer claimed by {old_assignee}"
            )

        await self._publish_task_event(
            TaskRevokedEvent(team_name=self.team_name, task_id=task_id, member_name=old_assignee),
            error_label=f"Task revoked event for {task_id} (from {old_assignee})",
        )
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

        if not approved:
            self._write_task_plan_index(
                task_id,
                {**approval, "tool_call_id": tool_call_id, "updated_at": _now_iso()},
            )
            await self._publish_task_event(
                TaskPlanResponseEvent(
                    team_name=self.team_name,
                    task_id=task_id,
                    member_name=existing.assignee,
                    approved=False,
                    status=existing.status,
                    plan_id=plan_id,
                    feedback=feedback,
                    tool_call_id=tool_call_id,
                ),
                error_label=f"Task plan response event for {task_id}",
            )
            team_logger.info("Task %s plan rejected; task remains %s", task_id, existing.status)
            return TaskOpResult.success()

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
                member_name=task.assignee,
                approved=True,
                status=TaskStatus.IN_PROGRESS.value,
                plan_id=plan_id,
                feedback=feedback,
                tool_call_id=tool_call_id,
            ),
            error_label=f"Task plan response event for {task_id}",
        )
        team_logger.info(f"Task {task_id} approved successfully")
        return TaskOpResult.success()
