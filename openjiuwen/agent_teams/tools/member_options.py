# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Structured TeamMember options helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MemberLifetime = Literal["shutdown", "dormant"]


class MemberModelRef(BaseModel):
    """Lightweight model-pool reference stored on a team member."""

    model_name: str | None = None
    model_index: int | None = None
    route_tag: str | None = None
    """``fallback_tag`` pinning a model-group member to one model."""


class MemberBuiltinModel(BaseModel):
    """Built-in CLI model (and effort) an external-CLI member runs on its own login."""

    model: str
    effort: str | None = None


class MemberServedModel(BaseModel):
    """A model a model-group member was routed to, from ``since`` (ms epoch) on."""

    model: str
    since: int


# Served-model history entries kept per member: enough to tell a user about
# recent switches, bounded so a flapping route cannot grow the row.
MAX_SERVED_MODELS = 5


class MemberWorktreeOptions(BaseModel):
    """Worktree isolation options stored on a team member."""

    isolation: str | None = None
    path: str | None = None
    session_id: str | None = None
    project_hash: str | None = None
    managed_root: str | None = None
    worktree_branch: str | None = None
    head_commit: str | None = None


class MemberAgentTemplate(BaseModel):
    """The expert template a member was spawned from (``spawn_expert``).

    Persisted so the member rebuilds from the row alone — in a subprocess, on
    cold recovery, after the package was upgraded or removed. A native member
    carries ``snapshot``; an external-CLI member carries ``external_cli``.
    """

    model_config = ConfigDict(extra="allow")

    ref: dict[str, Any] = Field(default_factory=dict)
    """``{"name": ..., "group": ...}`` (``ExpertRef.to_dict()``)."""
    version: str = ""
    """Template version at spawn time; empty when unknown."""
    snapshot: dict[str, Any] | None = None
    """Capability snapshot (``AgentTemplateSpec`` without prompt sections) of a native member."""
    external_cli: dict[str, Any] | None = None
    """Merged ``ExternalCliAgentSpec`` JSON of an external-CLI member."""


class TeamMemberOptions(BaseModel):
    """Extensible per-member configuration blob persisted in TeamMember.options."""

    model_config = ConfigDict(extra="allow")

    model_ref: MemberModelRef | None = None
    fallback_model_ref: MemberModelRef | None = None
    builtin_model: MemberBuiltinModel | None = None
    served_models: list[MemberServedModel] | None = Field(
        default=None,
        description=(
            "Models the team's model group routed this member to, oldest first, one "
            "entry per change of model (bounded). Written only on a model-group pool."
        ),
    )
    cli_agent: str | None = None
    worktree: MemberWorktreeOptions | None = None
    lifetime: MemberLifetime | None = Field(
        default=None,
        description=(
            "Retirement policy for a task-scoped member (scheduled dispatch only, "
            "set by create_task's inline `member`). None = resident, the leader "
            "retires it explicitly. 'shutdown' / 'dormant' name the state the "
            "member settles into once the scheduler finds nothing left on its board."
        ),
    )
    goal: bool | None = Field(
        default=None,
        description=(
            "Per-member goal-mode switch. None follows the team's member_goal; "
            "False opts this member out. Has no effect when the team has no member_goal."
        ),
    )
    permissions_override: dict[str, str] | None = Field(
        default=None,
        description=(
            "Per-member permission narrowing from spawn_teammate.permissions. "
            "Flat {tool_name: level_string} dict fed to narrow_permissions "
            "to tighten the base config. None when no override was specified."
        ),
    )
    agent_template: MemberAgentTemplate | None = None


def load_member_options(raw: str | None) -> TeamMemberOptions:
    """Parse a TeamMember.options JSON string."""
    if not raw:
        return TeamMemberOptions()
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return TeamMemberOptions()
    if not isinstance(data, dict):
        return TeamMemberOptions()
    try:
        return TeamMemberOptions.model_validate(data)
    except ValueError:
        return TeamMemberOptions()


def dump_member_options(options: TeamMemberOptions) -> str | None:
    """Serialize options, returning None for an empty config."""
    data = options.model_dump(mode="json", exclude_none=True)
    if not data:
        return None
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _model_ref_from_mapping(value: Mapping[str, Any] | None) -> MemberModelRef | None:
    if not value:
        return None
    return MemberModelRef(
        model_name=value.get("model_name") if isinstance(value.get("model_name"), str) else None,
        model_index=value.get("model_index") if isinstance(value.get("model_index"), int) else None,
        route_tag=value.get("route_tag") if isinstance(value.get("route_tag"), str) else None,
    )


def _model_ref_from_json(raw: str | None) -> MemberModelRef | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return _model_ref_from_mapping(data)


def merge_legacy_member_options(
    *,
    options: str | None = None,
    model_ref: Mapping[str, Any] | None = None,
    model_ref_json: str | None = None,
) -> str | None:
    """Build options JSON while preserving the legacy model-ref column input."""
    parsed = load_member_options(options)
    if parsed.model_ref is None:
        parsed.model_ref = _model_ref_from_mapping(model_ref) or _model_ref_from_json(model_ref_json)
    return dump_member_options(parsed)


def build_member_options(
    *,
    model_ref: Mapping[str, Any] | None = None,
    fallback_model_ref: Mapping[str, Any] | None = None,
    builtin_model: MemberBuiltinModel | None = None,
    cli_agent: str | None = None,
    worktree: MemberWorktreeOptions | None = None,
    worktree_isolation: str | None = None,
    worktree_path: str | None = None,
    permissions_override: dict[str, str] | None = None,
    lifetime: MemberLifetime | None = None,
    agent_template: MemberAgentTemplate | None = None,
    goal: bool | None = None,
) -> str | None:
    """Build a TeamMember.options JSON string for new writes."""
    parsed = TeamMemberOptions()
    parsed.goal = goal
    parsed.agent_template = agent_template
    parsed.lifetime = lifetime
    parsed.model_ref = _model_ref_from_mapping(model_ref)
    parsed.fallback_model_ref = _model_ref_from_mapping(fallback_model_ref)
    parsed.builtin_model = builtin_model
    parsed.cli_agent = cli_agent
    if worktree is not None:
        parsed.worktree = worktree
    elif worktree_isolation or worktree_path:
        parsed.worktree = MemberWorktreeOptions(
            isolation=worktree_isolation,
            path=worktree_path,
        )
    if permissions_override:
        parsed.permissions_override = permissions_override
    return dump_member_options(parsed)


def set_member_worktree_options(
    raw_options: str | None,
    worktree: MemberWorktreeOptions | None = None,
    *,
    isolation: str | None = None,
    worktree_path: str | None = None,
) -> str | None:
    """Replace the worktree section inside a TeamMember.options JSON string."""
    parsed = load_member_options(raw_options)
    if worktree is not None:
        parsed.worktree = worktree
    elif isolation or worktree_path:
        parsed.worktree = MemberWorktreeOptions(isolation=isolation, path=worktree_path)
    else:
        parsed.worktree = None
    return dump_member_options(parsed)


def set_member_builtin_model(raw_options: str | None, builtin_model: MemberBuiltinModel | None) -> str | None:
    """Replace the built-in model section inside a TeamMember.options JSON string."""
    parsed = load_member_options(raw_options)
    parsed.builtin_model = builtin_model
    return dump_member_options(parsed)


def append_member_served_model(raw_options: str | None, model: str, since: int) -> str | None:
    """Record that a model-group member was routed to ``model`` from ``since`` on.

    A model equal to the latest entry is not a change and leaves the options
    as they are; the history keeps the newest ``MAX_SERVED_MODELS`` entries.
    """
    parsed = load_member_options(raw_options)
    history = parsed.served_models or []
    if history and history[-1].model == model:
        return raw_options
    parsed.served_models = [*history, MemberServedModel(model=model, since=since)][-MAX_SERVED_MODELS:]
    return dump_member_options(parsed)


def set_member_permissions_override(
    raw_options: str | None,
    *,
    permissions_override: dict[str, str] | None,
) -> str | None:
    """Replace the permissions_override section inside a TeamMember.options JSON string."""
    parsed = load_member_options(raw_options)
    parsed.permissions_override = permissions_override
    return dump_member_options(parsed)


def clear_member_model_ref_for_model(
    raw_options: str | None,
    model_name: str,
) -> tuple[bool, str | None]:
    """Drop the model reference of a member that was assigned ``model_name``.

    The member follows the team's default model again after its next start.
    A reference to any other model, and every other option, is left as it is.

    Returns:
        Whether the reference was dropped, and the new options JSON.
    """
    parsed = load_member_options(raw_options)
    if parsed.model_ref is None or parsed.model_ref.model_name != model_name:
        return False, raw_options
    parsed.model_ref = None
    return True, dump_member_options(parsed)


def get_member_options(record: object) -> TeamMemberOptions:
    """Read options from a DB-like record."""
    return load_member_options(_record_value(record, "options"))


def get_member_model_ref(record: object) -> MemberModelRef | None:
    """Return the member's model reference from options."""
    return get_member_options(record).model_ref


def get_member_fallback_model_ref(record: object) -> MemberModelRef | None:
    """Return the member's authentication fallback model reference."""
    return get_member_options(record).fallback_model_ref


def promote_member_fallback_model(raw_options: str | None) -> str | None:
    """Promote a member's fallback model to its active model reference.

    The fallback is an external endpoint, so a built-in model chosen for the
    CLI's own login no longer applies and is dropped.
    """
    parsed = load_member_options(raw_options)
    if parsed.fallback_model_ref is None:
        return raw_options
    parsed.model_ref = parsed.fallback_model_ref.model_copy()
    parsed.builtin_model = None
    return dump_member_options(parsed)


def get_member_builtin_model(record: object) -> MemberBuiltinModel | None:
    """Return the member's built-in CLI model selection from options."""
    return get_member_options(record).builtin_model


def get_member_served_models(record: object) -> list[MemberServedModel]:
    """Return the models the team's model group routed the member to, oldest first."""
    return get_member_options(record).served_models or []


def get_member_cli_agent(record: object) -> str | None:
    """Return the external CLI backend name from options."""
    return get_member_options(record).cli_agent


def get_member_worktree(record: object) -> MemberWorktreeOptions | None:
    """Return the member's worktree options from options."""
    return get_member_options(record).worktree


def get_member_goal(record: object) -> bool | None:
    """Return the member's own goal-mode switch from options.

    ``None`` means the member follows the team's ``member_goal``.
    """
    return get_member_options(record).goal


def get_member_permissions_override(record: object) -> dict[str, str] | None:
    """Return the member's permissions override from options.

    A flat ``{tool_name: level_string}`` dict — e.g.
    ``{"bash": "deny", "write_file": "ask"}``.  ``None`` when no
    override was specified at spawn time.
    """
    return get_member_options(record).permissions_override


def _record_value(record: object, key: str) -> Any:
    if isinstance(record, Mapping):
        return record.get(key)
    return getattr(record, key, None)


def get_member_agent_template(record: object) -> MemberAgentTemplate | None:
    """Return the expert template the member was spawned from, or None."""
    return get_member_options(record).agent_template


def get_member_lifetime(record: object) -> MemberLifetime | None:
    """Return the member's retirement policy from options (None = resident)."""
    return get_member_options(record).lifetime
