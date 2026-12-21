# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Per-team state namespace stored in agent team session checkpoints.

Session state organises per-team data under a dedicated ``teams`` bucket
keyed by ``team_name``. Each bucket holds the persisted spec, runtime
context, allocator state, and lifecycle hint for one team.

    state["teams"][team_name] = {
        "spec": ...,                      # TeamAgentSpec.model_dump()
        "context": ...,                   # TeamRuntimeContext.model_dump()
        "model_allocator_state": ...,     # optional
        "lifecycle": "running"|"paused",  # optional, written by pause path
        "db_state": "pending_create"|"created"|"cleaned",
        "pending_resume": {"query": ...}, # optional, set by pause / consumed by start
        "pending_model_remap": "name",    # optional, old session model awaiting member migration
        "checkpoints": {name: count},     # optional, named fork snapshots
    }

``pending_resume`` is what makes ``pause -> stop -> start`` equivalent to
``pause -> resume``: the leader's paused round stops at a clean inner-iteration
boundary and its context is committed on teardown, so a cold-started harness only
needs this marker (and the round's originating query) to continue it in place.

The query is **not** replayed into the continuation's context — that comes back
from the checkpoint. It drives the rounds that *follow* the continuation: a
task-plan continuation, or a failure retry. Without it a cold-resumed leader
stops after one round and never works off the rest of its plan.

This module owns access to that namespace; recovery and runtime code call
into here rather than poking dict keys directly. ``session.update_state``
performs a shallow merge on the top level, so writes here always read the
current ``teams`` map, mutate it, and write the whole map back.
"""

from __future__ import annotations

from typing import Any

TEAMS_KEY = "teams"
TEAM_PENDING_RESUME_KEY = "pending_resume"
TEAM_PENDING_MODEL_REMAP_KEY = "pending_model_remap"
TEAM_DB_STATE_KEY = "db_state"
TEAM_CHECKPOINTS_KEY = "checkpoints"
TEAM_DB_STATE_PENDING_CREATE = "pending_create"
TEAM_DB_STATE_CREATED = "created"
TEAM_DB_STATE_CLEANED = "cleaned"


def read_teams_bucket(session) -> dict[str, dict[str, Any]]:
    """Return the full teams namespace, or an empty dict if absent."""
    teams = session.get_state(TEAMS_KEY)
    if not isinstance(teams, dict):
        return {}
    return teams


def read_team_namespace(session, team_name: str) -> dict[str, Any] | None:
    """Return the per-team bucket, or ``None`` when not persisted."""
    bucket = read_teams_bucket(session).get(team_name)
    if not isinstance(bucket, dict):
        return None
    return bucket


def read_team_names_in_session(session) -> list[str]:
    """List the team names persisted in the session."""
    return list(read_teams_bucket(session).keys())


def write_team_namespace(session, team_name: str, payload: dict[str, Any]) -> None:
    """Replace the per-team bucket with ``payload`` (full overwrite)."""
    teams = dict(read_teams_bucket(session))
    teams[team_name] = dict(payload)
    session.update_state({TEAMS_KEY: teams})


def merge_team_namespace(session, team_name: str, partial: dict[str, Any]) -> None:
    """Merge ``partial`` into the per-team bucket (creating it if absent)."""
    teams = dict(read_teams_bucket(session))
    bucket = dict(teams.get(team_name) or {})
    bucket.update(partial)
    teams[team_name] = bucket
    session.update_state({TEAMS_KEY: teams})


def read_team_db_state(session, team_name: str) -> str | None:
    """Return the persisted team DB lifecycle state, if present."""
    bucket = read_team_namespace(session, team_name)
    if bucket is None:
        return None
    value = bucket.get(TEAM_DB_STATE_KEY)
    if not isinstance(value, str):
        return None
    return value


def merge_team_db_state(session, team_name: str, state: str) -> None:
    """Persist the DB lifecycle state in the per-team bucket."""
    merge_team_namespace(session, team_name, {TEAM_DB_STATE_KEY: state})


def read_pending_resume(session, team_name: str) -> dict[str, Any] | None:
    """Return the pending cold-resume payload, or ``None`` when absent."""
    bucket = read_team_namespace(session, team_name)
    if bucket is None:
        return None
    value = bucket.get(TEAM_PENDING_RESUME_KEY)
    if not isinstance(value, dict):
        return None
    return value


def merge_pending_resume(session, team_name: str, payload: dict[str, Any]) -> None:
    """Record what a later cold start needs to continue the paused round."""
    merge_team_namespace(session, team_name, {TEAM_PENDING_RESUME_KEY: dict(payload)})


def clear_pending_resume(session, team_name: str) -> bool:
    """Drop the pending-resume marker once consumed. ``True`` when removed."""
    teams = dict(read_teams_bucket(session))
    bucket = dict(teams.get(team_name) or {})
    if bucket.pop(TEAM_PENDING_RESUME_KEY, None) is None:
        return False
    teams[team_name] = bucket
    session.update_state({TEAMS_KEY: teams})
    return True


def read_pending_model_remap(session, team_name: str) -> str | None:
    """Return the old session model name awaiting a member migration, if any."""
    bucket = read_team_namespace(session, team_name)
    if bucket is None:
        return None
    value = bucket.get(TEAM_PENDING_MODEL_REMAP_KEY)
    if not isinstance(value, str) or not value:
        return None
    return value


def merge_pending_model_remap(session, team_name: str, model_name: str) -> None:
    """Record the old session model that member rows still have to leave.

    The marker is written when a rebuild finds that the session model was
    switched while the team was stopped. Member rows still assigned to the
    old model are migrated when the leader starts, and the marker is cleared
    only after that migration, so an interrupted migration is repeated.
    """
    merge_team_namespace(session, team_name, {TEAM_PENDING_MODEL_REMAP_KEY: model_name})


def clear_pending_model_remap(session, team_name: str) -> None:
    """Drop the migration marker once consumed.

    Session state merges nested maps instead of replacing them, so a key
    cannot be removed by rewriting the bucket without it. The marker is
    therefore cleared by overwriting it with ``None``, which readers treat
    as absent.
    """
    merge_team_namespace(session, team_name, {TEAM_PENDING_MODEL_REMAP_KEY: None})


def read_team_checkpoints(session, team_name: str) -> dict[str, dict] | None:
    """Return the persisted named checkpoints for a team, or ``None`` when absent.

    Each checkpoint is a record ``{"count": int, "description": str,
    "created_by": str}``. Legacy blobs that still hold a bare ``int`` count
    are coerced to a record with empty description / creator so cold
    recovery never breaks on an old format.
    """
    bucket = read_team_namespace(session, team_name)
    if bucket is None:
        return None
    raw = bucket.get(TEAM_CHECKPOINTS_KEY)
    if not isinstance(raw, dict):
        return None
    result: dict[str, dict] = {}
    for name, value in raw.items():
        if not isinstance(name, str):
            continue
        if isinstance(value, int):
            result[name] = {"count": value, "description": "", "created_by": ""}
        elif isinstance(value, dict) and isinstance(value.get("count"), int):
            result[name] = {
                "count": value["count"],
                "description": str(value.get("description") or ""),
                "created_by": str(value.get("created_by") or ""),
            }
    return result


def merge_team_checkpoints(session, team_name: str, mapping: dict[str, dict]) -> None:
    """Replace the team bucket's named-checkpoint mapping (whole overwrite)."""
    merge_team_namespace(session, team_name, {TEAM_CHECKPOINTS_KEY: dict(mapping)})


def remove_team_namespace(session, team_name: str) -> bool:
    """Drop the per-team bucket. Returns ``True`` when removed."""
    teams = dict(read_teams_bucket(session))
    if team_name not in teams:
        return False
    del teams[team_name]
    session.update_state({TEAMS_KEY: teams})
    return True


__all__ = [
    "TEAMS_KEY",
    "TEAM_PENDING_RESUME_KEY",
    "TEAM_DB_STATE_KEY",
    "TEAM_DB_STATE_PENDING_CREATE",
    "TEAM_DB_STATE_CREATED",
    "TEAM_DB_STATE_CLEANED",
    "TEAM_CHECKPOINTS_KEY",
    "read_team_db_state",
    "read_team_checkpoints",
    "merge_team_checkpoints",
    "read_teams_bucket",
    "read_team_namespace",
    "read_team_names_in_session",
    "write_team_namespace",
    "merge_team_namespace",
    "merge_team_db_state",
    "read_pending_resume",
    "merge_pending_resume",
    "clear_pending_resume",
    "remove_team_namespace",
]
