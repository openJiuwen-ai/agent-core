# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Records of tool operations, revert plans and their results.

An *operation* is one tool call and everything it left behind. Each operation
lists its *changes*: one per object it touched (a workspace path, a package in a
dependency environment, a global package, a path outside the workspace, a
background process). Reverting an operation brings each of its objects back to the
state before the call. A revert is itself recorded as an operation; it is final
and cannot be reverted.
"""

from __future__ import annotations

import time
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from openjiuwen.harness.revert.effects import EffectCategory, RevertCheck

SCHEMA_VERSION = 1


class OpStatus(str, Enum):
    INTENDED = "intended"
    """Recorded before the call; no outcome yet. Once the call no longer runs (its round ended, or its
    process is gone) the call was interrupted and what it changed is unknown."""
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    """The tool raised or reported failure. What it changed before failing is still recorded."""


class ChangeKind(str, Enum):
    PATH = "path"
    """A workspace path; ``before`` and ``after`` are manifest entries as lists, ``None`` when absent."""
    PACKAGE = "package"
    """A package in a workspace dependency environment, keyed ``<env>::<name>``; values are versions."""
    ENVIRONMENT = "environment"
    """A workspace dependency environment itself, keyed by its path; values are ``"present"`` or ``None``."""
    GLOBAL = "global"
    """A globally installed package, keyed ``<manager>::<name>``; values are versions."""
    EXTERNAL = "external"
    """A declared path outside the workspace, keyed by its absolute path; see ``external_backups``."""
    PROCESS = "process"
    """A background process the call started, keyed by its pid."""


Obj = tuple[ChangeKind, str]


class Change(BaseModel):
    kind: ChangeKind
    key: str
    before: Any = None
    after: Any = None


class EffectOutcome(str, Enum):
    REVERTED = "reverted"
    FAILED = "failed"
    UNKNOWN = "unknown"
    PENDING = "pending"
    """The revert was submitted, but its tool did not confirm it took effect; the effect may still be there."""
    CANCELLED = "cancelled"
    """The person unchecked it in the confirmation."""
    SKIPPED = "skipped"
    """Not tried, because a revert on the same object failed first."""


class LaterChange(str, Enum):
    """How someone changed a path or package after the agent's call left it."""

    CHANGED = "changed"
    ADDED = "added"
    """It was not there after the call: someone created or installed it."""
    REMOVED = "removed"
    """Someone deleted or uninstalled it."""


class PathBackup(BaseModel):
    """One path outside the workspace that a call declared it writes, before and right after the call.

    Entries are ``Entry.to_list()`` values keyed by POSIX path relative to the
    parent of ``path``, so the path itself is keyed by its own name.
    """

    path: str
    before: dict[str, list] | None = None
    """``None`` when the path did not exist before the call."""
    error: str | None = None
    """Why the path was not backed up; it cannot be put back then."""
    after: dict[str, list] | None = None
    after_taken: bool = False
    after_error: str | None = None
    """Why what the call left at the path could not be recorded; a later change to it is then not named."""


class Initiator(str, Enum):
    HUMAN = "human"
    MODEL = "model"


class OperationRecord(BaseModel):
    """One tool call and what it left behind."""

    schema_version: int = SCHEMA_VERSION
    session_id: str
    workspace_key: str = ""
    op_id: int
    """Number in the session, from 1; shown to people and the model as ``#op_id``."""
    round: int
    tool_call_id: str = ""
    tool_name: str
    args_summary: str = ""
    category: EffectCategory = EffectCategory.NONE
    """What the call does outside the workspace, from the declaration table or the call's own declaration."""
    detail: str = ""
    """Why ``category`` was chosen when it overrides a declaration, such as an outward command."""
    status: OpStatus = OpStatus.INTENDED
    error: str | None = None
    changes: list[Change] = Field(default_factory=list)
    revert_tool: str | None = None
    """Tool that reverses the call's effect outside the workspace: the shell for a model-given reverse command."""
    revert_args: dict[str, Any] | None = None
    revert_check: RevertCheck | None = None
    """How to tell from ``revert_tool``'s result whether the revert took effect."""
    cwd: str | None = None
    """For a shell or code call: the directory it ran in, absolute. Its reverse command runs there too.
    ``None`` when that is unknown (an older record, or a ``workdir`` that was not a directory as given);
    then, as when the directory is gone, the reverse command is not run."""
    unattributed: bool = False
    """Another session ran calls that may change the workspace while this call ran. The scans cannot tell
    their changes from this call's, so none of what they saw (workspace paths, environments, global
    packages, outside paths) is reverted; ``generated_cannot`` says so. A reverse command and a process
    the call started are its own and are still reverted."""
    pip_sources: dict[str, list[str]] = Field(default_factory=dict)
    """For a shell call that ran ``pip install``: by where each install went (``dependencies.pip_sources``),
    the options saying where packages came from, such as ``--no-index --find-links /abs/wheels``, a local
    path made absolute. Reinstalling an old version there passes them again, so a package that only that
    source has can come back."""
    generated_revert: list[str] = Field(default_factory=list)
    """Shell commands built from global package lists before and after the call."""
    generated_managers: list[str] = Field(default_factory=list)
    """The global package manager of each command in ``generated_revert``, in the same order."""
    generated_cannot: list[str] = Field(default_factory=list)
    packages_before: dict[str, dict[str, str] | None] = Field(default_factory=dict)
    """Full package list before the call of each environment the call changed; ``None``: it did not exist."""
    packages_after: dict[str, dict[str, str]] = Field(default_factory=dict)
    """Full package list after the call of each environment in ``packages_before`` that is still there.
    A later change by someone else shows against it; older records lack it."""
    external_backups: list[PathBackup] = Field(default_factory=list)
    pid: int | None = None
    ownership_receipt: str | None = None
    revert_of: list[int] = Field(default_factory=list)
    """For a revert: the operations it reverted."""
    initiator: Initiator | None = None
    """For a revert: who asked for it."""
    reverted_by: int | None = None
    """The revert operation that reverted this one."""
    reverted_partly: bool = False
    """Its revert left part of it in place: an effect that cannot be reverted."""
    completed_actions: list[str] = Field(default_factory=list)
    """Stable IDs of confirmed effects, persisted before the next effect runs."""
    inflight_commands: list[str] = Field(default_factory=list)
    """Dispatched commands without a durable result. A restart must not replay them blindly."""
    created_at: float = Field(default_factory=time.time)
    completed_at: float | None = None


class RoundRecord(BaseModel):
    schema_version: int = SCHEMA_VERSION
    session_id: str
    round: int
    query: str = ""
    """The start of the user's input for the round."""
    started_at: float = Field(default_factory=time.time)
    ended_at: float | None = None


class OperationView(BaseModel):
    """One line of the revert list."""

    op_id: int
    round: int
    tool_name: str
    args_summary: str
    status: OpStatus
    revertible: bool
    reason: str = ""
    """Why it cannot be reverted, when ``revertible`` is false; when it is true, what of it stays after a revert.
    ``reasons`` joined with ``"; "``."""
    reasons: list[str] = Field(default_factory=list)
    """The same reasons one by one. A reason may hold ``"; "`` itself, so read these rather than split ``reason``."""
    interrupted: bool = False
    """It stopped before its outcome was recorded, so what it changed is unknown and it is not reverted.
    A call still running also has no outcome, but is not interrupted."""
    reverted_by: int | None = None
    reverted_partly: bool = False
    """Its revert left part of it in place; see ``PlannedOperation.partial``."""
    revert_of: list[int] = Field(default_factory=list)
    initiator: Initiator | None = None
    files: list[str] = Field(default_factory=list)
    """Workspace paths it changed."""
    revert: list[str] = Field(default_factory=list)
    """What reverting it does, one short line per action."""


class RoundView(BaseModel):
    round: int
    query: str
    started_at: float
    ended_at: float | None = None
    operations: list[OperationView] = Field(default_factory=list)


class ActionKind(str, Enum):
    STOP = "stop"
    COMMAND = "command"
    REMOVE_ENV = "remove_env"
    RESTORE_ENV = "restore_env"
    WRITE = "write"
    DELETE = "delete"
    MODE = "mode"
    """Put back the permissions of a directory that is still there; ``detail`` reads ``0700 → 0755``."""
    EXTERNAL = "external"


class RevertAction(BaseModel):
    action_id: str
    """``<op_id>:<n>``; the person cancels a command by this id."""
    op_id: int
    kind: ActionKind
    target: str
    """The path, environment, command or pid acted on."""
    detail: str = ""
    environment_manager: str | None = None
    requires_verification: bool = False
    overwrites: dict[str, LaterChange] = Field(default_factory=dict)
    """What someone changed after the agent that this action overwrites or deletes: a path, an
    environment, or ``<env>::<package>``. Shown to the person; it does not stop the action."""
    unchecked: str = ""
    """For an outside path whose state after the call was not recorded: why, such as
    ``more than 10000 entries``. Later changes by someone else cannot be told there; the
    action still puts the path back. Shown to the person; it does not stop the action."""
    outcome: EffectOutcome | None = None
    message: str = ""


class PlannedOperation(BaseModel):
    op_id: int
    round: int
    tool_name: str
    args_summary: str
    pulled_in: bool = False
    """Added because it changed the same object after a selected operation."""
    pulled_by: int | None = None
    """For an operation taken along: the earliest operation in the plan it shares an object with."""
    shared: list[str] = Field(default_factory=list)
    """For an operation taken along: the objects it shares with ``pulled_by``, as change keys."""
    actions: list[RevertAction] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    """Effects the plan cannot undo or verify, with their reasons."""
    irreversible: bool = False
    """It acted outside the workspace in a way no revert undoes, such as sending a message."""
    reverted: bool = False
    """Its revert ran to the end: no action failed, is unknown, waits for a receipt or was cancelled,
    and the operation is marked reverted."""
    partial: bool = False
    """Reverted, but part of it is still in place: an effect outside the workspace that cannot be reverted."""


class RevertStatus(str, Enum):
    PLANNED = "planned"
    APPLYING = "applying"
    COMPLETED = "completed"
    PARTIAL = "partial"
    DECLINED = "declined"


class RevertPlan(BaseModel):
    """What reverting a set of operations would do; a person confirms it before it runs."""

    schema_version: int = SCHEMA_VERSION
    plan_id: str
    session_id: str
    workspace_key: str = ""
    initiator: Initiator = Initiator.HUMAN
    reason: str = ""
    selected: list[int] = Field(default_factory=list)
    operations: list[PlannedOperation] = Field(default_factory=list)
    """Newest first, the order they are reverted in."""
    changed_after: list[str] = Field(default_factory=list)
    """Every key in the actions' ``overwrites``, sorted: what of someone's later changes the revert overwrites."""
    status: RevertStatus = RevertStatus.PLANNED
    signature: str = ""
    """Digest of what the plan would do; the plan is recomputed and compared before it runs."""
    revert_op_id: int | None = None
    created_at: float = Field(default_factory=time.time)


class RevertApproval(BaseModel):
    """A person's answer to a plan. Unknown fields are refused: a misspelled one would silently drop their choices."""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    verified_actions: list[str] = Field(default_factory=list)
    cancelled_actions: list[str] = Field(default_factory=list)
    """Action ids not to run, such as a reverse command the person does not want run."""


class RevertResult(BaseModel):
    plan_id: str
    session_id: str
    status: RevertStatus
    revert_op_id: int | None = None
    operations: list[PlannedOperation] = Field(default_factory=list)
    note: str = ""
    """What happened, in the words the model is given."""


class RevertEventKind(str, Enum):
    AVAILABLE = "available"
    ROUND_READY = "round_ready"
    REVERT_APPLIED = "revert_applied"
    REVERT_PARTIAL = "revert_partial"
    UNAVAILABLE = "unavailable"


class RevertEvent(BaseModel):
    kind: RevertEventKind
    session_id: str
    round: int | None = None
    detail: str = ""
    round_view: RoundView | None = None
    result: RevertResult | None = None
