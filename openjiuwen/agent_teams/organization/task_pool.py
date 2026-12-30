# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DB-backed organization task pool."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import case, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from openjiuwen.agent_teams.context import get_session_id
from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.organization.db import (
    OrgStorage,
    PostgresOrgDbContext,
    json_dumps,
    json_loads,
    organization_cleanup_session,
    organization_session,
    resolve_org_storage,
)
from openjiuwen.agent_teams.organization.events import (
    BaseOrgEvent,
    OrgEventMessage,
    OrgLeaderMessageEvent,
    OrgSummaryTaskCreatedEvent,
    OrgTaskClaimedEvent,
    OrgTaskCompletedEvent,
    OrgTaskCreatedEvent,
    OrgTaskDelegatedEvent,
    OrgTaskDescriptionRevisedEvent,
    OrgTaskDescriptionRevisionRequestedEvent,
    OrgTaskFailedEvent,
    OrgTaskReviewedEvent,
    OrgTaskReviewRequestedEvent,
    OrgTopic,
)
from openjiuwen.agent_teams.organization.message_service import OrgMessageService
from openjiuwen.agent_teams.organization.placements import DISSOLVING, filter_ready_leaders, reserve_placement
from openjiuwen.agent_teams.organization.schema import (
    ORG_TASK_LEGACY_STATUS_FAILURE_CODES,
    ORG_TASK_REPAIRS_TASK_ID_KEY,
    ORG_TASK_RETRY_COUNT_KEY,
    ORG_TASK_RETRY_LIMIT_KEY,
    ORG_TASK_TERMINAL_STATUS_VALUES,
    OrganizationSpec,
    OrgAssignment,
    OrgAssignmentType,
    OrgCreatorType,
    OrgInfoRecord,
    OrgLeaderHandle,
    OrgLeaderMessageReceiptRecord,
    OrgLeaderMessageRecord,
    OrgLeaderRecord,
    OrgSummaryExecutionRecord,
    OrgSummaryExecutionStatus,
    OrgSummaryTeamRecord,
    OrgSummaryTeamStatus,
    OrgTask,
    OrgTaskAggregationConfig,
    OrgTaskAggregationMode,
    OrgTaskCreator,
    OrgTaskEventRecord,
    OrgTaskFailureCode,
    OrgTaskOutputContext,
    OrgTaskOutputSpec,
    OrgTaskRecord,
    OrgTaskReview,
    OrgTaskReviewRecord,
    OrgTaskReviewStatus,
    OrgTaskSource,
    OrgTaskSourceRecord,
    OrgTaskStatus,
    OrgTeamPlacement,
    OrgTeamPlacementRecord,
    OrgTeamPlacementSource,
    OrgTeamPlacementState,
    OrgUnclaimedPhase,
    OrgUnclaimedTaskPolicy,
    OrgUnclaimedTaskState,
    default_root_aggregation,
)
from openjiuwen.agent_teams.schema.events import EventMessage
from openjiuwen.agent_teams.tools.database import TeamDatabase
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.core.common.logging import team_logger

logger = team_logger

_FAILABLE_TASK_STATUSES = frozenset(
    {
        OrgTaskStatus.CLAIMED.value,
        OrgTaskStatus.DELEGATED.value,
        OrgTaskStatus.IN_PROGRESS.value,
    }
)

# Rejected / needs-revision children may be superseded by an accepted repair sibling.
_SUPERSEDEABLE_REVIEW_STATUSES = frozenset(
    {
        OrgTaskReviewStatus.REJECTED.value,
        OrgTaskReviewStatus.NEEDS_REVISION.value,
    }
)


def _normalize_parent_task_id(value: str | None) -> str | None:
    """Treat omitted / blank parent_task_id as NULL (LLMs often pass \"\" for roots)."""
    return str(value or "").strip() or None


def _is_root_task_row(row: Any) -> bool:
    """True when a task has no parent (NULL or legacy blank), including summary siblings."""
    return _normalize_parent_task_id(getattr(row, "parent_task_id", None)) is None


def _is_normal_root_task_row(row: Any) -> bool:
    """True for a decomposable root (excludes organization.summary sibling tasks)."""
    return _is_root_task_row(row) and getattr(row, "task_type", None) != "organization.summary"


def _sql_is_root_parent():
    """SQL match for root rows: parent IS NULL or legacy empty string."""
    return or_(
        col(OrgTaskRecord.parent_task_id).is_(None),
        col(OrgTaskRecord.parent_task_id) == "",
    )


def _heal_blank_parent_task_id(row: OrgTaskRecord) -> bool:
    """Rewrite legacy blank parent_task_id to NULL. Returns True when the row mutated."""
    if row.parent_task_id is None:
        return False
    if _normalize_parent_task_id(row.parent_task_id) is not None:
        return False
    row.parent_task_id = None
    return True


def _is_accepted_task(status: str, review: Any) -> bool:
    return (
        status == OrgTaskStatus.COMPLETED.value
        and review is not None
        and str(review.review_status) == OrgTaskReviewStatus.ACCEPTED.value
    )


def _has_aggregation_source_output(task: OrgTaskRecord) -> bool:
    """Return whether a child task persisted content that its parent can aggregate."""
    if isinstance(task.output_abstract, str) and task.output_abstract.strip():
        return True
    context = _json_loads(task.output_context_json, {})
    if not isinstance(context, dict):
        return False
    return any(
        isinstance(context.get(field), str) and context[field].strip() for field in ("description", "result_uri")
    )


def _is_supersedable_task(status: str, review: Any) -> bool:
    """FAILED, or COMPLETED with REJECTED/NEEDS_REVISION — repairable / abandonable terminal."""
    if status == OrgTaskStatus.FAILED.value:
        return True
    return (
        status == OrgTaskStatus.COMPLETED.value
        and review is not None
        and str(review.review_status) in _SUPERSEDEABLE_REVIEW_STATUSES
    )


@dataclass
class OrgTaskOpResult:
    ok: bool
    task: OrgTask | None = None
    reason: str = ""
    data: dict[str, Any] | None = None


# Local aliases keep call sites stable while sharing helpers with message_service.
_json_dumps = json_dumps
_json_loads = json_loads


def _repairs_target_id(metadata_json: str | None) -> str | None:
    target = _json_loads(metadata_json, {}).get(ORG_TASK_REPAIRS_TASK_ID_KEY)
    if isinstance(target, str) and target.strip():
        return target.strip()
    return None


class OrgTaskManager:
    """Process-local manager for tasks persisted in the organization store."""

    def __init__(
        self,
        *,
        db: TeamDatabase | None = None,
        organization_id: str,
        messager: Messager | None = None,
        session_id: str | None = None,
        db_context: OrgStorage | None = None,
    ) -> None:
        self.db = db
        self.organization_id = organization_id
        self.messager = messager
        self.session_id = session_id
        self.db_context = resolve_org_storage(db, db_context)

    async def initialize(self) -> None:
        await self.db_context.initialize()

    def _read(self):
        return organization_session(self.db_context, self.organization_id, self.session_id)

    def _write(self, *, create: bool = False):
        return organization_session(self.db_context, self.organization_id, self.session_id, write=True, create=create)

    async def ensure_organization(
        self,
        *,
        display_name: str | None = None,
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
        unclaimed_task_policy: OrgUnclaimedTaskPolicy | None = None,
        owner_node_id: str | None = None,
    ) -> OrganizationSpec:
        await self.initialize()
        now = get_current_time()
        async with self._write(create=True) as session:
            row = await session.get(OrgInfoRecord, self.organization_id)
            if row is None:
                row = OrgInfoRecord(
                    organization_id=self.organization_id,
                    session_id=self.session_id if isinstance(self.db_context, PostgresOrgDbContext) else None,
                    display_name=display_name,
                    description=description,
                    metadata_json=_json_dumps(metadata or {}),
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                if isinstance(self.db_context, PostgresOrgDbContext):
                    existing = _json_loads(row.metadata_json, {})
                    if existing.get(DISSOLVING):
                        raise ValueError("organization membership is being detached")
                    # A different node may have claimed the organization since the runtime's preflight read.
                    owner = existing.get("owner_team_id")
                    if owner and metadata is not None:
                        if metadata.get("owner_team_id", owner) != owner:
                            raise ValueError(f"organization already belongs to team: {owner}")
                        identity = {k: existing[k] for k in ("owner_team_id", "owner_leader_id") if k in existing}
                        metadata = {**identity, **metadata}
                row.display_name = display_name if display_name is not None else row.display_name
                row.description = description if description is not None else row.description
                if metadata is not None:
                    row.metadata_json = _json_dumps(metadata)
                row.updated_at = now
            if unclaimed_task_policy is not None:
                row.unclaimed_task_policy_json = _json_dumps(unclaimed_task_policy.model_dump())
            if owner_node_id is not None:
                owner_id = (metadata or {}).get("owner_team_id")
                if not isinstance(self.db_context, PostgresOrgDbContext) or not self.session_id:
                    raise ValueError("owner placement requires a shared organization session")
                if not owner_node_id.strip() or not isinstance(owner_id, str) or not owner_id.strip():
                    raise ValueError("owner_team_id and owner_node_id are required")
                # Flush the parent for the foreign key, but commit only after the reservation succeeds.
                await session.flush()
                await reserve_placement(session, OrgTeamPlacement(
                    organization_id=self.organization_id, session_id=self.session_id,
                    team_id=owner_id, node_id=owner_node_id, source=OrgTeamPlacementSource.OWNER,
                ))
            await session.commit()
            return OrganizationSpec(
                unclaimed_task_policy=OrgUnclaimedTaskPolicy.model_validate(
                    _json_loads(row.unclaimed_task_policy_json, {})
                ),
                organization_id=row.organization_id,
                display_name=row.display_name,
                description=row.description,
                owner_team_id=_json_loads(row.metadata_json, {}).get("owner_team_id"),
                owner_leader_id=_json_loads(row.metadata_json, {}).get("owner_leader_id"),
                metadata=_json_loads(row.metadata_json, {}),
            )

    async def get_organization(self) -> OrganizationSpec | None:
        """Return the persisted organization and its registered leaders."""

        await self.initialize()
        async with self._read() as session:
            row = await session.get(OrgInfoRecord, self.organization_id)
            if row is None:
                return None
            stmt = select(OrgLeaderRecord).where(col(OrgLeaderRecord.organization_id) == self.organization_id)
            stmt = filter_ready_leaders(stmt, self.db_context, self.session_id)
            leaders = (await session.execute(stmt)).scalars().all()
            metadata = _json_loads(row.metadata_json, {})
            return OrganizationSpec(
                unclaimed_task_policy=OrgUnclaimedTaskPolicy.model_validate(
                    _json_loads(row.unclaimed_task_policy_json, {})
                ),
                organization_id=row.organization_id,
                display_name=row.display_name,
                description=row.description,
                owner_team_id=metadata.get("owner_team_id"),
                owner_leader_id=metadata.get("owner_leader_id"),
                leaders=[
                    OrgLeaderHandle(
                        organization_id=leader.organization_id,
                        team_id=leader.team_id,
                        leader_id=leader.leader_id,
                        leader_member_name=leader.leader_member_name,
                        capabilities=_json_loads(leader.capabilities_json, []),
                    )
                    for leader in leaders
                ],
                metadata=metadata,
            )

    @classmethod
    async def find_organization_ids_for_team(
        cls,
        db: TeamDatabase | None,
        team_id: str,
        *,
        db_context: OrgStorage | None = None,
        session_id: str | None = None,
        node_id: str | None = None,
    ) -> list[str]:
        """Return persisted organizations that contain ``team_id``.

        The process-local organization runtime is intentionally ephemeral.  A
        cold-recovered team therefore needs a DB lookup to recover its
        organization binding before its leader tool set is assembled.
        """

        context = resolve_org_storage(db, db_context)
        sessions = await context.initialize()
        async with sessions.read() as session:
            stmt = select(col(OrgLeaderRecord.organization_id)).where(col(OrgLeaderRecord.team_id) == team_id)
            if isinstance(context, PostgresOrgDbContext):
                if not session_id:
                    raise ValueError("shared organization storage requires a session_id")
                stmt = stmt.join(
                    OrgInfoRecord, col(OrgInfoRecord.organization_id) == col(OrgLeaderRecord.organization_id)
                ).where(col(OrgInfoRecord.session_id) == session_id).distinct()
                stmt = filter_ready_leaders(stmt, context, session_id, node_id=node_id)
            return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    def empty_deletion_counts() -> dict[str, int]:
        """Return the same counters for an already dissolved organization."""
        keys = (
            "task_sources", "task_reviews", "task_events", "summary_executions",
            "summary_teams", "tasks", "leaders", "organization",
        )
        return dict.fromkeys(keys, 0)

    async def dissolve_organization(self, *, db_session: AsyncSession | None = None) -> dict[str, int]:
        """Delete every persisted row owned by this organization."""

        if db_session is None:
            await self.initialize()
        async with organization_cleanup_session(
            self.db_context, self.organization_id, self.session_id, db_session=db_session
        ) as session:
            counts = self.empty_deletion_counts()
            if session is None:
                return counts
            await self._ensure_members_detached(session)
            task_ids = list(
                (
                    await session.execute(
                        select(col(OrgTaskRecord.task_id)).where(
                            col(OrgTaskRecord.organization_id) == self.organization_id
                        )
                    )
                )
                .scalars()
                .all()
            )

            async def _delete(statement: Any, name: str) -> None:
                result = await session.execute(statement)
                counts[name] = max(result.rowcount or 0, 0)

            if task_ids:
                await _delete(
                    delete(OrgTaskSourceRecord).where(
                        or_(
                            col(OrgTaskSourceRecord.summary_task_id).in_(task_ids),
                            col(OrgTaskSourceRecord.source_task_id).in_(task_ids),
                        )
                    ),
                    "task_sources",
                )
                await _delete(
                    delete(OrgTaskReviewRecord).where(col(OrgTaskReviewRecord.task_id).in_(task_ids)),
                    "task_reviews",
                )
            await _delete(
                delete(OrgTaskEventRecord).where(col(OrgTaskEventRecord.organization_id) == self.organization_id),
                "task_events",
            )
            await _delete(
                delete(OrgSummaryExecutionRecord).where(
                    col(OrgSummaryExecutionRecord.organization_id) == self.organization_id
                ),
                "summary_executions",
            )
            await _delete(
                delete(OrgSummaryTeamRecord).where(col(OrgSummaryTeamRecord.organization_id) == self.organization_id),
                "summary_teams",
            )
            await _delete(
                delete(OrgTaskRecord).where(col(OrgTaskRecord.organization_id) == self.organization_id),
                "tasks",
            )
            await _delete(
                delete(OrgLeaderRecord).where(col(OrgLeaderRecord.organization_id) == self.organization_id),
                "leaders",
            )
            await _delete(
                delete(OrgInfoRecord).where(col(OrgInfoRecord.organization_id) == self.organization_id),
                "organization",
            )
            if db_session is None:
                await session.commit()
            return counts

    async def _ensure_members_detached(self, session: AsyncSession) -> None:
        if isinstance(self.db_context, PostgresOrgDbContext):
            team_id = await session.scalar(select(col(OrgTeamPlacementRecord.team_id)).where(
                col(OrgTeamPlacementRecord.organization_id) == self.organization_id,
            ).limit(1))
            if team_id is not None:
                raise ValueError("organization still has teams awaiting detachment")

    async def release_membership(self) -> None:
        """Drop leader registration and the owner identity.

        Tasks, reviews, summary rows, and stored outputs stay in place. This is
        the membership half of leaving an organization, not ``dissolve_organization``.
        """

        await self.initialize()
        now = get_current_time()
        async with organization_cleanup_session(self.db_context, self.organization_id, self.session_id) as session:
            if session is None:
                return
            await self._ensure_members_detached(session)
            await session.execute(
                delete(OrgLeaderRecord).where(col(OrgLeaderRecord.organization_id) == self.organization_id)
            )
            row = await session.get(OrgInfoRecord, self.organization_id)
            if row is not None:
                metadata = _json_loads(row.metadata_json, {})
                metadata.pop("owner_team_id", None)
                metadata.pop("owner_leader_id", None)
                metadata.pop(DISSOLVING, None)
                row.metadata_json = _json_dumps(metadata)
                row.updated_at = now
            await session.commit()

    async def register_leader(
        self,
        *,
        team_id: str,
        leader_id: str,
        leader_member_name: str | None = None,
        capabilities: list[str] | None = None,
    ) -> OrgLeaderHandle:
        await self.initialize()
        # A late registration from another node must not recreate a dissolved organization.
        if not isinstance(self.db_context, PostgresOrgDbContext):
            await self.ensure_organization()
        now = get_current_time()
        key = (self.organization_id, team_id, leader_id)
        async with self._write() as session:
            if isinstance(self.db_context, PostgresOrgDbContext):
                placement = await session.get(OrgTeamPlacementRecord, (self.organization_id, team_id))
                if placement is None or placement.state == OrgTeamPlacementState.PENDING_DETACH:
                    raise ValueError(f"team must have an active placement before registering its leader: {team_id}")
            row = await session.get(OrgLeaderRecord, key)
            if row is None:
                row = OrgLeaderRecord(
                    organization_id=self.organization_id,
                    team_id=team_id,
                    leader_id=leader_id,
                    leader_member_name=leader_member_name,
                    capabilities_json=_json_dumps(capabilities or []),
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                if leader_member_name is not None:
                    row.leader_member_name = leader_member_name
                if capabilities is not None:
                    row.capabilities_json = _json_dumps(capabilities)
                row.updated_at = now
            await session.commit()
            return OrgLeaderHandle(
                organization_id=row.organization_id,
                team_id=row.team_id,
                leader_id=row.leader_id,
                leader_member_name=row.leader_member_name,
                capabilities=_json_loads(row.capabilities_json, []),
            )

    async def create_task(
        self,
        *,
        title: str,
        description: str,
        created_by: OrgTaskCreator,
        task_id: str | None = None,
        parent_task_id: str | None = None,
        root_task_id: str | None = None,
        task_type: str | None = None,
        required_capabilities: list[str] | None = None,
        output_spec: OrgTaskOutputSpec | dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        repairs_task_id: str | None = None,
        delegated_to_team_id: str | None = None,
        aggregation_mode: OrgTaskAggregationMode | str | None = None,
        recreation_request_id: str | None = None,
    ) -> OrgTaskOpResult:
        await self.initialize()
        capabilities = required_capabilities or []
        if created_by.organization_id != self.organization_id:
            return OrgTaskOpResult(ok=False, reason="task creator belongs to another organization")
        if task_type == "organization.summary":
            return OrgTaskOpResult(
                ok=False,
                reason="organization.summary is reserved for SUMMARY_TEAM executions",
            )
        if not capabilities or any(
            not isinstance(capability, str) or not capability.strip() for capability in capabilities
        ):
            return OrgTaskOpResult(
                ok=False,
                reason="required_capabilities must contain at least one non-empty capability",
            )
        capabilities = list(dict.fromkeys(capability.strip() for capability in capabilities))
        # LLMs often pass parent_task_id="" for roots; treat blank as omitted so aggregation
        # init and set_root_aggregation_mode see a real root (parent_task_id IS NULL).
        parent_task_id = _normalize_parent_task_id(parent_task_id)
        task_id = task_id or f"org-task-{uuid.uuid4().hex[:12]}"
        now = get_current_time()
        task_metadata = dict(metadata or {})
        # Single entry: only the repairs_task_id param establishes the link.
        task_metadata.pop(ORG_TASK_REPAIRS_TASK_ID_KEY, None)
        repairs_target: str | None = None
        if repairs_task_id is not None:
            if not isinstance(repairs_task_id, str) or not repairs_task_id.strip():
                return OrgTaskOpResult(ok=False, reason="repairs_task_id must be a non-empty string")
            repairs_target = repairs_task_id.strip()
            if not parent_task_id:
                return OrgTaskOpResult(
                    ok=False,
                    reason="repairs_task_id requires parent_task_id (repair must be a sibling child)",
                )
            if repairs_target == task_id:
                return OrgTaskOpResult(ok=False, reason="repairs_task_id cannot reference the new task itself")
            task_metadata[ORG_TASK_REPAIRS_TASK_ID_KEY] = repairs_target
        if parent_task_id and aggregation_mode is not None:
            return OrgTaskOpResult(ok=False, reason="aggregation_mode is only allowed on root tasks")
        mode: OrgTaskAggregationMode | None = None
        if aggregation_mode is not None:
            try:
                mode = OrgTaskAggregationMode(aggregation_mode)
            except ValueError:
                return OrgTaskOpResult(ok=False, reason=f"invalid aggregation_mode: {aggregation_mode!r}")
            if mode not in {
                OrgTaskAggregationMode.HIERARCHICAL,
                OrgTaskAggregationMode.SUMMARY_TEAM,
            }:
                return OrgTaskOpResult(ok=False, reason=f"invalid aggregation_mode: {aggregation_mode!r}")
        delegated_to_team_id = str(delegated_to_team_id or "").strip() or None
        assignment_type = OrgAssignmentType.DELEGATED if delegated_to_team_id else OrgAssignmentType.UNASSIGNED
        status = OrgTaskStatus.DELEGATED if delegated_to_team_id else OrgTaskStatus.OPEN
        async with self._write() as session:
            team_is_required = created_by.team_id is not None or created_by.creator_type == OrgCreatorType.TEAM_LEADER
            if team_is_required and not await self._can_accept_work(session, created_by.team_id or ""):
                return OrgTaskOpResult(ok=False, reason="task creator is not a ready organization team")
            if delegated_to_team_id is not None and not await self._is_org_member_team(
                delegated_to_team_id, session=session,
            ):
                return OrgTaskOpResult(
                    ok=False,
                    reason=self._non_member_team_reason(delegated_to_team_id, action="org_create_task"),
                )
            spec_model = self._coerce_output_spec(output_spec)
            now = get_current_time()
            recreated_from = None
            if recreation_request_id is not None:
                notification = await session.get(OrgLeaderMessageRecord, recreation_request_id)
                if not self._is_valid_recreation_notification(notification, created_by):
                    return OrgTaskOpResult(ok=False, reason="invalid recreation request or creator")
                notification_meta = _json_loads(notification.metadata_json, {})
                if notification_meta.get("unclaimed_kind") != "expired":
                    return OrgTaskOpResult(ok=False, reason="request is not an expiration notification")
                existing = (
                    (
                        await session.execute(
                            select(OrgTaskRecord).where(
                                col(OrgTaskRecord.recreation_request_id) == recreation_request_id,
                                col(OrgTaskRecord.organization_id) == self.organization_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if existing is not None:
                    return OrgTaskOpResult(ok=True, task=self._to_task(existing))
                source = await session.get(OrgTaskRecord, notification_meta["task_id"])
                if not self._is_expired_recreation_source(source):
                    return OrgTaskOpResult(ok=False, reason="recreation source is not expired")
                source_parent = _normalize_parent_task_id(source.parent_task_id)
                if parent_task_id is not None and parent_task_id != source_parent:
                    return OrgTaskOpResult(ok=False, reason="recreation must keep the original parent")
                # Re-normalize after copying from the source so legacy "" does not reappear.
                parent_task_id = source_parent
                target = _repairs_target_id(source.metadata_json) or source.task_id
                if parent_task_id:
                    if repairs_target is not None and repairs_target != target:
                        return OrgTaskOpResult(ok=False, reason="recreation must repair the original sibling")
                    repairs_target = target
                    task_metadata[ORG_TASK_REPAIRS_TASK_ID_KEY] = target
                recreated_from = source.task_id
                # Lock the source before repair-budget checks and creation. Concurrent
                # requests recheck the receipt after this update acquires the row lock.
                await session.execute(
                    update(OrgTaskRecord)
                    .where(
                        col(OrgTaskRecord.task_id) == source.task_id,
                    )
                    .values(updated_at=col(OrgTaskRecord.updated_at))
                )
                existing = (
                    (
                        await session.execute(
                            select(OrgTaskRecord).where(
                                col(OrgTaskRecord.recreation_request_id) == recreation_request_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if existing is not None:
                    return OrgTaskOpResult(ok=True, task=self._to_task(existing))
            if parent_task_id:
                parent = await session.get(OrgTaskRecord, parent_task_id)
                if parent is None or parent.organization_id != self.organization_id:
                    return OrgTaskOpResult(ok=False, reason=f"parent task not found: {parent_task_id}")
                if not created_by.team_id:
                    return OrgTaskOpResult(ok=False, reason="child task must be created by a team")
                if parent.assigned_team_id != created_by.team_id:
                    return OrgTaskOpResult(
                        ok=False,
                        reason="only the parent task's assigned team can create child tasks",
                    )
                if parent.status in ORG_TASK_TERMINAL_STATUS_VALUES:
                    return OrgTaskOpResult(ok=False, reason=f"parent task is terminal: {parent_task_id}")
                if _is_normal_root_task_row(parent):
                    aggregation = OrgTaskAggregationConfig.model_validate(_json_loads(parent.aggregation_json, {}))
                    if not aggregation.controller_team_id:
                        return OrgTaskOpResult(
                            ok=False,
                            reason="root task leader must select aggregation mode before creating child tasks",
                        )
                    if parent.status != OrgTaskStatus.IN_PROGRESS.value:
                        return OrgTaskOpResult(
                            ok=False,
                            reason="root task must be started before creating child tasks",
                        )
                expected_root = parent.root_task_id
                if root_task_id is not None and root_task_id != expected_root:
                    return OrgTaskOpResult(
                        ok=False,
                        reason=(
                            f"root_task_id must match parent.root_task_id ({expected_root!r}); got {root_task_id!r}"
                        ),
                    )
                root_task_id = expected_root
            else:
                if root_task_id is not None and root_task_id != task_id:
                    return OrgTaskOpResult(
                        ok=False,
                        reason=f"root task root_task_id must equal task_id ({task_id!r}); got {root_task_id!r}",
                    )
                root_task_id = task_id
                # Client-supplied roots may be queued by the host. A Team
                # Leader must split its claimed root into children, not create
                # another independent root to bypass the final aggregation.
                active_root = (
                    (
                        await session.execute(
                            select(OrgTaskRecord).where(
                                col(OrgTaskRecord.organization_id) == self.organization_id,
                                _sql_is_root_parent(),
                                or_(
                                    col(OrgTaskRecord.task_type).is_(None),
                                    col(OrgTaskRecord.task_type) != "organization.summary",
                                ),
                                col(OrgTaskRecord.status).in_(
                                    (
                                        OrgTaskStatus.CLAIMED.value,
                                        OrgTaskStatus.DELEGATED.value,
                                        OrgTaskStatus.IN_PROGRESS.value,
                                    )
                                ),
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if active_root is not None and created_by.creator_type == "team_leader":
                    return OrgTaskOpResult(
                        ok=False,
                        reason=(
                            "cannot create a parallel root while another root is claimed or running; "
                            f"active root is {active_root.task_id}. "
                            f"For work under that root, set parent_task_id='{active_root.task_id}'."
                        ),
                    )
            if repairs_target is not None:
                repaired = await session.get(OrgTaskRecord, repairs_target)
                if repaired is None or repaired.organization_id != self.organization_id:
                    return OrgTaskOpResult(
                        ok=False,
                        reason=f"repairs_task_id target not found: {repairs_target}",
                    )
                if repaired.parent_task_id != parent_task_id:
                    return OrgTaskOpResult(
                        ok=False,
                        reason=(
                            "repairs_task_id target must share the same parent_task_id "
                            f"({parent_task_id!r}); got {repaired.parent_task_id!r}"
                        ),
                    )
                repaired_meta = _json_loads(repaired.metadata_json, {})
                nested = repaired_meta.get(ORG_TASK_REPAIRS_TASK_ID_KEY)
                if isinstance(nested, str) and nested.strip():
                    return OrgTaskOpResult(
                        ok=False,
                        reason=(
                            "repairs_task_id must point at the original sibling task, "
                            f"not another repair ({repairs_target} already repairs {nested.strip()})"
                        ),
                    )
                if not await self._is_repairable_target(session, repaired):
                    return OrgTaskOpResult(
                        ok=False,
                        reason=(
                            "repairs_task_id target must be FAILED, or COMPLETED with latest "
                            f"review REJECTED/NEEDS_REVISION; got status={repaired.status!r} "
                            f"for {repairs_target}"
                        ),
                    )
                repair_gate = await self._apply_repair_create_guards(
                    session,
                    repaired=repaired,
                    parent_task_id=parent_task_id,
                    repairs_target=repairs_target,
                    now=now,
                )
                if repair_gate is not None:
                    return repair_gate
            if await session.get(OrgTaskRecord, task_id) is not None:
                return OrgTaskOpResult(ok=False, reason=f"org task already exists: {task_id}")
            aggregation_json = None
            if parent_task_id is None:
                aggregation = default_root_aggregation(task_id)
                if mode is not None:
                    aggregation.mode = mode
                aggregation_json = _json_dumps(aggregation.model_dump())
            row = OrgTaskRecord(
                recreation_request_id=recreation_request_id,
                recreated_from_task_id=recreated_from,
                task_id=task_id,
                organization_id=self.organization_id,
                parent_task_id=parent_task_id,
                root_task_id=root_task_id,
                creator_type=created_by.creator_type,
                creator_id=created_by.creator_id,
                creator_team_id=created_by.team_id,
                status=status.value,
                created_at=now,
                updated_at=now,
                title=title,
                description=description,
                task_type=task_type,
                required_capabilities_json=_json_dumps(capabilities),
                assignment_type=assignment_type.value,
                assigned_team_id=delegated_to_team_id,
                assigned_by_team_id=created_by.team_id if delegated_to_team_id else None,
                assigned_at=now if delegated_to_team_id else None,
                aggregation_json=aggregation_json,
                output_spec_json=_json_dumps(spec_model.model_dump() if spec_model else None),
                metadata_json=_json_dumps(task_metadata),
            )
            organization = await session.get(OrgInfoRecord, self.organization_id)
            policy = OrgUnclaimedTaskPolicy.model_validate(
                _json_loads(organization.unclaimed_task_policy_json, {}) if organization else {}
            )
            if self._should_track_unclaimed_task(policy, status, created_by, task_type):
                self._set_unclaimed(
                    row,
                    OrgUnclaimedTaskState(
                        phase=OrgUnclaimedPhase.INITIAL_WAIT,
                        deadline_at=now + policy.initial_claim_timeout_seconds * 1000,
                        policy=policy,
                    ),
                )
            session.add(row)
            if recreation_request_id is not None:
                await self._ack_system_notification(session, recreation_request_id, created_by.team_id, now)
            await session.commit()
        task = self._to_task(row)
        await self._publish_task_created(task)
        if delegated_to_team_id:
            await self._publish_task_delegated(
                task,
                created_by.team_id or "",
                delegated_to_team_id,
            )
        return OrgTaskOpResult(ok=True, task=task)

    @staticmethod
    def _set_unclaimed(row: OrgTaskRecord, state: OrgUnclaimedTaskState) -> None:
        row.unclaimed_phase = state.phase.value
        row.unclaimed_deadline_at = state.deadline_at
        row.unclaimed_json = _json_dumps(state.model_dump())

    def _is_valid_recreation_notification(
        self,
        notification: OrgLeaderMessageRecord | None,
        created_by: OrgTaskCreator,
    ) -> bool:
        if notification is None or created_by.creator_type != "team_leader":
            return False
        return (
            notification.organization_id == self.organization_id
            and notification.from_team_id == "__organization__"
            and notification.to_team_id == created_by.team_id
            and notification.to_leader_id == created_by.creator_id
        )

    def _is_expired_recreation_source(self, source: OrgTaskRecord | None) -> bool:
        if source is None or source.organization_id != self.organization_id:
            return False
        return source.status == OrgTaskStatus.FAILED.value and source.failure_code == OrgTaskFailureCode.EXPIRED.value

    @staticmethod
    def _should_track_unclaimed_task(
        policy: OrgUnclaimedTaskPolicy,
        status: OrgTaskStatus,
        created_by: OrgTaskCreator,
        task_type: str | None,
    ) -> bool:
        if not policy.enabled or status is not OrgTaskStatus.OPEN:
            return False
        return (
            created_by.creator_type == "team_leader"
            and bool(created_by.team_id)
            and task_type != "organization.summary"
        )

    def _is_due_unclaimed_task(self, row: OrgTaskRecord | None, now: int) -> bool:
        if row is None or row.organization_id != self.organization_id:
            return False
        if row.unclaimed_deadline_at is None or row.unclaimed_deadline_at > now:
            return False
        return row.status == OrgTaskStatus.OPEN.value and row.assignment_type == OrgAssignmentType.UNASSIGNED.value

    def _is_description_creator(self, row: OrgTaskRecord | None, team_id: str, leader_id: str) -> bool:
        if row is None or row.organization_id != self.organization_id:
            return False
        return row.creator_team_id == team_id and row.creator_id == leader_id

    @staticmethod
    def _can_revise_unclaimed_description(
        state: OrgUnclaimedTaskState,
        row: OrgTaskRecord,
        expected_description_revision: int,
        now: int,
    ) -> bool:
        if state.phase is not OrgUnclaimedPhase.REVISION_PENDING:
            return False
        if row.status != OrgTaskStatus.OPEN.value or row.assignment_type != OrgAssignmentType.UNASSIGNED.value:
            return False
        return state.description_revision == expected_description_revision and state.deadline_at > now

    @staticmethod
    def _unclaimed_state(row: OrgTaskRecord) -> OrgUnclaimedTaskState | None:
        if row.unclaimed_json is None:
            return None
        state = OrgUnclaimedTaskState.model_validate_json(row.unclaimed_json)
        state.phase = OrgUnclaimedPhase(row.unclaimed_phase)
        state.deadline_at = row.unclaimed_deadline_at
        if state.phase is OrgUnclaimedPhase.CLOSED and state.closed_reason is None:
            state.closed_reason = row.assignment_type
        return state

    @staticmethod
    def _unclaimed_assignment_allowed(now: int):
        return or_(
            col(OrgTaskRecord.unclaimed_phase).is_(None),
            col(OrgTaskRecord.unclaimed_phase).not_in(
                (
                    OrgUnclaimedPhase.REVISION_PENDING.value,
                    OrgUnclaimedPhase.POST_REVISION_WAIT.value,
                )
            ),
            col(OrgTaskRecord.unclaimed_deadline_at) > now,
        )

    @staticmethod
    async def _ack_system_notification(session: Any, message_id: str, team_id: str, now: int) -> None:
        await session.execute(
            update(OrgLeaderMessageReceiptRecord)
            .where(
                col(OrgLeaderMessageReceiptRecord.message_id) == message_id,
                col(OrgLeaderMessageReceiptRecord.recipient_team_id) == team_id,
                col(OrgLeaderMessageReceiptRecord.handled_at).is_(None),
            )
            .values(handled_at=now)
        )

    def _add_unclaimed_notification(
        self,
        session: Any,
        row: OrgTaskRecord,
        *,
        kind: str,
        team_id: str,
        leader_id: str | None,
        now: int,
    ) -> str:
        notification_key = _json_dumps([self.organization_id, row.task_id, kind, team_id])
        message_id = f"org-unclaimed-{uuid.uuid5(uuid.NAMESPACE_URL, notification_key).hex}"
        state = self._unclaimed_state(row)
        metadata = {
            "unclaimed_kind": kind,
            "task_id": row.task_id,
            "request_id": state.request_id,
            "deadline_at": state.deadline_at,
            "description_revision": state.description_revision,
            "parent_task_id": row.parent_task_id,
            "repairs_task_id": _repairs_target_id(row.metadata_json) or row.task_id,
            "failure_reason": row.failure_reason,
        }
        OrgMessageService.add_system_notification(
            session,
            organization_id=self.organization_id,
            message_id=message_id,
            team_id=team_id,
            leader_id=leader_id,
            content=_json_dumps(metadata),
            metadata=metadata,
            now=now,
        )
        return message_id

    def _add_unclaimed_audit(
        self,
        session: Any,
        event: BaseOrgEvent,
        now: int,
        **details: Any,
    ) -> None:
        message = OrgEventMessage.from_event(event)
        session.add(
            OrgTaskEventRecord(
                event_id=f"org-event-{uuid.uuid4().hex}",
                organization_id=self.organization_id,
                event_type=message.event_type,
                task_id=message.payload["task_id"],
                team_id=event.team_id,
                leader_id=event.leader_id,
                payload_json=_json_dumps({**message.payload, **details}),
                created_at=now,
            )
        )

    async def advance_unclaimed_tasks(self, *, now: int | None = None, batch_size: int = 100) -> int:
        """Process one deadline snapshot in keyset pages; no model or transport awaits in transactions."""
        await self.initialize()
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        scan_at = get_current_time() if now is None else now
        after_id = ""
        changed = 0
        while True:
            async with self._read() as session:
                ids = list(
                    (
                        await session.execute(
                            select(col(OrgTaskRecord.task_id))
                            .where(
                                col(OrgTaskRecord.organization_id) == self.organization_id,
                                col(OrgTaskRecord.status) == OrgTaskStatus.OPEN.value,
                                col(OrgTaskRecord.assignment_type) == OrgAssignmentType.UNASSIGNED.value,
                                col(OrgTaskRecord.unclaimed_phase).in_(
                                    [
                                        OrgUnclaimedPhase.INITIAL_WAIT.value,
                                        OrgUnclaimedPhase.REVISION_PENDING.value,
                                        OrgUnclaimedPhase.POST_REVISION_WAIT.value,
                                    ]
                                ),
                                col(OrgTaskRecord.unclaimed_deadline_at) <= scan_at,
                                col(OrgTaskRecord.task_id) > after_id,
                            )
                            .order_by(col(OrgTaskRecord.task_id))
                            .limit(batch_size)
                        )
                    )
                    .scalars()
                    .all()
                )
            if not ids:
                return changed
            for task_id in ids:
                changed += await self._advance_unclaimed_task(task_id, now)
            after_id = ids[-1]

    async def _advance_unclaimed_task(self, task_id: str, now: int | None) -> bool:
        async with self._write() as session:
            now = get_current_time() if now is None else now
            row = await session.get(OrgTaskRecord, task_id)
            if not self._is_due_unclaimed_task(row, now):
                return False
            state = self._unclaimed_state(row)
            old_phase = state.phase
            old_deadline = state.deadline_at
            if old_phase is OrgUnclaimedPhase.INITIAL_WAIT:
                state.phase = OrgUnclaimedPhase.REVISION_PENDING
                state.revision_requested_at = now
                state.deadline_at = now + state.policy.description_update_timeout_seconds * 1000
                state.request_id = f"org-revision-{uuid.uuid4().hex}"
                values = {}
                kind = "revision"
                event: BaseOrgEvent = OrgTaskDescriptionRevisionRequestedEvent(
                    organization_id=self.organization_id,
                    team_id=row.creator_team_id,
                    leader_id=row.creator_id,
                    task_id=task_id,
                    request_id=state.request_id,
                    deadline_at=state.deadline_at,
                )
            else:
                state.phase = OrgUnclaimedPhase.CLOSED
                state.deadline_at = None
                state.closed_reason = (
                    "description_update_timeout"
                    if old_phase is OrgUnclaimedPhase.REVISION_PENDING
                    else "post_update_claim_timeout"
                )
                values = {
                    "status": OrgTaskStatus.FAILED.value,
                    "failure_code": OrgTaskFailureCode.EXPIRED.value,
                    "failure_reason": state.closed_reason,
                    "failed_at": now,
                }
                kind = "expired"
                event = OrgTaskFailedEvent(
                    organization_id=self.organization_id,
                    team_id=row.creator_team_id,
                    leader_id=row.creator_id,
                    task_id=task_id,
                    failure_code=OrgTaskFailureCode.EXPIRED.value,
                    failure_reason=state.closed_reason,
                )
            result = await session.execute(
                update(OrgTaskRecord)
                .where(
                    col(OrgTaskRecord.task_id) == task_id,
                    col(OrgTaskRecord.organization_id) == self.organization_id,
                    col(OrgTaskRecord.status) == OrgTaskStatus.OPEN.value,
                    col(OrgTaskRecord.assignment_type) == OrgAssignmentType.UNASSIGNED.value,
                    col(OrgTaskRecord.unclaimed_phase) == old_phase.value,
                    col(OrgTaskRecord.unclaimed_deadline_at) == old_deadline,
                )
                .values(
                    **values,
                    updated_at=now,
                    unclaimed_phase=state.phase.value,
                    unclaimed_deadline_at=state.deadline_at,
                    unclaimed_json=_json_dumps(state.model_dump()),
                )
            )
            if result.rowcount != 1:
                return False
            await session.refresh(row)
            self._add_unclaimed_notification(
                session,
                row,
                kind=kind,
                team_id=row.creator_team_id,
                leader_id=row.creator_id,
                now=now,
            )
            self._add_unclaimed_audit(session, event, now)
            await session.commit()
        await self._publish_event(event, persist=False)
        return True

    async def revise_unclaimed_task_description(
        self,
        *,
        task_id: str,
        team_id: str,
        leader_id: str,
        request_id: str,
        expected_description_revision: int,
        description: str,
    ) -> OrgTaskOpResult:
        """The creator may successfully supplement the description once during Tr."""
        await self.initialize()
        description = description.strip()
        if not description or expected_description_revision < 0:
            return OrgTaskOpResult(ok=False, reason="non-empty description and non-negative revision required")
        async with self._write() as session:
            now = get_current_time()
            row = await session.get(OrgTaskRecord, task_id)
            if not self._is_description_creator(row, team_id, leader_id):
                return OrgTaskOpResult(ok=False, reason="only the task creator may supplement its description")
            state = self._unclaimed_state(row)
            if state is None or state.request_id != request_id:
                return OrgTaskOpResult(ok=False, reason="invalid description revision request")
            if state.description_revision == expected_description_revision + 1 and row.description == description:
                return OrgTaskOpResult(ok=True, task=self._to_task(row))
            if not self._can_revise_unclaimed_description(state, row, expected_description_revision, now):
                return OrgTaskOpResult(ok=False, reason="task is no longer awaiting description revision")
            if row.description.strip() == description:
                return OrgTaskOpResult(ok=False, reason="description must change")
            previous_description = row.description
            state.phase = OrgUnclaimedPhase.POST_REVISION_WAIT
            state.description_revision += 1
            state.description_revised_at = now
            state.deadline_at = now + state.policy.post_update_claim_timeout_seconds * 1000
            result = await session.execute(
                update(OrgTaskRecord)
                .where(
                    col(OrgTaskRecord.task_id) == task_id,
                    col(OrgTaskRecord.organization_id) == self.organization_id,
                    col(OrgTaskRecord.status) == OrgTaskStatus.OPEN.value,
                    col(OrgTaskRecord.assignment_type) == OrgAssignmentType.UNASSIGNED.value,
                    col(OrgTaskRecord.unclaimed_phase) == OrgUnclaimedPhase.REVISION_PENDING.value,
                    col(OrgTaskRecord.unclaimed_deadline_at) > now,
                )
                .values(
                    description=description,
                    updated_at=now,
                    unclaimed_phase=state.phase.value,
                    unclaimed_deadline_at=state.deadline_at,
                    unclaimed_json=_json_dumps(state.model_dump()),
                )
            )
            if result.rowcount != 1:
                return OrgTaskOpResult(ok=False, reason="task changed while supplementing description")
            await session.refresh(row)
            stmt = select(OrgLeaderRecord).where(col(OrgLeaderRecord.organization_id) == self.organization_id)
            stmt = filter_ready_leaders(stmt, self.db_context, self.session_id)
            leaders = (await session.scalars(stmt)).all()
            required = set(_json_loads(row.required_capabilities_json, []))
            notified = set()
            for leader in leaders:
                if (
                    leader.team_id != row.creator_team_id
                    and leader.team_id not in notified
                    and required.issubset(set(_json_loads(leader.capabilities_json, [])))
                ):
                    self._add_unclaimed_notification(
                        session,
                        row,
                        kind="revised",
                        team_id=leader.team_id,
                        leader_id=leader.leader_id,
                        now=now,
                    )
                    notified.add(leader.team_id)
            event = OrgTaskDescriptionRevisedEvent(
                organization_id=self.organization_id,
                team_id=team_id,
                leader_id=leader_id,
                task_id=task_id,
                request_id=request_id,
                description_revision=state.description_revision,
                deadline_at=state.deadline_at,
            )
            self._add_unclaimed_audit(
                session,
                event,
                now,
                previous_description=previous_description,
                description=description,
            )
            await session.commit()
        await self._publish_event(event, persist=False)
        return OrgTaskOpResult(ok=True, task=self._to_task(row))

    async def get_task(self, task_id: str) -> OrgTask | None:
        await self.initialize()
        async with self._read() as session:
            row = await session.get(OrgTaskRecord, task_id)
            if row is None or row.organization_id != self.organization_id:
                return None
            return self._to_task(row)

    async def list_tasks(
        self,
        *,
        status: str | OrgTaskStatus | None = None,
        assigned_team_id: str | None = None,
        limit: int = 50,
    ) -> list[OrgTask]:
        await self.initialize()
        stmt = select(OrgTaskRecord).where(col(OrgTaskRecord.organization_id) == self.organization_id)
        if status:
            stmt = stmt.where(col(OrgTaskRecord.status) == str(status))
        if assigned_team_id:
            stmt = stmt.where(col(OrgTaskRecord.assigned_team_id) == assigned_team_id)
        stmt = stmt.order_by(col(OrgTaskRecord.updated_at).desc()).limit(limit)
        async with self._read() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_task(row) for row in rows]

    async def list_open_tasks(self, *, limit: int = 50) -> list[OrgTask]:
        return await self.list_tasks(status=OrgTaskStatus.OPEN, limit=limit)

    async def list_notification_tasks(self, team_id: str, *, after_id: str = "", limit: int = 100) -> list[OrgTask]:
        """Read eligible tasks for a notification scan without skipping older rows."""
        await self.initialize()
        stmt = (
            select(OrgTaskRecord)
            .where(
                col(OrgTaskRecord.organization_id) == self.organization_id,
                col(OrgTaskRecord.task_id) > after_id,
                or_(
                    (col(OrgTaskRecord.status) == OrgTaskStatus.OPEN.value)
                    & (col(OrgTaskRecord.assignment_type) == OrgAssignmentType.UNASSIGNED.value)
                    & self._unclaimed_assignment_allowed(get_current_time()),
                    (col(OrgTaskRecord.assigned_team_id) == team_id)
                    & col(OrgTaskRecord.status).in_((OrgTaskStatus.DELEGATED.value, OrgTaskStatus.CLAIMED.value)),
                ),
            )
            .order_by(col(OrgTaskRecord.task_id))
            .limit(limit)
        )
        async with self._read() as session:
            return [self._to_task(row) for row in (await session.execute(stmt)).scalars().all()]

    async def list_tasks_for_team(self, team_id: str, *, include_open: bool = True, limit: int = 50) -> list[OrgTask]:
        await self.initialize()
        stmt = select(OrgTaskRecord).where(col(OrgTaskRecord.organization_id) == self.organization_id)
        if include_open:
            stmt = stmt.where(
                (col(OrgTaskRecord.assigned_team_id) == team_id)
                | (col(OrgTaskRecord.status) == OrgTaskStatus.OPEN.value)
            )
        else:
            stmt = stmt.where(col(OrgTaskRecord.assigned_team_id) == team_id)
        stmt = stmt.order_by(col(OrgTaskRecord.updated_at).desc()).limit(limit)
        async with self._read() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_task(row) for row in rows]

    async def list_tasks_created_by_team(self, *, team_id: str, limit: int = 100) -> list[OrgTask]:
        """Tasks this team created (parent follow-ups on rebind use creator_team_id)."""
        await self.initialize()
        stmt = (
            select(OrgTaskRecord)
            .where(
                col(OrgTaskRecord.organization_id) == self.organization_id,
                col(OrgTaskRecord.creator_team_id) == team_id,
            )
            .order_by(col(OrgTaskRecord.updated_at).desc())
            .limit(limit)
        )
        async with self._read() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_task(row) for row in rows]

    async def has_accepted_or_active_repair(
        self,
        *,
        parent_task_id: str,
        repairs_target: str,
    ) -> bool:
        """True when repairs_target already has an accepted or still-active sibling repair."""
        await self.initialize()
        async with self._read() as session:
            repair_siblings = await self._list_sibling_repairs_of(
                session,
                parent_task_id=parent_task_id,
                repairs_target=repairs_target,
            )
            for sibling in repair_siblings:
                review = await self._get_latest_review_row(session, sibling.task_id)
                if _is_accepted_task(sibling.status, review):
                    return True
                if _is_supersedable_task(sibling.status, review):
                    continue
                return True
            return False

    async def claim_task(self, *, task_id: str, team_id: str) -> OrgTaskOpResult:
        """Claim an open task while preserving each summary mode's ownership boundary."""
        await self.initialize()
        async with self._write() as session:
            if not await self._can_accept_work(session, team_id):
                return OrgTaskOpResult(ok=False, reason="claiming team is not a ready organization team")
            row = await session.get(OrgTaskRecord, task_id)
            if row is None or row.organization_id != self.organization_id:
                return OrgTaskOpResult(ok=False, reason=f"org task not found: {task_id}")
            if row.task_type == "organization.summary":
                execution = (
                    (
                        await session.execute(
                            select(OrgSummaryExecutionRecord).where(
                                col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                                col(OrgSummaryExecutionRecord.summary_task_id) == task_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if execution is not None:
                    return OrgTaskOpResult(
                        ok=False,
                        reason="SUMMARY_TEAM summary tasks are assigned only by their execution binding",
                    )
                if row.creator_team_id != team_id:
                    return OrgTaskOpResult(
                        ok=False,
                        reason="only the HIERARCHICAL summary task creator can claim it",
                    )
            now = get_current_time()
            result = await session.execute(
                update(OrgTaskRecord)
                .where(
                    col(OrgTaskRecord.task_id) == task_id,
                    col(OrgTaskRecord.organization_id) == self.organization_id,
                    col(OrgTaskRecord.status) == OrgTaskStatus.OPEN.value,
                    col(OrgTaskRecord.assignment_type) == OrgAssignmentType.UNASSIGNED.value,
                    self._unclaimed_assignment_allowed(now),
                )
                .values(
                    status=OrgTaskStatus.CLAIMED.value,
                    assignment_type=OrgAssignmentType.CLAIMED.value,
                    assigned_team_id=team_id,
                    assigned_by_team_id=None,
                    assigned_at=now,
                    updated_at=now,
                    unclaimed_phase=case(
                        (col(OrgTaskRecord.unclaimed_phase).is_not(None), OrgUnclaimedPhase.CLOSED.value)
                    ),
                    unclaimed_deadline_at=None,
                )
            )
            if result.rowcount != 1:
                return OrgTaskOpResult(ok=False, reason=f"task is not open/unassigned: {task_id}")
            await session.refresh(row)
            task = self._to_task(row)
            await session.commit()
        await self._publish_event(
            OrgTaskClaimedEvent(
                organization_id=self.organization_id,
                team_id=team_id,
                task_id=task_id,
                claimed_by_team_id=team_id,
            )
        )
        return OrgTaskOpResult(ok=True, task=task)

    async def _is_org_member_team(self, team_id: str, *, session: Any | None = None) -> bool:
        """Return whether ``team_id`` is a registered organization leader team."""
        tid = str(team_id or "").strip()
        if not tid:
            return False
        stmt = (
            select(col(OrgLeaderRecord.team_id))
            .where(
                col(OrgLeaderRecord.organization_id) == self.organization_id,
                col(OrgLeaderRecord.team_id) == tid,
            )
            .limit(1)
        )
        stmt = filter_ready_leaders(stmt, self.db_context, self.session_id)
        if session is not None:
            return (await session.execute(stmt)).scalar_one_or_none() is not None
        await self.initialize()
        async with self._read() as read_session:
            return (await read_session.execute(stmt)).scalar_one_or_none() is not None

    async def _can_accept_work(self, session: AsyncSession, team_id: str) -> bool:
        if isinstance(self.db_context, PostgresOrgDbContext):
            return await self._is_org_member_team(team_id, session=session)
        return True

    @staticmethod
    def _non_member_team_reason(team_id: str, *, action: str) -> str:
        return (
            f"{action} target is not an organization member team: {team_id}. "
            "Use this Team's create_task / claim_task / send_message for in-team teammates; "
            "org_* tools only target other organization teams (org team_id), never member names."
        )

    async def delegate_task(
        self,
        *,
        task_id: str,
        from_team_id: str,
        to_team_id: str,
    ) -> OrgTaskOpResult:
        """Delegate a normal task without allowing a Summary Task to change its responsible team."""
        await self.initialize()
        to_team_id = str(to_team_id or "").strip()
        if not to_team_id:
            return OrgTaskOpResult(ok=False, reason="to_team_id is required")
        async with self._write() as session:
            if not await self._can_accept_work(session, from_team_id):
                return OrgTaskOpResult(ok=False, reason="delegating team is not a ready organization team")
            row = await session.get(OrgTaskRecord, task_id)
            if row is None or row.organization_id != self.organization_id:
                return OrgTaskOpResult(ok=False, reason=f"org task not found: {task_id}")
            if _is_normal_root_task_row(row):
                return OrgTaskOpResult(
                    ok=False,
                    reason=(
                        "org_delegate_task cannot reassign a root task. "
                        "Keep the root on the claiming team; create child work with "
                        "org_create_task(parent_task_id=<root>, delegated_to_team_id=<org team_id>) "
                        "or org_delegate_task only on that child."
                    ),
                )
            if row.task_type == "organization.summary":
                execution = (
                    (
                        await session.execute(
                            select(OrgSummaryExecutionRecord).where(
                                col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                                col(OrgSummaryExecutionRecord.summary_task_id) == task_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if execution is not None:
                    return OrgTaskOpResult(
                        ok=False,
                        reason="SUMMARY_TEAM summary tasks are assigned only by their execution binding",
                    )
                return OrgTaskOpResult(
                    ok=False,
                    reason="HIERARCHICAL summary tasks must remain with their creator team",
                )
            if not await self._is_org_member_team(to_team_id, session=session):
                return OrgTaskOpResult(
                    ok=False,
                    reason=self._non_member_team_reason(to_team_id, action="org_delegate_task"),
                )
            now = get_current_time()
            result = await session.execute(
                update(OrgTaskRecord)
                .where(
                    col(OrgTaskRecord.task_id) == task_id,
                    col(OrgTaskRecord.organization_id) == self.organization_id,
                    col(OrgTaskRecord.status).not_in(ORG_TASK_TERMINAL_STATUS_VALUES),
                    self._unclaimed_assignment_allowed(now),
                    or_(
                        col(OrgTaskRecord.assigned_team_id).is_(None),
                        col(OrgTaskRecord.assigned_team_id) == from_team_id,
                    ),
                )
                .values(
                    status=OrgTaskStatus.DELEGATED.value,
                    assignment_type=OrgAssignmentType.DELEGATED.value,
                    assigned_team_id=to_team_id,
                    assigned_by_team_id=from_team_id,
                    assigned_at=now,
                    updated_at=now,
                    unclaimed_phase=case(
                        (col(OrgTaskRecord.unclaimed_phase).is_not(None), OrgUnclaimedPhase.CLOSED.value)
                    ),
                    unclaimed_deadline_at=None,
                )
            )
            if result.rowcount != 1:
                if row.status in ORG_TASK_TERMINAL_STATUS_VALUES:
                    return OrgTaskOpResult(ok=False, reason=f"task is terminal: {task_id}")
                if row.assigned_team_id and row.assigned_team_id != from_team_id:
                    return OrgTaskOpResult(
                        ok=False,
                        reason=f"task is assigned to another team: {row.assigned_team_id}",
                    )
                return OrgTaskOpResult(ok=False, reason=f"task delegate failed: {task_id}")
            await session.refresh(row)
            task = self._to_task(row)
            await session.commit()
        await self._publish_task_delegated(task, from_team_id, to_team_id)
        return OrgTaskOpResult(ok=True, task=task)

    async def start_task(self, *, task_id: str, team_id: str) -> OrgTaskOpResult:
        await self.initialize()
        now = get_current_time()
        async with self._write() as session:
            if not await self._can_accept_work(session, team_id):
                return OrgTaskOpResult(ok=False, reason="assigned team is not a ready organization team")
            row = await session.get(OrgTaskRecord, task_id)
            if row is None or row.organization_id != self.organization_id:
                return OrgTaskOpResult(ok=False, reason=f"org task not found: {task_id}")
            if row.assigned_team_id != team_id:
                return OrgTaskOpResult(ok=False, reason=f"task is not assigned to team: {team_id}")
            if row.status in ORG_TASK_TERMINAL_STATUS_VALUES:
                return OrgTaskOpResult(ok=False, reason=f"task is terminal: {task_id}")
            if row.status == OrgTaskStatus.IN_PROGRESS.value:
                return OrgTaskOpResult(ok=True, task=self._to_task(row))
            if row.status not in {
                OrgTaskStatus.CLAIMED.value,
                OrgTaskStatus.DELEGATED.value,
            }:
                return OrgTaskOpResult(ok=False, reason=f"task cannot be started from status {row.status}: {task_id}")
            row.status = OrgTaskStatus.IN_PROGRESS.value
            row.updated_at = now
            await session.commit()
        return OrgTaskOpResult(ok=True, task=self._to_task(row))

    async def _stage_root_completion_notice(self, session: Any, row: OrgTaskRecord, now: int) -> str | None:
        """Keep the result notice and its receipt in the task completion transaction."""
        if row.status != OrgTaskStatus.COMPLETED.value or not _is_normal_root_task_row(row):
            return None
        if not row.creator_team_id or not row.assigned_team_id or row.creator_team_id == row.assigned_team_id:
            return None
        aggregation = OrgTaskAggregationConfig.model_validate(_json_loads(row.aggregation_json, {}))
        if aggregation.mode is not OrgTaskAggregationMode.HIERARCHICAL:
            return None
        if not await self._can_accept_work(session, row.creator_team_id):
            return None
        recipient = await session.get(
            OrgLeaderRecord, (self.organization_id, row.creator_team_id, row.creator_id),
        )
        if recipient is None:
            return None
        identity = _json_dumps([self.organization_id, row.task_id])
        message_id = f"org-root-result-{uuid.uuid5(uuid.NAMESPACE_URL, identity).hex}"
        if await session.get(OrgLeaderMessageRecord, message_id) is not None:
            return message_id
        session.add(OrgLeaderMessageRecord(
            message_id=message_id, organization_id=self.organization_id,
            from_team_id=row.assigned_team_id,
            from_leader_id=aggregation.controller_leader_id or row.assigned_team_id,
            to_team_id=row.creator_team_id, to_leader_id=recipient.leader_id,
            content=(f"Delegated root task {row.task_id} completed. "
                     "Read its saved output_abstract/output_context and deliver the verified result."),
            metadata_json=_json_dumps({"kind": "root_completed", "root_task_id": row.task_id}),
            created_at=now,
        ))
        session.add(OrgLeaderMessageReceiptRecord(
            message_id=message_id, organization_id=self.organization_id,
            recipient_team_id=row.creator_team_id, recipient_leader_id=recipient.leader_id,
            created_at=now,
        ))
        return message_id

    async def ensure_root_completion_notices(
        self, *, team_id: str, task_id: str | None = None,
    ) -> list[dict[str, str]]:
        """Backfill older completed roots without recreating acknowledged notices."""
        await self.initialize()
        stmt = select(OrgTaskRecord).where(
            col(OrgTaskRecord.organization_id) == self.organization_id,
            col(OrgTaskRecord.creator_team_id) == team_id,
            col(OrgTaskRecord.status) == OrgTaskStatus.COMPLETED.value,
            _sql_is_root_parent(),
        )
        if task_id is not None:
            stmt = stmt.where(col(OrgTaskRecord.task_id) == task_id)
        pending = []
        async with self._write() as session:
            rows = (await session.execute(stmt)).scalars().all()
            for row in rows:
                message_id = await self._stage_root_completion_notice(session, row, get_current_time())
                if message_id is None:
                    continue
                await session.flush()
                receipt = await session.get(OrgLeaderMessageReceiptRecord, (message_id, team_id))
                if receipt is not None and receipt.handled_at is None:
                    pending.append({"root_task_id": row.task_id, "message_id": message_id})
            await session.commit()
        return pending

    async def complete_task(
        self,
        *,
        task_id: str,
        team_id: str,
        output_context: OrgTaskOutputContext | dict[str, Any] | None = None,
        output_abstract: str | None = None,
    ) -> OrgTaskOpResult:
        await self.initialize()
        now = get_current_time()
        context_model = self._coerce_output_context(output_context)
        completed_root_task_id: str | None = None
        async with self._write() as session:
            row = await session.get(OrgTaskRecord, task_id)
            if row is None or row.organization_id != self.organization_id:
                return OrgTaskOpResult(ok=False, reason=f"org task not found: {task_id}")
            if row.assigned_team_id != team_id:
                return OrgTaskOpResult(ok=False, reason=f"task is not assigned to team: {team_id}")
            if row.status in ORG_TASK_TERMINAL_STATUS_VALUES:
                return OrgTaskOpResult(ok=False, reason=f"task is terminal: {task_id}")
            if _is_normal_root_task_row(row):
                aggregation = OrgTaskAggregationConfig.model_validate(_json_loads(row.aggregation_json, {}))
                if not aggregation.controller_team_id:
                    logger.warning(
                        "complete_task blocked: root %s has no aggregation mode selected",
                        task_id,
                    )
                    return OrgTaskOpResult(ok=False, reason="root task leader must select aggregation mode first")
                if aggregation.mode is OrgTaskAggregationMode.SUMMARY_TEAM:
                    logger.warning(
                        "complete_task blocked: SUMMARY_TEAM root %s cannot be completed directly",
                        task_id,
                    )
                    return OrgTaskOpResult(
                        ok=False,
                        reason="SUMMARY_TEAM root tasks can only be completed by their Summary Task",
                    )
            child_stmt = select(OrgTaskRecord).where(
                col(OrgTaskRecord.organization_id) == self.organization_id,
                col(OrgTaskRecord.parent_task_id) == task_id,
                col(OrgTaskRecord.creator_team_id) == team_id,
            )
            child_rows = (await session.execute(child_stmt)).scalars().all()
            blocked_reason = await self._parent_complete_blocked_reason(session, child_rows)
            if blocked_reason is not None:
                logger.warning(
                    "complete_task blocked: task=%s team=%s reason=%s",
                    task_id,
                    team_id,
                    blocked_reason,
                )
                return OrgTaskOpResult(ok=False, reason=blocked_reason)
            if _is_normal_root_task_row(row):
                if row.status != OrgTaskStatus.IN_PROGRESS.value:
                    return OrgTaskOpResult(ok=False, reason="root task must be started before completion")
            if context_model is not None:
                row.output_context_json = _json_dumps(context_model.model_dump())
            row.output_abstract = output_abstract if output_abstract is not None else row.output_abstract
            if row.parent_task_id and not _has_aggregation_source_output(row):
                return OrgTaskOpResult(
                    ok=False,
                    reason=(
                        "a child task needs output_context.description, result_uri, "
                        "or output_abstract before completion"
                    ),
                )
            row.status = OrgTaskStatus.COMPLETED.value
            row.updated_at = now
            await self._stage_root_completion_notice(session, row, now)
            if row.task_type == "organization.summary":
                execution = (
                    (
                        await session.execute(
                            select(OrgSummaryExecutionRecord).where(
                                col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                                col(OrgSummaryExecutionRecord.summary_task_id) == row.task_id,
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if execution is not None:
                    root = await session.get(OrgTaskRecord, row.root_task_id)
                    if root is None:
                        logger.warning("complete_task failed: summary %s root missing", task_id)
                        return OrgTaskOpResult(ok=False, reason="summary execution root task is missing")
                    if execution.status != OrgSummaryExecutionStatus.RUNNING.value:
                        logger.warning(
                            "complete_task blocked: summary %s sources not ready (status=%s)",
                            task_id,
                            execution.status,
                        )
                        return OrgTaskOpResult(ok=False, reason="summary sources are not ready")
                    root.status = OrgTaskStatus.COMPLETED.value
                    root.output_context_json = row.output_context_json
                    root.output_abstract = row.output_abstract
                    root.updated_at = now
                    completed_root_task_id = root.task_id
                    execution.status = OrgSummaryExecutionStatus.COMPLETED.value
                    execution.updated_at = now
            review_event: OrgTaskReviewRequestedEvent | None = None
            if row.parent_task_id and row.creator_team_id:
                review = await self._get_latest_review_row(session, row.task_id)
                if review is None:
                    review = OrgTaskReviewRecord(
                        review_id=f"org-review-{uuid.uuid4().hex[:12]}",
                        task_id=row.task_id,
                        reviewer_team_id=row.creator_team_id,
                        review_status=OrgTaskReviewStatus.PENDING.value,
                        required_changes_json=_json_dumps([]),
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(review)
                else:
                    review.reviewer_team_id = row.creator_team_id
                    review.review_status = OrgTaskReviewStatus.PENDING.value
                    review.updated_at = now
                review_event = OrgTaskReviewRequestedEvent(
                    organization_id=self.organization_id,
                    team_id=row.creator_team_id,
                    task_id=row.task_id,
                    parent_task_id=row.parent_task_id,
                    reviewer_team_id=row.creator_team_id,
                )
            await session.commit()
        task = self._to_task(row)
        await self._publish_event(
            OrgTaskCompletedEvent(
                organization_id=self.organization_id,
                team_id=team_id,
                task_id=task_id,
            )
        )
        if completed_root_task_id is not None:
            await self._publish_event(
                OrgTaskCompletedEvent(
                    organization_id=self.organization_id,
                    team_id=team_id,
                    task_id=completed_root_task_id,
                )
            )
        if review_event is not None:
            await self._publish_event(review_event)
        await self.activate_ready_summary_tasks()
        logger.info(
            "task completed: org=%s task=%s team=%s root_cascade=%s",
            self.organization_id,
            task_id,
            team_id,
            completed_root_task_id,
        )
        return OrgTaskOpResult(ok=True, task=task)

    async def fail_task(
        self,
        *,
        task_id: str,
        team_id: str,
        failure_code: OrgTaskFailureCode | str,
        failure_reason: str,
        output_context: OrgTaskOutputContext | dict[str, Any] | None = None,
    ) -> OrgTaskOpResult:
        await self.initialize()
        reason = (failure_reason or "").strip()
        if not reason:
            return OrgTaskOpResult(ok=False, reason="failure_reason is required")
        try:
            code = OrgTaskFailureCode(failure_code)
        except ValueError:
            return OrgTaskOpResult(ok=False, reason=f"invalid failure_code: {failure_code!r}")

        now = get_current_time()
        context_model = self._coerce_output_context(output_context)
        async with self._write() as session:
            row = await session.get(OrgTaskRecord, task_id)
            if row is None or row.organization_id != self.organization_id:
                return OrgTaskOpResult(ok=False, reason=f"org task not found: {task_id}")
            if row.assigned_team_id != team_id:
                return OrgTaskOpResult(ok=False, reason=f"task is not assigned to team: {team_id}")
            if row.status in ORG_TASK_TERMINAL_STATUS_VALUES:
                return OrgTaskOpResult(ok=False, reason=f"task is terminal: {task_id}")
            if row.status not in _FAILABLE_TASK_STATUSES:
                return OrgTaskOpResult(
                    ok=False,
                    reason=f"task cannot be failed from status {row.status}: {task_id}",
                )
            row.status = OrgTaskStatus.FAILED.value
            row.failure_code = code.value
            row.failure_reason = reason
            row.failed_at = now
            row.updated_at = now
            if context_model is not None:
                row.output_context_json = _json_dumps(context_model.model_dump())
            await session.commit()
        task = self._to_task(row)
        await self._publish_event(
            OrgTaskFailedEvent(
                organization_id=self.organization_id,
                team_id=team_id,
                task_id=task_id,
                failure_code=code.value,
                failure_reason=reason,
            )
        )
        logger.warning(
            "task failed: org=%s task=%s team=%s code=%s reason=%s",
            self.organization_id,
            task_id,
            team_id,
            code.value,
            reason,
        )
        return OrgTaskOpResult(ok=True, task=task)

    async def list_child_tasks(self, *, parent_task_id: str, creator_team_id: str | None = None) -> list[OrgTask]:
        await self.initialize()
        stmt = select(OrgTaskRecord).where(
            col(OrgTaskRecord.organization_id) == self.organization_id,
            col(OrgTaskRecord.parent_task_id) == parent_task_id,
        )
        if creator_team_id:
            stmt = stmt.where(col(OrgTaskRecord.creator_team_id) == creator_team_id)
        stmt = stmt.order_by(col(OrgTaskRecord.created_at).asc())
        async with self._read() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_task(row) for row in rows]

    async def list_child_task_views(
        self,
        *,
        parent_task_id: str,
        creator_team_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Direct children with their output context, abstract, and latest review summary."""
        await self.initialize()
        stmt = select(OrgTaskRecord).where(
            col(OrgTaskRecord.organization_id) == self.organization_id,
            col(OrgTaskRecord.parent_task_id) == parent_task_id,
        )
        if creator_team_id:
            stmt = stmt.where(col(OrgTaskRecord.creator_team_id) == creator_team_id)
        stmt = stmt.order_by(col(OrgTaskRecord.created_at).asc())
        async with self._read() as session:
            rows = (await session.execute(stmt)).scalars().all()
            views: list[dict[str, Any]] = []
            for row in rows:
                task = self._to_task(row)
                payload = task.brief()
                payload["output_context"] = task.output_context.model_dump() if task.output_context else None
                payload["output_abstract"] = task.output_abstract
                review_row = await self._get_latest_review_row(session, row.task_id)
                if review_row is None:
                    payload["review"] = None
                else:
                    review = self._to_review(review_row)
                    verdict = review.verdict
                    if isinstance(verdict, str) and len(verdict) > 200:
                        verdict = verdict[:200]
                    payload["review"] = {
                        "review_id": review.review_id,
                        "review_status": review.review_status.value,
                        "verdict": verdict,
                        "required_changes": list(review.required_changes or [])[:10],
                        "updated_at": review.updated_at,
                    }
                repairs_target = task.metadata.get(ORG_TASK_REPAIRS_TASK_ID_KEY)
                if isinstance(repairs_target, str) and repairs_target.strip():
                    payload["repairs_task_id"] = repairs_target.strip()
                views.append(payload)
            return views

    async def list_pending_reviews(self, *, team_id: str, limit: int = 50) -> list[dict[str, Any]]:
        await self.initialize()
        stmt = (
            select(OrgTaskReviewRecord)
            .where(
                col(OrgTaskReviewRecord.reviewer_team_id) == team_id,
                col(OrgTaskReviewRecord.review_status) == OrgTaskReviewStatus.PENDING.value,
            )
            .order_by(col(OrgTaskReviewRecord.updated_at).desc())
            .limit(limit)
        )
        async with self._read() as session:
            rows = (await session.execute(stmt)).scalars().all()
            results = []
            for row in rows:
                task_row = await session.get(OrgTaskRecord, row.task_id)
                if task_row is None or task_row.organization_id != self.organization_id:
                    continue
                results.append(
                    {
                        "review": self._to_review(row).model_dump(),
                        "task": self._to_task(task_row).brief(),
                    }
                )
            return results

    async def get_task_review(self, task_id: str) -> OrgTaskReview | None:
        await self.initialize()
        async with self._read() as session:
            task_row = await session.get(OrgTaskRecord, task_id)
            if task_row is None or task_row.organization_id != self.organization_id:
                return None
            row = await self._get_latest_review_row(session, task_id)
            return self._to_review(row) if row is not None else None

    async def review_task(
        self,
        *,
        task_id: str,
        reviewer_team_id: str,
        review_status: OrgTaskReviewStatus | str,
        verdict: str | None = None,
        required_changes: list[str] | None = None,
    ) -> OrgTaskOpResult:
        await self.initialize()
        now = get_current_time()
        status = OrgTaskReviewStatus(str(review_status))
        async with self._write() as session:
            task_row = await session.get(OrgTaskRecord, task_id)
            if task_row is None or task_row.organization_id != self.organization_id:
                return OrgTaskOpResult(ok=False, reason=f"org task not found: {task_id}")
            if task_row.creator_team_id != reviewer_team_id:
                return OrgTaskOpResult(ok=False, reason="only the task creator team can review this task")
            if task_row.status != OrgTaskStatus.COMPLETED.value:
                return OrgTaskOpResult(ok=False, reason=f"task is not completed: {task_id}")
            row = await self._get_latest_review_row(session, task_id)
            if row is not None:
                if _is_accepted_task(task_row.status, row):
                    return OrgTaskOpResult(
                        ok=False,
                        reason=f"task review is final (ACCEPTED): {task_id}",
                    )
                if _is_supersedable_task(task_row.status, row) and task_row.parent_task_id:
                    repair_siblings = await self._list_sibling_repairs_of(
                        session,
                        parent_task_id=task_row.parent_task_id,
                        repairs_target=task_id,
                    )
                    if repair_siblings:
                        return OrgTaskOpResult(
                            ok=False,
                            reason=(
                                f"task review is locked after repair was created "
                                f"({repair_siblings[0].task_id} repairs {task_id})"
                            ),
                        )
            if (
                status is OrgTaskReviewStatus.ACCEPTED
                and _normalize_parent_task_id(task_row.parent_task_id) is not None
                and not _has_aggregation_source_output(task_row)
            ):
                return OrgTaskOpResult(
                    ok=False,
                    reason=(
                        "a child task needs output_context.description, result_uri, or output_abstract before ACCEPTED"
                    ),
                )
            if row is None:
                row = OrgTaskReviewRecord(
                    review_id=f"org-review-{uuid.uuid4().hex[:12]}",
                    task_id=task_id,
                    reviewer_team_id=reviewer_team_id,
                    review_status=status.value,
                    verdict=verdict,
                    required_changes_json=_json_dumps(required_changes or []),
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.reviewer_team_id = reviewer_team_id
                row.review_status = status.value
                row.verdict = verdict
                row.required_changes_json = _json_dumps(required_changes or [])
                row.updated_at = now
            await session.commit()
        review = self._to_review(row)
        await self._publish_event(
            OrgTaskReviewedEvent(
                organization_id=self.organization_id,
                team_id=reviewer_team_id,
                task_id=task_id,
                review_id=review.review_id,
                review_status=review.review_status.value,
            )
        )
        if status is OrgTaskReviewStatus.ACCEPTED:
            await self.activate_ready_summary_tasks()
        logger.info(
            "task reviewed: org=%s task=%s reviewer=%s status=%s",
            self.organization_id,
            task_id,
            reviewer_team_id,
            review.review_status.value,
        )
        return OrgTaskOpResult(ok=True, task=self._to_task(task_row), data={"review": review.model_dump()})

    async def can_complete_parent_task(self, *, parent_task_id: str, team_id: str) -> bool:
        await self.initialize()
        async with self._read() as session:
            stmt = select(OrgTaskRecord).where(
                col(OrgTaskRecord.organization_id) == self.organization_id,
                col(OrgTaskRecord.parent_task_id) == parent_task_id,
                col(OrgTaskRecord.creator_team_id) == team_id,
            )
            child_rows = (await session.execute(stmt)).scalars().all()
            return await self._parent_complete_blocked_reason(session, child_rows) is None

    async def _parent_complete_blocked_reason(
        self,
        session: Any,
        child_rows: list[OrgTaskRecord],
    ) -> str | None:
        """Return a block reason, or None when every direct child is accepted or one-level superseded."""
        if not child_rows:
            return None

        reviews: dict[str, OrgTaskReviewRecord | None] = {}
        for child in child_rows:
            reviews[child.task_id] = await self._get_latest_review_row(session, child.task_id)

        repairs_of: dict[str, list[OrgTaskRecord]] = {}
        for child in child_rows:
            target = _repairs_target_id(child.metadata_json)
            if target is not None:
                repairs_of.setdefault(target, []).append(child)

        def _is_accepted(child: OrgTaskRecord) -> bool:
            return _is_accepted_task(child.status, reviews.get(child.task_id))

        def _is_supersedable(child: OrgTaskRecord) -> bool:
            return _is_supersedable_task(child.status, reviews.get(child.task_id))

        def _is_repair_child(child: OrgTaskRecord) -> bool:
            return _repairs_target_id(child.metadata_json) is not None

        for child in child_rows:
            if _is_accepted(child):
                continue
            # Abandoned repair attempts (failed/rejected repair-of-original) do not block.
            if _is_supersedable(child) and _is_repair_child(child):
                continue
            if _is_supersedable(child) and any(_is_accepted(repair) for repair in repairs_of.get(child.task_id, ())):
                continue
            if _is_supersedable(child):
                return f"child task is not superseded by an accepted repair: {child.task_id}"
            if child.status != OrgTaskStatus.COMPLETED.value:
                return f"child task is not completed: {child.task_id}"
            return f"child task review is not accepted: {child.task_id}"
        return None

    async def _is_repairable_target(self, session: Any, repaired: OrgTaskRecord) -> bool:
        """True when the target matches the parent-complete supersedeable criteria."""
        review = await self._get_latest_review_row(session, repaired.task_id)
        return _is_supersedable_task(repaired.status, review)

    async def _list_sibling_repairs_of(
        self,
        session: Any,
        *,
        parent_task_id: str,
        repairs_target: str,
    ) -> list[OrgTaskRecord]:
        """Return direct siblings whose repairs_task_id points at repairs_target."""
        sibling_rows = (
            (
                await session.execute(
                    select(OrgTaskRecord).where(
                        col(OrgTaskRecord.organization_id) == self.organization_id,
                        col(OrgTaskRecord.parent_task_id) == parent_task_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return [sibling for sibling in sibling_rows if _repairs_target_id(sibling.metadata_json) == repairs_target]

    async def _apply_repair_create_guards(
        self,
        session: Any,
        *,
        repaired: OrgTaskRecord,
        parent_task_id: str,
        repairs_target: str,
        now: int,
    ) -> OrgTaskOpResult | None:
        """One sibling scan: reject active/accepted repairs, then enforce retry_limit and bump count."""
        repaired_meta = _json_loads(repaired.metadata_json, {})
        raw_limit = repaired_meta.get(ORG_TASK_RETRY_LIMIT_KEY)
        retry_limit: int | None = None
        if raw_limit is not None:
            try:
                retry_limit = int(raw_limit)
            except (TypeError, ValueError):
                return OrgTaskOpResult(
                    ok=False,
                    reason=f"invalid retry_limit on repaired task {repairs_target!r}: {raw_limit!r}",
                )
            if retry_limit < 0:
                return OrgTaskOpResult(
                    ok=False,
                    reason=f"invalid retry_limit on repaired task {repairs_target!r}: {raw_limit!r}",
                )

        repair_siblings = await self._list_sibling_repairs_of(
            session,
            parent_task_id=parent_task_id,
            repairs_target=repairs_target,
        )
        existing = len(repair_siblings)
        for sibling in repair_siblings:
            review = await self._get_latest_review_row(session, sibling.task_id)
            if _is_accepted_task(sibling.status, review):
                return OrgTaskOpResult(
                    ok=False,
                    reason=(
                        f"repairs_task_id target already superseded by accepted repair "
                        f"{sibling.task_id}: {repairs_target}"
                    ),
                )
            # Abandoned repair attempts (failed / rejected) do not block a new attempt.
            if _is_supersedable_task(sibling.status, review):
                continue
            return OrgTaskOpResult(
                ok=False,
                reason=(f"repairs_task_id target already has an active repair {sibling.task_id}: {repairs_target}"),
            )

        if retry_limit is not None and existing >= retry_limit:
            return OrgTaskOpResult(
                ok=False,
                reason=(f"retry_limit reached for repaired task {repairs_target}: {existing}/{retry_limit}"),
            )

        repaired_meta[ORG_TASK_RETRY_COUNT_KEY] = existing + 1
        repaired.metadata_json = _json_dumps(repaired_meta)
        repaired.updated_at = now
        return None

    async def create_summary_execution(
        self,
        *,
        root_task_id: str,
        title: str,
        description: str,
        created_by: OrgTaskCreator,
        summary_team_id: str | None = None,
        task_id: str | None = None,
        source_task_ids: list[str],
        output_spec: OrgTaskOutputSpec | dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> OrgTaskOpResult:
        """Create the one waiting Summary Task for a claimed SUMMARY_TEAM root.

        Sources are bound atomically here rather than through a general-purpose
        summary-source attachment API.
        """
        await self.initialize()
        if not source_task_ids or len(set(source_task_ids)) != len(source_task_ids):
            return OrgTaskOpResult(ok=False, reason="source_task_ids must be non-empty and unique")
        if created_by.organization_id != self.organization_id or not created_by.team_id:
            return OrgTaskOpResult(ok=False, reason="summary execution creator must be an organization team leader")
        summary_task_id = task_id or f"org-summary-{uuid.uuid4().hex[:12]}"
        now = get_current_time()
        async with self._write() as session:
            root = await session.get(OrgTaskRecord, root_task_id)
            if root is None or root.organization_id != self.organization_id or not _is_root_task_row(root):
                return OrgTaskOpResult(ok=False, reason=f"root task not found: {root_task_id}")
            if _heal_blank_parent_task_id(root):
                root.updated_at = now
            aggregation = OrgTaskAggregationConfig.model_validate(_json_loads(root.aggregation_json, {}))
            if aggregation.mode is not OrgTaskAggregationMode.SUMMARY_TEAM:
                return OrgTaskOpResult(ok=False, reason="root task is not configured for SUMMARY_TEAM aggregation")
            if root.assigned_team_id != created_by.team_id:
                return OrgTaskOpResult(
                    ok=False, reason="only the root task's claimed team leader can create its summary"
                )
            if (
                aggregation.controller_team_id != created_by.team_id
                or aggregation.controller_leader_id != created_by.creator_id
            ):
                return OrgTaskOpResult(
                    ok=False,
                    reason="the Root Leader must select SUMMARY_TEAM aggregation after claiming the root task",
                )
            if aggregation.summary_task_id:
                existing = await session.get(OrgTaskRecord, aggregation.summary_task_id)
                return OrgTaskOpResult(ok=True, task=self._to_task(existing) if existing else None)
            conflicting_execution = (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            or_(
                                col(OrgSummaryExecutionRecord.root_task_id) == root_task_id,
                                col(OrgSummaryExecutionRecord.summary_task_id) == summary_task_id,
                            )
                        )
                    )
                )
                .scalars()
                .first()
            )
            if conflicting_execution is not None:
                return OrgTaskOpResult(
                    ok=False,
                    reason=(
                        "summary execution already exists for this root task"
                        if conflicting_execution.root_task_id == root_task_id
                        else f"summary task id already used by another execution: {summary_task_id}"
                    ),
                )
            for source_task_id in source_task_ids:
                source = await session.get(OrgTaskRecord, source_task_id)
                if source is None or source.organization_id != self.organization_id:
                    return OrgTaskOpResult(ok=False, reason=f"source task not found: {source_task_id}")
                if source.root_task_id != root_task_id or source.parent_task_id != root_task_id:
                    return OrgTaskOpResult(
                        ok=False, reason="summary sources must be direct children of the same root task"
                    )
            if await session.get(OrgTaskRecord, summary_task_id) is not None:
                return OrgTaskOpResult(ok=False, reason=f"org task already exists: {summary_task_id}")
            summary = OrgTaskRecord(
                task_id=summary_task_id,
                organization_id=self.organization_id,
                parent_task_id=None,
                root_task_id=root_task_id,
                creator_type=created_by.creator_type,
                creator_id=created_by.creator_id,
                creator_team_id=created_by.team_id,
                status=OrgTaskStatus.WAITING_SOURCES.value,
                created_at=now,
                updated_at=now,
                title=title,
                description=description,
                task_type="organization.summary",
                required_capabilities_json=_json_dumps(["summary"]),
                assignment_type=OrgAssignmentType.DELEGATED.value
                if summary_team_id
                else OrgAssignmentType.UNASSIGNED.value,
                assigned_team_id=summary_team_id,
                assigned_by_team_id=created_by.team_id if summary_team_id else None,
                assigned_at=now if summary_team_id else None,
                output_spec_json=_json_dumps(
                    self._coerce_output_spec(output_spec).model_dump() if output_spec else None
                ),
                metadata_json=_json_dumps(metadata or {}),
            )
            session.add(summary)
            for source_task_id in source_task_ids:
                session.add(
                    OrgTaskSourceRecord(
                        summary_task_id=summary_task_id,
                        source_task_id=source_task_id,
                        required=True,
                        created_at=now,
                    )
                )
            session.add(
                OrgSummaryExecutionRecord(
                    execution_id=f"org-summary-execution-{uuid.uuid4().hex[:12]}",
                    organization_id=self.organization_id,
                    root_task_id=root_task_id,
                    summary_task_id=summary_task_id,
                    summary_team_id=summary_team_id,
                    status=(
                        OrgSummaryExecutionStatus.WAITING_SOURCES.value
                        if summary_team_id
                        else OrgSummaryExecutionStatus.PROVISIONING.value
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )
            aggregation.summary_task_id = summary_task_id
            aggregation.summary_team_id = summary_team_id
            aggregation.controller_team_id = created_by.team_id
            aggregation.controller_leader_id = created_by.creator_id
            root.aggregation_json = _json_dumps(aggregation.model_dump())
            root.updated_at = now
            await session.commit()
        await self._publish_event(
            OrgSummaryTaskCreatedEvent(
                organization_id=self.organization_id,
                team_id=created_by.team_id,
                leader_id=created_by.creator_id,
                summary_task_id=summary_task_id,
            )
        )
        logger.info(
            "summary execution created: summary=%s root=%s sources=%s team=%s",
            summary_task_id,
            root_task_id,
            source_task_ids,
            summary_team_id,
        )
        return OrgTaskOpResult(ok=True, task=self._to_task(summary))

    async def set_root_aggregation_mode(
        self,
        *,
        task_id: str,
        team_id: str,
        leader_id: str,
        aggregation_mode: OrgTaskAggregationMode | str | None,
    ) -> OrgTaskOpResult:
        """Persist the Root Leader's one-time aggregation choice before decomposition starts."""
        try:
            mode = OrgTaskAggregationMode(aggregation_mode)
        except (TypeError, ValueError):
            return OrgTaskOpResult(ok=False, reason="aggregation_mode must be HIERARCHICAL or SUMMARY_TEAM")
        await self.initialize()
        now = get_current_time()
        async with self._write() as session:
            root = await session.get(OrgTaskRecord, task_id)
            if root is None or root.organization_id != self.organization_id or not _is_root_task_row(root):
                return OrgTaskOpResult(ok=False, reason="aggregation mode can only be selected for a root task")
            if _heal_blank_parent_task_id(root):
                root.updated_at = now
            if root.assigned_team_id != team_id:
                return OrgTaskOpResult(ok=False, reason="current team has not claimed this root task")
            aggregation = OrgTaskAggregationConfig.model_validate(_json_loads(root.aggregation_json, {}))
            if aggregation.controller_team_id:
                if (
                    aggregation.controller_team_id == team_id
                    and aggregation.controller_leader_id == leader_id
                    and aggregation.mode is mode
                ):
                    return OrgTaskOpResult(ok=True, task=self._to_task(root))
                return OrgTaskOpResult(ok=False, reason="root task aggregation mode is already selected")
            if root.status not in {OrgTaskStatus.CLAIMED.value, OrgTaskStatus.IN_PROGRESS.value}:
                return OrgTaskOpResult(
                    ok=False,
                    reason="aggregation mode must be selected while the root task is CLAIMED or IN_PROGRESS",
                )
            if root.status == OrgTaskStatus.IN_PROGRESS.value:
                child = (
                    await session.execute(
                        select(col(OrgTaskRecord.task_id)).where(
                            col(OrgTaskRecord.organization_id) == self.organization_id,
                            col(OrgTaskRecord.parent_task_id) == root.task_id,
                        )
                    )
                ).first()
                if child is not None:
                    logger.warning(
                        "set_root_aggregation_mode blocked: root %s already has children",
                        task_id,
                    )
                    return OrgTaskOpResult(
                        ok=False,
                        reason="aggregation mode must be selected before starting root-task decomposition",
                    )
            if aggregation.summary_task_id:
                return OrgTaskOpResult(ok=False, reason="root task already has a Summary Task")
            if mode is OrgTaskAggregationMode.SUMMARY_TEAM:
                active_root = (
                    await session.execute(
                        select(col(OrgTaskRecord.task_id)).where(
                            col(OrgTaskRecord.organization_id) == self.organization_id,
                            col(OrgTaskRecord.task_id) != root.task_id,
                            _sql_is_root_parent(),
                            or_(
                                col(OrgTaskRecord.task_type).is_(None),
                                col(OrgTaskRecord.task_type) != "organization.summary",
                            ),
                            col(OrgTaskRecord.status).not_in(ORG_TASK_TERMINAL_STATUS_VALUES),
                        )
                    )
                ).first()
                if active_root is not None:
                    logger.warning(
                        "set_root_aggregation_mode blocked: SUMMARY_TEAM concurrency with active root %s",
                        active_root[0],
                    )
                    return OrgTaskOpResult(
                        ok=False,
                        reason=(
                            "only one non-terminal root task is supported for SUMMARY_TEAM aggregation; "
                            f"active root is {active_root[0]}"
                        ),
                    )
            aggregation.mode = mode
            aggregation.controller_team_id = team_id
            aggregation.controller_leader_id = leader_id
            aggregation.final_output_task_id = root.task_id
            root.aggregation_json = _json_dumps(aggregation.model_dump())
            root.updated_at = now
            await session.commit()
        logger.info(
            "root aggregation mode selected: org=%s root=%s mode=%s controller=%s",
            self.organization_id,
            task_id,
            mode.value,
            team_id,
        )
        return OrgTaskOpResult(ok=True, task=self._to_task(root))

    async def bind_summary_execution(self, *, summary_task_id: str, summary_team_id: str) -> OrgTaskOpResult:
        """Bind a provisioned Summary Task to its ready shared Summary Team."""
        await self.initialize()
        now = get_current_time()
        async with self._write() as session:
            execution = (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                            col(OrgSummaryExecutionRecord.summary_task_id) == summary_task_id,
                        )
                    )
                )
                .scalars()
                .first()
            )
            summary = await session.get(OrgTaskRecord, summary_task_id)
            if execution is None or summary is None:
                logger.warning("bind_summary_execution failed: summary=%s not found", summary_task_id)
                return OrgTaskOpResult(ok=False, reason="summary execution not found")
            if execution.status == OrgSummaryExecutionStatus.FAILED.value:
                logger.warning("bind_summary_execution rejected: summary=%s already FAILED", summary_task_id)
                return OrgTaskOpResult(ok=False, reason="summary execution provisioning failed")
            if execution.summary_team_id and execution.summary_team_id != summary_team_id:
                return OrgTaskOpResult(ok=False, reason="summary execution is already bound to another Summary Team")
            if execution.status in {
                OrgSummaryExecutionStatus.RUNNING.value,
                OrgSummaryExecutionStatus.COMPLETED.value,
            }:
                # A repeated create request must not move active or completed work
                # back to WAITING_SOURCES.
                return OrgTaskOpResult(
                    ok=True,
                    task=self._to_task(summary),
                    data={"execution_id": execution.execution_id},
                )
            execution.summary_team_id = summary_team_id
            if execution.status == OrgSummaryExecutionStatus.PROVISIONING.value:
                execution.status = OrgSummaryExecutionStatus.WAITING_SOURCES.value
            execution.updated_at = now
            summary.assignment_type = OrgAssignmentType.DELEGATED.value
            summary.assigned_team_id = summary_team_id
            summary.assigned_at = now
            summary.updated_at = now
            root = await session.get(OrgTaskRecord, execution.root_task_id)
            if root is not None:
                aggregation = OrgTaskAggregationConfig.model_validate(_json_loads(root.aggregation_json, {}))
                aggregation.summary_team_id = summary_team_id
                root.aggregation_json = _json_dumps(aggregation.model_dump())
                root.updated_at = now
            await session.commit()
        await self.activate_ready_summary_tasks()
        logger.info(
            "summary execution bound: summary=%s team=%s execution=%s",
            summary_task_id,
            summary_team_id,
            execution.execution_id,
        )
        return OrgTaskOpResult(ok=True, task=self._to_task(summary), data={"execution_id": execution.execution_id})

    async def fail_summary_execution(self, *, summary_task_id: str, failure_reason: str) -> OrgTaskOpResult:
        """Persist a provisioning failure so the Root Leader can decide how to proceed."""
        await self.initialize()
        now = get_current_time()
        async with self._write() as session:
            execution = (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                            col(OrgSummaryExecutionRecord.summary_task_id) == summary_task_id,
                        )
                    )
                )
                .scalars()
                .first()
            )
            summary = await session.get(OrgTaskRecord, summary_task_id)
            if execution is None or summary is None:
                logger.warning("fail_summary_execution: summary=%s not found", summary_task_id)
                return OrgTaskOpResult(ok=False, reason="summary execution not found")
            execution.status = OrgSummaryExecutionStatus.FAILED.value
            execution.updated_at = now
            summary.status = OrgTaskStatus.FAILED.value
            summary.failure_code = OrgTaskFailureCode.SUMMARY_PROVISION_FAILED.value
            summary.failure_reason = failure_reason
            summary.failed_at = now
            summary.updated_at = now
            await session.commit()
        logger.warning(
            "summary provision failed: summary=%s execution=%s reason=%s",
            summary_task_id,
            execution.execution_id,
            failure_reason,
        )
        await self._publish_event(
            OrgTaskFailedEvent(
                organization_id=self.organization_id,
                team_id=summary.creator_team_id,
                task_id=summary_task_id,
                failure_code=OrgTaskFailureCode.SUMMARY_PROVISION_FAILED.value,
                failure_reason=failure_reason,
            )
        )
        return OrgTaskOpResult(ok=True, task=self._to_task(summary), data={"execution_id": execution.execution_id})

    async def get_summary_execution(self, *, summary_task_id: str) -> OrgSummaryExecutionRecord | None:
        """Return the execution row used to scope one Summary Task invocation."""
        await self.initialize()
        async with self._read() as session:
            return (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                            col(OrgSummaryExecutionRecord.summary_task_id) == summary_task_id,
                        )
                    )
                )
                .scalars()
                .first()
            )

    async def list_incomplete_summary_executions(self) -> list[OrgSummaryExecutionRecord]:
        """Return durable Summary Team executions that need recovery after a team rebind."""
        await self.initialize()
        active_statuses = (
            OrgSummaryExecutionStatus.PROVISIONING.value,
            OrgSummaryExecutionStatus.WAITING_SOURCES.value,
            OrgSummaryExecutionStatus.RUNNING.value,
        )
        async with self._read() as session:
            return (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                            col(OrgSummaryExecutionRecord.status).in_(active_statuses),
                        )
                    )
                )
                .scalars()
                .all()
            )

    async def get_summary_team(self) -> OrgSummaryTeamRecord | None:
        """Return the durable organization-wide Summary Team record, if provisioned."""
        await self.initialize()
        async with self._read() as session:
            return await session.get(OrgSummaryTeamRecord, self.organization_id)

    async def reserve_summary_team(self) -> OrgSummaryTeamRecord:
        """Create or return the singleton Summary Team record in PROVISIONING state."""
        await self.initialize()
        now = get_current_time()
        async with self._write() as session:
            row = await session.get(OrgSummaryTeamRecord, self.organization_id)
            if row is None:
                row = OrgSummaryTeamRecord(
                    organization_id=self.organization_id,
                    status=OrgSummaryTeamStatus.PROVISIONING.value,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await session.commit()
            return row

    async def mark_summary_team_ready(self, *, team_id: str, leader_id: str) -> None:
        """Persist the launched singleton team identity after it has joined the organization."""
        await self.initialize()
        async with self._write() as session:
            if not await self._can_accept_work(session, team_id):
                raise ValueError("summary team placement is not ready")
            row = await session.get(OrgSummaryTeamRecord, self.organization_id)
            if row is None:
                raise ValueError("summary team was not reserved")
            row.summary_team_id = team_id
            row.leader_id = leader_id
            row.status = OrgSummaryTeamStatus.READY.value
            row.updated_at = get_current_time()
            await session.commit()

    async def mark_summary_team_failed(self) -> None:
        """Record that the shared Summary Team could not be provisioned."""
        await self.initialize()
        async with self._write() as session:
            row = await session.get(OrgSummaryTeamRecord, self.organization_id)
            if row is None:
                now = get_current_time()
                row = OrgSummaryTeamRecord(
                    organization_id=self.organization_id,
                    status=OrgSummaryTeamStatus.FAILED.value,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await session.commit()
                return
            row.status = OrgSummaryTeamStatus.FAILED.value
            row.updated_at = get_current_time()
            await session.commit()

    async def activate_ready_summary_tasks(self) -> list[OrgTask]:
        """Open waiting Summary Tasks whose bound sources are all accepted.

        The caller publishes normal task-created events after the transaction so
        the shared Summary Team can claim and execute the task through existing
        organization scheduling machinery.
        """
        await self.initialize()
        ready: list[OrgTask] = []
        async with self._write() as session:
            executions = (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                            col(OrgSummaryExecutionRecord.status) == OrgSummaryExecutionStatus.WAITING_SOURCES.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for execution in executions:
                if not await self._can_accept_work(session, execution.summary_team_id or ""):
                    continue
                sources = (
                    (
                        await session.execute(
                            select(OrgTaskSourceRecord).where(
                                col(OrgTaskSourceRecord.summary_task_id) == execution.summary_task_id,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if not sources:
                    continue
                all_ready = True
                for source in sources:
                    if not source.required:
                        continue
                    source_task = await session.get(OrgTaskRecord, source.source_task_id)
                    review = await self._get_latest_review_row(session, source.source_task_id)
                    if source_task is None or not _is_accepted_task(source_task.status, review):
                        all_ready = False
                        break
                if not all_ready:
                    continue
                summary = await session.get(OrgTaskRecord, execution.summary_task_id)
                if summary is None or summary.status != OrgTaskStatus.WAITING_SOURCES.value:
                    continue
                summary.status = OrgTaskStatus.DELEGATED.value
                summary.updated_at = get_current_time()
                execution.status = OrgSummaryExecutionStatus.RUNNING.value
                execution.updated_at = summary.updated_at
                ready.append(self._to_task(summary))
            await session.commit()
        if ready:
            logger.info(
                "activated %s summary task(s): %s",
                len(ready),
                [task.task_id for task in ready],
            )
        for task in ready:
            await self._publish_task_created(task)
            await self._publish_task_delegated(task, task.created_by.team_id or "", task.assignment.team_id or "")
        return ready

    async def get_summary_source_blockers(self, *, summary_task_id: str) -> list[dict[str, Any]]:
        """Describe unready required bindings without exposing source output content."""
        await self.initialize()
        async with self._read() as session:
            summary = await session.get(OrgTaskRecord, summary_task_id)
            if summary is None or summary.organization_id != self.organization_id:
                return []
            sources = (
                await session.execute(
                    select(OrgTaskSourceRecord).where(
                        col(OrgTaskSourceRecord.summary_task_id) == summary_task_id,
                        col(OrgTaskSourceRecord.required).is_(True),
                    ).order_by(col(OrgTaskSourceRecord.source_task_id))
                )
            ).scalars().all()
            blockers = []
            for source in sources:
                task = await session.get(OrgTaskRecord, source.source_task_id)
                review = await self._get_latest_review_row(session, source.source_task_id)
                if task is not None and _is_accepted_task(task.status, review):
                    continue
                blockers.append({
                    "task_id": source.source_task_id,
                    "task_status": task.status if task is not None else None,
                    "review_status": review.review_status if review is not None else None,
                    "reviewer_team_id": (
                        review.reviewer_team_id if review is not None else task.creator_team_id if task else None
                    ),
                })
            return blockers

    async def get_summary_inputs(
        self,
        *,
        summary_task_id: str,
        requester_team_id: str,
    ) -> dict[str, Any] | None:
        """Return bound source outputs only to the Summary Team assigned to this execution."""
        await self.initialize()
        async with self._read() as session:
            if not await self._can_accept_work(session, requester_team_id):
                return None
            summary = await session.get(OrgTaskRecord, summary_task_id)
            if (
                summary is None
                or summary.organization_id != self.organization_id
                or summary.task_type != "organization.summary"
            ):
                return None
            execution = (
                (
                    await session.execute(
                        select(OrgSummaryExecutionRecord).where(
                            col(OrgSummaryExecutionRecord.organization_id) == self.organization_id,
                            col(OrgSummaryExecutionRecord.summary_task_id) == summary_task_id,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if execution is None:
                return None
            if summary.assigned_team_id != requester_team_id:
                return None
            if execution.summary_team_id != requester_team_id:
                return None
            if execution.root_task_id != summary.root_task_id:
                return None
            root = await session.get(OrgTaskRecord, execution.root_task_id)
            if root is None or root.organization_id != self.organization_id:
                return None
            root_task = self._to_task(root)
            stmt = select(OrgTaskSourceRecord).where(col(OrgTaskSourceRecord.summary_task_id) == summary_task_id)
            source_rows = (await session.execute(stmt)).scalars().all()
            sources = []
            for source_row in source_rows:
                task_row = await session.get(OrgTaskRecord, source_row.source_task_id)
                if task_row is None or task_row.organization_id != self.organization_id:
                    continue
                review_row = await self._get_latest_review_row(session, task_row.task_id)
                sources.append(
                    {
                        "source": self._to_source(source_row).model_dump(),
                        "task": self._to_task(task_row).model_dump(),
                        "review": self._to_review(review_row).model_dump() if review_row is not None else None,
                    }
                )
            return {
                "execution_id": execution.execution_id,
                "root_task_id": execution.root_task_id,
                "root_task": {
                    "task_id": root_task.task_id,
                    "title": root_task.title,
                    "description": root_task.description,
                    "output_spec": root_task.output_spec.model_dump() if root_task.output_spec is not None else None,
                },
                "summary_task": self._to_task(summary).model_dump(),
                "source_tasks": sources,
            }

    async def _publish_task_created(self, task: OrgTask) -> None:
        await self._publish_event(
            OrgTaskCreatedEvent(
                organization_id=self.organization_id,
                team_id=task.created_by.team_id,
                leader_id=task.created_by.creator_id if task.created_by.creator_type == "team_leader" else None,
                task_id=task.task_id,
                parent_task_id=task.parent_task_id,
                root_task_id=task.root_task_id,
            )
        )

    async def _publish_task_delegated(
        self,
        task: OrgTask,
        from_team_id: str,
        to_team_id: str,
    ) -> None:
        await self._publish_event(
            OrgTaskDelegatedEvent(
                organization_id=self.organization_id,
                team_id=from_team_id,
                task_id=task.task_id,
                delegated_by_team_id=from_team_id,
                delegated_to_team_id=to_team_id,
            ),
            team_inbox_id=to_team_id,
        )

    async def _publish_event(
        self,
        event: BaseOrgEvent,
        *,
        team_inbox_id: str | None = None,
        persist: bool = True,
    ) -> None:
        message = OrgEventMessage.from_event(event)
        # Keep a compact durable activity trail for the web UI and for
        # post-run inspection.  Transport delivery remains best effort.
        try:
            if persist:
                async with self._write() as session:
                    session.add(
                        OrgTaskEventRecord(
                            event_id=f"org-event-{uuid.uuid4().hex[:12]}",
                            organization_id=self.organization_id,
                            event_type=message.event_type,
                            task_id=message.payload.get("task_id"),
                            team_id=message.payload.get("team_id"),
                            leader_id=message.payload.get("leader_id"),
                            payload_json=_json_dumps(message.payload),
                            created_at=get_current_time(),
                        )
                    )
                    await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("Failed to persist organization activity event", exc_info=True)

        if self.messager is None:
            return
        session_id = self.session_id or get_session_id()
        if not session_id:
            return
        try:
            wire_message = EventMessage.model_validate(message.model_dump())
            await self.messager.publish(OrgTopic.ORG.build(session_id, self.organization_id), wire_message)
            if isinstance(
                event,
                (
                    OrgTaskCreatedEvent,
                    OrgTaskDescriptionRevisionRequestedEvent,
                    OrgTaskDescriptionRevisedEvent,
                    OrgTaskClaimedEvent,
                    OrgTaskDelegatedEvent,
                    OrgTaskCompletedEvent,
                    OrgTaskFailedEvent,
                    OrgTaskReviewRequestedEvent,
                    OrgTaskReviewedEvent,
                    OrgSummaryTaskCreatedEvent,
                ),
            ):
                await self.messager.publish(OrgTopic.TASK.build(session_id, self.organization_id), wire_message)
            if isinstance(event, OrgLeaderMessageEvent):
                await self.messager.publish(OrgTopic.LEADER.build(session_id, self.organization_id), wire_message)
            # Leader inbox delivery is owned by TransportAPI.deliver; skip duplicate TEAM_INBOX publish.
            if team_inbox_id and not isinstance(event, OrgLeaderMessageEvent):
                await self.messager.publish(
                    OrgTopic.TEAM_INBOX.build(session_id, self.organization_id, team_inbox_id),
                    wire_message,
                )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to publish organization event event_type=%s task_id=%s organization_id=%s",
                message.event_type,
                message.payload.get("task_id"),
                self.organization_id,
                exc_info=True,
            )

    async def publish_event(self, event: BaseOrgEvent, *, team_inbox_id: str | None = None) -> None:
        """Publish an organization lifecycle event through the configured transport."""

        await self._publish_event(event, team_inbox_id=team_inbox_id)

    @staticmethod
    def _to_task(row: OrgTaskRecord) -> OrgTask:
        output_spec = _json_loads(row.output_spec_json, None)
        output_context = _json_loads(row.output_context_json, None)
        aggregation_payload = _json_loads(row.aggregation_json, None)
        status, failure_code = OrgTaskManager._task_status_from_row(row)
        return OrgTask(
            unclaimed=OrgTaskManager._unclaimed_state(row),
            recreated_from_task_id=row.recreated_from_task_id,
            task_id=row.task_id,
            parent_task_id=_normalize_parent_task_id(row.parent_task_id),
            root_task_id=row.root_task_id,
            created_by=OrgTaskCreator(
                creator_type=row.creator_type,
                creator_id=row.creator_id,
                organization_id=row.organization_id,
                team_id=row.creator_team_id,
            ),
            status=status,
            created_at=row.created_at,
            updated_at=row.updated_at,
            title=row.title,
            description=row.description,
            task_type=row.task_type,
            required_capabilities=_json_loads(row.required_capabilities_json, []),
            assignment=OrgAssignment(
                assignment_type=OrgAssignmentType(row.assignment_type),
                team_id=row.assigned_team_id,
                assigned_by_team_id=row.assigned_by_team_id,
                assigned_at=row.assigned_at,
            ),
            aggregation=OrgTaskAggregationConfig.model_validate(aggregation_payload) if aggregation_payload else None,
            output_spec=OrgTaskOutputSpec.model_validate(output_spec) if output_spec else None,
            output_context=OrgTaskOutputContext.model_validate(output_context) if output_context else None,
            output_abstract=row.output_abstract,
            failure_code=failure_code,
            failure_reason=row.failure_reason,
            failed_at=row.failed_at,
            metadata=_json_loads(row.metadata_json, {}),
        )

    @staticmethod
    def _task_status_from_row(row: OrgTaskRecord) -> tuple[OrgTaskStatus, OrgTaskFailureCode | None]:
        legacy_failure = ORG_TASK_LEGACY_STATUS_FAILURE_CODES.get(row.status)
        if legacy_failure is not None:
            return OrgTaskStatus.FAILED, legacy_failure

        failure_code: OrgTaskFailureCode | None = None
        if row.failure_code:
            try:
                failure_code = OrgTaskFailureCode(row.failure_code)
            except ValueError:
                logger.warning(
                    "Unknown org task failure_code=%r task_id=%s; treating as None",
                    row.failure_code,
                    row.task_id,
                )

        try:
            return OrgTaskStatus(row.status), failure_code
        except ValueError:
            logger.warning(
                "Unknown org task status=%r task_id=%s; degrading to FAILED",
                row.status,
                row.task_id,
            )
            return OrgTaskStatus.FAILED, failure_code

    @staticmethod
    def _to_review(row: OrgTaskReviewRecord) -> OrgTaskReview:
        return OrgTaskReview(
            review_id=row.review_id,
            task_id=row.task_id,
            reviewer_team_id=row.reviewer_team_id,
            review_status=OrgTaskReviewStatus(row.review_status),
            verdict=row.verdict,
            required_changes=_json_loads(row.required_changes_json, []),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _to_source(row: OrgTaskSourceRecord) -> OrgTaskSource:
        return OrgTaskSource(
            summary_task_id=row.summary_task_id,
            source_task_id=row.source_task_id,
            source_role=row.source_role,
            required=row.required,
            created_at=row.created_at,
        )

    @staticmethod
    async def _get_latest_review_row(session: Any, task_id: str) -> OrgTaskReviewRecord | None:
        stmt = (
            select(OrgTaskReviewRecord)
            .where(col(OrgTaskReviewRecord.task_id) == task_id)
            .order_by(col(OrgTaskReviewRecord.updated_at).desc())
            .limit(1)
        )
        return (await session.execute(stmt)).scalars().first()

    @staticmethod
    def _coerce_output_spec(value: OrgTaskOutputSpec | dict[str, Any] | None) -> OrgTaskOutputSpec | None:
        if value is None:
            return None
        if isinstance(value, OrgTaskOutputSpec):
            return value
        return OrgTaskOutputSpec.model_validate(value)

    @staticmethod
    def _coerce_output_context(value: OrgTaskOutputContext | dict[str, Any] | None) -> OrgTaskOutputContext | None:
        if value is None:
            return None
        if isinstance(value, OrgTaskOutputContext):
            return value
        return OrgTaskOutputContext.model_validate(value)


__all__ = ["OrgTaskManager", "OrgTaskOpResult"]
