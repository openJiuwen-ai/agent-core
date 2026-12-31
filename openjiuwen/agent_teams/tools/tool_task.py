# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Task management tools: create, view, update, submit, claim, and complete."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from openjiuwen.agent_teams.message_template import task_links, unblocked_lines, upstream_lines
from openjiuwen.agent_teams.schema.status import MEMBER_DEPARTED_STATUSES, MemberMode, MemberStatus, TaskStatus
from openjiuwen.agent_teams.schema.task import TaskGraphSpec
from openjiuwen.agent_teams.timefmt import format_time_context
from openjiuwen.agent_teams.tools.database.engine import get_current_time
from openjiuwen.agent_teams.tools.database.graph import TASK_TERMINAL_STATUSES, TASK_WORKING_STATUSES
from openjiuwen.agent_teams.tools.locales import Translator
from openjiuwen.agent_teams.tools.task_manager import TeamTaskManager
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_base import TeamTool
from openjiuwen.agent_teams.tools.tool_member import (
    check_model_selectable,
    external_cli_option_properties,
    model_name_description,
    register_external_cli_member,
    register_teammate,
    validate_member_name,
)
from openjiuwen.core.common.logging import team_logger
from openjiuwen.core.foundation.tool.base import ToolCard
from openjiuwen.core.sys_operation.config import LocalWorkConfig
from openjiuwen.harness.tools.base_tool import ToolOutput

if TYPE_CHECKING:
    from openjiuwen.agent_teams.models.allocator import Allocation
    from openjiuwen.agent_teams.tools.tool_expert import ExpertTemplate, ExpertTemplateResolver


# ========== Task Management ==========


def _base_task_node_properties(t: Translator) -> dict[str, Any]:
    """Build the task fields shared by every ``create_task`` variant."""
    return {
        "task_id": {"type": "string", "description": t("create_task", "task.task_id")},
        "title": {"type": "string", "description": t("create_task", "task.title")},
        "content": {"type": "string", "description": t("create_task", "task.content")},
        "depends_on": {
            "type": "array",
            "items": {"type": "string"},
            "description": t("create_task", "task.depends_on"),
        },
        "depended_by": {
            "type": "array",
            "items": {"type": "string"},
            "description": t("create_task", "task.depended_by"),
        },
        "requires_artifacts": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Artifact paths that must exist in the team outputs directory before this task can unblock",
        },
    }


def _task_node_schema(
    properties: dict[str, Any],
    *,
    extra_required: list[str] | None = None,
) -> dict:
    """Build a per-task JSON schema from mode-specific properties.

    The mode-specific wrapper decides which properties exist. This keeps the
    schema readable at the call site instead of hiding dispatch semantics behind
    boolean flags.
    """
    return {
        "type": "object",
        "properties": properties,
        "required": ["title", "content", *(extra_required or [])],
    }


def _autonomous_task_node_schema(t: Translator) -> dict:
    """Build the autonomous create_task node schema."""
    properties = _base_task_node_properties(t)
    properties["assignee"] = {"type": "string", "description": t("create_task", "task.assignee")}
    return _task_node_schema(properties)


_MEMBER_LIFETIMES = ("shutdown", "dormant")


def _inline_member_schema(
    t: Translator,
    member_model_description: str | None = None,
    *,
    expert_enabled: bool = False,
    external_cli_properties: dict[str, Any] | None = None,
    cli_agent_enum: list[str] | None = None,
) -> dict:
    """Schema of ``create_task``'s inline ``member`` object (scheduled only, F_118).

    The five public fields are ``spawn_teammate``'s, word for word — an inline
    member *is* a teammate row, only written by ``create_task`` — so their
    descriptions are shared. ``isolation`` is ``spawn_teammate``'s too, for a
    native member that edits the repository; an external CLI member cannot
    take it. ``lifetime`` is what makes it inline: a member
    declared with its task always carries a retirement policy.
    ``member_model_description`` overrides the plain ``model_name`` prose,
    e.g. with a model group's selectable catalog. ``expert_enabled`` (the host
    injected an expert catalog, the same gate as ``spawn_expert``) adds
    ``expert`` / ``group``: the member then runs as that expert template and
    ``display_name`` / ``desc`` become optional additions to the template's own.
    ``external_cli_properties`` (the team declares external CLI kinds, the
    same gate as ``spawn_teammate``'s ``cli_agent``) adds ``cli_agent`` — the
    member runs on that CLI, as with ``spawn_teammate`` — and the
    ``external_cli`` object, for either kind of external CLI member.
    ``cli_agent_enum`` carries the declared kinds into the parameter's enum
    whenever ``external_cli_properties`` is present.
    """
    schema = {
        "type": "object",
        "properties": {
            "member_name": {"type": "string", "description": t("spawn_teammate", "member_name")},
            "display_name": {"type": "string", "description": t("spawn_teammate", "display_name")},
            "desc": {"type": "string", "description": t("spawn_teammate", "desc")},
            "prompt": {"type": "string", "description": t("spawn_teammate", "prompt")},
            "model_name": {
                "type": "string",
                "description": member_model_description or t("spawn_teammate", "model_name"),
            },
            "isolation": {
                "type": "string",
                "enum": ["worktree"],
                "description": t("create_task_scheduled", "task.member.isolation"),
            },
            "lifetime": {
                "type": "string",
                "enum": list(_MEMBER_LIFETIMES),
                "description": t("create_task_scheduled", "task.member.lifetime"),
            },
        },
        "required": ["member_name", "display_name", "desc", "lifetime"],
    }
    if expert_enabled:
        schema["properties"].update(
            {
                "expert": {"type": "string", "description": t("create_task_scheduled", "task.member.expert")},
                "group": {"type": "string", "description": t("create_task_scheduled", "task.member.group")},
            }
        )
        schema["required"] = ["member_name", "lifetime"]
    if external_cli_properties is not None:
        schema["properties"].update(
            {
                "cli_agent": {
                    "type": "string",
                    "enum": cli_agent_enum or [],
                    "description": t("create_task_scheduled", "task.member.cli_agent"),
                },
                "external_cli": {
                    "type": "object",
                    "description": t("create_task_scheduled", "task.member.external_cli"),
                    "properties": external_cli_properties,
                },
            }
        )
    return schema


def _verification_off_error(passed: list[str]) -> str:
    """Rejection for verify-gate arguments when the team's verification is off."""
    return (
        f"Cannot use {', '.join(passed)}: task verification is switched off for this team, "
        "so tasks carry no reviewers and complete without review. Write the acceptance "
        "criteria into the task content and check the result yourself."
    )


def _scheduled_review_properties(t: Translator) -> dict[str, Any]:
    """The verify-gate properties of a scheduled task node.

    ``reviewer`` is a list of structured objects; the model passes ``type``
    (+ ``instruction``) and ``reviewer_id`` is numbered per type in code
    (verifier_1, inspector_1, ...) when omitted.
    """
    return {
        "reviewer": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["verifier", "inspector", "challenger"],
                        "description": t("create_task", "task.reviewer_type"),
                    },
                    "reviewer_id": {"type": "string", "description": t("create_task", "task.reviewer_id")},
                    "instruction": {"type": "string", "description": t("create_task", "task.reviewer_instruction")},
                },
                "required": ["type"],
            },
            "description": t("create_task", "task.reviewer"),
        },
        "max_review_rounds": {
            "type": "integer",
            "minimum": 1,
            "description": t("create_task", "task.max_review_rounds"),
        },
    }


def _scheduled_task_node_schema(
    t: Translator,
    *,
    inline_member_enabled: bool = True,
    member_model_description: str | None = None,
    expert_enabled: bool = False,
    external_cli_properties: dict[str, Any] | None = None,
    review_enabled: bool = True,
    cli_agent_enum: list[str] | None = None,
) -> dict:
    """Build the scheduled create_task node schema.

    ``assignee`` and ``member`` are the two ways to name a task's owner —
    exactly one per task, enforced in ``invoke`` (JSON schema has no clean
    "one of two keys" without ``anyOf``, which the team schemas avoid). The
    ``member`` property is gated like ``spawn_teammate`` itself: a predefined
    roster cannot grow, so the property and its prose both disappear. The
    verify-gate properties (``reviewer`` / ``max_review_rounds``) follow the
    team's task-verification flag the same way.
    """
    properties = _base_task_node_properties(t)
    properties["assignee"] = {"type": "string", "description": t("create_task_scheduled", "task.assignee")}
    if review_enabled:
        properties.update(_scheduled_review_properties(t))
    if inline_member_enabled:
        properties["member"] = {
            **_inline_member_schema(
                t,
                member_model_description,
                expert_enabled=expert_enabled,
                external_cli_properties=external_cli_properties,
                cli_agent_enum=cli_agent_enum,
            ),
            "description": t("create_task_scheduled", "task.member"),
        }
    return _task_node_schema(properties)


def _validate_inline_members(
    tasks: list[dict],
    *,
    leader_member_name: str | None,
    expert_enabled: bool = False,
    external_cli_enabled: bool = False,
) -> str | None:
    """Pure batch checks on inline ``member`` objects, before any write.

    One owner per task: an ``assignee`` beside ``member`` must repeat the
    inline ``member_name`` (redundant but unambiguous, tolerated and noted by
    the caller); naming someone else is a conflict. Plus a well-formed,
    unique, non-leader ``member_name`` and a known ``lifetime``. A member
    runs as an expert or on ``cli_agent``, never both. Existence against the
    roster, and whether an expert's runtime takes ``external_cli``, are checked
    by the caller (they need the backend / catalog).
    """
    seen: set[str] = set()
    for spec in tasks:
        member = spec.get("member")
        if member is None:
            continue
        if not isinstance(member, dict):
            return f"Task {_spec_label(spec)!r}: 'member' must be an object"
        name = (member.get("member_name") or "").strip()
        assignee = (spec.get("assignee") or "").strip()
        if assignee and assignee != name:
            return (
                f"Task {_spec_label(spec)!r}: 'assignee' {assignee!r} conflicts with inline "
                f"member {name!r} — a task has one owner; keep only 'member' to create "
                f"{name!r}, or only 'assignee' to give it to {assignee!r}"
            )
        name_error = validate_member_name(name)
        if name_error:
            return f"Task {_spec_label(spec)!r}: member.{name_error}"
        if name in seen:
            return f"Task {_spec_label(spec)!r}: member.member_name {name!r} is declared twice in this call"
        seen.add(name)
        if leader_member_name and name == leader_member_name:
            return f"Task {_spec_label(spec)!r}: member.member_name {name!r} is the team leader"
        expert = (member.get("expert") or "").strip()
        if (expert or (member.get("group") or "").strip()) and not expert_enabled:
            return (
                f"Task {_spec_label(spec)!r}: member.expert / member.group are unavailable: this host "
                "provides no expert catalog"
            )
        if (member.get("group") or "").strip() and not expert:
            return f"Task {_spec_label(spec)!r}: member.group needs member.expert (a member name of that group)"
        error = _check_inline_external_cli(member, expert=expert, external_cli_enabled=external_cli_enabled)
        if error:
            return f"Task {_spec_label(spec)!r}: {error}"
        isolation = member.get("isolation")
        if isolation not in (None, "worktree") or (isolation and (member.get("cli_agent") or "").strip()):
            reason = (
                "must be 'worktree' or omitted"
                if isolation not in (None, "worktree")
                else "cannot be set for an external CLI member (member.cli_agent)"
            )
            return f"Task {_spec_label(spec)!r}: member.isolation {reason}"
        # An expert member takes its display name and description from the template.
        for key in () if expert else ("display_name", "desc"):
            if not (member.get(key) or "").strip():
                return f"Task {_spec_label(spec)!r}: member.{key} is required"
        if member.get("lifetime") not in _MEMBER_LIFETIMES:
            return (
                f"Task {_spec_label(spec)!r}: member.lifetime must be one of "
                f"{', '.join(_MEMBER_LIFETIMES)}"
            )
    return None


def _check_inline_external_cli(member: dict, *, expert: str, external_cli_enabled: bool) -> str | None:
    """Reject ``cli_agent`` / ``external_cli`` on an inline member that cannot take them."""
    cli_agent = (member.get("cli_agent") or "").strip()
    external_args = member.get("external_cli")
    if (cli_agent or external_args is not None) and not external_cli_enabled:
        return "member.cli_agent / member.external_cli are unavailable: this team declares no external CLI kinds"
    if cli_agent and expert:
        return (
            "member.cli_agent and member.expert are exclusive: an expert brings its own runtime; drop "
            "member.cli_agent"
        )
    if external_args is not None and not isinstance(external_args, dict):
        return "member.external_cli must be an object"
    if external_args and not (cli_agent or expert):
        return "member.external_cli applies only to an external CLI member: set member.cli_agent, or omit it"
    return None


async def _materialize_inline_members(
    agent_team: TeamBackend,
    tasks: list[dict],
    *,
    allocate: "Callable[[str | None], Allocation | None] | None",
    templates: "dict[str, ExpertTemplate] | None" = None,
    resolver: "ExpertTemplateResolver | None" = None,
) -> tuple[list[str], str | None]:
    """Write one UNSTARTED roster row per inline ``member`` and bind it as the assignee.

    Registration only — the same ``spawn_member`` that ``spawn_teammate``
    calls, so S_05's register/launch split holds: the scheduler's handoff
    starts the member once its task is on the board. Returns the names
    written (for compensation if the task graph then fails) and an error.
    Rows written before a later member is rejected are rolled back here.
    A member declared with ``expert`` runs as that template (``templates``,
    resolved before any write): the same persona, snapshot and display-name
    rule as ``spawn_expert``. A ``cli_agent`` member, or an expert with an
    external runtime, is registered like ``spawn_teammate`` (with
    ``cli_agent``) / ``spawn_expert`` register theirs, model rules included.
    """
    from openjiuwen.agent_teams.tools.tool_expert import (
        expert_member_cli_config,
        expert_member_record,
        expert_member_texts,
    )

    templates = templates or {}
    created: list[str] = []
    chosen_display_names: set[str] = set()
    for spec in tasks:
        member = spec.get("member")
        if member is None:
            continue
        name = member["member_name"].strip()
        if await agent_team.member_exists(name):
            await _discard_inline_members(agent_team, created)
            return [], f"Task {_spec_label(spec)!r}: member {name!r} already exists in the team"
        template = templates.get(name)
        if template is None:
            display_name = member["display_name"].strip()
            desc = member["desc"].strip()
            prompt = (member.get("prompt") or "").strip() or None
            agent_template = None
        else:
            display_name = (member.get("display_name") or "").strip() or await resolver.unique_display_name(
                agent_team, template.display_name, name, also_taken=frozenset(chosen_display_names)
            )
            desc, prompt = expert_member_texts(template, desc=member.get("desc"), prompt=member.get("prompt"))
            agent_template = expert_member_record(template)
        cli_agent = _inline_cli_agent(member, template)
        if cli_agent is not None:
            external_args = member.get("external_cli") or {}
            result = await register_external_cli_member(
                agent_team,
                tool_name="create_task",
                allocate_model_config=allocate,
                cli_agent=cli_agent,
                member_name=name,
                display_name=display_name,
                desc=desc,
                prompt=prompt or "",
                model_name=member.get("model_name"),
                fallback_model_name=external_args.get("fallback_model_name"),
                builtin_model=external_args.get("builtin_model"),
                effort=external_args.get("effort"),
                member_config=expert_member_cli_config(agent_team, template) if template is not None else None,
                agent_template=agent_template,
                lifetime=member["lifetime"],
            )
        else:
            allocation = allocate(member.get("model_name")) if allocate else None
            error = check_model_selectable(agent_team, member.get("model_name"), allocation)
            if error:
                await _discard_inline_members(agent_team, created)
                return [], f"Task {_spec_label(spec)!r}: {error}"
            result = await register_teammate(
                agent_team,
                member_name=name,
                display_name=display_name,
                desc=desc,
                prompt=prompt,
                allocation=allocation,
                isolation=member.get("isolation"),
                lifetime=member["lifetime"],
                agent_template=agent_template,
            )
        if not result.ok:
            await _discard_inline_members(agent_team, created)
            return [], f"Task {_spec_label(spec)!r}: {result.reason}"
        created.append(name)
        chosen_display_names.add(display_name)
        spec["assignee"] = name
    return created, None


def _inline_cli_agent(member: dict, template: "ExpertTemplate | None") -> str | None:
    """CLI kind an inline member runs on: its expert's external runtime, or its own ``cli_agent``."""
    if template is not None:
        return template.external_cli.cli_agent if template.external_cli is not None else None
    return (member.get("cli_agent") or "").strip() or None


async def _resolve_inline_experts(
    tasks: list[dict],
    resolver: "ExpertTemplateResolver | None",
) -> tuple[dict[str, "ExpertTemplate"], str | None]:
    """Resolve every inline member's expert template before anything is written.

    As in ``spawn_expert``, ``external_cli`` is rejected for an expert that
    runs natively, and ``isolation`` for one with an external runtime.
    """
    from openjiuwen.agent_teams.tools.tool_expert import ExpertUnavailable

    templates: dict[str, ExpertTemplate] = {}
    for spec in tasks:
        member = spec.get("member")
        expert = (member.get("expert") or "").strip() if member is not None else ""
        if not expert:
            continue
        group = (member.get("group") or "").strip() or None
        try:
            template = await resolver.resolve(expert, group)
        except ExpertUnavailable as exc:
            return {}, f"Task {_spec_label(spec)!r}: member.expert: {exc}"
        if template.external_cli is None and member.get("external_cli"):
            return {}, (
                f"Task {_spec_label(spec)!r}: expert '{template.ref.label()}' runs natively; member.external_cli "
                "applies only to experts with an external runtime — omit it"
            )
        if template.external_cli is not None and member.get("isolation") is not None:
            return {}, (
                f"Task {_spec_label(spec)!r}: member.isolation cannot be set for expert "
                f"'{template.ref.label()}': it runs on an external CLI runtime"
            )
        templates[member["member_name"].strip()] = template
    return templates, None


async def _discard_inline_members(agent_team: TeamBackend, names: list[str]) -> None:
    """Roll back inline member rows whose task batch did not land."""
    for name in names:
        try:
            if not await agent_team.delete_unstarted_member(name):
                team_logger.warning("create_task: inline member %s could not be rolled back", name)
        except Exception:
            team_logger.error("create_task: rollback of inline member %s failed", name, exc_info=True)


async def _validate_assignees(
    agent_team: TeamBackend,
    tasks: list[dict],
    *,
    required: bool,
    batch_members: frozenset[str] = frozenset(),
) -> str | None:
    """Reject assignees that are missing, unknown, retired, or point to the leader.

    A ``SHUTDOWN`` member left the team for good: no startup path can bring
    it back, so a task handed to it would sit on the board with nobody to
    work it; one still shutting down is refused too (see
    ``_retired_assignee_error``). A ``DORMANT`` member stays assignable — the
    start handoff wakes it.

    Args:
        agent_team: Backend used for the leader lookup and the roster probe.
        tasks: Task specs whose ``assignee`` is checked.
        required: Whether every spec must name an assignee.
        batch_members: Inline member names declared by this same call. They
            are written to the roster only after validation, so an assignee
            naming one of them is accepted without the existence probe.
    """
    leader_member_name = await agent_team.resolve_leader_member_name()
    for spec in tasks:
        assignee = (spec.get("assignee") or "").strip()
        if not assignee:
            if required:
                return (
                    f"Task {_spec_label(spec)!r} missing required 'assignee' — "
                    f"assigned tasks must name a non-leader team member"
                )
            continue
        if leader_member_name and assignee == leader_member_name:
            return (
                f"Task {_spec_label(spec)!r}: assignee {assignee!r} is the team leader; "
                f"assign the task to a non-leader member"
            )
        if assignee in batch_members:
            continue
        status = await agent_team.get_member_status(assignee)
        if status is None:
            return f"Task {_spec_label(spec)!r}: member {assignee!r} not found in the team"
        error = _retired_assignee_error(_spec_label(spec), assignee, status)
        if error:
            return error
    return None


#: Persisted values of ``MEMBER_DEPARTED_STATUSES``; rows may hold strings no enum member matches.
_DEPARTED_STATUS_VALUES = frozenset(status.value for status in MEMBER_DEPARTED_STATUSES)


def _retired_assignee_error(label: str, assignee: str, status: str | None) -> str | None:
    """Refuse handing a task to a member that has left the team or is leaving it.

    ``SHUTDOWN`` is final: no startup path brings it back. A member still
    shutting down (``SHUTDOWN_REQUESTED``) is refused as well: it may settle
    into ``SHUTDOWN`` — a leader force shutdown does so even for a
    ``"dormant"`` lifetime — and a task accepted in that window would be
    started on a member that is gone. One settling into ``DORMANT`` can take
    the task once it has settled.

    Args:
        label: Task label for the error message.
        assignee: The member the task would be handed to.
        status: ``assignee``'s current persisted status.

    Returns:
        The error message, or None when the member can take the task.
    """
    if status not in _DEPARTED_STATUS_VALUES:
        return None
    if status == MemberStatus.SHUTDOWN.value:
        return (
            f"Task {label!r}: member {assignee!r} has shut down and cannot be started again; "
            f"spawn a new member for this task or assign it to another live member"
        )
    return (
        f"Task {label!r}: member {assignee!r} is shutting down; if it is settling into dormant, "
        f"assign the task once it has settled, otherwise spawn a new member or assign it to another live member"
    )


async def _unseen_revision_error(task_manager: TeamTaskManager, task: Any) -> str | None:
    """Refuse to complete a task edited since its assignee last saw it (F_129 / D4).

    Optimistic concurrency on the task body: the submission is based on the
    revision the assignee was shown, so a newer one must be read first.
    Reading it (``view_task(action=get)``) records it as seen. A human
    assignee reads the task on its own screen, not through the notices that
    record a revision as seen, so it is never held back here.
    """
    observed = int(getattr(task, "observed_revision", 0) or 0)
    revision = int(getattr(task, "revision", 0) or 0)
    if revision <= observed:
        return None
    member_dao = task_manager.db.member
    if member_dao is not None and await member_dao.is_live_human_agent(task_manager.team_name, task.assignee or ""):
        return None
    return (
        f"Task '{task.task_id}' was edited after you started it (r{observed} -> r{revision}). "
        f"Read the latest requirements with view_task(action='get', task_id='{task.task_id}'), "
        "adjust your work if needed, then submit again."
    )


# How update_task reports the way a new revision reaches the assignee (F_129).
_REVISION_DELIVERY_LINES = {
    "pushed": "The new revision is sent to {assignee} with the latest content.",
    "notified": "{assignee} is told to re-read the task before continuing.",
    "review_requested": (
        "{assignee} is asked to review this task's subtasks against the new revision before it resumes."
    ),
    "on_start": "{assignee} has not started it yet and will start from the latest content.",
}


# Appended to member_complete_task results under scheduled dispatch (F_119).
_SCHEDULED_HANDOFF_NOTICE = (
    "The scheduler passes the result and your summary to the leader; do not send a separate "
    "completion report. A review verdict, if any, reaches you on your next input."
)


def _spec_label(spec: dict) -> str:
    """Human-readable label for a task spec in error messages."""
    return spec.get("task_id") or spec.get("title") or "<unnamed>"


def _validate_task_batch(tasks: list[dict]) -> str | None:
    """Validate batch-level invariants shared by every ``create_task`` variant.

    Returns an error string, or None when the batch is well-formed. In-batch
    edges have exactly one representation (``depends_on`` on the dependent
    task), so a ``depended_by`` pointing at a task of the same call is
    rejected instead of silently deduplicated — the error teaches the caller
    the canonical form.
    """
    batch_ids: set[str] = set()
    for spec in tasks:
        if not spec.get("title") or not spec.get("content"):
            return f"Task {_spec_label(spec)!r} missing required title/content"
        task_id = spec.get("task_id")
        if task_id:
            if task_id in batch_ids:
                return f"Duplicate task_id {task_id!r} in this call"
            batch_ids.add(task_id)

    for spec in tasks:
        in_batch_targets = [dep for dep in spec.get("depended_by") or () if dep in batch_ids]
        if in_batch_targets:
            return (
                f"Task {_spec_label(spec)!r}: depended_by may only reference "
                f"tasks that already exist on the board, but {in_batch_targets} are created "
                f"in this same call — express in-batch edges with depends_on on the dependent task"
            )
    return None


def _clean_reviewers(spec: dict) -> list[dict]:
    """Extract a spec's reviewer list as structured dicts.

    Handles both old (plain string) and new (object) formats on read.
    Old format entries are upgraded to ``{"type": "verifier", ...}``.

    ``reviewer_id`` is auto-generated from the type with a per-type counter
    (``verifier_1``, ``inspector_1``, ``challenger_2`` …) when not
    already provided by an old-format entry.

    Returns ``list[dict]`` with keys ``type``, ``reviewer_id``, ``description``.
    """
    raw = spec.get("reviewer") or ()
    result: list[dict] = []
    counter: dict[str, int] = {}
    for entry in raw:
        if isinstance(entry, dict):
            rtype = entry.get("type", "verifier")
            counter[rtype] = counter.get(rtype, 0) + 1
            rid = entry.get("reviewer_id") or f"{rtype}_{counter[rtype]}"
            if isinstance(rid, str):
                rid = rid.strip()
            if rid:
                result.append({
                    "type": rtype,
                    "reviewer_id": rid,
                    "instruction": str(entry.get("instruction", "")),
                })
        elif isinstance(entry, str):
            stripped = str(entry).strip()
            if stripped:
                result.append({"type": "verifier", "reviewer_id": stripped, "instruction": ""})
    return result


async def _validate_reviewers(agent_team: TeamBackend, tasks: list[dict]) -> str | None:
    """Reject a batch whose reviewer equals the task's own author.

    Reviewers no longer must be pre-existing team members — the scheduler
    spawns a temporary harness for any reviewer name not found in the roster.
    Only the self-review guard remains.

    reviewer 条目现在是结构化对象，通过 ``reviewer_id`` 字段与 assignee 比较。
    """
    for spec in tasks:
        reviewers = _clean_reviewers(spec)
        if not reviewers:
            continue
        assignee = (spec.get("assignee") or "").strip()
        for reviewer in reviewers:
            # 从结构化对象中取 reviewer_id，而非旧版的裸字符串
            rid = reviewer.get("reviewer_id", "")
            if assignee and rid == assignee:
                return (
                    f"Task {_spec_label(spec)!r}: reviewer {rid!r} cannot review their own task "
                    f"(they are the assignee)"
                )
    return None


class TaskCreateTool(TeamTool):
    """Create autonomous-dispatch team tasks, optionally pre-assigned.

    The whole call is one atomic graph mutation via ``add_graph``: edges
    among tasks of the same call are expressed with ``depends_on`` only
    (forward references allowed), while ``depended_by`` is reserved for
    wiring *existing* tasks to depend on a new task. In-batch ``depended_by``
    targets are rejected at this boundary as redundant. Tasks without an
    ``assignee`` are claimable from the shared board; tasks with an assignee
    are reserved for that non-leader member.

    The inline ``member`` object belongs to the scheduled variant only (F_118):
    this schema never exposes it, and ``invoke`` rejects it instead of
    dropping it — a silently ignored ``member`` lands an unassigned task on
    the board while the leader believes it created a member (B_04).
    """

    def __init__(self, agent_team: TeamBackend, t: Translator):
        super().__init__(
            ToolCard(
                id="team.create_task",
                name="create_task",
                description=t("create_task"),
            )
        )
        self.agent_team = agent_team
        self.task_manager = agent_team.task_manager
        self.card.input_params = {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": _autonomous_task_node_schema(t),
                    "description": t("create_task", "tasks"),
                },
            },
            "required": ["tasks"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        tasks = inputs.get("tasks", [])
        if not tasks:
            return ToolOutput(success=False, error="'tasks' is required")

        error = _validate_task_batch(tasks)
        if error:
            return ToolOutput(success=False, error=error)
        inline = [_spec_label(spec) for spec in tasks if spec.get("member") is not None]
        if inline:
            return ToolOutput(
                success=False,
                error=(
                    f"Tasks {inline}: 'member' is not accepted under autonomous dispatch — this team has no "
                    "inline-member creation. Register the member with spawn_teammate first and pass its "
                    "member_name as 'assignee', or omit 'assignee' to put the task on the shared board."
                ),
            )
        error = await _validate_assignees(self.agent_team, tasks, required=False)
        if error:
            return ToolOutput(success=False, error=error)

        # One atomic graph mutation for the whole call: depends_on may
        # forward-reference tasks later in the batch, and either every
        # task lands or none does (with the real failure reason).
        result = await self.task_manager.add_graph(
            [
                TaskGraphSpec(
                    title=spec["title"],
                    content=spec["content"],
                    task_id=spec.get("task_id"),
                    depends_on=tuple(spec.get("depends_on") or ()),
                    depended_by=tuple(spec.get("depended_by") or ()),
                    assignee=(spec.get("assignee") or "").strip() or None,
                    requires_artifacts=tuple(spec.get("requires_artifacts") or ()),
                )
                for spec in tasks
            ]
        )
        if not result.ok:
            return ToolOutput(success=False, error=result.reason)

        await self._auto_start_members()

        briefs = [{**task.brief(), "assignee": task.assignee} for task in result.tasks]
        if len(briefs) == 1:
            return ToolOutput(success=True, data=briefs[0])
        return ToolOutput(
            success=True,
            data={"tasks": briefs, "count": len(briefs)},
        )

    async def _auto_start_members(self) -> None:
        """Bring unstarted members up now that the board has work on it.

        Under autonomous dispatch, work reaches members two ways: a message
        the leader writes, and a task it puts on the board. Only the first
        used to start anybody, so a leader that created tasks and then never
        broadcast left the whole roster parked at UNSTARTED — with nothing
        subscribed, the TaskCreatedEvent went out to nobody, and the
        leader-side stale-pending sweep could not recover it either (that
        sweep requires at least one READY member). Members are started here
        for the same reason the message path starts them: an unstarted member
        cannot be handed anything.

        Every unstarted member is started, not just the assignees — an
        unassigned task goes to the shared claim pool, where any member may
        turn out to be the claimant. Best-effort: the tasks are already
        committed, so a spawn failure is logged and left to the leader's
        round-idle reconcile rather than turned into a tool failure that
        would invite the model to create the tasks a second time.
        """
        try:
            started = await self.agent_team.autostart_unstarted()
        except Exception as e:
            team_logger.error("create_task failed to auto-start members: {}", e, exc_info=True)
            return
        if started:
            team_logger.info(f"Auto-started members: {started}")

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Operation failed"
        d = output.data
        if "task_id" in d and "title" in d:
            line = f"Task created: task_id={d['task_id']} title={d['title']}"
            if d.get("assignee"):
                line += f" -> {d['assignee']}"
            return line
        lines = []
        for task in d.get("tasks", []):
            line = f"task_id={task['task_id']} title={task['title']}"
            if task.get("assignee"):
                line += f" -> {task['assignee']}"
            lines.append(line)
        lines.append(f"Created {d['count']}")
        return "\n".join(lines)


def _inline_brief(assignee: str | None, lifetimes: dict[str, str]) -> dict:
    """Mark a brief whose owner was declared inline, with its lifetime."""
    lifetime = lifetimes.get(assignee or "")
    return {"lifetime": lifetime} if lifetime else {}


def _redundant_assignee_note(tasks: list[dict]) -> str | None:
    """Note the tasks that repeated their inline member's name in ``assignee``.

    Must run before the inline name is bound to ``assignee``, which would
    make every inline task look redundant.
    """
    labels = [
        _spec_label(spec) for spec in tasks if spec.get("member") is not None and (spec.get("assignee") or "").strip()
    ]
    if not labels:
        return None
    return (
        f"Note: {', '.join(repr(label) for label in labels)} set 'assignee' to the inline member's own name; "
        f"'member' already makes that member the owner. Next time fill only 'member'."
    )


def _owner_phrase(task: dict) -> str:
    """Render a scheduled task's owner and whether it is ready or waiting."""
    if task.get("status") == TaskStatus.BLOCKED.value:
        return f"-> {task['assignee']} (blocked; starts once its dependencies complete)"
    return f"-> {task['assignee']} (assigned; the scheduler starts it)"


class ScheduledTaskCreateTool(TeamTool):
    """Create team tasks, each naming its owner (scheduled dispatch).

    Same atomic ``add_graph`` and same edge rules as ``TaskCreateTool``, plus
    a required ``assignee`` that rides along in the same mutation: the task
    rests at PENDING (or BLOCKED, if it has dependencies) *with its owner on
    record*, and the scheduler starts it when execution begins. Members never
    claim in this mode, so a task without an assignee would never run — hence
    ``assignee`` is required and the result echoes the owner and landing
    status. ``max_review_rounds`` optionally caps the verify-gate rework loop
    of one task (requires ``reviewer``, F_62); beyond it the scheduler
    escalates to the leader instead of looping.
    """

    #: Description slot documenting the inline ``member`` object. Schema and
    #: prose are gated together (``inline_member_enabled``), like
    #: ``spawn_teammate``'s fork slot: the model never reads about an
    #: argument it has no way to pass.
    _INLINE_MEMBER_SLOT = frozenset({"create_task_inline_member"})
    #: Verify-gate properties and the description slot documenting them, gated
    #: together on the team's task-verification flag.
    _REVIEW_PARAMS = ("reviewer", "max_review_rounds")
    _REVIEW_SLOT = frozenset({"create_task_review_fields"})

    def __init__(
        self,
        agent_team: TeamBackend,
        t: Translator,
        *,
        inline_member_enabled: bool = True,
        model_config_allocator: "Callable[[str | None], Allocation | None] | None" = None,
        expert_resolver: "ExpertTemplateResolver | None" = None,
    ):
        # The verify gate follows the team's task-verification flag: with it
        # off, reviewers are dropped on write, so neither the properties nor
        # the prose about them reach the model.
        review_enabled = agent_team.task_verification_enabled()
        omit = (frozenset() if inline_member_enabled else self._INLINE_MEMBER_SLOT) | (
            frozenset() if review_enabled else self._REVIEW_SLOT
        )
        super().__init__(
            ToolCard(
                id="team.create_task",
                name="create_task",
                description=t("create_task_scheduled", omit=omit or None),
            )
        )
        self.agent_team = agent_team
        self.task_manager = agent_team.task_manager
        self._inline_member_enabled = inline_member_enabled
        self._review_enabled = review_enabled
        self._allocate_model_config = model_config_allocator
        # Same gate as spawn_expert: inline members may name an expert only
        # when the host injected an expert catalog.
        self._expert_resolver = expert_resolver if inline_member_enabled else None
        # Same gate as spawn_teammate's cli_agent: inline members may run on an
        # external CLI only when the team declares CLI kinds — the parameter's
        # enum lists the declared kinds so the leader sees the legal values.
        self._external_cli_enabled = inline_member_enabled and bool(agent_team.external_cli_kinds())
        external_cli_properties = (
            external_cli_option_properties(
                agent_team, t, builtin_model_description=t("create_task_scheduled", "task.member.builtin_model")
            )
            if self._external_cli_enabled
            else None
        )
        self.card.input_params = {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": _scheduled_task_node_schema(
                        t,
                        inline_member_enabled=inline_member_enabled,
                        member_model_description=model_name_description(agent_team, t),
                        expert_enabled=self._expert_resolver is not None,
                        external_cli_properties=external_cli_properties,
                        review_enabled=review_enabled,
                        cli_agent_enum=sorted(agent_team.external_cli_kinds()) if self._external_cli_enabled else None,
                    ),
                    "description": t("create_task", "tasks"),
                },
            },
            "required": ["tasks"],
        }

    @staticmethod
    def _validate_review_rounds(tasks: list[dict]) -> str | None:
        """Reject a round ceiling on a task that has no reviewers to vote."""
        for spec in tasks:
            rounds = spec.get("max_review_rounds")
            if rounds is None:
                continue
            if not isinstance(rounds, int) or isinstance(rounds, bool) or rounds < 1:
                return f"Task {_spec_label(spec)!r}: 'max_review_rounds' must be an integer >= 1"
            if not _clean_reviewers(spec):
                return (
                    f"Task {_spec_label(spec)!r}: 'max_review_rounds' only applies to reviewed "
                    f"tasks — set 'reviewer' as well, or drop the round ceiling"
                )
        return None

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        tasks = inputs.get("tasks", [])
        if not tasks:
            return ToolOutput(success=False, error="'tasks' is required")

        # Second-layer enforcement of the verify-gate gate for MCP clients,
        # which call ``invoke`` without validating against ``input_params``.
        if not self._review_enabled:
            passed_keys: set[str] = set()
            for spec in tasks:
                if isinstance(spec, dict):
                    passed_keys.update(key for key in self._REVIEW_PARAMS if spec.get(key) is not None)
            passed = sorted(passed_keys)
            if passed:
                return ToolOutput(success=False, error=_verification_off_error(passed))

        error = _validate_task_batch(tasks)
        if error:
            return ToolOutput(success=False, error=error)
        # Inline members (F_118): schema omission binds the hosting LLM; this
        # rejects the same argument from an MCP client, which calls ``invoke``
        # directly. Checked before anything is written.
        if not self._inline_member_enabled and any(spec.get("member") is not None for spec in tasks):
            return ToolOutput(
                success=False,
                error="Cannot use 'member': this team's roster is predefined (team_mode='predefined'); "
                "name an existing member via 'assignee' instead",
            )
        leader_member_name = await self.agent_team.resolve_leader_member_name()
        error = _validate_inline_members(
            tasks,
            leader_member_name=leader_member_name,
            expert_enabled=self._expert_resolver is not None,
            external_cli_enabled=self._external_cli_enabled,
        )
        if error:
            return ToolOutput(success=False, error=error)
        note = _redundant_assignee_note(tasks)
        # Validators below read ``assignee``; bind the inline name now so the
        # self-review guard and the owner checks see the future owner.
        for spec in tasks:
            if spec.get("member") is not None:
                spec["assignee"] = spec["member"]["member_name"].strip()
        error = self._validate_review_rounds(tasks)
        if error:
            return ToolOutput(success=False, error=error)
        error = await _validate_reviewers(self.agent_team, tasks)
        if error:
            return ToolOutput(success=False, error=error)
        # Existing-member checks for plain assignees; inline names are written
        # right after and would fail the existence probe here by design. A
        # plain task may still name an inline member declared elsewhere in
        # this call: its row lands before ``add_graph`` needs the owner.
        plain = [spec for spec in tasks if spec.get("member") is None]
        batch_members = frozenset(spec["assignee"] for spec in tasks if spec.get("member") is not None)
        error = await _validate_assignees(
            self.agent_team,
            plain,
            required=True,
            batch_members=batch_members,
        )
        if error:
            return ToolOutput(success=False, error=error)

        templates, error = await _resolve_inline_experts(tasks, self._expert_resolver)
        if error:
            return ToolOutput(success=False, error=error)
        created, error = await _materialize_inline_members(
            self.agent_team,
            tasks,
            allocate=self._allocate_model_config,
            templates=templates,
            resolver=self._expert_resolver,
        )
        if error:
            return ToolOutput(success=False, error=error)

        verify_disabled = not self.agent_team.task_verification_enabled()

        result = await self.task_manager.add_graph(
            [
                TaskGraphSpec(
                    title=spec["title"],
                    content=spec["content"],
                    task_id=spec.get("task_id"),
                    depends_on=tuple(spec.get("depends_on") or ()),
                    depended_by=tuple(spec.get("depended_by") or ()),
                    assignee=(spec.get("assignee") or "").strip() or None,
                    reviewer=() if verify_disabled else tuple(_clean_reviewers(spec)),
                    max_review_rounds=spec.get("max_review_rounds"),
                    requires_artifacts=tuple(spec.get("requires_artifacts") or ()),
                )
                for spec in tasks
            ]
        )
        if not result.ok:
            # The member rows landed first (add_graph needs the owner to
            # exist); a rejected graph must not leave orphan members behind.
            await _discard_inline_members(self.agent_team, created)
            return ToolOutput(success=False, error=result.reason)

        # The owner and landing status are the whole point of the scheduled
        # contract: the leader must tell "starts now" from "waiting on
        # dependencies" without a follow-up view_task. Autonomous-effective
        # batches carry no assignee and render like the claimable variant.
        lifetimes = {
            spec["assignee"]: spec["member"]["lifetime"] for spec in tasks if spec.get("member") is not None
        }
        experts = {name: template.ref.label() for name, template in templates.items()}
        cli_agents: dict[str, str] = {}
        for spec in tasks:
            if spec.get("member") is None:
                continue
            cli_agent = _inline_cli_agent(spec["member"], templates.get(spec["assignee"]))
            if cli_agent:
                cli_agents[spec["assignee"]] = cli_agent
        briefs = [
            {
                **task.brief(),
                "assignee": task.assignee,
                **_inline_brief(task.assignee, lifetimes),
                **({"expert": experts[task.assignee]} if task.assignee in experts else {}),
                **({"cli_agent": cli_agents[task.assignee]} if task.assignee in cli_agents else {}),
            }
            for task in result.tasks
        ]
        data = briefs[0] if len(briefs) == 1 else {"tasks": briefs, "count": len(briefs)}
        if note:
            data["note"] = note
        return ToolOutput(success=True, data=data)

    @staticmethod
    def _task_line(task: dict) -> str:
        line = f"task_id={task['task_id']} title={task['title']}"
        if task.get("assignee"):
            line += f" {_owner_phrase(task)}"
        if task.get("lifetime"):
            expert = f", expert={task['expert']}" if task.get("expert") else ""
            cli_agent = f", cli_agent={task['cli_agent']}" if task.get("cli_agent") else ""
            line += f" [new member, lifetime={task['lifetime']}{expert}{cli_agent}]"
        return line

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Operation failed"
        d = output.data
        if "task_id" in d and "title" in d:
            lines = [f"Task created: {self._task_line(d)}"]
        else:
            lines = [self._task_line(task) for task in d.get("tasks", [])]
            lines.append(f"Created {d['count']}")
        if d.get("note"):
            lines.append(d["note"])
        return "\n".join(lines)


# Arguments only the leader's scheduled ``create_task`` takes, plus the two
# subtask columns the tool fills itself (F_128). Named so a stray one from an
# MCP client is rejected rather than dropped.
_SUBTASK_FORBIDDEN_FIELDS = (
    "member",
    "reviewer",
    "max_review_rounds",
    "depended_by",
    "parent_task_id",
    "created_by",
)

# Appended to a successful split (F_128): the parent is parked, so anything
# the member does on it before resuming is wasted.
_SUBTASK_SUSPEND_NOTICE = (
    "Your task {parent} is suspended until these subtasks finish. End this turn now; the scheduler "
    "resumes {parent} with the subtask results once all of them are done."
)


def _subtask_node_schema(t: Translator) -> dict:
    """Build the member subtask node schema: base fields, required owner, no in-place edges."""
    properties = _base_task_node_properties(t)
    properties.pop("depended_by")
    properties["assignee"] = {"type": "string", "description": t("create_task_subtask", "task.assignee")}
    return _task_node_schema(properties, extra_required=["assignee"])


def _validate_subtask_owner(
    spec: dict,
    *,
    leader_member_name: str | None,
    roster_statuses: dict[str, str | None],
    humans: set[str],
) -> str | None:
    """Validate one subtask assignee against existence, leader, human, and retired rules."""
    label = _spec_label(spec)
    assignee = (spec.get("assignee") or "").strip()
    error: str | None = None
    if not assignee:
        error = (
            f"Task {label!r} missing required 'assignee' — "
            f"assigned tasks must name a non-leader team member"
        )
    elif leader_member_name and assignee == leader_member_name:
        error = (
            f"Task {label!r}: assignee {assignee!r} is the team leader; "
            f"assign the task to a non-leader member"
        )
    elif assignee not in roster_statuses:
        error = f"Task {label!r}: member {assignee!r} not found in the team"
    elif assignee in humans:
        error = (
            f"Task {label!r}: {assignee!r} is a human member; subtasks go to "
            f"agent members only — ask the leader to involve a human"
        )
    else:
        error = _retired_assignee_error(label, assignee, roster_statuses[assignee])
    return error


class MemberSubtaskCreateTool(TeamTool):
    """Split the caller's executing task into subtasks (scheduled members, F_128).

    The parent is always the caller's own ``IN_PROGRESS`` task — derived
    here, never a model argument. One ``add_graph`` call creates the
    subtasks, makes the parent depend on each of them and parks it at
    ``BLOCKED``, which frees the caller's active slot: a subtask may go to the
    caller itself, and no two members can wait on each other's slot. The
    dependency refresh returns the parent to ``PENDING`` once every subtask is
    terminal, and the scheduler resumes it with their summaries.

    Narrower than the leader's scheduled form: every subtask names an
    existing member (no inline ``member``, no reviewers), and there is no
    ``depended_by`` — a member wires only its own subtasks.
    """

    def __init__(self, agent_team: TeamBackend, t: Translator):
        super().__init__(
            ToolCard(
                id="team.create_task",
                name="create_task",
                description=t("create_task_subtask"),
            )
        )
        self.agent_team = agent_team
        self.task_manager = agent_team.task_manager
        self.card.input_params = {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": _subtask_node_schema(t),
                    "description": t("create_task", "tasks"),
                },
            },
            "required": ["tasks"],
        }

    async def _validate_owners(self, tasks: list[dict]) -> str | None:
        """Existing non-leader, non-retired owners, and no live human — the leader cannot cancel their tasks.

        Uses the narrow roster projection (which already carries each teammate's
        status and excludes the caller) plus the live human set; the caller's
        own status is queried only when a subtask is assigned to self.
        """
        leader_member_name = await self.agent_team.resolve_leader_member_name()
        roster_statuses: dict[str, str | None] = {
            entry.member_name: entry.status for entry in await self.agent_team.list_member_roster()
        }
        caller_name = self.agent_team.member_name
        if any((spec.get("assignee") or "").strip() == caller_name for spec in tasks):
            roster_statuses[caller_name] = await self.agent_team.get_member_status(caller_name)
        else:
            roster_statuses[caller_name] = None
        humans = await self.agent_team.live_human_agent_names()
        for spec in tasks:
            error = _validate_subtask_owner(
                spec,
                leader_member_name=leader_member_name,
                roster_statuses=roster_statuses,
                humans=humans,
            )
            if error:
                return error
        return None

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        tasks = inputs.get("tasks", [])
        if not tasks:
            return ToolOutput(success=False, error="'tasks' is required")

        error = _validate_task_batch(tasks)
        if error:
            return ToolOutput(success=False, error=error)
        for spec in tasks:
            # Presence, not truthiness: an empty ``member: {}`` is still an
            # argument this form does not take. Only an explicit null counts
            # as absent.
            stray = [name for name in _SUBTASK_FORBIDDEN_FIELDS if spec.get(name) is not None]
            if stray:
                return ToolOutput(
                    success=False,
                    error=(
                        f"Task {_spec_label(spec)!r}: {stray} are not accepted when splitting your task — "
                        "subtasks name an existing member as 'assignee' and only use 'depends_on'"
                    ),
                )

        member_name = self.agent_team.member_name
        executing = await self.task_manager.get_tasks_by_assignee(member_name, TaskStatus.IN_PROGRESS.value)
        if not executing:
            return ToolOutput(
                success=False,
                error=(
                    "create_task splits the task you are executing, but you have no in-progress task; "
                    "ask the leader if new work is needed"
                ),
            )
        parent = executing[0]
        limit = self.agent_team.subtask_depth_limit()
        depth = await self.task_manager.task_depth(parent)
        if depth + 1 > limit:
            return ToolOutput(
                success=False,
                error=(
                    f"Task {parent.task_id} is already a subtask at depth {depth}; this team allows "
                    f"subtasks {limit} level(s) deep. Finish it yourself, or tell the leader it needs splitting"
                ),
            )
        error = await self._validate_owners(tasks)
        if error:
            return ToolOutput(success=False, error=error)

        result = await self.task_manager.add_graph(
            [
                TaskGraphSpec(
                    title=spec["title"],
                    content=spec["content"],
                    task_id=spec.get("task_id"),
                    depends_on=tuple(spec.get("depends_on") or ()),
                    assignee=spec["assignee"].strip(),
                    parent_task_id=parent.task_id,
                    created_by=member_name,
                    parent_revision=parent.revision or 0,
                    requires_artifacts=tuple(spec.get("requires_artifacts") or ()),
                )
                for spec in tasks
            ],
            suspend_parent=parent.task_id,
        )
        if not result.ok:
            return ToolOutput(success=False, error=result.reason)

        briefs = [{**task.brief(), "assignee": task.assignee} for task in result.tasks]
        return ToolOutput(
            success=True,
            data={"parent_task_id": parent.task_id, "tasks": briefs, "count": len(briefs)},
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Operation failed"
        d = output.data
        lines = [f"task_id={task['task_id']} title={task['title']} {_owner_phrase(task)}" for task in d["tasks"]]
        lines.append(f"Created {d['count']} subtask(s) of {d['parent_task_id']}")
        lines.append(_SUBTASK_SUSPEND_NOTICE.format(parent=d["parent_task_id"]))
        return "\n".join(lines)


# Arguments of the leader's update_task a subtask owner does not get (F_129).
_SUBTASK_UPDATE_FORBIDDEN_FIELDS = ("assignee", "reviewer", "max_review_rounds", "add_blocked_by")


class MemberSubtaskUpdateTool(TeamTool):
    """Edit, confirm or cancel the subtasks of your own task (scheduled members, F_129).

    The review step of member subtasks: when the parent is edited, its
    subtasks were split off an older revision and are stale. The parent's
    current owner — not the subtask's creator, ownership follows the parent —
    goes through them: edits one (a revision bump the scheduler pushes to its
    executor), confirms one still holds (re-aligns its ``parent_revision``
    without touching it), or cancels one (with its own subtasks). Reassigning,
    reviewers and dependencies stay the leader's.
    """

    def __init__(self, agent_team: TeamBackend, t: Translator):
        super().__init__(
            ToolCard(
                id="team.update_task",
                name="update_task",
                description=t("update_task_subtask"),
            )
        )
        self.agent_team = agent_team
        self.task_manager = agent_team.task_manager
        self.card.input_params = {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": t("update_task_subtask", "task_id")},
                "title": {"type": "string", "description": t("update_task", "title")},
                "content": {"type": "string", "description": t("update_task", "content")},
                "change_note": {"type": "string", "description": t("update_task", "change_note")},
                "confirm": {"type": "boolean", "description": t("update_task_subtask", "confirm")},
                "status": {
                    "type": "string",
                    "enum": ["cancelled"],
                    "description": t("update_task_subtask", "status"),
                },
            },
            "required": ["task_id"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        task_id = (inputs.get("task_id") or "").strip()
        if not task_id:
            return ToolOutput(success=False, error="'task_id' is required")
        stray = [name for name in _SUBTASK_UPDATE_FORBIDDEN_FIELDS if inputs.get(name) is not None]
        if stray:
            return ToolOutput(
                success=False,
                error=f"{stray} are not accepted on subtasks — ask the leader to reassign or rewire a task",
            )
        title = inputs.get("title")
        content = inputs.get("content")
        change_note = (inputs.get("change_note") or "").strip() or None
        confirm = inputs.get("confirm") is True
        cancel = inputs.get("status") == "cancelled"
        if inputs.get("status") is not None and not cancel:
            return ToolOutput(success=False, error="'status' only takes 'cancelled'")
        if change_note and not (title or content):
            return ToolOutput(success=False, error="'change_note' describes an edit; pass it with title / content")
        if not (title or content or confirm or cancel):
            return ToolOutput(success=False, error="Pass title / content to edit, confirm=true, or status='cancelled'")

        task = await self.task_manager.get(task_id)
        if task is None:
            return ToolOutput(success=False, error=f"Task '{task_id}' not found")
        parent = await self.task_manager.get(task.parent_task_id) if task.parent_task_id else None
        if parent is None or parent.assignee != self.agent_team.member_name:
            return ToolOutput(
                success=False,
                error=(
                    f"Task '{task_id}' is not a subtask of a task you hold; you can only manage the "
                    "subtasks of your own tasks — ask the leader for anything else"
                ),
            )
        if task.status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value):
            return ToolOutput(success=False, error=f"Task '{task_id}' is already {task.status}")

        if cancel:
            cancelled = await self.task_manager.cancel(task_id)
            if cancelled is None:
                return ToolOutput(success=False, error=f"Failed to cancel task '{task_id}'")
            return ToolOutput(success=True, data={"task_id": task_id, "action": "cancelled"})

        result = await self.task_manager.update_task(
            task_id,
            title=title,
            content=content,
            change_note=change_note,
            parent_revision=parent.revision or 0,
        )
        if not result.ok:
            return ToolOutput(success=False, error=result.reason)
        revised = bool((result.data or {}).get("revised"))
        return ToolOutput(
            success=True,
            data={
                "task_id": task_id,
                "action": "revised" if revised else "confirmed",
                "revision": (result.data or {}).get("revision"),
                "assignee": task.assignee,
            },
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Operation failed"
        d = output.data
        if d["action"] == "cancelled":
            return f"Subtask #{d['task_id']} cancelled, with any subtasks of its own."
        if d["action"] == "revised":
            return (
                f"Subtask #{d['task_id']} revised (now r{d['revision']}); "
                f"the latest content is sent to {d.get('assignee') or 'its executor'}."
            )
        return f"Subtask #{d['task_id']} confirmed as still valid against its parent."



def _assignee_label(task: dict) -> str:
    """Render a task's owner as ``name`` or ``name[member status]``."""
    status = task.get("assignee_status")
    return f"{task['assignee']}[{status}]" if status else task["assignee"]


class ViewTaskToolV2(TeamTool):
    """Unified task viewing tool (V2).

    Explicit action enum instead of implicit param-based dispatch.
    """

    def __init__(
        self,
        task_manager: TeamTaskManager,
        t: Translator,
        *,
        desc_key: str = "view_task",
        language: str | None = None,
        review_enabled: bool = True,
    ):
        # ``in_review`` lists the tasks a reviewer has to rule on; with the
        # team's task verification off no task ever gets there, so the action
        # and the prose about it are dropped together.
        super().__init__(
            ToolCard(
                id="team.view_task",
                name="view_task",
                description=t(desc_key, omit=None if review_enabled else frozenset({"view_task_in_review"})),
            )
        )
        self.task_manager = task_manager
        # ``None`` and any code other than ``cn`` / ``en`` follow the process-global
        # language. Callers that know the team language pass it explicitly so an
        # English team does not render Chinese relative times.
        self._language = language if language in ("cn", "en") else None
        self.card.input_params = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["get", "note", "list", "claimable", *(["in_review"] if review_enabled else [])],
                    "description": t("view_task", "action" if review_enabled else "action_unreviewed"),
                },
                "task_id": {"type": "string", "description": t("view_task", "task_id")},
                "status": {
                    "type": "string",
                    "description": t("view_task", "status" if review_enabled else "status_unreviewed"),
                },
            },
            "required": [],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        action = inputs.get("action", "list")

        if action == "get":
            task_id = inputs.get("task_id")
            if not task_id:
                return ToolOutput(success=False, error="task_id required for get action")
            detail = await self.task_manager.get_task_detail(task_id=task_id)
            if detail:
                # The assignee reading its own task has now seen this revision (F_129).
                if detail.assignee and detail.assignee == self.task_manager.member_name:
                    await self.task_manager.observe_revision(task_id, detail.revision)
                data = detail.model_dump(exclude_none=True)
                # Direct upstream deliveries as one summary line each (F_120).
                upstream, _downstream = await task_links(self.task_manager.db, task_id)
                if upstream:
                    data["upstream"] = upstream_lines(upstream)
                return ToolOutput(success=True, data=data)
            return ToolOutput(success=False, error="Task not found")

        if action == "note":
            # The full completion summary + detail of one task (F_119): the
            # untruncated text behind the summaries shown in digests and briefs.
            task_id = inputs.get("task_id")
            if not task_id:
                return ToolOutput(success=False, error="task_id required for note action")
            task = await self.task_manager.get(task_id)
            if task is None:
                return ToolOutput(success=False, error="Task not found")
            return ToolOutput(
                success=True,
                data={
                    "view": "note",
                    "task_id": task.task_id,
                    "title": task.title,
                    "status": task.status,
                    "assignee": task.assignee,
                    "summary": task.summary,
                    "note": task.note,
                },
            )

        if action == "in_review":
            # Tasks this member must verify (it is a reviewer and status=IN_REVIEW).
            result = await self.task_manager.list_review_tasks(self.task_manager.member_name)
        elif action == "claimable":
            result = await self.task_manager.list_tasks_with_deps(
                status=TaskStatus.PENDING.value,
            )
        else:
            result = await self.task_manager.list_tasks_with_deps(
                status=inputs.get("status"),
            )

        return ToolOutput(success=True, data=result.model_dump())

    def render_for_llm(self, output: ToolOutput) -> str:
        """Map view_task result — tiered output by action.

        Both tiers render the task's last-transition time as ``<absolute
        local time> (<relative diff>)`` so the model can tell how long a
        task has been sitting in its current status.
        """
        if not output.success:
            return output.error or "Task not found"
        d = output.data
        now_ms = get_current_time()
        if d.get("view") == "note":
            return _render_completion_note(d)
        # Detail view (get action) — mirrors TaskGetTool
        if "content" in d:
            lines = [
                f"Task #{d['task_id']}: {d['title']}",
                f"Status: {d['status']}",
                f"Content: {d['content']}",
            ]
            if d.get("assignee"):
                lines.append(f"Assignee: {_assignee_label(d)}")
            if d.get("reviewer"):
                lines.append(f"Reviewers: {', '.join(d['reviewer'])}")
            if d.get("summary"):
                lines.append(f"Summary: {d['summary']}")
            if d.get("note"):
                lines.append(f"Note: {d['note']}")
            if d.get("updated_at") is not None:
                lines.append(
                    f"Updated: {format_time_context(d['updated_at'], now_ms, language=self._language)}"
                )
            if d.get("requires_artifacts"):
                lines.append(f"Requires artifacts: {', '.join(d['requires_artifacts'])}")
            if d.get("waiting_on"):
                lines.append(f"Waiting on: {d['waiting_on']}")
            if d.get("artifact_validation"):
                lines.append(f"Artifact validation: {d['artifact_validation']}")
            if d.get("blocked_by"):
                lines.append(f"Blocked by: {', '.join(f'#{tid}' for tid in d['blocked_by'])}")
            if d.get("blocks"):
                lines.append(f"Blocks: {', '.join(f'#{tid}' for tid in d['blocks'])}")
            if d.get("parent_task_id"):
                lines.append(f"Subtask of: #{d['parent_task_id']}")
            if d.get("revision"):
                lines.append(f"Revision: r{d['revision']}")
            if d.get("subtasks"):
                stale = set(d.get("stale_subtasks") or ())
                marked = [f"#{tid} [stale]" if tid in stale else f"#{tid}" for tid in d["subtasks"]]
                lines.append(f"Subtasks: {', '.join(marked)}")
            if d.get("upstream"):
                lines.append("Upstream deliveries:")
                lines.extend(d["upstream"])
            return "\n".join(lines)
        # List view (list/claimable action) — mirrors TaskListTool
        tasks = d.get("tasks", [])
        if not tasks:
            return "No tasks found"
        lines = []
        for task in tasks:
            parts = [f"#{task['task_id']} [{task['status']}] {task['title']}"]
            if task.get("assignee"):
                parts.append(f"assignee={_assignee_label(task)}")
            if task.get("updated_at") is not None:
                parts.append(
                    f"({format_time_context(task['updated_at'], now_ms, language=self._language)})"
                )
            if task.get("blocked_by"):
                parts.append(f"[blocked by {', '.join(f'#{tid}' for tid in task['blocked_by'])}]")
            if task.get("parent_task_id"):
                parts.append(f"[subtask of #{task['parent_task_id']}]")
            if task.get("stale_against"):
                parent_revision, based_on = task["stale_against"]
                parts.append(f"[stale: parent r{parent_revision} / based on r{based_on}]")
            lines.append(" ".join(parts))
        return "\n".join(lines)


def _render_completion_note(d: dict[str, Any]) -> str:
    """Render ``view_task(action='note')``: the full completion summary and detail."""
    owner = f", assignee: {d['assignee']}" if d.get("assignee") else ""
    head = f"Task #{d['task_id']} \"{d['title']}\" ({d['status']}{owner})"
    if not d.get("summary") and not d.get("note"):
        return f"{head}\nTask #{d['task_id']} has no completion summary or note."
    lines = [head]
    if d.get("summary"):
        lines.append(f"Summary: {d['summary']}")
    if d.get("note"):
        lines.append(f"Completion note:\n{d['note']}")
    return "\n".join(lines)


class UpdateTaskTool(TeamTool):
    """Update task content or cancel tasks (Leader only).

    The verify gate is a gated capability, exactly like ``spawn_teammate``'s
    fork properties: under autonomous dispatch the ``reviewer`` /
    ``max_review_rounds`` properties are absent from the schema *and* the
    verify-gate section is dropped from the description, both off the one
    signal. The gate is not cosmetic — that mode has no scheduling runtime to
    summon reviewers (``TeamScheduler`` is built only for a scheduled-dispatch
    leader), so a task pushed into ``IN_REVIEW`` there would stall forever and
    hold its assignee's only active-task slot. Under scheduled dispatch the
    same unit also follows the team's task-verification flag: switched off,
    reviewers are dropped on write, so the model is told nothing about them.
    """

    #: Verify-gate properties and the description slot documenting them.
    #: Schema and prose are gated together — the model must never read about
    #: an argument it has no way to pass.
    _REVIEW_PARAMS = ("reviewer", "max_review_rounds")
    _REVIEW_SLOT = "update_task_verify_gate"

    def __init__(self, agent_team: TeamBackend, t: Translator, *, dispatch_mode: str = "autonomous"):
        """Build the update_task tool.

        Args:
            agent_team: Backend the tool mutates tasks through.
            t: Locale-bound translator.
            dispatch_mode: How tasks reach members. ``"scheduled"`` wires the
                verify-gate properties and their description section (unless
                the team's task verification is off);
                ``"autonomous"`` drops both as one unit.
        """
        # The gate needs both: a scheduling runtime to summon reviewers, and
        # the team's task-verification flag (F_62) not switched off.
        review_enabled = dispatch_mode == "scheduled" and agent_team.task_verification_enabled()
        self._scheduled = dispatch_mode == "scheduled"
        super().__init__(
            ToolCard(
                id="team.update_task",
                name="update_task",
                description=t("update_task", omit=None if review_enabled else frozenset({self._REVIEW_SLOT})),
            )
        )
        self.agent_team = agent_team
        self.task_manager = agent_team.task_manager
        self.t = t
        self._review_enabled = review_enabled
        properties: dict[str, Any] = {
            "task_id": {"type": "string", "description": t("update_task", "task_id")},
            "status": {
                "type": "string",
                "enum": ["cancelled"],
                "description": t("update_task", "status"),
            },
            "title": {"type": "string", "description": t("update_task", "title")},
            "content": {"type": "string", "description": t("update_task", "content")},
            "change_note": {"type": "string", "description": t("update_task", "change_note")},
            "assignee": {"type": "string", "description": t("update_task", "assignee")},
            "add_blocked_by": {
                "type": "array",
                "items": {"type": "string"},
                "description": t("update_task", "add_blocked_by"),
            },
        }
        if review_enabled:
            properties.update({
                # reviewer 结构化对象数组，与 create_task 一致
                "reviewer": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": ["verifier", "inspector", "challenger"],
                                "description": t("update_task", "reviewer_type"),
                            },
                            "instruction": {"type": "string", "description": t("update_task", "reviewer_instruction")},
                        },
                        "required": ["type"],
                    },
                    "description": t("update_task", "reviewer"),
                },
                "max_review_rounds": {
                    "type": "integer",
                    "minimum": 1,
                    "description": t("update_task", "max_review_rounds"),
                },
            })
        self.card.input_params = {
            "type": "object",
            "properties": properties,
            "required": ["task_id"],
        }

    async def _is_human_agent_locked(self, task) -> bool:
        """Whether a task is held by a human-agent member still on the team,
        and therefore leader-immutable.

        The leader may not cancel, reassign or edit such tasks — only the
        human collaborator can release them (by completing them). While that
        human is on the team, the leader's only recourse is send_message
        nudges.

        The lock keys on a *live* human, not on the bare role: once the
        leader shuts the member down, the task it still holds becomes an
        ordinary orphan the leader may cancel or reassign, exactly like the
        leftovers of a shut-down teammate. Keying on the role alone would
        strand the task of every human the leader ever removes — nobody left
        to complete it, and the leader forbidden from touching it.
        """
        active = (
            TaskStatus.PLANNING.value,
            TaskStatus.IN_PROGRESS.value,
            TaskStatus.IN_REVIEW.value,
        )
        return await self.agent_team.is_live_human_agent(task.assignee) and task.status in active

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        task_id = inputs.get("task_id")
        if not task_id:
            return ToolOutput(success=False, error="'task_id' is required")

        # Second-layer enforcement of the verify-gate gate, for arguments coming
        # from an MCP client, which calls ``invoke`` directly without validating
        # against ``input_params``. Rejected loudly rather than stripped: a
        # silently dropped reviewer reads as "verification is on" to the leader,
        # and it would go on waiting for a verdict that is never coming.
        if not self._review_enabled:
            passed = [key for key in self._REVIEW_PARAMS if inputs.get(key) is not None]
            if passed and self._scheduled:
                return ToolOutput(success=False, error=_verification_off_error(passed))
            if passed:
                return ToolOutput(
                    success=False,
                    error=(
                        f"Cannot use {', '.join(passed)}: the verify gate does not exist under "
                        "autonomous dispatch — there is no scheduling runtime to summon reviewers, "
                        "so the task would stall in 'in_review' forever. Write the acceptance "
                        "criteria into the task content and review the result yourself, or run the "
                        "team in scheduled dispatch mode."
                    ),
                )

        status = inputs.get("status")
        title = inputs.get("title")
        content = inputs.get("content")
        change_note = (inputs.get("change_note") or "").strip() or None
        if change_note and not (title or content):
            return ToolOutput(success=False, error="'change_note' describes an edit; pass it with title / content")
        assignee = inputs.get("assignee")
        reviewer = inputs.get("reviewer")
        max_review_rounds = inputs.get("max_review_rounds")
        add_blocked_by = inputs.get("add_blocked_by")

        # cancel_all: task_id="*" + status="cancelled"
        if task_id == "*" and status == "cancelled":
            # Each cancelled task fires a targeted TASK_CANCELLED carrying its
            # assignee, so every affected member is steered off its task via
            # on_task_cancelled — no member-wide cancel needed. Preserve every
            # task claimed by a human still on the team (empty set is treated
            # as None); a departed human's leftovers are cancelled like any
            # other member's.
            skip = set(await self.agent_team.live_human_agent_names())
            count = await self.agent_team.cancel_all_tasks(skip_assignees=skip or None)
            return ToolOutput(success=True, data={"cancelled_count": count})

        task = await self.task_manager.get(task_id)
        if not task:
            return ToolOutput(success=False, error="Task not found")
        # Before any edit lands: a rejected reassignment must not leave a
        # half-applied update behind. Only a real hand-over is checked — a
        # cancel, or naming the current owner again, hands nothing to anyone.
        if assignee and assignee != task.assignee and status != "cancelled":
            error = _retired_assignee_error(
                task_id,
                assignee,
                await self.agent_team.get_member_status(assignee),
            )
            if error:
                return ToolOutput(success=False, error=error)

        if status == "completed":
            return ToolOutput(
                success=False,
                error=(
                    "update_task cannot mark a task completed. Assign or reassign the task to a non-leader member "
                    "with update_task(task_id=..., assignee=...), then that member must complete it with their "
                    "task-completion tool."
                ),
            )
        if status and status != "cancelled":
            return ToolOutput(
                success=False,
                error=(
                    f"Invalid status {status!r}; omit status unless you want to cancel the task "
                    "with status='cancelled'"
                ),
            )

        # Cancel single task
        if status == "cancelled":
            if await self._is_human_agent_locked(task):
                return ToolOutput(
                    success=False,
                    error=self.t(
                        "update_task",
                        "error_human_agent_locked_cancel",
                        task_id=task_id,
                    ),
                )
            if task.status == TaskStatus.COMPLETED.value:
                return ToolOutput(
                    success=False,
                    error=(
                        f"Task {task_id} is already completed and cannot be cancelled; it needs no "
                        "further action. To redo the work, create a new task."
                    ),
                )
            success = await self.agent_team.cancel_task(task_id=task_id)
            if not success:
                return ToolOutput(success=False, error=f"Failed to cancel task {task_id} (status: {task.status})")
            return ToolOutput(success=True, data={"task_id": task_id, "status": "cancelled"})

        # Collect all field updates in one pass
        updated: list[str] = []

        # Content update (title and/or content). A human-agent-claimed task is
        # leader-immutable (same rule as cancel / reassign); refuse the edit.
        if title or content:
            if await self._is_human_agent_locked(task):
                return ToolOutput(
                    success=False,
                    error=self.t("update_task", "error_human_agent_locked_edit", task_id=task_id),
                )
            result = await self.task_manager.update_task(task_id, title=title, content=content, change_note=change_note)
            if not result.ok:
                return ToolOutput(success=False, error=result.reason)
            if change_note and not (result.data or {}).get("revised"):
                return ToolOutput(
                    success=False,
                    error=(
                        f"Task #{task_id}: the title and content are unchanged, so no new revision was made "
                        "and the change_note was not recorded. To tell the assignee something without "
                        "editing the task, use send_message."
                    ),
                )
            if title:
                updated.append("title")
            if content:
                updated.append("content")
            revision_info = await self._revision_info(task, result.data or {})

        # Reassignment of executing work writes directed pending atomically.
        # Only the replacement can start it, even if it misses the claim event.
        # The former owner receives TASK_REVOKED. Same-owner assignment is idempotent.
        if assignee:
            # One active task per member: reject before any state change so a
            # rejected assign never disturbs the current owner or this task.
            busy_task_id = await self.task_manager.get_other_active_task_id(assignee, task_id)
            if busy_task_id:
                return ToolOutput(
                    success=False,
                    error=(
                        f"Member '{assignee}' already has an active task #{busy_task_id}; "
                        f"wait for it to complete before assigning another."
                    ),
                )
            if task.assignee and task.assignee != assignee:
                if await self._is_human_agent_locked(task):
                    return ToolOutput(
                        success=False,
                        error=self.t(
                            "update_task",
                            "error_human_agent_locked_reassign",
                            task_id=task_id,
                            new_assignee=assignee,
                        ),
                    )
                assign_result = await self.task_manager.reassign(task_id, assignee)
            else:
                assign_result = await self.task_manager.assign(task_id, assignee)
            if not assign_result.ok:
                return ToolOutput(success=False, error=assign_result.reason)
            updated.append("assignee")

        # Set / clear verify-gate reviewers. A leader may (re)assign reviewers
        # at any status; an empty list clears the gate. Reviewers are structured
        # objects (type + reviewer_id + description); none may be the task's
        # author (no self-verification).
        if reviewer is not None:
            # 用 _clean_reviewers 将输入（可能是对象数组或旧格式字符串数组）统一为结构化 dict 列表
            reviewer_entries = _clean_reviewers({"reviewer": reviewer})
            if not self.agent_team.task_verification_enabled():
                reviewer_entries = []  # silently stripped when verification is disabled
            current_assignee = (assignee or task.assignee or "").strip()
            for entry in reviewer_entries:
                rid = entry.get("reviewer_id", "")
                if current_assignee and rid == current_assignee:
                    return ToolOutput(
                        success=False,
                        error=f"Reviewer '{rid}' cannot review their own task (they are the assignee)",
                    )
            # set_reviewer 现在是 list[dict]，内部 json.dumps 后写入 DB
            reviewer_result = await self.task_manager.set_reviewer(task_id, reviewer_entries)
            if not reviewer_result.ok:
                return ToolOutput(success=False, error=reviewer_result.reason)
            updated.append("reviewer")

        # Cap the verify-gate rework loop (F_62). Meaningful only for a
        # reviewed task — the ceiling counts review rounds, so a task with
        # no reviewers (current or being set in this same call) has nothing
        # to count.
        if max_review_rounds is not None:
            if not isinstance(max_review_rounds, int) or isinstance(max_review_rounds, bool) or max_review_rounds < 1:
                return ToolOutput(success=False, error="'max_review_rounds' must be an integer >= 1")
            # effective_reviewers 检查是否有 reviewer：优先取本次调用的输入，否则取 task 已有的
            # _clean_reviewers 返回 list[dict]，len > 0 表示有 reviewer
            effective_reviewers = (
                _clean_reviewers({"reviewer": reviewer}) if reviewer is not None else task.reviewers()
            )
            if not effective_reviewers:
                return ToolOutput(
                    success=False,
                    error=(
                        "'max_review_rounds' only applies to reviewed tasks — "
                        "set 'reviewer' as well, or drop the round ceiling"
                    ),
                )
            rounds_result = await self.task_manager.set_max_review_rounds(task_id, max_review_rounds)
            if not rounds_result.ok:
                return ToolOutput(success=False, error=rounds_result.reason)
            updated.append("max_review_rounds")

        # Add dependencies (blocked_by edges)
        if add_blocked_by:
            deps_result = await self.task_manager.add_dependencies(task_id, add_blocked_by)
            if not deps_result.ok:
                return ToolOutput(success=False, error=deps_result.reason)
            updated.append("blocked_by")

        if not updated:
            return ToolOutput(
                success=False,
                error=(
                    "No update specified — provide status, title, content, assignee, "
                    "reviewer, max_review_rounds, or add_blocked_by"
                ),
            )

        return ToolOutput(
            success=True,
            data={
                "task_id": task_id,
                "status": "updated",
                "updated_fields": updated,
                **(revision_info if title or content else {}),
            },
        )

    async def _revision_info(self, task: Any, result: dict) -> dict:
        """What the leader should know after an edit (F_129): the new revision,
        how its assignee gets it, and the subtasks it leaves stale."""
        if not result.get("revised"):
            return {}
        info: dict[str, Any] = {"revision": result.get("revision")}
        delivery = self._revision_delivery(task)
        if delivery:
            info["assignee"] = task.assignee
            info["delivery"] = delivery
        stale = await self.task_manager.open_subtask_ids(task.task_id)
        if stale:
            info["stale_subtasks"] = stale
            info["subtask_owner"] = task.assignee
        return info

    def _revision_delivery(self, task: Any) -> str | None:
        """How the assignee learns of a new revision, from the task's status at edit time.

        Mirrors the paths that actually carry it: under scheduled dispatch the
        scheduler pushes an executing task's revision and asks a suspended
        parent's owner to review its subtasks; an autonomous executor is
        steered (or told on its next input). A task not started yet gets
        nothing now — the content it is started with is the latest.
        """
        if not task.assignee or task.status in TASK_TERMINAL_STATUSES or task.status == TaskStatus.IN_REVIEW.value:
            return None
        if task.status in TASK_WORKING_STATUSES:
            return "pushed" if self._scheduled else "notified"
        if self._scheduled and task.status == TaskStatus.BLOCKED.value and task.resume_pending:
            return "review_requested"
        return "on_start"

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Operation failed"
        d = output.data
        if "cancelled_count" in d:
            return f"Cancelled {d['cancelled_count']} tasks"
        lines = [f"Task #{d['task_id']} {d['status']}"]
        if d.get("revision") is not None:
            lines[0] += f" (now r{d['revision']})"
        delivery_line = _REVISION_DELIVERY_LINES.get(d.get("delivery") or "")
        if delivery_line:
            lines.append(delivery_line.format(assignee=d.get("assignee")))
        if d.get("stale_subtasks"):
            subtasks = ", ".join(f"#{tid}" for tid in d["stale_subtasks"])
            lines.append(
                f"Its open subtasks {subtasks} are now stale against it; {d.get('subtask_owner') or 'its owner'} "
                "is asked to review them. You may also edit or cancel them directly."
            )
        return "\n".join(lines)


class SubmitPlanTool(TeamTool):
    """Submit an execution plan for a plan-mode task."""

    def __init__(
        self,
        task_manager: TeamTaskManager,
        t: Translator,
        *,
        name: str = "submit_plan",
        tool_id: str = "team.submit_plan",
        work_config: LocalWorkConfig | None = None,
    ):
        super().__init__(
            ToolCard(
                id=tool_id,
                name=name,
                description=t("submit_plan"),
            )
        )
        self.task_manager = task_manager
        self._work_config = work_config
        self.card.input_params = {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": t("submit_plan", "task_id")},
                "plan_id": {"type": "string", "description": t("submit_plan", "plan_id")},
                "plan_path": {"type": "string", "description": t("submit_plan", "plan_path")},
            },
            "required": ["task_id", "plan_path"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        result = await self.task_manager.submit_plan(
            task_id=inputs.get("task_id"),
            plan_id=inputs.get("plan_id"),
            plan_path=inputs.get("plan_path") or "",
            work_config=self._work_config,
        )
        return ToolOutput(
            success=bool(result.get("success")),
            data=result,
            error=None if result.get("success") else result.get("message", "Failed to submit member plan"),
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to submit member plan"
        d = output.data
        if d.get("pending_dispatch"):
            return d.get("message") or (
                f"Task {d.get('task_id')} is waiting for the scheduler to start it"
            )
        return (
            f"Member plan submitted: task_id={d.get('task_id')} plan_id={d.get('plan_id')} "
            f"status={d.get('status')} "
            f"member_plan_md={d.get('member_plan_md')}"
        )


class ClaimTaskTool(TeamTool):
    """Claim or complete a task (Teammate only)."""

    def __init__(self, task_manager: TeamTaskManager, t: Translator):
        super().__init__(
            ToolCard(
                id="team.claim_task",
                name="claim_task",
                description=t("claim_task"),
            )
        )
        self.task_manager = task_manager
        self._t = t
        self.card.input_params = {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": t("claim_task", "task_id")},
                "status": {
                    "type": "string",
                    "enum": ["claimed", "completed"],
                    "description": t("claim_task", "status"),
                },
                "summary": {"type": "string", "description": t("claim_task", "summary")},
                "note": {"type": "string", "description": t("claim_task", "note")},
            },
            "required": ["task_id", "status"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        task_id = inputs.get("task_id")
        status = inputs.get("status")
        if not task_id:
            return ToolOutput(success=False, error="'task_id' is required")

        task = await self.task_manager.get(task_id)
        if not task:
            return ToolOutput(success=False, error="Task not found")

        summary = (inputs.get("summary") or "").strip() or None
        note = (inputs.get("note") or "").strip() or None
        extra: dict[str, Any] = {}

        if status == "claimed":
            # One active task per member: refuse a second concurrent claim so a
            # teammate finishes its current task before picking up another.
            busy_task_id = await self.task_manager.get_other_active_task_id(self.task_manager.member_name, task_id)
            if busy_task_id:
                return ToolOutput(
                    success=False,
                    error=(
                        f"You already have an active task #{busy_task_id}; "
                        f"complete it before claiming another."
                    ),
                )
            claim_result = await self.task_manager.claim(task_id=task_id)
            if not claim_result.ok:
                return ToolOutput(success=False, error=claim_result.reason)
            # Idempotent re-claim (a late "go claim" instruction): no state
            # changed, so there is no status transition to report — carry the
            # task's facts (owner and current status) so the renderer can
            # state them, rather than fabricating a pending→in_progress
            # transition.
            already = (claim_result.data or {}).get("already")
            if already:
                return ToolOutput(
                    success=True,
                    data={
                        "task_id": task_id,
                        "assignee": (claim_result.data or {}).get("assignee"),
                        "current_status": (claim_result.data or {}).get("status"),
                    },
                )
            status_change = {"from": task.status, "to": TaskStatus.IN_PROGRESS.value}
            # Claiming is when an autonomous member starts the work, so this is
            # when it needs to know what its direct upstream delivered (F_120).
            upstream, _downstream = await task_links(self.task_manager.db, task_id)
            if upstream:
                extra["upstream"] = upstream_lines(upstream)
            if summary is not None or note is not None:
                extra["fields_ignored"] = True

        elif status == "completed":
            error = await _unseen_revision_error(self.task_manager, task)
            if error:
                return ToolOutput(success=False, error=error)
            complete_result = await self.task_manager.complete(task_id=task_id, summary=summary, note=note)
            if not complete_result.ok:
                hint = await self._unstarted_assignment_hint(task_id)
                return ToolOutput(success=False, error=complete_result.reason + hint)
            # A reviewer-carrying task enters IN_REVIEW instead of completing.
            settled = await self.task_manager.get(task_id)
            to_status = (
                TaskStatus.IN_REVIEW.value
                if settled and settled.status == TaskStatus.IN_REVIEW.value
                else TaskStatus.COMPLETED.value
            )
            status_change = {"from": task.status, "to": to_status}
            # The completer never receives its own TASK_UNBLOCKED events (the
            # kernel self-filter drops them), so the unblocked dependents are
            # rendered into this tool result — the one channel guaranteed to
            # reach the member that just completed.
            unblocked = (complete_result.data or {}).get("unblocked") or []
            if unblocked:
                extra["unblocked"] = unblocked_lines(unblocked)

        else:
            return ToolOutput(success=False, error=f"Invalid status: {status}")

        return ToolOutput(
            success=True,
            data={
                "task_id": task_id,
                "updated_fields": ["status"],
                "status_change": status_change,
                **extra,
            },
        )

    async def _unstarted_assignment_hint(self, task_id: str) -> str:
        """Recovery steps for completing a task assigned to the caller but never claimed.

        Returned only when ``claim_task(status=claimed)`` would succeed right
        now: the task is still pending under the caller, the caller is not a
        plan-mode member (its entry gate is ``submit_plan``) and holds no other
        active task. Any other rejection keeps the original reason as is.
        """
        member_name = self.task_manager.member_name
        task = await self.task_manager.get(task_id)
        if task is None or task.status != TaskStatus.PENDING.value or task.assignee != member_name:
            return ""
        member = await self.task_manager.db.member.get_member(member_name, self.task_manager.team_name)
        if member is None or member.mode == MemberMode.PLAN_MODE.value:
            return ""
        if await self.task_manager.get_other_active_task_id(member_name, task_id):
            return ""
        return (
            "\nIt is assigned to you but not started yet. Run this first:\n"
            f"claim_task(task_id='{task_id}', status='claimed')\n"
            f"then submit claim_task(task_id='{task_id}', status='completed') again with your summary/note."
        )

    def render_for_llm(self, output: ToolOutput) -> str:
        """Map claim_task result with behavior guidance on completion.

        A claim also lists the direct upstream deliveries (completion summaries)
        so the member starts with what it builds on (F_120). A completion lists
        the dependents this completion unblocked: the completer's own
        TASK_UNBLOCKED events are dropped by the kernel self-filter, so the
        tool text is the only channel that tells it what just became
        actionable.
        """
        if not output.success:
            return output.error or "Task not found"
        d = output.data
        current = d.get("current_status")
        if current is not None:
            # Idempotent re-claim: no transition happened, the facts speak.
            owner = d.get("assignee") or "you"
            if current == TaskStatus.COMPLETED.value:
                return (
                    f"Task #{d['task_id']} is already completed (assignee: {owner}) — no action needed. "
                    "Call view_task to find your next available task."
                )
            if current == TaskStatus.IN_REVIEW.value:
                return (
                    f"Task #{d['task_id']} is already submitted for review (assignee: {owner}) — "
                    "waiting for the verdict. No action needed."
                )
            return (
                f"Task #{d['task_id']} is already in progress (assignee: {owner}) — "
                "continue your current work."
            )
        sc = d["status_change"]
        result = f"Task #{d['task_id']} {sc['from']} → {sc['to']}"
        if d.get("upstream"):
            lines = [self._t("claim_task", "upstream_header"), *d["upstream"]]
            lines.append(self._t("claim_task", "upstream_note_hint"))
            result += "\n\n" + "\n".join(lines)
        if d.get("fields_ignored"):
            result += "\n\n" + self._t("claim_task", "fields_ignored")
        if sc["to"] == TaskStatus.COMPLETED.value:
            if d.get("unblocked"):
                lines = [self._t("claim_task", "unblocked_header"), *d["unblocked"]]
                result += "\n\n" + "\n".join(lines)
            result += "\n\nTask completed. Call view_task now to find your next available task."
        return result


class MemberCompleteTaskTool(TeamTool):
    """Complete a task whose ``assignee`` is the calling member.

    Self-only by design: the tool refuses any task whose ``assignee``
    differs from the caller's ``member_name``. Distinct from
    ``ClaimTaskTool`` (which couples claim and complete and is
    teammate-only) and from leader's ``UpdateTaskTool`` (which manages
    the team-wide task graph). Wired into ``HUMAN_AGENT_TOOLS`` so the
    user's avatar can mark its leader-assigned tasks as done without
    inheriting any of leader's coordination authority, and into the
    scheduled-dispatch member set, where no member claims its own work.

    Behaviour is identical either way; only the description differs, so the
    caller picks the ``desc_key`` instead of the class.
    """

    def __init__(
        self,
        task_manager: TeamTaskManager,
        t: Translator,
        *,
        desc_key: str = "member_complete_task",
        team_outputs_dir: str | None = None,
    ):
        super().__init__(
            ToolCard(
                id="team.member_complete_task",
                name="member_complete_task",
                description=t(desc_key),
            )
        )
        self.task_manager = task_manager
        self.team_outputs_dir = (
            team_outputs_dir.strip()
            if isinstance(team_outputs_dir, str) and team_outputs_dir.strip()
            else None
        )
        properties = {
            "task_id": {
                "type": "string",
                "description": t("member_complete_task", "task_id"),
            },
            "summary": {
                "type": "string",
                "description": t("member_complete_task", "summary"),
            },
            "note": {
                "type": "string",
                "description": t("member_complete_task", "note"),
            },
        }
        if self.team_outputs_dir:
            properties["artifacts"] = {
                "type": "array",
                "items": {"type": "string"},
                "description": t("member_complete_task", "artifacts"),
            }
        self.card.input_params = {
            "type": "object",
            "properties": properties,
            "required": ["task_id"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        task_id = (inputs.get("task_id") or "").strip()
        if not task_id:
            return ToolOutput(success=False, error="'task_id' is required")

        try:
            task = await self.task_manager.get(task_id)
        except Exception as e:
            team_logger.error("member_complete_task: get(%s) failed: %s", task_id, e)
            return ToolOutput(success=False, error=f"Internal error: {e}")
        if not task:
            return ToolOutput(success=False, error=f"Task '{task_id}' not found")

        caller = self.task_manager.member_name
        if task.assignee != caller:
            return ToolOutput(
                success=False,
                error=(
                    f"Task '{task_id}' is assigned to "
                    f"'{task.assignee or '<unassigned>'}', not '{caller}'; "
                    "you can only complete tasks assigned to yourself"
                ),
            )

        error = await _unseen_revision_error(self.task_manager, task)
        if error:
            return ToolOutput(success=False, error=error)

        summary = (inputs.get("summary") or "").strip() or None
        note = (inputs.get("note") or "").strip() or None
        artifact_error = self._validate_artifacts(inputs.get("artifacts"))
        if artifact_error:
            return ToolOutput(success=False, error=artifact_error)
        try:
            result = await self.task_manager.complete(task_id=task_id, summary=summary, note=note)
        except Exception as e:
            team_logger.error("member_complete_task: complete(%s) failed: %s", task_id, e)
            return ToolOutput(success=False, error=f"Internal error: {e}")
        if not result.ok:
            return ToolOutput(success=False, error=result.reason)

        # The task carries reviewers -> it entered the verify gate (IN_REVIEW)
        # rather than completing. Report the true outcome so the author knows a
        # reviewer decision is pending.
        settled = await self.task_manager.get(task_id)
        outcome = "in_review" if settled and settled.status == TaskStatus.IN_REVIEW.value else "completed"

        # The summary / note are not echoed back: the caller already holds them
        # in its own tool-call arguments, and repeating them only doubles them
        # in context.
        return ToolOutput(
            success=True,
            data={
                "task_id": task_id,
                "status": outcome,
            },
        )

    def _validate_artifacts(self, artifacts: Any) -> str | None:
        """Validate declared deliverables before the task can complete."""
        if artifacts is None:
            return None
        if not self.team_outputs_dir:
            # The artifacts field is not exposed in the schema without a
            # configured outputs directory; if a caller supplies it anyway,
            # skip validation rather than trapping the model in a retry loop.
            return None
        if not isinstance(artifacts, list) or not artifacts:
            return "Artifact validation failed: 'artifacts' must be a non-empty list of paths"
        root = Path(self.team_outputs_dir).expanduser().resolve(strict=False)
        errors: list[str] = []
        for raw in artifacts:
            if not isinstance(raw, str) or not raw.strip():
                errors.append("empty artifact path")
                continue
            value = raw.strip()
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                errors.append(f"{value}: file does not exist or is unreadable")
                continue
            if not resolved.is_relative_to(root):
                errors.append(f"{value}: outside team outputs directory ({root})")
                continue
            if not resolved.is_file():
                errors.append(f"{value}: not a regular file")
        if errors:
            return "Artifact validation failed: " + "; ".join(errors)
        return None

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to complete task"
        d = output.data
        if d.get("status") == "in_review":
            line = f"Task #{d['task_id']} submitted for review — awaiting a reviewer's verdict"
        else:
            line = f"Task #{d['task_id']} completed"
        # Under scheduled dispatch the scheduler hands the result and summary to
        # the leader (F_119); a separate report would only repeat it.
        if self.task_manager.dispatch_mode == "scheduled":
            line += f"\n\n{_SCHEDULED_HANDOFF_NOTICE}"
        return line


class WaitForArtifactTool(TeamTool):
    """Register that the caller is waiting on an upstream artifact or task (#28).

    The value is persisted on the caller's own task as ``waiting_on``:
    ``artifact:<path>`` wakes on WORKSPACE_ARTIFACT_UPDATED, ``task:<id>``
    wakes on TASK_COMPLETED. Passing an empty value clears the wait.
    """

    def __init__(self, task_manager: TeamTaskManager, t: Translator):
        super().__init__(
            ToolCard(
                id="team.wait_for_artifact",
                name="wait_for_artifact",
                description=(
                    "Register or clear an explicit wait on an artifact or upstream task so the "
                    "runtime wakes you immediately when it arrives instead of polling."
                ),
            )
        )
        self.task_manager = task_manager
        self.card.input_params = {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Your task ID"},
                "waiting_on": {
                    "type": "string",
                    "description": "artifact:<path> or task:<task_id>; empty clears the wait",
                },
            },
            "required": ["task_id"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        task_id = (inputs.get("task_id") or "").strip()
        if not task_id:
            return ToolOutput(success=False, error="'task_id' is required")
        task = await self.task_manager.get(task_id)
        if task is None:
            return ToolOutput(success=False, error=f"Task '{task_id}' not found")
        if task.assignee != self.task_manager.member_name:
            return ToolOutput(
                success=False,
                error=f"Task '{task_id}' is not assigned to '{self.task_manager.member_name}'",
            )
        waiting_on = (inputs.get("waiting_on") or "").strip() or None
        result = await self.task_manager.set_waiting_on(task_id, waiting_on)
        if not result.ok:
            return ToolOutput(success=False, error=result.reason)
        return ToolOutput(success=True, data=result.data)

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to set waiting state"
        d = output.data or {}
        if d.get("waiting_on"):
            return f"Task #{d['task_id']} now waiting on {d['waiting_on']}"
        return f"Task #{d['task_id']} wait cleared"


class VerifyTaskTool(TeamTool):
    """Reviewer verdict on a task in the verify gate (reviewer only).

    A task carrying reviewers enters ``IN_REVIEW`` when its author completes.
    A reviewer named on the task calls this with a ``pass`` / ``fail``
    decision. What the verdict does is the team's dispatch-mode policy
    (selected in the manager, described by the per-mode ``desc_key``):
    autonomous applies the first verdict directly; scheduled records a vote
    and the leader-side scheduler settles the tally (F_62). The manager
    enforces that the caller is a reviewer of the task and not its author.
    """

    def __init__(self, task_manager: TeamTaskManager, t: Translator, *, desc_key: str = "verify_task"):
        super().__init__(
            ToolCard(
                id="team.verify_task",
                name="verify_task",
                description=t(desc_key),
            )
        )
        self.task_manager = task_manager
        self.card.input_params = {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": t("verify_task", "task_id")},
                "decision": {
                    "type": "string",
                    "description": t("verify_task", "decision"),
                },
                "feedback": {"type": "string", "description": t("verify_task", "feedback")},
            },
            "required": ["task_id", "decision"],
        }

    async def invoke(self, inputs: dict[str, Any], **kwargs) -> ToolOutput:
        task_id = (inputs.get("task_id") or "").strip()
        if not task_id:
            return ToolOutput(success=False, error="'task_id' is required")
        decision = (inputs.get("decision") or "").strip()
        feedback = (inputs.get("feedback") or "").strip()

        result = await self.task_manager.verify_task(task_id, decision, feedback)
        if not result.ok:
            return ToolOutput(success=False, error=result.reason)
        data: dict[str, Any] = {"task_id": task_id, "decision": decision.lower(), "feedback": feedback or None}
        if result.data:
            # Scheduled dispatch (F_62): the call recorded a vote, no verdict
            # yet — surface the tally so the reviewer knows where the round
            # stands without a follow-up view_task.
            data["tally"] = result.data
        return ToolOutput(success=True, data=data)

    def render_for_llm(self, output: ToolOutput) -> str:
        if not output.success:
            return output.error or "Failed to verify task"
        d = output.data
        tally = d.get("tally")
        if tally:
            return (
                f"Vote recorded for task #{d['task_id']}: {d['decision']} "
                f"(round {tally['review_round']}: pass {tally['pass_count']}, fail {tally['fail_count']}, "
                f"{tally['reviewer_count']} reviewer(s)). The verdict settles once the tally decides — "
                f"no further action needed from you."
            )
        if d["decision"] == "pass":
            return f"Task #{d['task_id']} verified and completed."
        line = f"Task #{d['task_id']} sent back for revision"
        if d.get("feedback"):
            line += f" (feedback: {d['feedback']})"
        return line
