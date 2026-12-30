# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only team completion event and invocation-scoped trajectory snapshots."""
from __future__ import annotations

import asyncio
import copy
import logging
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator
from weakref import WeakKeyDictionary

from openjiuwen.agent_teams.extensions.ops import bind_team_scope
from openjiuwen.core.events.types import Event, SessionContext

logger = logging.getLogger(__name__)
TEAM_COMPLETED = "team.completed"
_ACCESS: WeakKeyDictionary = WeakKeyDictionary()
_ACTIVE: dict[int, TeamCapture] = {}
_PENDING: set[asyncio.Task] = set()
_SNAPSHOT: ContextVar[TeamSnapshot | None] = ContextVar("team_completed_snapshot", default=None)


@dataclass(frozen=True, slots=True)
class TeamCompletedInput:
    team_name: str
    session_id: str
    round_id: str
    completion_reason: str
    accepted: bool
    snapshot_id: str | None


@dataclass(frozen=True, slots=True)
class TeamTrajectoryItem:
    round_id: str
    subject_id: str
    member_name: str
    team_role: str
    sequence: int
    message: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TeamTrajectoryPage:
    items: tuple[TeamTrajectoryItem, ...]
    next_cursor: str | None


@dataclass
class TeamSnapshot:
    event: TeamCompletedInput
    records: tuple[TeamTrajectoryItem, ...]
    authorize: Callable
    expires: float = field(default_factory=lambda: time.monotonic() + 120)
    cursors: dict[str, tuple[tuple, int]] = field(default_factory=dict)
    live: bool = True


def bind_trajectory_provider(bus: Any, provider: Callable) -> None:
    """Bind a host capability factory. No binding grants access by default."""
    _ACCESS[bus] = provider


async def trajectory(
    ops: Any, *, snapshot_id: str, team_role: str | None = None,
    member_name: str | None = None, team_name: str | None = None,
    session_id: str | None = None, round_id: str | None = None,
    limit: int = 50, cursor: str | None = None,
) -> TeamTrajectoryPage:
    """Read one page from the current handler's authorized frozen snapshot."""
    state = _SNAPSHOT.get()
    if not state or not state.live or time.monotonic() >= state.expires:
        raise PermissionError("Team snapshot expired")
    event = state.event
    if not snapshot_id or snapshot_id != event.snapshot_id:
        raise PermissionError("Team snapshot outside invocation scope")
    if not ops.session_context or ops.session_context.session_id != event.session_id or not ops.package_metadata:
        raise PermissionError("Team snapshot outside invocation scope")
    for given, expected in (
        (session_id, event.session_id), (team_name, event.team_name), (round_id, event.round_id),
    ):
        if given is not None and given != expected:
            raise PermissionError("Team snapshot outside invocation scope")
    if team_role not in (None, "leader", "member") or type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Invalid trajectory filters")
    permitted = state.authorize(ops, event)
    if not permitted or (member_name is not None and member_name not in permitted):
        raise PermissionError("Team trajectory not authorized")
    key = (id(ops.package_metadata), snapshot_id, team_role, member_name, tuple(sorted(permitted)))
    offset = 0
    if cursor is not None:
        bound, offset = state.cursors.get(cursor, (None, 0))
        if bound != key:
            raise ValueError("Invalid trajectory cursor")
    records = []
    for record in state.records:
        if record.member_name not in permitted:
            continue
        if member_name is not None and record.member_name != member_name:
            continue
        if team_role is not None and record.team_role != team_role:
            continue
        records.append(record)
    end = offset + limit
    token = None
    if end < len(records):
        token = secrets.token_urlsafe(20)
        state.cursors[token] = (key, end)
    return TeamTrajectoryPage(copy.deepcopy(tuple(records[offset:end])), token)


def register_completion_event(bus: Any) -> None:
    from openjiuwen.agent_teams.extensions.models import TeamMonitorEventOutput

    async def finish(event, ops, next_handler):
        return TeamMonitorEventOutput()

    bus.register_event_type(
        TEAM_COMPLETED, lambda data, pattern: isinstance(data, TeamCompletedInput) and not pattern,
        finish, input_validator=lambda data: isinstance(data, TeamCompletedInput),
        output_validator=lambda value: isinstance(value, TeamMonitorEventOutput),
    )


def _complete_tool_pairs(calls: list, results: list, tool_times: dict) -> bool:
    """Each call needs a unique ID, one result and a corresponding tool span."""
    call_ids = set(calls)
    if not all(calls) or len(call_ids) != len(calls) or len(calls) != len(results):
        return False
    return call_ids == set(results) and call_ids.issubset(tool_times)


def project_records(data: Any, capture: TeamCapture) -> tuple[TeamTrajectoryItem, ...]:
    """Project each actor separately so parallel tool call IDs cannot collide."""
    from openjiuwen.agent_evolving.trajectory.model import Trajectory
    from openjiuwen.agent_evolving.trajectory.messages import trajectory_to_messages
    from openjiuwen.agent_evolving.trajectory.spans import iter_spans, read_tool_call, span_attributes, span_sort_key
    from openjiuwen.agent_evolving.trajectory.team import span_category
    from openjiuwen.extensions.observability.semconv import OJ_EXECUTION_SUBJECT_ID, OJ_EXECUTION_SUBJECT_KIND

    groups: dict[tuple[str, str, str], list] = {}
    prefix = f"team-member:{capture.session}:{capture.team}:"
    for span in iter_spans(data):
        attrs = span_attributes(span)
        role = {"team_leader": "leader", "team_member": "member"}.get(attrs.get(OJ_EXECUTION_SUBJECT_KIND))
        subject = str(attrs.get(OJ_EXECUTION_SUBJECT_ID) or "")
        if role and subject.startswith(prefix):
            name = subject[len(prefix):]
            groups.setdefault((subject, name, role), []).append(span)
    resource = data.to_otlp()["resourceSpans"][0]["resource"]
    result = []
    for (subject, name, role), spans in groups.items():
        spans.sort(key=span_sort_key)
        payload = {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": spans}]}]}
        messages = trajectory_to_messages(Trajectory.from_otlp(payload), invoke_local=True)
        cleaned = capture.access.filter_messages(name, role, messages)
        calls = [item.get("id") for m in cleaned for item in m.get("tool_calls", [])]
        results = [m.get("tool_call_id") for m in cleaned if m.get("role") == "tool"]
        tool_times = {read_tool_call(s).get("id"): span_sort_key(s)[0] for s in spans if span_category(s) == "tool"}
        if not _complete_tool_pairs(calls, results, tool_times):
            logger.warning("Skipping incomplete team trajectory subject=%s", name)
            continue
        requests = iter(span_sort_key(s)[0] for s in spans if span_category(s) == "llm")
        stamp = span_sort_key(spans[0])[0]
        for msg in cleaned:
            if msg["role"] == "assistant":
                stamp = max(stamp, next(requests, stamp))
            elif msg["role"] == "tool":
                stamp = max(stamp, tool_times[msg["tool_call_id"]])
            result.append(TeamTrajectoryItem(capture.uid, subject, name, role, stamp, msg))
    result.sort(key=lambda row: row.sequence)
    return tuple(replace(row, sequence=i) for i, row in enumerate(result))


@dataclass
class TeamCapture:
    bus: Any
    session: str
    team: str
    access: Any
    uid: str
    processor: Any = None
    subscription: Any = None
    started_ms: int = field(default_factory=lambda: time.time_ns() // 1_000_000)
    completed: bool = False

    def close(self) -> None:
        try:
            if self.subscription is not None:
                self.processor.unsubscribe(self.subscription)
                self.subscription = None
        except Exception:
            logger.exception("Could not release team subscription")
        try:
            if self.access is not None:
                self.access.close()
        except Exception:
            logger.exception("Could not release team capture")

    async def publish(self, accepted: bool, data: Any) -> None:
        state = None
        try:
            records = ()
            if data is not None:
                try:
                    records = await asyncio.to_thread(project_records, data, self)
                except Exception:
                    logger.exception("Cannot project team snapshot")
            event = TeamCompletedInput(
                self.team, self.session, self.uid, "completed" if accepted else "not_accepted",
                accepted, secrets.token_urlsafe(24) if records else None,
            )
            state = TeamSnapshot(event, records, self.access.authorize if self.access else None)
            token = _SNAPSHOT.set(state)
            try:
                with bind_team_scope(self.team):
                    await self.bus.trigger(Event(TEAM_COMPLETED, event), SessionContext(session_id=self.session))
            finally:
                state.live = False
                state.cursors.clear()
                _SNAPSHOT.reset(token)
        except Exception:
            logger.exception("Team completion extension dispatch failed")
        finally:
            self.close()


@contextmanager
def team_capture_scope(agent: Any, session_id: str) -> Iterator[None]:
    """Hold one subscription across the whole leader stream, including idle periods."""
    capture = None
    key = None
    try:
        from openjiuwen.core.runner import Runner
        from openjiuwen.agent_teams.schema.team import TeamRole

        bus = Runner.get_extension_bus()
        leader_session = bus is not None and agent.role == TeamRole.LEADER and bool(session_id)
        if leader_session and agent.team_backend is not None:
            team = agent.team_backend.team_name
            key = id(agent.team_backend)
            provider = _ACCESS.get(bus)
            uid = secrets.token_hex(16)
            access = provider(session_id, team, uid) if provider else None
            capture = TeamCapture(bus, session_id, team, access, uid)
            _ACTIVE[key] = capture
            if access is not None:
                from openjiuwen.agent_teams.observability.setup import ensure_team_root
                from openjiuwen.extensions.observability.demand import get_trajectory_span_processor

                root = ensure_team_root(team, session_id=session_id)
                if root is not None and root.context.trace_id:
                    capture.processor = get_trajectory_span_processor()
                    capture.subscription = capture.processor.subscribe(
                        include_span_categories=("llm", "tool"), trace_id=f"{root.context.trace_id:032x}",
                    )
    except Exception:
        logger.exception("Unable to subscribe to team trajectory")
    try:
        yield
    finally:
        if capture is not None and _ACTIVE.get(key) is capture:
            _ACTIVE.pop(key, None)
            if not capture.completed:
                capture.close()


def publish_completed(backend: Any, snapshot: Any) -> None:
    """Detach the finished subscription before the leader can auto-pause."""
    capture = _ACTIVE.get(id(backend))
    if capture is None or capture.completed:
        return
    capture.completed = True
    try:
        changed = [status for stamp, status in snapshot.task_outcomes if stamp >= capture.started_ms]
        accepted = bool(changed) and all(status == "completed" for status in changed)
        data = None
        if capture.subscription is not None:
            data, issues = capture.processor.drain(capture.subscription)
            capture.processor.unsubscribe(capture.subscription)
            capture.subscription = None
            if issues:
                logger.warning("Incomplete team snapshot, capture issues=%s", len(issues))
                data = None
        task = asyncio.create_task(capture.publish(accepted, data), name="team-completed-dispatch")
        _PENDING.add(task)
        task.add_done_callback(_PENDING.discard)
    except Exception:
        logger.exception("Unable to detach team snapshot")
        capture.close()
