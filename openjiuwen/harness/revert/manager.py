# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Revert of tool operations: records each call's effects and reverts chosen calls on confirmation.

Design: ``.agents/agent-docs/designs/active/D-20261129-1937-tool-undo``.

The conversation is never rolled back. Around every tool call that may change
something, the workspace is scanned before and after; the difference, the
dependency environments' package lists, global installs, declared outside paths,
a background process and a model-given reverse command make up the call's
*operation record*. At the end of a round the round's operations form the revert
list. Operations are picked for revert (``initiator`` says by whom);
:meth:`RevertManager.plan_revert` adds every later operation on the same objects and
:meth:`RevertManager.apply_revert` reverts them newest first once a person confirmed.
The revert is recorded as an operation of its own, which is final (it cannot be
reverted), and the model is told what was reverted.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import create_async_engine

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA
from openjiuwen.core.foundation.store.base_kv_store import BaseKVStore
from openjiuwen.core.foundation.store.kv.db_based_kv_store import DbBasedKVStore
from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment, execution_environment_scope
from openjiuwen.harness.prompts import resolve_language
from openjiuwen.harness.revert import planning
from openjiuwen.harness.revert.dependencies import (
    NODE_LOCKFILES,
    environment_manager,
    diff_packages,
    env_kind,
    fingerprint,
    global_managers,
    global_revert,
    list_global,
    list_packages,
    env_sources,
    global_sources,
    pip_sources,
    resolve_global,
    restore_environment,
    restore_packages,
    sudo_managers,
)
from openjiuwen.harness.revert.effects import (
    DEFAULT_OUTWARD_COMMANDS,
    DISPATCH_TOOLS,
    EXTERNAL_PATHS_ARG,
    FILE_WRITING_TOOLS,
    PER_CALL_TOOLS,
    REVERSE_COMMAND_ARG,
    SHELL_TOOL,
    SHELL_TOOLS,
    SIDE_EFFECT_ARG,
    UNTRACKED_TOOLS,
    DeclarationTable,
    EffectCategory,
    EffectDeclaration,
    build_revert_args,
    declaration_schema,
    is_failure,
    parse_args,
    result_data,
    reverse_command_problem,
    revert_outcome,
)
from openjiuwen.harness.revert.external import (
    back_up_paths, backup_changed, later_change, put_back, record_after, resolve_paths,
)
from openjiuwen.harness.revert.lock import OtherCallsMark, WorkspaceLock, overlapped
from openjiuwen.harness.revert.manifest import Entry, Manifest, ManifestRecord
from openjiuwen.harness.revert.models import (
    ActionKind,
    Change,
    ChangeKind,
    EffectOutcome,
    Initiator,
    OperationRecord,
    OperationView,
    OpStatus,
    PathBackup,
    PlannedOperation,
    RoundRecord,
    RoundView,
    RevertAction,
    RevertApproval,
    RevertEvent,
    RevertEventKind,
    RevertPlan,
    RevertResult,
    RevertStatus,
)
from openjiuwen.harness.revert.objects import ObjectStore, make_private_dir, remove_tree
from openjiuwen.harness.revert.presentation import (
    CWD_UNKNOWN, FROM_LISTS, RUNS_IN, WHOLE_ENVIRONMENT, action_text, later_text, unchecked_text,
)
from openjiuwen.core.sys_operation.shell_process_registry import SHELL_PROCESS_REGISTRY
from openjiuwen.harness.tools.shell.background import BackgroundShellOutput
from openjiuwen.harness.revert.reasons import (
    ALREADY_BACK, BLOCKED, CALL_DIR_GONE, DENIED, FAILED_CALL_COMMAND, GLOBAL_IN_SANDBOX, HOST_CHECK_FAILED,
    IN_SANDBOX, LIST_UNREAD_AFTER, LIST_UNREAD_BEFORE, MANAGER_CHANGED, NO_ANSWER, NO_CALL_DIR, NO_PROCESS_HANDLE,
    OTHER_SESSION_CALLS, OTHER_SESSION_INSIDE, POLICY_UNCHECKED, PREVIOUS_UNKNOWN, PROCESS_UNAVAILABLE,
    RESULT_UNKNOWN, SAME_OBJECT_FAILED, STILL_RUNNING, TIMED_OUT, UNOBSERVED_SUBTREE, VERIFIED_BY_HAND, reason_text,
)
from openjiuwen.harness.revert.rail import RevertRail
from openjiuwen.harness.revert.store import RevertStore, owner_key
from openjiuwen.harness.revert.tool import RevertConfirmRail
from openjiuwen.harness.revert.workspace import (
    DEFAULT_BUILD_OUTPUT_DIRS,
    DEFAULT_DEPENDENCY_DIRS,
    WorkspaceSnapshot,
    changed_paths,
)

if TYPE_CHECKING:
    from openjiuwen.core.session import Session
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
    from openjiuwen.harness.deep_agent import DeepAgent

DEFAULT_STORAGE_DIR = Path("~/.openjiuwen/revert").expanduser()
DEFAULT_FILE_SIZE_CAP = 1 << 30
"""Largest file stored when the file system cannot clone (1 GB)."""
REVERT_NOTE_SOURCE_KIND = "revert_note"
"""``source_kind`` metadata of the message that tells the model about a revert."""
REVERT_NOTE_IDS_METADATA = "revert_note_ids"
"""Message metadata key: the ids of the revert notes in that message."""
_DB_FILENAME = "revert.db"
_UNFINISHED_OUTCOMES = (EffectOutcome.FAILED, EffectOutcome.UNKNOWN, EffectOutcome.PENDING, EffectOutcome.CANCELLED)
_RECORD_KEY = "_revert_record"
_OTHER_CALL_KEY = "_revert_other_call"
_UNRECORDED = "this call was not run because revert could not record it; check the revert storage"
_SUMMARY_LIMIT = 300
_REVERT_TOOL_TIMEOUT_S = 300
"""How long a revert tool other than a shell may take; a shell command has its own timeout."""
_CALL_SETTINGS = ("shell_type", "timeout")
"""Arguments of a shell call that its reverse command, run through the same shell, keeps."""

EventListener = Callable[[RevertEvent], Any]


def _summary(tool_name: str, args: dict) -> str:
    """The call in one line: the command for the shell, the file for file tools, else the arguments."""
    if tool_name in PER_CALL_TOOLS and isinstance(args.get("command") or args.get("code"), str):
        text = args.get("command") or args["code"]
    elif tool_name in FILE_WRITING_TOOLS and isinstance(args.get(FILE_WRITING_TOOLS[tool_name]), str):
        text = args[FILE_WRITING_TOOLS[tool_name]]
    else:
        shown = {k: v for k, v in args.items() if k not in (SIDE_EFFECT_ARG, REVERSE_COMMAND_ARG, EXTERNAL_PATHS_ARG)}
        text = json.dumps(shown, ensure_ascii=False, default=str)
    return text if len(text) <= _SUMMARY_LIMIT else text[:_SUMMARY_LIMIT] + "…"


@dataclass
class _Env:
    fingerprint: str
    packages: dict[str, str]


@dataclass
class _Before:
    """What the manager saw right before a call."""

    record: OperationRecord
    manifest: Manifest | None
    envs: dict[str, _Env] = field(default_factory=dict)
    global_before: dict[str, dict[str, str] | None] = field(default_factory=dict)
    """Each global package manager the call's command uses, with its package list; ``None``: it could not be read."""
    global_sudo: set[str] = field(default_factory=set)
    """The managers of ``global_before`` that the command runs through ``sudo``."""
    global_written: dict[str, list[str]] = field(default_factory=dict)
    """The managers of ``global_before`` as the command names them, e.g. ``pip:pip3`` for ``pip:/usr/bin/pip3``."""
    gaps: list[str] = field(default_factory=list)
    """What the call may change that is known before it runs not to be recorded."""
    others: OtherCallsMark | None = None
    """Other sessions' calls in the workspace right before the first scan; ``None`` without a workspace lock."""


class _CommandNotDispatched(RuntimeError):
    """Tool lookup or execution-environment setup failed before invocation."""


class RevertManager:
    """Records the effects of a DeepAgent's tool calls and reverts chosen calls once a person confirms.

    Put :meth:`rails` on the agent, or call :meth:`attach` before each round. Records persist in ``kv_store``, by
    default a SQLite file under ``storage_dir``; file content is kept under
    ``storage_dir/objects``. Both survive a restart.

    Args:
        kv_store: Store for operation records, rounds and plans. Defaults to SQLite
            at ``storage_dir/revert.db``.
        storage_dir: Directory for revert data, outside the workspace and ideally on
            the same volume so files can be cloned. Defaults to ``~/.openjiuwen/revert``.
        storage_owner: Stable host session id owning the snapshots, plans and records, also used
            to delete them. Defaults to the DeepAgent session id.
        workspace_root: The directory to scan, when the agent edits another
            directory than its workspace (the CLI edits the current directory).
        dependency_dirs: Directory names left out of the scans at any depth; their
            package lists are kept instead.
        build_output_dirs: Directory names left out of the scans when git ignores them.
        file_size_cap: Largest file stored when the file system cannot clone;
            ``None`` for no cap. The workspace's top-level ``.git`` is never capped.
        use_clones: Try file clones before copying.
        declarations: Side-effect declarations of the host's tools, by tool name.
        outward_commands: Programs whose shell calls cannot be reverted.
        on_event: Called with every :class:`RevertEvent`.
        model_tool: Give the model ``list_revertible_operations`` and ``revert_operations``.
            Every model revert waits for a person through the rail from :meth:`rails`.
        display_language: Returns the language, ``cn`` or ``en``, of the person who confirms a
            model's revert, such as the host's interface language; asked each time a
            confirmation is shown. ``None``: the agent's language.
        command_check: Checks a reverse command once more before it runs unattended, after the
            built-in checks (shell injection, the deny rules of the agent's
            ``PermissionInterruptRail``). Gets the agent, shell tool name, and command; returns why the command
            must not run, or ``None``, synchronously or asynchronously. Use it for rules held by
            a host wrapper around the permission rail.
    """

    def __init__(
        self,
        *,
        kv_store: BaseKVStore | None = None,
        storage_dir: str | Path | None = None,
        workspace_root: str | Path | None = None,
        storage_owner: str | None = None,
        dependency_dirs: frozenset[str] = DEFAULT_DEPENDENCY_DIRS,
        build_output_dirs: frozenset[str] = DEFAULT_BUILD_OUTPUT_DIRS,
        file_size_cap: int | None = DEFAULT_FILE_SIZE_CAP,
        use_clones: bool = True,
        declarations: dict[str, EffectDeclaration] | None = None,
        outward_commands: frozenset[str] = DEFAULT_OUTWARD_COMMANDS,
        on_event: EventListener | None = None,
        model_tool: bool = True,
        display_language: Callable[[], str] | None = None,
        command_check: Callable[["DeepAgent", str, str], str | None | Awaitable[str | None]] | None = None,
    ):
        # Resolved, so a link in the path (a linked home directory) cannot hide it inside the workspace.
        self._storage_dir = Path(storage_dir or DEFAULT_STORAGE_DIR).expanduser().resolve()
        self._storage_private = False
        self._storage_owner = storage_owner
        self._deleting_owners: set[str] = set()
        self._deleted_owners: set[str] = set()
        self._snapshot_owner: str | None = None
        self._backup_tasks: dict[str | None, set[asyncio.Task]] = {}
        self._workspace_config: tuple[Path, frozenset[str]] | None = None
        self._kv_store = kv_store
        self._store: RevertStore | None = None
        self._workspace_root = Path(workspace_root).expanduser().resolve() if workspace_root else None
        self._dependency_dirs = frozenset(dependency_dirs)
        self._build_output_dirs = frozenset(build_output_dirs)
        self._file_size_cap = file_size_cap
        self._use_clones = use_clones
        self._declarations = DeclarationTable(declarations, frozenset(outward_commands))
        self._on_event = on_event
        self._model_tool = model_tool
        self._display_language = display_language
        self._command_check = command_check
        self._rail = RevertRail(self)
        self._confirm_rail = RevertConfirmRail(self)
        self._workspace: WorkspaceSnapshot | None = None
        self._workspace_key = "unbound"
        self._workspace_lock: WorkspaceLock | None = None
        self._baseline: Manifest | None = None
        self._baseline_task: asyncio.Task | None = None
        self._scan_lock = asyncio.Lock()
        self._envs: dict[str, _Env] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._running: Counter[str] = Counter()
        """Rounds in progress per session, recording or not: a person reverts only while it has none."""
        self._inflight: set[tuple[str, int]] = set()
        self._unavailable: dict[str, str] = {}
        self._other_calls: Counter[str] = Counter()
        """Calls running per session that does not hold the workspace, counted on the workspace lock."""
        self._card_overrides = {}
        self._applying: set[str] = set()
        self._language = "cn"

    # ------------------------------------------------------------------ setup

    @property
    def storage_dir(self) -> Path:
        return self._storage_dir

    @property
    def _sandboxed(self) -> bool:
        """The bound workspace runs in a sandbox: its calls do not run on this machine."""
        return self._workspace_key.startswith("sandbox:")

    @property
    def workspace_root(self) -> Path | None:
        """The directory named at construction to scan instead of the agent's workspace."""
        return self._workspace_root

    @property
    def model_tool(self) -> bool:
        return self._model_tool

    @property
    def language(self) -> str:
        """The agent's language, ``cn`` or ``en``: of the model's revert tools and the notes it gets."""
        return self._language

    def display_language(self) -> str:
        """The language of the person who confirms a model's revert: the host's, else the agent's."""
        return resolve_language(self._display_language()) if self._display_language else self._language

    def rail(self) -> RevertRail:
        """The recording rail; register it, and :meth:`rails` when the model may ask for a revert."""
        return self._rail

    def rails(self) -> list:
        """Every rail to register on the DeepAgent: recording, and confirmation of the model's revert."""
        return [self._rail, self._confirm_rail] if self._model_tool else [self._rail]

    async def attach(self, deep_agent: "DeepAgent") -> None:
        """Put :meth:`rails` on ``deep_agent``; a host calls it before every round.

        Rails already on the agent stay; rails a hot reload dropped go back on. When the host
        rebuilt its agent, the rails leave the old one, so this manager records the session on
        the new agent and its records continue.
        """
        old = self._rail.deep_agent
        if old is not None and old is not deep_agent:
            for rail in self.rails():
                await old.unregister_rail(rail)
        configured = deep_agent.configured_rails()
        for rail in self.rails():
            if rail not in configured:
                await deep_agent.register_rail(rail)

    def check_workspace(self, workspace_root: str | Path) -> None:
        """Refuse storage inside the workspace, where the agent's tools could rewrite it."""
        root = Path(workspace_root).expanduser().resolve()
        if self._storage_dir == root or root in self._storage_dir.parents:
            raise build_error(
                StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR,
                error_msg=f"revert storage {self._storage_dir} is inside the workspace {root}; "
                          "pass a storage_dir outside the workspace",
            )

    def bind_workspace(
        self, workspace_root: str | Path, *, sandboxed: bool, kept_dirs: frozenset[str] = frozenset(),
    ) -> None:
        """Scan ``workspace_root``; a sandboxed workspace is not on this machine and is not scanned."""
        self.check_workspace(workspace_root)
        root = Path(workspace_root).expanduser().resolve()
        key = ("sandbox:" if sandboxed else "") + hashlib.sha256(str(root).encode()).hexdigest()
        already_bound = key == self._workspace_key if sandboxed else self._workspace_config == (root, kept_dirs)
        if already_bound:
            return
        if self._applying:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg="cannot change the workspace during a revert")
        if sandboxed:
            if self._workspace_lock is not None:
                self._workspace_lock.release()
            self._workspace_key = key
            self._workspace_config = self._snapshot_owner = None
            self._workspace, self._workspace_lock = None, None
            logger.warning("revert: the workspace is in a sandbox; its files cannot be reverted")
            return
        key = key[:16]
        self._workspace_key = key
        lock_path = self._storage_dir / "locks" / f"{key}.lock"
        if self._workspace_lock is None or self._workspace_lock.path != lock_path:
            if self._workspace_lock is not None:
                self._workspace_lock.release()
            self._workspace_lock = WorkspaceLock(lock_path)
        self._workspace_config = (root, kept_dirs)
        self._snapshot_owner = None
        self._workspace = None
        if self._storage_owner:
            self._select_snapshot(self._storage_owner)

    def _select_snapshot(self, session_id: str) -> None:
        owner = self._storage_owner or session_id
        if self._workspace_config is None or self._snapshot_owner == owner:
            return
        root, kept_dirs = self._workspace_config
        self._snapshot_owner = owner
        directory = self._storage_dir / "objects" / owner_key(owner)
        self._private_storage()
        objects = ObjectStore(directory, size_cap=self._file_size_cap, use_clones=self._use_clones)
        self._workspace = WorkspaceSnapshot(root, objects, dependency_dirs=self._dependency_dirs,
                                            build_output_dirs=self._build_output_dirs, kept_dirs=kept_dirs)
        self._baseline, self._baseline_task, self._envs = None, None, {}

    def prepare_agent(self, deep_agent: "DeepAgent") -> None:
        """Add the declaration arguments to shell and code calls; run calls that may write one at a time."""
        self._language = resolve_language(getattr(deep_agent.deep_config, "language", None))
        react_agent = deep_agent.react_agent
        if react_agent is None:
            return
        manager = react_agent.ability_manager
        for name in PER_CALL_TOOLS:
            card = manager.get(name) if self._declarations.declared_per_call(name) else None
            params = getattr(card, "input_params", None)
            if isinstance(params, dict) and SIDE_EFFECT_ARG not in params.get("properties", {}):
                additions = {key: value for key, value in declaration_schema(self._language).items()
                             if key not in params.get("properties", {})}
                self._card_overrides.setdefault(id(card), (card, {}))[1]["schema"] = (params, additions)
                card.input_params = copy.deepcopy(params)
                params = card.input_params
                params.setdefault("properties", {}).update(copy.deepcopy(additions))
                required = params.setdefault("required", [])
                if SIDE_EFFECT_ARG not in required:
                    required.append(SIDE_EFFECT_ARG)
        for card in manager.list():
            name = getattr(card, "name", "")
            # An MCP tool's hints sit on the server's card, not on the agent's copy.
            if getattr(card, "parallel_safe", False) and self._tracked(name, self._mcp_card(name) or card):
                self._card_overrides.setdefault(id(card), (card, {}))[1].setdefault("parallel", card.parallel_safe)
                card.parallel_safe = False  # The scans around a call must not see another call's changes.

    def restore_agent_cards(self) -> None:
        for card, previous in self._card_overrides.values():
            if "schema" in previous:
                original, added = previous["schema"]
                schema = card.input_params
                for key, value in added.items():
                    if schema.get("properties", {}).get(key) == value:
                        schema["properties"].pop(key)
                required = schema.get("required", [])
                if SIDE_EFFECT_ARG not in original.get("required", []) and SIDE_EFFECT_ARG in required:
                    required.remove(SIDE_EFFECT_ARG)
                for key in ("required", "properties"):
                    if key not in original and not schema.get(key):
                        schema.pop(key, None)
            if "parallel" in previous and card.parallel_safe is False:
                card.parallel_safe = previous["parallel"]
        self._card_overrides.clear()

    def release_session(self, session_id: str) -> bool:
        """Let another session record and revert in this workspace.

        False when ``session_id`` did not hold it, or still uses it: a round of it runs or a revert of it applies.
        """
        return (session_id not in self._applying and not self._running[session_id]
                and self._workspace_lock is not None and self._workspace_lock.release(session_id))

    def block_session(self, session_id: str) -> None:
        """Fence new rounds and confirmations once the host accepts permanent deletion."""
        if self._storage_owner is not None and session_id != self._storage_owner:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg=f"expected the storage owner {self._storage_owner}, got {session_id}")
        self._deleting_owners.add(session_id)

    def unblock_session(self, session_id: str) -> None:
        """Withdraw the admission fence when the host abandons a non-destructive delete."""
        self._deleting_owners.discard(session_id)

    async def drain_reverts(self, session_id: str) -> None:
        """Fence new reverts and wait for any admitted confirmation before disposing its agent."""
        self.block_session(session_id)
        async with self._session_lock(session_id):
            return

    async def delete_session(self, session_id: str) -> None:
        """Permanently purge this owner's revert records and private file copies after its round stops."""
        self.block_session(session_id)
        async with self._session_lock(session_id):
            if (self._storage_owner and self._running) or self._running[session_id]:
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="the agent is running")
            if self._snapshot_owner == session_id and self._baseline_task is not None:
                await asyncio.shield(self._baseline_task)
            copies = self._backup_tasks.get(session_id, ())
            if copies:
                await asyncio.gather(*(asyncio.shield(task) for task in tuple(copies)), return_exceptions=True)
            self._backup_tasks.pop(session_id, None)
            # The backup purge is irreversible from here, even if a later store write fails.
            self._deleted_owners.add(session_id)
            directory = self._storage_dir / "objects" / owner_key(session_id)
            try:
                await asyncio.to_thread(remove_tree, directory)
            except FileNotFoundError:
                if directory.exists():
                    raise
            await self._revert_store().delete_session(session_id)
            if self._snapshot_owner == session_id:
                self._workspace = self._baseline = self._baseline_task = None
                self._snapshot_owner = None
                self._envs.clear()
            if self._storage_owner and self._workspace_lock is not None:
                self._workspace_lock.release()
            else:
                self.release_session(session_id)

    async def stored_session_id(self, owner: str) -> str | None:
        """Look up a host chat's last bound Core session without attaching an agent."""
        return await self._revert_store().records_id(owner)

    def _require_live(self, session_id: str) -> None:
        owner = self._storage_owner or session_id
        if owner in self._deleting_owners or owner in self._deleted_owners:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="the session was deleted")

    # ---------------------------------------------------------------- listing

    async def list_rounds(self, session_id: str, *, limit: int | None = None) -> list[RoundView]:
        """The session's rounds with their operations, newest first."""
        store = self._revert_store()
        ops = await store.ops(session_id)
        by_round: dict[int, list[OperationRecord]] = {}
        for record in ops:
            if record.workspace_key == self._workspace_key and planning.listed(record):
                by_round.setdefault(record.round, []).append(record)
        views = []
        seen = await self._overlapped([r for r in ops if r.workspace_key == self._workspace_key])
        for round_record in reversed(await store.rounds(session_id)):
            views.append(RoundView(
                round=round_record.round, query=round_record.query, started_at=round_record.started_at,
                ended_at=round_record.ended_at,
                operations=[self._view(session_id, r, seen) for r in by_round.get(round_record.round, [])],
            ))
            if limit is not None and len(views) >= limit:
                break
        return views

    def _view(self, session_id: str, record: OperationRecord,
              seen: list[tuple[int, planning.Obj]] | tuple = ()) -> OperationView:
        protected = planning.protected(record, seen)
        reasons = self._blockers(session_id, record, protected)
        refused = planning.refusals(record, reasons, protected)
        interrupted = record.status == OpStatus.INTENDED and (session_id, record.op_id) not in self._inflight
        return OperationView(
            op_id=record.op_id, round=record.round, tool_name=record.tool_name, args_summary=record.args_summary,
            status=record.status, revertible=not refused and record.reverted_by is None, reason="; ".join(reasons),
            reasons=reasons,
            interrupted=interrupted,
            reverted_by=record.reverted_by, reverted_partly=record.reverted_partly,
            revert_of=record.revert_of, initiator=record.initiator,
            files=[c.key for c in record.changes if c.kind == ChangeKind.PATH],
            revert=planning.summary(record, include_stop=PROCESS_UNAVAILABLE not in reasons, protected=protected),
        )

    async def _overlapped(self, records: list[OperationRecord]) -> list[tuple[int, planning.Obj]]:
        """``planning.overlapped_objects`` of ``records``, as the workspace and outside paths are now."""
        root = self._workspace.root if self._workspace is not None else None

        def present(obj: planning.Obj) -> bool:
            kind, key = obj
            if kind == ChangeKind.EXTERNAL:
                return os.path.lexists(key)
            if kind in (ChangeKind.PATH, ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE) and root is not None:
                return os.path.lexists(root / key.split("::", 1)[0])
            return True  # A global package: its list is not read again here.

        if not any(record.unattributed for record in records):
            return []
        return await asyncio.to_thread(planning.overlapped_objects, records, present)

    def _blockers(self, session_id: str, record: OperationRecord,
                  protected: list[planning.Obj] | tuple[planning.Obj, ...] = ()) -> list[str]:
        if record.status == OpStatus.INTENDED and (session_id, record.op_id) in self._inflight:
            return [STILL_RUNNING]
        owner = self._storage_owner or session_id
        objects = self._workspace.objects if self._workspace is not None else None
        if self._workspace_config and self._snapshot_owner != owner:
            objects = ObjectStore(self._storage_dir / "objects" / owner_key(owner), size_cap=self._file_size_cap)
        completed_paths = set()
        if record.completed_actions:
            completed = set(record.completed_actions)
            completed_paths = {a.target for a in self._actions(record)
                               if a.kind == ActionKind.WRITE and a.action_id in completed}
        reasons = planning.blockers(record, objects.has if objects is not None else (lambda _d: False),
                                 completed_paths=completed_paths)
        reasons.extend(OTHER_SESSION_INSIDE.format(path=key) for _, key in protected)
        if record.pid is not None and f"{record.op_id}:1" not in record.completed_actions:
            if not SHELL_PROCESS_REGISTRY.receipt_available(record.ownership_receipt):
                reasons.append(PROCESS_UNAVAILABLE)
        return reasons

    # --------------------------------------------------------------- planning

    def _check_revert_admission(self, session_id: str, initiator: Initiator) -> None:
        self._require_live(session_id)
        running = bool(self._running) if self._storage_owner else bool(self._running[session_id])
        if initiator == Initiator.HUMAN and running:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg="the agent is running; revert after the round ends")

    async def plan_revert(
        self, session_id: str, op_ids: list[int], *, initiator: Initiator = Initiator.HUMAN, reason: str = "",
    ) -> RevertPlan:
        """Work out what reverting ``op_ids`` does, with every later operation on the same objects.

        A person may only revert while the session runs no round; the model reverts
        from inside its own round. The plan is stored and runs after a person
        confirms it with :meth:`apply_revert`.
        """
        async with self._session_lock(session_id):
            self._check_revert_admission(session_id, initiator)
            plan = await self._build_plan(session_id, sorted(set(op_ids)), initiator, reason)
            await self._revert_store().put_plan(plan)
            return plan

    async def _build_plan(
        self, session_id: str, selected: list[int], initiator: Initiator, reason: str,
    ) -> RevertPlan:
        if self._workspace_lock is not None and self._workspace_lock.holder not in (None, session_id):
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="another session holds the workspace")
        self._select_snapshot(session_id)
        records = []
        for record in await self._revert_store().ops(session_id):
            if record.workspace_key == self._workspace_key and (session_id, record.op_id) not in self._inflight:
                records.append(record)
        known = {r.op_id: r for r in records}
        seen = await self._overlapped(records)
        for op_id in selected:
            record = known.get(op_id)
            if record is None and (session_id, op_id) in self._inflight:
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=f"#{op_id} {STILL_RUNNING}")
            if record is None or not planning.listed(record):
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=f"there is no operation #{op_id}")
            if record.reverted_by is not None:
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                                  error_msg=f"#{op_id} was already reverted by #{record.reverted_by}")
            protected = planning.protected(record, seen)
            blocked = planning.refusals(record, self._blockers(session_id, record, protected), protected)
            if blocked:  # Only taken along by a newer choice; then its revertible part runs.
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                                  error_msg=f"#{op_id} cannot be reverted: {'; '.join(blocked)}")
        if not selected:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="no operation was chosen")
        ordered = planning.closure(records, set(selected))
        operations = []
        planned_files: dict[Path, bool] = {}
        for record in ordered:
            pulled_by, shared = None, []
            if record.op_id not in selected:  # Say why: the earliest operation in the plan it shares an object with.
                for earlier in sorted(ordered, key=lambda r: r.op_id):
                    if earlier.op_id >= record.op_id:
                        break
                    shared = planning.shared(earlier, record)
                    if shared:
                        pulled_by = earlier.op_id
                        break
            protected = planning.protected(record, seen)
            blockers = self._blockers(session_id, record, protected)
            completed = set(record.completed_actions)
            # What an earlier, partial revert already did is not done again, and is not where later changes are marked.
            # A target where another session may have changed something is left (planning.protected).
            actions = []
            for action in self._actions(record, planned_files):
                if action.action_id in completed:
                    continue
                if action.kind == ActionKind.STOP and PROCESS_UNAVAILABLE in blockers:
                    continue
                if not planning.left_alone(action, protected):
                    actions.append(action)
            operations.append(PlannedOperation(
                op_id=record.op_id, round=record.round, tool_name=record.tool_name,
                args_summary=record.args_summary, pulled_in=record.op_id not in selected,
                pulled_by=pulled_by, shared=shared, actions=actions, blockers=blockers,
                irreversible=planning.irreversible(record),
            ))
        await self._mark_later_changes(list(zip(ordered, operations)))
        changed_after = set()
        for operation in operations:
            for action in operation.actions:
                changed_after.update(action.overwrites)
        plan = RevertPlan(
            plan_id=self._revert_store().new_plan_id(session_id), session_id=session_id,
            workspace_key=self._workspace_key, initiator=initiator,
            reason=reason, selected=selected, operations=operations, changed_after=sorted(changed_after),
        )
        plan.signature = _signature(plan)
        return plan

    async def _mark_later_changes(self, plan: list[tuple[OperationRecord, PlannedOperation]]) -> None:
        """Note on each action what someone changed after the agent that it overwrites; the revert still runs it."""
        if self._workspace is not None:
            current = await self._scan()
            envs = await self._list_envs(current)
            whole = set()
            for _, operation in plan:
                for action in operation.actions:
                    if action.kind == ActionKind.RESTORE_ENV and action.environment_manager not in ("python", "npm"):
                        whole.add(action.target)
            planning.mark_later_changes(plan, current.entries, current.dependency_dirs,
                                        {env: listed.packages for env, listed in envs.items()}, whole, current.observes)
        seen: set[str] = set()
        for record, planned in plan:  # Newest first: the newest call on a path left what it should hold.
            for backup in record.external_backups:
                if backup.path in seen:
                    continue
                action = next((a for a in planned.actions
                               if a.kind == ActionKind.EXTERNAL and a.target == backup.path), None)
                if action is None:  # Not backed up, or already put back: an older call's action compares.
                    continue
                seen.add(backup.path)
                if backup.after_error is not None:  # Nothing recorded after the call to compare with.
                    action.unchecked = backup.after_error
                    continue
                kind = await asyncio.to_thread(later_change, backup)
                if kind is not None:
                    action.overwrites[backup.path] = kind

    def _actions(self, record: OperationRecord, planned_files: dict[Path, bool] | None = None) -> list[RevertAction]:
        """What reverting one operation runs, in order: processes, commands, files, environments, outside paths."""
        actions: list[RevertAction] = []

        def add(kind: ActionKind, target: str, detail: str = "") -> None:
            actions.append(RevertAction(action_id=f"{record.op_id}:{len(actions) + 1}", op_id=record.op_id,
                                      kind=kind, target=target, detail=detail))

        if record.pid is not None:
            add(ActionKind.STOP, str(record.pid))
        if record.revert_tool and record.revert_args is not None:
            command = record.revert_args.get("command")
            by_shell = record.revert_tool in SHELL_TOOLS
            if by_shell:
                detail = f"{RUNS_IN}{record.cwd}" if record.cwd else CWD_UNKNOWN
            else:
                detail = json.dumps(record.revert_args, default=str)
            add(ActionKind.COMMAND, str(command) if by_shell and command else record.revert_tool, detail)
        # What its scans saw may be another session's: none of it is reverted (OperationRecord.unattributed).
        scanned = not record.unattributed
        for command in record.generated_revert if scanned else []:
            add(ActionKind.COMMAND, command, FROM_LISTS)
        completed = set(record.completed_actions)
        for change in planning.path_changes(record) if scanned else []:
            if change.before is None:
                add(ActionKind.DELETE, change.key)
            elif planning.needs_write(change):
                add(ActionKind.WRITE, change.key)
            elif planning.mode_detail(change):  # A directory still there that only got other permissions.
                add(ActionKind.MODE, change.key, planning.mode_detail(change))
            else:
                continue
            if planned_files is not None and self._workspace is not None and actions[-1].action_id not in completed:
                path = self._workspace.root / change.key
                if path.name in NODE_LOCKFILES or path.name == "package.json":
                    planned_files[path] = change.before is not None
        for env, before in sorted(record.packages_before.items()) if scanned else []:
            detail = planning.package_detail(record, env)
            if before is None:
                add(ActionKind.REMOVE_ENV, env)
            else:
                manager = (
                    environment_manager(self._workspace.root / env, planned_files) if self._workspace else "unknown"
                )
                if manager not in ("python", "npm"):
                    detail = f"{WHOLE_ENVIRONMENT}: {detail}" if detail else WHOLE_ENVIRONMENT
                add(ActionKind.RESTORE_ENV, env, detail)
                actions[-1].environment_manager = manager
        for backup in record.external_backups if scanned else []:
            if backup.error is None:
                add(ActionKind.EXTERNAL, backup.path)
        for action in actions:
            action.requires_verification = action.action_id in record.inflight_commands
        return actions

    async def decline_revert(self, plan_id: str) -> RevertPlan:
        store = self._revert_store()
        plan = await store.get_plan(plan_id)
        if plan is None or plan.status != RevertStatus.PLANNED:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=f"revert {plan_id} is not waiting")
        async with self._session_lock(plan.session_id):
            self._require_live(plan.session_id)
            plan = await store.get_plan(plan_id)
            if plan is None or plan.status != RevertStatus.PLANNED:
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=f"revert {plan_id} is not waiting")
            plan.status = RevertStatus.DECLINED
            await store.put_plan(plan)
            return plan

    # ---------------------------------------------------------------- applying

    async def apply_revert(self, approval: RevertApproval, *, round_number: int | None = None,
                           initiator: Initiator | None = None, session_id: str | None = None) -> RevertResult:
        """Run a confirmed plan; the revert becomes an operation of its own.

        The plan is recomputed first; when anything it would do changed since it
        was shown, the plan is refused and must be confirmed again. ``initiator``
        and ``session_id``, when given, must match the plan: the model's tool
        passes them so it can run only plans it asked for in its own session.
        """
        store = self._revert_store()
        plan = await store.get_plan(approval.plan_id)
        if plan is not None and (initiator not in (None, plan.initiator)
                                 or session_id not in (None, plan.session_id)):
            plan = None
        if plan is None or plan.status != RevertStatus.PLANNED:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg=f"revert {approval.plan_id} is not waiting for confirmation")
        session_id = plan.session_id
        cancelled = False
        async with self._session_lock(session_id):
            self._check_revert_admission(session_id, plan.initiator)
            plan = await store.get_plan(approval.plan_id)
            if plan is None or plan.status != RevertStatus.PLANNED:
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="revert is no longer waiting")
            if plan.workspace_key != self._workspace_key:
                raise build_error(
                    StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="the plan belongs to a different workspace",
                )
            lock = self._workspace_lock
            newly_claimed = lock is not None and lock.holder is None
            if lock is not None:
                refusal = lock.claim(session_id)
                if refusal:
                    raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=refusal)
            self._applying.add(session_id)
            try:
                try:
                    await self._validate_approval(plan, approval)
                except BaseException:
                    if newly_claimed:
                        lock.release(session_id)
                    raise
                # Once confirmed, a revert runs to its end: stopping half way would leave its plan applying,
                # its record without an outcome and the model without a note. A cancellation waits for it.
                execution = asyncio.create_task(self._apply_confirmed(plan, approval, round_number))
                while True:
                    try:
                        result, applied_round = await asyncio.shield(execution)
                        break
                    except asyncio.CancelledError:
                        if execution.cancelled():
                            raise
                        cancelled = True
            finally:
                self._applying.discard(session_id)
        kind = (RevertEventKind.REVERT_APPLIED if result.status == RevertStatus.COMPLETED
                else RevertEventKind.REVERT_PARTIAL)
        await self._emit(RevertEvent(kind=kind, session_id=session_id, round=applied_round, result=result))
        if cancelled:
            raise asyncio.CancelledError()
        return result

    async def _validate_approval(self, plan: RevertPlan, approval: RevertApproval) -> None:
        session_id = plan.session_id
        store = self._revert_store()
        fresh = await self._build_plan(session_id, plan.selected, plan.initiator, plan.reason)
        if fresh.signature != plan.signature:
            plan.status = RevertStatus.DECLINED
            await store.put_plan(plan)
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg="what this revert would do changed since it was shown; plan it again")
        commands = {}
        for operation in fresh.operations:
            for action in operation.actions:
                if action.kind == ActionKind.COMMAND:
                    commands[action.action_id] = action

        cancelled = set(approval.cancelled_actions)
        verified = set(approval.verified_actions)
        duplicates = (len(cancelled) != len(approval.cancelled_actions)
                      or len(verified) != len(approval.verified_actions))
        invalid_cancellations = not cancelled.issubset(commands) or not cancelled.isdisjoint(verified)
        verifiable = set()
        if plan.initiator == Initiator.HUMAN:
            verifiable = {key for key, command in commands.items() if command.requires_verification}
        invalid_verifications = not verified.issubset(verifiable)
        if duplicates or invalid_cancellations or invalid_verifications:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="invalid command action selection")

    async def _apply_confirmed(
        self, plan: RevertPlan, approval: RevertApproval, round_number: int | None,
    ) -> tuple[RevertResult, int]:
        store = self._revert_store()
        session_id = plan.session_id
        records = {r.op_id: r for r in await store.ops(session_id)}
        revert_record = OperationRecord(
            session_id=session_id, workspace_key=self._workspace_key, op_id=await store.next_op_id(session_id),
            round=round_number if round_number is not None else await store.current_round(session_id),
            tool_name="revert", args_summary=", ".join(f"#{op.op_id}" for op in plan.operations),
            revert_of=[op.op_id for op in plan.operations], initiator=plan.initiator,
        )
        await store.put_op(revert_record)
        plan.status, plan.revert_op_id = RevertStatus.APPLYING, revert_record.op_id
        await store.put_plan(plan)
        running = (session_id, revert_record.op_id)
        self._inflight.add(running)  # Listed as running, not as interrupted, until it ends.
        try:
            await self._apply_operations(plan, records, approval, revert_record)
        finally:
            self._inflight.discard(running)
        done = all(op.reverted and not op.partial for op in plan.operations)
        plan.status = RevertStatus.COMPLETED if done else RevertStatus.PARTIAL
        await store.put_plan(plan)
        result = RevertResult(plan_id=plan.plan_id, session_id=session_id, status=plan.status,
                            revert_op_id=revert_record.op_id, operations=plan.operations,
                            note=self._note(plan, records))
        if plan.initiator == Initiator.HUMAN:
            await store.add_note(session_id, result.note, note_id=plan.plan_id)
        return result, revert_record.round

    async def _apply_operations(
        self, plan: RevertPlan, records: dict[int, OperationRecord], approval: RevertApproval,
        revert_record: OperationRecord,
    ) -> None:
        store = self._revert_store()
        # Scanned like a call, so the files it puts back are not taken for someone's later edits.
        before = await self._observe_before(revert_record)
        failed_objects: set[planning.Obj] = set()
        for planned in plan.operations:
            record = records[planned.op_id]
            failed = planning.ObjectIndex(failed_objects)
            if any(failed.touches(obj) for obj in planning.objects(record)):
                failed_objects.update(planning.objects(record))  # Nothing of it ran: older ones wait for all of it.
                for action in planned.actions:
                    action.outcome, action.message = EffectOutcome.SKIPPED, SAME_OBJECT_FAILED
                continue
            await self._revert_operation(record, planned, approval)
            unfinished = [action for action in planned.actions if action.outcome in _UNFINISHED_OUTCOMES]
            if unfinished:  # Only what those actions should have put back holds older operations back.
                failed_objects |= {obj for action in unfinished for obj in _action_objects(record, action)}
            else:
                # A submitted but unconfirmed revert leaves it revertible: it can be tried again.
                planned.reverted = True
                # What it could not undo stays: an effect outside the workspace.
                planned.partial = bool(planned.blockers)
                record.reverted_by, record.reverted_partly = revert_record.op_id, planned.partial
                await store.put_op(record)
        revert_record = await self._observe_after(before, None, None)
        revert_record.status, revert_record.completed_at = OpStatus.SUCCEEDED, time.time()
        await store.put_op(revert_record)

    async def _revert_operation(
        self, record: OperationRecord, planned: PlannedOperation, approval: RevertApproval,
    ) -> None:
        wanted: dict[str, Entry | None] = {}
        writes: dict[str, RevertAction] = {}
        modes: dict[str, RevertAction] = {}
        changes = {c.key: c for c in planning.path_changes(record)}
        verified = set(approval.verified_actions)
        cancelled = set(approval.cancelled_actions)
        for action in planned.actions:
            if action.action_id in verified:
                action.outcome, action.message = EffectOutcome.REVERTED, VERIFIED_BY_HAND
                record.inflight_commands.remove(action.action_id)
                await self._checkpoint(record, action)
                continue
            if action.action_id in cancelled:
                action.outcome = EffectOutcome.CANCELLED
                continue
            if action.kind == ActionKind.STOP:
                stopped, action.message = await asyncio.to_thread(
                    SHELL_PROCESS_REGISTRY.stop_background, record.ownership_receipt,
                )
                action.outcome = EffectOutcome.REVERTED if stopped else EffectOutcome.FAILED
            elif action.kind == ActionKind.COMMAND:
                if action.action_id in record.inflight_commands:
                    action.outcome = EffectOutcome.UNKNOWN
                    action.message = PREVIOUS_UNKNOWN
                    continue
                record.inflight_commands.append(action.action_id)
                await self._revert_store().put_op(record)
                action.outcome, action.message = await self._run_command(record, action)
                if action.outcome != EffectOutcome.UNKNOWN:
                    record.inflight_commands.remove(action.action_id)
                if action.outcome != EffectOutcome.REVERTED:
                    await self._revert_store().put_op(record)
            elif action.kind in (ActionKind.WRITE, ActionKind.DELETE, ActionKind.MODE):
                if action.kind == ActionKind.MODE:
                    modes[action.target] = action
                    continue
                change = changes[action.target]
                wanted[action.target] = Entry.from_list(change.before) if change.before is not None else None
                writes[action.target] = action
            await self._checkpoint(record, action)
        if wanted or modes:  # Files before environments: a Node project's package manager reads package.json.
            permissions = {path: Entry.from_list(changes[path].before).mode & 0o7777 for path in modes}
            report = await asyncio.to_thread(self._workspace.apply, wanted, modes=permissions)
            failed = set(report.failed)
            unrecoverable = set(report.unrecoverable)
            for path, action in (writes | modes).items():
                if path in failed or path in unrecoverable:
                    reason = ("its earlier content was not stored" if path in unrecoverable
                              else report.errors.get(path, "write failed"))
                    action.outcome, action.message = EffectOutcome.FAILED, reason
                else:
                    action.outcome = EffectOutcome.REVERTED
                    record.completed_actions.append(action.action_id)
            await self._revert_store().put_op(record)
        for action in planned.actions:
            if action.outcome is not None:
                continue
            if action.kind == ActionKind.REMOVE_ENV:
                error = await asyncio.to_thread(self._workspace.remove_environment, action.target)
                action.outcome, action.message = (
                    (EffectOutcome.FAILED, error) if error else (EffectOutcome.REVERTED, "")
                )
            elif action.kind == ActionKind.RESTORE_ENV:
                error = await self._restore_env(record, action)
                action.outcome, action.message = (
                    (EffectOutcome.FAILED, error) if error else (EffectOutcome.REVERTED, "")
                )
            elif action.kind == ActionKind.EXTERNAL:
                backup = next(b for b in record.external_backups if b.path == action.target)
                action.outcome, action.message = await asyncio.to_thread(put_back, backup, self._workspace.objects)
            await self._checkpoint(record, action)

    async def _checkpoint(self, record: OperationRecord, action: RevertAction) -> None:
        if action.outcome == EffectOutcome.REVERTED:
            record.completed_actions.append(action.action_id)
            await self._revert_store().put_op(record)

    async def _restore_env(self, record: OperationRecord, action: RevertAction) -> str | None:
        """Put back the packages the call changed; an environment that cannot change by list goes back whole."""
        from openjiuwen.harness.revert.dependencies import PackageChange

        root = self._workspace.root
        env = action.target
        manager = action.environment_manager
        if environment_manager(root / env) != manager:
            return MANAGER_CHANGED
        if manager in ("python", "npm"):
            before = {name: old for name, (old, _new) in planning.package_changes(record, env).items()}
            return await asyncio.to_thread(restore_packages, root, env, before, manager=manager,
                                           sources=env_sources(record.pip_sources, root / env))
        target = record.packages_before[env] or {}
        current = await asyncio.to_thread(list_packages, root / env)
        diff = diff_packages(env, current, target)
        if not (diff.remove or diff.install):
            return None
        step = PackageChange(env=env, remove=diff.remove, install=diff.install)
        return await asyncio.to_thread(restore_environment, root, step, target, manager=manager)

    async def _run_command(self, record: OperationRecord, action: RevertAction) -> tuple[EffectOutcome, str]:
        """Run one revert command or tool through the agent's tool environment, without the model.

        A model-given reverse command runs in the directory its call ran in, and not at all
        when that directory is unknown or gone. A command built from the package lists runs
        in the workspace.
        """
        generated = action.detail == FROM_LISTS
        check = None if generated else record.revert_check
        if record.revert_tool and not generated:
            tool_name, args = record.revert_tool, dict(record.revert_args or {})
        else:  # Package commands run through the shell of the call that installed the packages.
            tool_name = record.tool_name if record.tool_name in SHELL_TOOLS else SHELL_TOOL
            args = {"command": action.target}
            already = await asyncio.to_thread(self._packages_already_back, record, action.target)
            if already:
                return EffectOutcome.REVERTED, already
        if tool_name in SHELL_TOOLS:
            blocked = await self._blocked_command(
                str(args.get("command") or ""), tool_name, session_id=record.session_id,
            )
            if blocked is not None:
                return EffectOutcome.FAILED, blocked
            if not generated:
                if not record.cwd:
                    return EffectOutcome.FAILED, NO_CALL_DIR
                if not self._sandboxed and not await asyncio.to_thread(Path(record.cwd).is_dir):
                    return EffectOutcome.FAILED, CALL_DIR_GONE.format(cwd=record.cwd)
                args["workdir"] = record.cwd
            elif self._workspace is not None:
                args.setdefault("workdir", str(self._workspace.root))
        try:
            invocation = self._invoke_tool(tool_name, args)
            result = await (invocation if tool_name in SHELL_TOOLS  # A shell command has its own timeout.
                            else asyncio.wait_for(invocation, _REVERT_TOOL_TIMEOUT_S))
        except _CommandNotDispatched as exc:
            return EffectOutcome.FAILED, str(exc)
        except asyncio.TimeoutError:
            return EffectOutcome.UNKNOWN, NO_ANSWER.format(tool=tool_name, seconds=_REVERT_TOOL_TIMEOUT_S)
        except Exception as exc:  # The tool may already have taken effect.
            error = f"{type(exc).__name__}: {exc}"
            return EffectOutcome.UNKNOWN, RESULT_UNKNOWN.format(tool=tool_name, error=error)[:300]
        data = result_data(result)
        failed_shell = tool_name in SHELL_TOOLS and is_failure(result)
        if failed_shell and isinstance(data, dict) and data.get("timed_out") is True:
            return EffectOutcome.UNKNOWN, TIMED_OUT
        outcome, message = revert_outcome(tool_name, result, check)
        return {"done": EffectOutcome.REVERTED, "pending": EffectOutcome.PENDING}.get(
            outcome, EffectOutcome.FAILED), message

    @staticmethod
    def _packages_already_back(record: OperationRecord, command: str) -> str:
        """For a command built from a global package list: why it need not run, or empty.

        It need not run when every package the call changed with that manager already has its
        version from before the call, such as when the model's own reverse command uninstalled it.
        A conda environment goes back by revision, which every change moves on, so it always runs.
        """
        try:
            manager = record.generated_managers[record.generated_revert.index(command)]
        except (ValueError, IndexError):  # A record from before managers were kept.
            return ""
        if manager.startswith("conda:"):
            return ""
        prefix = f"{manager}::"
        changed = {c.key[len(prefix):]: c.before for c in record.changes
                   if c.kind == ChangeKind.GLOBAL and c.key.startswith(prefix)}
        current = list_global(manager)
        if not changed or current is None or any(current.get(name) != before for name, before in changed.items()):
            return ""
        return ALREADY_BACK

    async def _blocked_command(
        self, command: str, tool_name: str = SHELL_TOOL, *, session_id: str | None = None,
    ) -> str | None:
        """Check a command again before it runs unattended through ``tool_name``, a shell tool."""
        from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
        from openjiuwen.harness.security.permission_engine.models import PermissionLevel

        # The shell tools check injection themselves only in strict mode; a command run unattended always is.
        if tool_name == SHELL_TOOL:
            from openjiuwen.harness.tools.shell.bash._security import check_injection
        else:
            from openjiuwen.harness.tools.shell.powershell._security import check_injection
        injection = check_injection(command)
        if injection.blocked:
            return BLOCKED.format(reason=injection.reason)
        deep_agent = self._rail.deep_agent
        if deep_agent is None:
            return None
        try:
            for rail in deep_agent.configured_rails():
                if isinstance(rail, PermissionInterruptRail):
                    level, rule = rail.evaluate_global_policy_directly(
                        tool_name, {"command": command}, session_id=session_id,
                    )
                    if level == PermissionLevel.DENY:
                        return DENIED.format(rule=rule)
        except Exception as exc:  # A check that cannot decide does not let the command run unattended.
            return POLICY_UNCHECKED.format(error=f"{type(exc).__name__}: {exc}")
        if self._command_check is None:
            return None
        try:
            result = self._command_check(deep_agent, tool_name, command)
            return await result if inspect.isawaitable(result) else result
        except Exception as exc:
            return HOST_CHECK_FAILED.format(error=f"{type(exc).__name__}: {exc}")

    async def _invoke_tool(self, tool_name: str, args: dict) -> object:
        from openjiuwen.core.runner import Runner

        try:
            deep_agent = self._rail.deep_agent
            react_agent = deep_agent.react_agent if deep_agent is not None else None
            if react_agent is None:
                raise build_error(StatusCode.DEEPAGENT_RUNTIME_ERROR,
                                  error_msg="the agent is not initialized; call DeepAgent.ensure_initialized() first")
            ability_manager = react_agent.ability_manager
            card = ability_manager.get(tool_name)
            tool = Runner.resource_mgr.get_tool(tool_id=card.id or card.name) if card is not None else None
            if tool is None:
                raise build_error(StatusCode.DEEPAGENT_RUNTIME_ERROR,
                                  error_msg=f"tool {tool_name} is not available to the agent")
            resolver = ability_manager.execution_environment_resolver
            environment = await resolver() if resolver is not None else ExecutionEnvironment()
        except Exception as exc:
            raise _CommandNotDispatched(str(exc)) from exc
        with execution_environment_scope(environment):
            return await tool.invoke(args)

    def _note(self, plan: RevertPlan, records: dict[int, OperationRecord]) -> str:
        """What the model is told: each operation, what reverting it did, and what of it is still in place."""
        cn = self._language == "cn"
        lines = []
        for planned in plan.operations:
            record = records.get(planned.op_id)
            number = record.round if record else planned.round
            what = f"#{planned.op_id} {planned.tool_name}: {planned.args_summary}"
            if planned.reverted and not planned.partial:
                status = "已撤销" if cn else "reverted"
            elif planned.reverted:
                status = "部分撤销" if cn else "partly reverted"
            else:
                status = "未完全撤销" if cn else "not fully reverted"
            if planned.pulled_in and planned.pulled_by is not None:
                objs = ", ".join(planned.shared)
                status += (f"（连带：它在 #{planned.pulled_by} 之后也改了 {objs}）" if cn
                           else f" (taken along: it changed {objs} after #{planned.pulled_by})")
            done = [a for a in planned.actions if a.outcome == EffectOutcome.REVERTED]
            items = [action_text(a, cn) for a in done]
            overwritten = {key: kind for a in done for key, kind in a.overwrites.items()}
            if overwritten:
                items.append(("覆盖或删除了之后的人为改动：" if cn
                              else "overwrote or deleted later changes by someone else: ")
                             + later_text(overwritten, cn))
            unchecked = unchecked_text(done, cn)
            if unchecked:
                items.append(("调用后的状态没有记下，无法确认是否覆盖了之后的人为改动：" if cn
                              else "not recorded after the call, so whether this overwrote later changes by "
                                   "someone else is unknown: ") + unchecked)
            for action in planned.actions:
                if action.outcome in (EffectOutcome.REVERTED, None):
                    continue
                text = action_text(action, cn, done=False)
                message = action.message or action.outcome.value
                if action.outcome == EffectOutcome.PENDING:
                    items.append(f"已提交、尚未确认：{text}（{message}）；它的效果可能还在" if cn
                                 else f"submitted, not confirmed: {text} ({message}); its effect may still be there")
                elif action.outcome == EffectOutcome.UNKNOWN:
                    items.append(f"执行结果未知，需人工核实：{text}（{message}）" if cn
                                 else f"outcome unknown, verify manually: {text} ({message})")
                else:
                    items.append(f"没有完成：{text}（{message}）" if cn else f"not done: {text} ({message})")
            if planned.blockers:
                reasons = "；".join(reason_text(r, cn) for r in planned.blockers) if cn else "; ".join(planned.blockers)
                if planned.irreversible:
                    if cn:
                        items.append(f"仍然有效、撤不回：它在工作区外的效果（{reasons}）")
                    else:
                        items.append(
                            f"still in effect, cannot be reverted: its effect outside the workspace ({reasons})"
                        )
                else:
                    items.append(f"未能撤销或核实：{reasons}" if cn else f"could not revert or verify: {reasons}")
            if not items:
                items.append("无需动作" if cn else "nothing to do")
            if cn:
                lines.append(f"- 第 {number} 轮 {what} — {status}：{'；'.join(items)}")
            else:
                lines.append(f"- round {number} {what} — {status}: {'; '.join(items)}")
        completed = plan.status == RevertStatus.COMPLETED
        pending = any(a.outcome == EffectOutcome.PENDING for op in plan.operations for a in op.actions)
        if cn:
            who = "用户撤销了下列操作" if plan.initiator == Initiator.HUMAN else "已按你的请求撤销下列操作"
            head = (f"[撤销] {who}。写明“已…”的改动已经撤掉，之后不要再依赖它们；"
                    "其余未完成或尚未核实的改动仍可能存在：\n")
            overall = "全部完成" if completed else "部分完成（有撤销已提交、尚未确认）" if pending else "部分完成"
            return head + "\n".join(lines) + f"\n整体结果：{overall}。"
        who = "The user reverted these operations" if plan.initiator == Initiator.HUMAN else "Reverted as you asked"
        head = (f"[Revert] {who}. What is marked done no longer exists; do not rely on it. "
                "Unconfirmed or incomplete changes may still be in effect:\n")
        overall = "completed" if completed else "partly done (a revert was submitted, not confirmed)" if pending \
            else "partly done"
        return head + "\n".join(lines) + f"\nOverall: {overall}."

    # --------------------------------------------------------------- recording

    def _tracked(self, tool_name: str, card: Any = None) -> bool:
        """Whether calls of ``tool_name`` are scanned and recorded."""
        if tool_name in UNTRACKED_TOOLS:
            return False
        if isinstance(card, McpToolCard) and tool_name not in PER_CALL_TOOLS:
            return self._declarations.for_call(tool_name, {}, card).declaration.category != EffectCategory.NONE
        return True

    async def begin_round(self, session: "Session", deep_agent: "DeepAgent", query: Any = None) -> None:
        """Hold the workspace, number the round, prepare the first scan.

        A resumed round (the answer to an interrupt) goes on with the round it paused.
        """
        session_id = session.get_session_id()
        async with self._session_lock(session_id):
            events = await self._begin_round(session_id, query)
        for event in events:  # Outside the lock: a listener may call back, such as to plan a revert.
            await self._emit(event)

    async def _begin_round(self, session_id: str, query: Any) -> list[RevertEvent]:
        from openjiuwen.core.session.interaction.interactive_input import InteractiveInput

        self._require_live(session_id)
        self._running[session_id] += 1  # Even unrecorded: a person may not revert while it runs.
        if self._workspace_lock is not None:
            refusal = self._workspace_lock.claim(session_id)
            if refusal is not None:
                if session_id in self._unavailable:
                    return []
                self._unavailable[session_id] = refusal
                logger.warning("revert: off for session %s: %s", session_id, refusal)
                return [RevertEvent(kind=RevertEventKind.UNAVAILABLE, session_id=session_id, detail=refusal)]
        self._select_snapshot(session_id)
        events = []
        if self._unavailable.pop(session_id, None):
            events.append(RevertEvent(kind=RevertEventKind.AVAILABLE, session_id=session_id))
        store = self._revert_store()
        try:
            if self._storage_owner:
                await store.bind_records(session_id)
            number = await store.current_round(session_id)
            paused = await store.get_round(session_id, number) if isinstance(query, InteractiveInput) else None
            if paused is not None:
                paused.ended_at = None
                await store.put_round(paused)
            else:
                number = await store.next_round(session_id)
                await store.put_round(RoundRecord(session_id=session_id, round=number, query=_query_text(query)))
            await self._note_interrupted_reverts(session_id)
            if self._workspace is not None and self._baseline is None and self._baseline_task is None:
                self._baseline_task = asyncio.create_task(self._first_scan(session_id), name="revert-first-scan")
        except BaseException:
            self._leave_round(session_id)
            self.release_session(session_id)
            raise
        return events

    def _leave_round(self, session_id: str) -> None:
        self._running[session_id] -= 1
        if self._running[session_id] <= 0:
            del self._running[session_id]
            # A call cancelled with its round never reaches after_tool.
            self._end_other_calls(session_id, self._other_calls[session_id])

    def _end_other_calls(self, session_id: str, count: int = 1) -> None:
        """End ``count`` calls a session that does not hold the workspace counted on its lock."""
        count = min(count, self._other_calls[session_id])
        for _ in range(count):
            self._workspace_lock.other_call_ended()
        self._other_calls[session_id] -= count
        if self._other_calls[session_id] <= 0:
            del self._other_calls[session_id]

    async def _note_interrupted_reverts(self, session_id: str) -> None:
        """Tell the model about a revert that stopped half way, as when its process ended; once."""
        store = self._revert_store()
        for record in await store.ops(session_id):
            if not record.revert_of or record.status != OpStatus.INTENDED:
                continue
            if (session_id, record.op_id) in self._inflight:
                continue
            record.status, record.completed_at = OpStatus.FAILED, time.time()
            await store.put_op(record)
            for plan in await store.plans(session_id):
                plan_state = (plan.session_id, plan.revert_op_id, plan.status)
                if plan_state == (session_id, record.op_id, RevertStatus.APPLYING):
                    plan.status = RevertStatus.PARTIAL
                    await store.put_plan(plan)
            ops = ", ".join(f"#{n}" for n in record.revert_of)
            text = (f"撤销 {ops}（#{record.op_id}）没有执行完就中断了，可能只做了一部分；用到相关文件前先检查。"
                    if self._language == "cn" else
                    f"The revert of {ops} (#{record.op_id}) stopped before it finished, so part of it may have run; "
                    "check the files it covers before relying on them.")
            await store.add_note(session_id, text, note_id=f"interrupted-revert-{record.op_id}")

    async def end_round(self, session: "Session") -> None:
        """Mark the session idle, keep the latest scan, and publish the round's revert list."""
        session_id = session.get_session_id()
        if not self._running[session_id]:
            return
        if session_id in self._unavailable:  # It recorded nothing.
            self._leave_round(session_id)
            return
        try:  # The first scan may still run; deleting the session waits for it.
            event = await self._finish_round(session_id)
        finally:
            self._leave_round(session_id)

        await self._emit(event)

    async def _finish_round(self, session_id: str) -> RevertEvent:
        # A call still without an outcome was cancelled with its round: its after-call hooks never ran.
        self._inflight = {key for key in self._inflight if key[0] != session_id}
        store = self._revert_store()
        number = await store.current_round(session_id)
        record = await store.get_round(session_id, number)
        if record is not None:
            record.ended_at = time.time()
            await store.put_round(record)
        if self._workspace is not None and self._baseline is not None:
            baseline = ManifestRecord.from_manifest(self._baseline)
            await store.put_baseline(session_id, self._workspace_key, baseline)
        views = await self.list_rounds(session_id, limit=1)
        view = views[0] if views and views[0].round == number else None
        return RevertEvent(kind=RevertEventKind.ROUND_READY, session_id=session_id, round=number, round_view=view)

    async def before_tool(self, session: "Session", ctx: "AgentCallbackContext") -> None:
        """Scan before a call that may change something, back up its declared outside paths, record its intent.

        If the intent cannot be recorded the call is skipped with an error result:
        a change nobody recorded could never be reverted. A session that does not hold
        the workspace records nothing; its call is counted on the workspace lock instead,
        so a call of the holder that overlaps it is not credited with its changes.
        """
        session_id = session.get_session_id()
        if not self._running[session_id]:
            return
        inputs = ctx.inputs
        call_id = str(getattr(getattr(inputs, "tool_call", None), "id", "") or "")
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        if tool_name in DISPATCH_TOOLS:
            return  # The tool it runs comes back through here with its own call id and is recorded then.
        skips = ctx.extra.get("_skip_tool_calls")
        if ctx.extra.get("_skip_tool") or (isinstance(skips, dict) and skips.get(call_id)):
            return  # An earlier rail already decided this call does not run.
        card = self._mcp_card(tool_name)
        if not self._tracked(tool_name, card):
            return
        args = parse_args(getattr(inputs, "tool_args", None))
        call = self._declarations.for_call(tool_name, args, card)
        if not call.tracked:
            return
        if session_id in self._unavailable:
            if self._workspace_lock is not None:
                self._workspace_lock.other_call_started()
                self._other_calls[session_id] += 1
                ctx.extra[_OTHER_CALL_KEY] = session_id
            return
        others = self._workspace_lock.other_calls() if self._workspace_lock is not None else None
        try:
            store = self._revert_store()
            record = OperationRecord(
                session_id=session_id, workspace_key=self._workspace_key,
                op_id=0, round=await store.current_round(session_id),
                tool_call_id=call_id, tool_name=tool_name, args_summary=_summary(tool_name, args),
                category=call.declaration.category, detail=call.detail,
            )
            async with self._session_lock(session_id):
                record.op_id = await store.next_op_id(session_id)
                await store.put_op(record)
            self._inflight.add((session_id, record.op_id))
            before = await self._observe_before(record, args=args)
        except Exception:  # Fail closed: the call must not run unrecorded.
            logger.exception("revert: cannot record the intent of %s; the call is skipped", tool_name)
            inputs.tool_result = {"success": False, "error": _UNRECORDED}
            inputs.tool_msg = ToolMessage(content=f"Error: {_UNRECORDED}.", tool_call_id=call_id)
            ctx.extra.setdefault("_skip_tool_calls", {})[call_id] = True
            return
        before.others = others
        ctx.extra[_RECORD_KEY] = before

    async def after_tool(self, ctx: "AgentCallbackContext", exception: BaseException | None) -> None:
        """Scan again and complete the call's record with what changed and how to revert it."""
        other = ctx.extra.pop(_OTHER_CALL_KEY, None)
        if other is not None:
            self._end_other_calls(other)
            return
        before: _Before | None = ctx.extra.pop(_RECORD_KEY, None)
        if before is None:
            return
        record = before.record
        session_id = record.session_id
        store = self._revert_store()
        try:
            inputs = ctx.inputs
            result = getattr(inputs, "tool_result", None)
            args = parse_args(getattr(inputs, "tool_args", None))
            record = await self._observe_after(before, args, result)
            failed = exception is not None or is_failure(result)
            record.status = OpStatus.FAILED if failed else OpStatus.SUCCEEDED
            if failed:
                record.error = str(exception or result_data(result))[:200]
            call = self._declarations.for_call(record.tool_name, args, self._mcp_card(record.tool_name))
            if call.gap:
                record.generated_cannot.append(call.gap)
            if call.declaration.category == EffectCategory.REVERSIBLE:
                self._keep_revert(record, call.declaration, args, result, failed)
            data = result_data(result)
            successful_shell = not failed and record.tool_name in SHELL_TOOLS
            if successful_shell and isinstance(data, dict) and data.get("status") == "started":
                # Only the local shell's own output carries a handle that can stop the process.
                receipt = result.ownership_receipt if isinstance(result, BackgroundShellOutput) else None
                if self._workspace_config is not None and SHELL_PROCESS_REGISTRY.receipt_available(receipt):
                    record.pid, record.ownership_receipt = data["pid"], receipt
                    record.changes.append(Change(kind=ChangeKind.PROCESS, key=str(record.pid), after="running"))
                else:
                    record.generated_cannot.append(NO_PROCESS_HANDLE)
            record.completed_at = time.time()
            await store.put_op(record)
        except Exception:  # The intent stays and reads as "outcome unknown".
            logger.exception("revert: cannot record the outcome of %s", record.tool_name)
        finally:
            self._inflight.discard((session_id, record.op_id))

    def _keep_revert(self, record: OperationRecord, declaration: EffectDeclaration, args: dict, result: Any,
                     failed: bool) -> None:
        """Keep how to revert a reversible call's effect outside the workspace.

        A failed call keeps nothing: what it was meant to create may not exist, or may be
        someone else's thing of the same name, which its reverse command would delete. Its
        changes in the workspace stay revertible, and its plan says to check by hand.
        """
        if failed:
            record.category = EffectCategory.NONE
            record.generated_cannot.append(FAILED_CALL_COMMAND)
            return
        record.revert_tool = declaration.revert_tool
        record.revert_check = declaration.revert_check
        record.revert_args = build_revert_args(declaration, args, result)
        if not self._declarations.declared_per_call(record.tool_name):
            return
        command = (record.revert_args or {}).get("command")
        problem = reverse_command_problem(command)
        if problem:
            record.revert_args, record.detail = None, problem
            return
        record.revert_args["command"] = command.strip()
        if record.revert_tool == record.tool_name:  # Run like the call: the same shell, the same time limit.
            record.revert_args.update({key: args[key] for key in _CALL_SETTINGS if args.get(key) is not None})

    async def _observe_before(self, record: OperationRecord, *, args: dict | None = None) -> _Before:
        """Scan, list packages and back up outside paths before ``record`` changes anything."""
        manifest = await self._scan() if self._workspace is not None else None
        envs = await self._list_envs(manifest) if manifest is not None else {}
        global_before: dict[str, dict[str, str] | None] = {}
        global_sudo: set[str] = set()
        global_written: dict[str, list[str]] = {}
        gaps: list[str] = []
        if args is not None and record.tool_name in SHELL_TOOLS:
            command = str(args.get("command") or "")
            managers = global_managers(command)
            if managers and self._sandboxed:  # The command installs in the sandbox, not on this machine.
                gaps.append(GLOBAL_IN_SANDBOX.format(managers=", ".join(managers)))
                managers = []
            sudo = sudo_managers(command)
            root = self._workspace.root if self._workspace is not None else None
            for written in managers:  # Asks conda where the environment is, and the path where pip is.
                manager = await asyncio.to_thread(resolve_global, written, root)
                if manager is not None and manager not in global_before:
                    global_before[manager] = await asyncio.to_thread(list_global, manager)
                if manager is not None:
                    global_written.setdefault(manager, []).append(written)
                    if written in sudo:
                        global_sudo.add(manager)
        declared: list[str] = []
        if args is not None:
            per_call = self._declarations.declared_per_call(record.tool_name)
            paths = args.get(EXTERNAL_PATHS_ARG) if per_call else None
            declared = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
            declared += self._outside_file(record.tool_name, args)
            call_dir = _call_cwd(args, sandboxed=self._sandboxed) if per_call else None
            if per_call:  # Where the command runs: its reverse command runs there too.
                record.cwd = str(call_dir) if call_dir is not None else None
            if record.tool_name in SHELL_TOOLS:  # Reinstalling an old version looks where the call did.
                record.pip_sources = pip_sources(str(args.get("command") or ""), call_dir)
            cwd = call_dir or (self._workspace.root if self._workspace is not None else Path.cwd())
        if declared:
            record.external_backups = await self._back_up(declared, cwd)
            await self._revert_store().put_op(record)
        return _Before(record=record, manifest=manifest, envs=envs, global_before=global_before,
                       global_sudo=global_sudo, global_written=global_written, gaps=gaps)

    async def _observe_after(self, before: _Before, args: dict | None, result: Any) -> OperationRecord:
        """Scan again and fill the record's changes."""
        record = before.record
        changes: list[Change] = []
        record.generated_revert, record.generated_managers, record.generated_cannot = [], [], list(before.gaps)
        if before.manifest is not None:
            after = await self._scan()
            for path, (old, new) in changed_paths(before.manifest, after).items():
                changes.append(Change(kind=ChangeKind.PATH, key=path,
                                      before=old.to_list() if old else None, after=new.to_list() if new else None))
            envs = await self._list_envs(after)
            # The scan can see the directory mode without seeing writes inside it.
            for path in sorted(before.manifest.unreadable_dirs ^ after.unreadable_dirs):
                existed = path in before.manifest.entries or path in before.envs or path == "."
                if existed or path in before.manifest.unreadable_dirs:
                    record.generated_cannot.append(UNOBSERVED_SUBTREE.format(path=path))
            packages_before: dict[str, dict[str, str] | None] = {}
            for env in sorted(before.envs.keys() | envs.keys()):
                if env in before.manifest.unreadable_dirs or env in after.unreadable_dirs:
                    continue
                if not before.manifest.observes(env) or not after.observes(env):
                    continue
                old_env, new_env = before.envs.get(env), envs.get(env)
                if old_env is None or new_env is None:
                    changes.append(Change(kind=ChangeKind.ENVIRONMENT, key=env,
                                          before="present" if old_env else None, after="present" if new_env else None))
                    if old_env is None:
                        packages_before[env] = None
                        record.packages_after[env] = dict(new_env.packages)
                    continue
                if old_env.fingerprint == new_env.fingerprint and old_env.packages == new_env.packages:
                    continue
                old_list, new_list = old_env.packages, new_env.packages
                for name in sorted(old_list.keys() | new_list.keys()):
                    if old_list.get(name) != new_list.get(name):
                        changes.append(Change(kind=ChangeKind.PACKAGE, key=f"{env}::{name}",
                                              before=old_list.get(name), after=new_list.get(name)))
                if old_list != new_list:
                    packages_before[env], record.packages_after[env] = old_list, dict(new_list)
            record.packages_before = packages_before
        for manager, old_global in before.global_before.items():
            new_global = await asyncio.to_thread(list_global, manager)
            if old_global is None or new_global is None:  # No reliable difference: nothing is guessed.
                unread = LIST_UNREAD_BEFORE if old_global is None else LIST_UNREAD_AFTER
                record.generated_cannot.append(unread.format(manager=manager))
                continue
            command, cannot = global_revert(manager, old_global, new_global, sudo=manager in before.global_sudo,
                                            sources=global_sources(record.pip_sources,
                                                                   before.global_written.get(manager, [])))
            if command:
                record.generated_revert.append(command)
                record.generated_managers.append(manager)
            # A conda reason already names its environment.
            record.generated_cannot.extend(reason if manager.startswith("conda:") else f"{manager}: {reason}"
                                           for reason in cannot)
            for name in sorted(old_global.keys() | new_global.keys()):
                if old_global.get(name) != new_global.get(name):
                    changes.append(Change(kind=ChangeKind.GLOBAL, key=f"{manager}::{name}",
                                          before=old_global.get(name), after=new_global.get(name)))
        if record.external_backups:  # Even after a failure: the call may have written part of them.
            record.external_backups = await asyncio.to_thread(
                lambda: [record_after(b, self._file_size_cap) for b in record.external_backups])
            record.external_backups = [b for b in record.external_backups if b.error is not None or backup_changed(b)]
            for backup in record.external_backups:
                if backup.error is None:
                    changes.append(Change(kind=ChangeKind.EXTERNAL, key=backup.path))
        record.changes = changes
        lock = self._workspace_lock
        if before.others is not None and lock is not None and overlapped(before.others, lock.other_calls()):
            record.unattributed = True
            record.generated_cannot.append(OTHER_SESSION_CALLS)
        return record

    def _outside_file(self, tool_name: str, args: dict) -> list[str]:
        """The file a file tool writes, when it lies outside the workspace; inside, the scans cover it."""
        target = args.get(FILE_WRITING_TOOLS.get(tool_name, ""))
        if not isinstance(target, str) or not target.strip() or self._workspace is None:
            return []
        root = self._workspace.root
        resolved = resolve_paths([target], root)
        return [target] if any(p != root and root not in p.parents for p in resolved) else []

    async def _back_up(self, declared: list[str], cwd: Path) -> list[PathBackup]:
        if self._workspace is None:
            return [PathBackup(path=path, error=IN_SANDBOX) for path in declared]
        # Outside copies share the workspace's store; they are stored whatever their size.
        return await self._save_files(back_up_paths, declared, cwd, self._workspace.root, self._storage_dir,
                                      self._workspace.objects, self._file_size_cap)

    def _mcp_card(self, tool_name: str) -> McpToolCard | None:
        """The card an MCP server listed for a model-facing tool name; else ``None``."""
        from openjiuwen.core.runner import Runner

        deep_agent = self._rail.deep_agent
        react_agent = deep_agent.react_agent if deep_agent is not None else None
        if react_agent is None or not tool_name.startswith("mcp_"):
            return None
        card = react_agent.ability_manager.get(tool_name)
        tool = Runner.resource_mgr.get_tool(tool_id=card.id) if card is not None and card.id else None
        listed = getattr(tool, "card", None)
        return listed if isinstance(listed, McpToolCard) else None

    # ---------------------------------------------------------------- scanning

    async def _save_files(self, function, *args):
        # Cancelling a tool does not stop its filesystem thread. Keep it until purge can join it.
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        pending = self._backup_tasks.setdefault(self._snapshot_owner, set())
        pending.add(task)
        task.add_done_callback(pending.discard)
        return await asyncio.shield(task)

    async def _first_scan(self, session_id: str) -> None:
        """The first scan of the session: reuse the stored one's digests, then scan."""
        try:
            stored = await self._revert_store().get_baseline(session_id, self._workspace_key)
            cache = stored.to_manifest() if stored is not None else None
            manifest = await self._save_files(self._workspace.scan, cache)
            async with self._scan_lock:
                if self._baseline is None:
                    self._baseline = manifest
            await self._list_envs(manifest)
        except Exception:  # The next call scans from scratch.
            logger.exception("revert: the first workspace scan failed")

    async def _scan(self) -> Manifest:
        if self._baseline_task is not None:
            await asyncio.shield(self._baseline_task)
        async with self._scan_lock:
            manifest = await self._save_files(self._workspace.scan, self._baseline)
            self._baseline = manifest
            return manifest

    async def _list_envs(self, manifest: Manifest) -> dict[str, _Env]:
        """Package lists of the workspace's environments; re-listed only when their fingerprint changed."""
        root = self._workspace.root


        def refresh() -> dict[str, _Env]:
            current = {}
            for env in manifest.dependency_dirs:
                try:
                    if env_kind(root / env) is None:
                        continue
                    print_ = fingerprint(root / env)
                except PermissionError:
                    manifest.unreadable_dirs.add(env)
                    continue
                cached = self._envs.get(env)
                if cached is None or cached.fingerprint != print_:
                    cached = _Env(print_, list_packages(root / env))
                current[env] = cached
            return current

        current = await asyncio.to_thread(refresh)
        self._envs = dict(current)
        return current

    # ------------------------------------------------------------------ helpers

    def _revert_store(self) -> RevertStore:
        if self._store is None:
            if self._kv_store is None:
                self._private_storage()
                database = self._storage_dir / _DB_FILENAME
                os.close(os.open(database, os.O_CREAT | os.O_RDWR, 0o600))  # SQLite gives its journal the same mode.
                if os.name != "nt":
                    os.chmod(database, 0o600)  # Made before it was private.
                engine = create_async_engine(f"sqlite+aiosqlite:///{database}")
                self._kv_store = DbBasedKVStore(engine)
            self._store = RevertStore(self._kv_store, self._storage_owner)
        return self._store

    def _private_storage(self) -> None:
        """Keep revert data from other users of this machine: it holds copies of the files it backs up.

        Directories it makes are for this user only. ``objects`` and ``locks`` are its own, so
        they are made private even when an earlier version made them readable to everyone.
        """
        if self._storage_private:
            return
        make_private_dir(self._storage_dir)
        for name in ("objects", "locks"):
            directory = self._storage_dir / name
            make_private_dir(directory)
            if os.name != "nt":
                try:
                    os.chmod(directory, 0o700)
                except OSError as exc:
                    logger.warning("revert: cannot make %s private: %s", directory, exc)
        self._storage_private = True

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        return self._session_locks.setdefault(self._storage_owner or session_id, asyncio.Lock())

    async def give_notes(self, session: "Session", deep_agent: "DeepAgent", context: Any = None) -> None:
        """Put the session's pending revert notes into the model context of the round; they leave the queue once
        saved there.

        Called when the round's input is admitted, after ReAct loaded the context it sends
        to the model (``context``), so a context state written back before then (a host
        committing an earlier state late) cannot drop the notes. Each note carries its id in
        the message metadata, so a note already in the context (the save failed after it was
        added) is not added a second time.
        """
        session_id = session.get_session_id()
        store = self._revert_store()
        pending = await store.pending_notes(session_id)
        if not pending:
            return
        context_engine = deep_agent.react_agent.context_engine
        if context is None:
            context = context_engine.get_context(session_id=session_id)
        if context is None:
            context = await context_engine.create_context(session=session)
        present = {note_id for message in context.get_messages() for note_id in _note_ids(message)}
        missing = [(note_id, text) for note_id, text in pending if note_id not in present]
        if missing:
            await context.add_messages(UserMessage(
                content="\n\n".join(text for _note_id, text in missing),
                metadata={OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: REVERT_NOTE_SOURCE_KIND,
                          REVERT_NOTE_IDS_METADATA: [note_id for note_id, _text in missing]},
            ))
        # ReAct reloads the context from the session state when the round starts; save it there too.
        await context_engine.save_contexts(session)
        await store.ack_notes(session_id, {note_id for note_id, _text in pending})

    async def _emit(self, event: RevertEvent) -> None:
        if self._on_event is None:
            return
        try:
            outcome = self._on_event(event)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:  # A listener must not break recording or revert.
            logger.exception("revert: event listener failed on %s", event.kind.value)


def _action_objects(record: OperationRecord, action: RevertAction) -> set[planning.Obj]:
    """The objects of ``record`` that ``action`` puts back."""
    if action.kind in (ActionKind.WRITE, ActionKind.DELETE, ActionKind.MODE):
        return {(ChangeKind.PATH, action.target)}
    if action.kind in (ActionKind.REMOVE_ENV, ActionKind.RESTORE_ENV):
        return {(ChangeKind.ENVIRONMENT, action.target)}
    if action.kind == ActionKind.EXTERNAL:
        return {(ChangeKind.EXTERNAL, action.target)}
    if action.kind == ActionKind.COMMAND and action.detail == FROM_LISTS:
        index = record.generated_revert.index(action.target) if action.target in record.generated_revert else -1
        manager = record.generated_managers[index] if 0 <= index < len(record.generated_managers) else None
        objects = set()
        for change in record.changes:
            if change.kind == ChangeKind.GLOBAL and (manager is None or change.key.startswith(f"{manager}::")):
                objects.add((change.kind, change.key))
        return objects
    # The model's command or the declared revert tool, or stopping a process: what no scan sees.
    return {obj for obj in planning.objects(record) if obj[0] == ChangeKind.PROCESS}


def _call_cwd(args: dict, *, sandboxed: bool = False) -> Path | None:
    """The directory a shell or code call runs in, resolved as the shell does: its ``workdir``, relative
    to the agent's current directory, or without one that directory.

    ``None`` when that is unknown: a ``workdir`` that is not a directory as given. The bash tool
    refuses it on one path (it checks a relative one against the process's directory) and runs
    it against the agent's directory on the other, so the call may not have run there at all.
    In a sandbox the directory is not on this machine: it is taken as given, without checks.
    """
    from openjiuwen.core.sys_operation.cwd import get_cwd

    base = Path(get_cwd()).expanduser()
    workdir = args.get("workdir")
    if not isinstance(workdir, str) or not workdir.strip():
        return base if sandboxed else base.resolve()
    if sandboxed:
        return Path(os.path.normpath(base / Path(workdir).expanduser()))
    if not os.path.isdir(workdir):
        return None
    return (base / Path(workdir).expanduser()).resolve()


def _signature(plan: RevertPlan) -> str:
    """What the plan does, without ids that change each time it is built."""
    shape = [plan.workspace_key, [(op.op_id, op.blockers, [a.model_dump(mode="json") for a in op.actions])
                                  for op in plan.operations]]
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()


def _query_text(query: Any, limit: int = 200) -> str:
    text = query if isinstance(query, str) else getattr(query, "content", None) or ""
    text = text if isinstance(text, str) else str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _note_ids(message: Any) -> list[str]:
    metadata = getattr(message, "metadata", None)
    ids = metadata.get(REVERT_NOTE_IDS_METADATA) if isinstance(metadata, dict) else None
    return [str(note_id) for note_id in ids] if isinstance(ids, list) else []
