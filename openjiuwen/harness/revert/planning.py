# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Which operations a revert must take along, and what reverting each one does.

Pure functions over operation records. An operation's *objects* are the keys of
its changes. Two objects are the same when their kind and key match; a workspace
or outside path is also the same as anything below it, an environment is the
same as each package in it, and a workspace path is the same as an environment
below it and its packages (deleting the directory deletes them). Reverting an
operation takes along every later operation, not yet reverted, that changed one
of its objects, and so on; all of them are reverted newest first. A revert is
final: it cannot be reverted and is never taken along.
"""

from __future__ import annotations

from typing import Callable

from openjiuwen.harness.revert.dependencies import shown_version
from openjiuwen.harness.revert.effects import EffectCategory
from openjiuwen.harness.revert.manifest import Entry, EntryKind
from openjiuwen.harness.revert.models import (
    ActionKind,
    Change,
    ChangeKind,
    LaterChange,
    OperationRecord,
    OpStatus,
    PlannedOperation,
    RevertAction,
)
from openjiuwen.harness.revert.reasons import (
    ACTS_OUTSIDE,
    ENV_DELETED,
    FINAL_REVERT,
    INTERRUPTED,
    NO_REVERT_COMMAND,
    NOT_BACKED_UP,
    NOT_STORED,
    OTHER_SESSION_INSIDE,
    PROCESS_UNAVAILABLE,
)

Obj = tuple[ChangeKind, str]


def objects(record: OperationRecord) -> set[Obj]:
    keys = {(change.kind, change.key) for change in record.changes if change.kind != ChangeKind.PROCESS}
    if record.pid is not None:
        keys.add((ChangeKind.PROCESS, record.ownership_receipt or f"operation:{record.op_id}"))
    if record.revert_tool and record.revert_args:  # A reverse command touches what no scan sees; only it owns that.
        keys.add((ChangeKind.PROCESS, f"command:{record.op_id}"))
    return keys


def _below(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def related(left: Obj, right: Obj) -> bool:
    (left_kind, left_key), (right_kind, right_key) = left, right
    if left_kind == right_kind:
        if left_kind in (ChangeKind.PATH, ChangeKind.EXTERNAL):
            return _below(left_key, right_key) or _below(right_key, left_key)
        return left_key == right_key
    kinds = {left_kind, right_kind}
    if kinds == {ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE}:
        env, package = (left_key, right_key) if left_kind == ChangeKind.ENVIRONMENT else (right_key, left_key)
        return package.startswith(env + "::")
    if ChangeKind.PATH in kinds and kinds <= {ChangeKind.PATH, ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE}:
        path, other = (left_key, right_key) if left_kind == ChangeKind.PATH else (right_key, left_key)
        return _below(other.split("::", 1)[0], path)
    return False


def _within(key: str) -> list[str]:
    """``key`` and every directory above it, as ``_below`` compares them: ``a/b/c`` → ``a/b/c``, ``a/b``, ``a``.

    A trailing ``/`` does not count, so ``/`` is ``""``, which is above every absolute path.
    """
    key = key.rstrip("/")
    parts = key.split("/")
    return [key] + ["/".join(parts[:n]) for n in range(len(parts) - 1, 0, -1)]


class ObjectIndex:
    """Answers :func:`related` against a set of objects without comparing every pair.

    A plan over many paths compares each later operation's objects with an operation's
    objects; pair by pair that grows with the product of their sizes.
    """

    def __init__(self, objs: set[Obj]):
        self._exact = set(objs)
        self._paths = {kind: {key.rstrip("/") for k, key in objs if k == kind}
                       for kind in (ChangeKind.PATH, ChangeKind.EXTERNAL)}
        self._above = {kind: {above for key in keys for above in _within(key)} for kind, keys in self._paths.items()}
        self._envs = {key for kind, key in objs if kind == ChangeKind.ENVIRONMENT}
        self._package_envs = {key.split("::", 1)[0] for kind, key in objs if kind == ChangeKind.PACKAGE}
        self._env_places = {key.split("::", 1)[0] for kind, key in objs
                            if kind in (ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE)}
        self._env_places_above = {above for key in self._env_places for above in _within(key)}

    def touches(self, obj: Obj) -> bool:
        kind, key = obj
        if kind in (ChangeKind.PATH, ChangeKind.EXTERNAL):
            if key.rstrip("/") in self._above[kind] or any(above in self._paths[kind] for above in _within(key)):
                return True
            return kind == ChangeKind.PATH and key.rstrip("/") in self._env_places_above  # An environment below it.
        if obj in self._exact:
            return True
        if kind == ChangeKind.ENVIRONMENT and key in self._package_envs:
            return True
        if kind == ChangeKind.PACKAGE and key.split("::", 1)[0] in self._envs:
            return True
        if kind in (ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE):
            return any(above in self._paths[ChangeKind.PATH] for above in _within(key.split("::", 1)[0]))
        return False


def listed(record: OperationRecord) -> bool:
    """Whether the operation appears in the revert list.

    It changed something, acts outside the workspace, or has no outcome yet. A call
    without an outcome is running or was interrupted; it may have changed things that
    no scan recorded, so it is listed rather than taken for a call that changed nothing.
    """
    return bool(
        record.status == OpStatus.INTENDED
        or record.changes or record.revert_of or record.generated_revert or record.generated_cannot
        or record.pid is not None or record.external_backups
        or record.category in (EffectCategory.REVERSIBLE, EffectCategory.IRREVERSIBLE)
    )


def irreversible(record: OperationRecord) -> bool:
    """Whether it acted outside the workspace in a way no revert undoes: that effect stays after a revert."""
    return record.category == EffectCategory.IRREVERSIBLE or (
        record.category == EffectCategory.REVERSIBLE and not record.revert_args
    )


def shared(earlier: OperationRecord, later: OperationRecord) -> list[str]:
    """The objects of ``later`` that are the same as one of ``earlier``'s, as change keys."""
    mine = ObjectIndex(objects(earlier))
    return sorted({str(later.pid) if kind == ChangeKind.PROCESS and key == later.ownership_receipt else key
                   for kind, key in objects(later) if mine.touches((kind, key))})


def blockers(record: OperationRecord, has_object: Callable[[str], bool] = lambda _digest: True,
             *, completed_paths: set[str] | None = None) -> list[str]:
    """Why (part of) the operation cannot be reverted; empty when all of it can.

    ``has_object`` says whether a file digest is still in the object store.
    """
    if record.revert_of:
        return [FINAL_REVERT]
    reasons: list[str] = []
    if record.status == OpStatus.INTENDED:
        reasons.append(INTERRUPTED)
    if record.category == EffectCategory.IRREVERSIBLE:
        reasons.append(record.detail or ACTS_OUTSIDE)
    elif record.category == EffectCategory.REVERSIBLE and not record.revert_args:
        reasons.append(record.detail or NO_REVERT_COMMAND)
    reasons.extend(record.generated_cannot)
    if record.unattributed:  # None of what its scans saw is reverted, so what they could not keep does not matter.
        return reasons
    for change in record.changes:
        if change.kind == ChangeKind.ENVIRONMENT and change.before is not None and change.after is None:
            reasons.append(ENV_DELETED.format(env=change.key))
        elif change.kind == ChangeKind.PATH and change.before is not None:
            if completed_paths and change.key in completed_paths:
                continue
            entry = Entry.from_list(change.before)
            if entry.kind == EntryKind.SKIPPED or (entry.kind == EntryKind.FILE and not has_object(entry.digest)):
                reasons.append(NOT_STORED.format(path=change.key))
    reasons.extend(NOT_BACKED_UP.format(path=backup.path, error=backup.error)
                   for backup in record.external_backups if backup.error is not None)
    return reasons


def refusals(record: OperationRecord, reasons: list[str], protected: list[Obj] | tuple[Obj, ...] = ()) -> list[str]:
    """Of the operation's ``blockers`` (``reasons``), those that keep it from being chosen directly.

    An observation gap, an expired process handle or a target left alone (``protected``)
    allows partial recovery when the same operation also has a recoverable effect. Its plan lists each gap.
    """
    gaps = set(record.generated_cannot) | {OTHER_SESSION_INSIDE.format(path=key) for _, key in protected}
    if PROCESS_UNAVAILABLE in reasons:
        gaps.add(PROCESS_UNAVAILABLE)
    if reasons and all(reason in gaps for reason in reasons) and summary(
            record, include_stop=PROCESS_UNAVAILABLE not in gaps, protected=protected):
        return []
    return reasons


def overlapped_objects(records: list[OperationRecord], present: Callable[[Obj], bool]) -> list[tuple[int, Obj]]:
    """What the scans of calls that overlapped another session's calls saw (``unattributed``) and is still
    there, with the op id of the call."""
    return [(record.op_id, obj) for record in records if record.unattributed
            for obj in objects(record) if obj[0] != ChangeKind.PROCESS and present(obj)]


def _targets(record: OperationRecord) -> list[Obj]:
    """What reverting ``record`` deletes or writes over: the targets of its delete, write, environment and
    outside-path actions (``RevertManager._actions``); a mode is only set back, so it is not one."""
    targets = [(ChangeKind.PATH, change.key) for change in path_changes(record)
               if change.before is None or needs_write(change)]
    targets += [(ChangeKind.ENVIRONMENT, env) for env in sorted(record.packages_before)]
    return targets + [(ChangeKind.EXTERNAL, backup.path) for backup in record.external_backups if backup.error is None]


def _inside(obj: Obj, target: Obj) -> bool:
    """Whether ``obj`` is ``target`` or below it: deleting or writing ``target`` changes it."""
    (kind, key), (target_kind, target_key) = obj, target
    if target_kind == ChangeKind.ENVIRONMENT:
        return key.split("::", 1)[0] == target_key if kind in (ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE) else (
            kind == ChangeKind.PATH and _below(key, target_key))
    if kind == target_kind:
        return _below(key, target_key)
    return target_kind == ChangeKind.PATH and kind in (ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE) and \
        _below(key.split("::", 1)[0], target_key)


def protected(record: OperationRecord, seen: list[tuple[int, Obj]]) -> list[Obj]:
    """The targets of ``record``'s revert left alone: something a later call saw while another session's calls ran
    (``seen``, from :func:`overlapped_objects`) is there or below it, and may be that session's.

    E.g. #1 ran ``mkdir reports``; while #2 wrote ``reports/a.txt``, another session wrote ``reports/b.txt``.
    Deleting ``reports`` would delete ``b.txt``, so it is left. A call before #1 saw nothing #1's revert
    removes: that revert puts back what was there when #1 started.
    """
    later = [obj for op_id, obj in seen if op_id > record.op_id]
    if record.unattributed or not later:
        return []
    return [target for target in _targets(record) if any(_inside(obj, target) for obj in later)]


_ACTION_TARGETS = {ActionKind.DELETE: ChangeKind.PATH, ActionKind.WRITE: ChangeKind.PATH,
                   ActionKind.REMOVE_ENV: ChangeKind.ENVIRONMENT, ActionKind.RESTORE_ENV: ChangeKind.ENVIRONMENT,
                   ActionKind.EXTERNAL: ChangeKind.EXTERNAL}


def left_alone(action: RevertAction, protected_targets: list[Obj]) -> bool:
    """Whether ``action`` deletes or writes over one of the ``protected`` targets."""
    kind = _ACTION_TARGETS.get(action.kind)
    return kind is not None and (kind, action.target) in protected_targets


def closure(records: list[OperationRecord], selected: set[int]) -> list[OperationRecord]:
    """The selected operations and every later one, not yet reverted and not a revert, sharing an object; newest first.

    A revert between them put its objects back to what the operations before it left, so it stays as it is.
    """
    chosen = {record.op_id: record for record in records if record.op_id in selected}
    candidates = {record.op_id: objects(record) for record in records
                  if record.reverted_by is None and not record.revert_of}
    pending = list(chosen.values())
    while pending:
        current = pending.pop()
        mine = ObjectIndex(objects(current))
        for later in records:
            if later.op_id <= current.op_id or later.op_id in chosen or later.op_id not in candidates:
                continue
            if any(mine.touches(obj) for obj in candidates[later.op_id]):
                chosen[later.op_id] = later
                pending.append(later)
    return sorted(chosen.values(), key=lambda record: record.op_id, reverse=True)


def path_changes(record: OperationRecord) -> list[Change]:
    return [change for change in record.changes if change.kind == ChangeKind.PATH]


def package_changes(record: OperationRecord, env: str) -> dict[str, tuple[str | None, str | None]]:
    """Each package the call changed in ``env``: its version before the call and after it, ``None`` when absent."""
    prefix = env + "::"
    return {change.key[len(prefix):]: (change.before, change.after) for change in record.changes
            if change.kind == ChangeKind.PACKAGE and change.key.startswith(prefix) and change.key != prefix}


def package_detail(record: OperationRecord, env: str) -> str:
    """What putting back the call's packages in ``env`` does, such as ``foo 1.1 → 1.0, uninstall bar 2.0``."""
    parts = []
    for name, (before, after) in sorted(package_changes(record, env).items()):
        if before is None:
            parts.append(f"uninstall {name} {shown_version(after)}")
        elif after is None:
            parts.append(f"reinstall {name} {shown_version(before)}")
        else:
            parts.append(f"{name} {shown_version(after)} → {shown_version(before)}")
    return ", ".join(parts)


def summary(record: OperationRecord, *, include_stop: bool = True,
            protected: list[Obj] | tuple[Obj, ...] = ()) -> list[str]:
    """What reverting the operation does, one short line per kind of action; ``protected`` targets are left."""
    lines: list[str] = []
    skip = set(protected)
    if include_stop and record.pid is not None:
        lines.append(f"stop background process {record.pid}")
    if record.revert_tool and record.revert_args:
        command = record.revert_args.get("command")
        lines.append(f"run {command}" if command else f"call {record.revert_tool}")
    if record.unattributed:  # What its scans saw may be another session's: none of it is reverted.
        return lines
    lines.extend(f"run {command}" for command in record.generated_revert)
    for change in record.changes:
        if change.kind == ChangeKind.ENVIRONMENT and change.before is None and (change.kind, change.key) not in skip:
            lines.append(f"delete the environment {change.key}")
    envs = sorted(env for env, before in record.packages_before.items()
                  if before is not None and (ChangeKind.ENVIRONMENT, env) not in skip)
    for env in envs:
        detail = package_detail(record, env)
        lines.append(f"restore the packages of {env}: {detail}" if detail else f"restore the packages of {env}")
    paths = path_changes(record)
    deletes = [c.key for c in paths if c.before is None and c.after is not None and (c.kind, c.key) not in skip]
    writes = [c.key for c in paths if needs_write(c) and (c.kind, c.key) not in skip]
    if writes:
        lines.append("write back " + _names(writes))
    if deletes:
        lines.append("delete " + _names(deletes))
    lines.extend(f"restore the permissions of {change.key}: {mode_detail(change)}"
                 for change in paths if mode_detail(change))
    lines.extend(f"put back {backup.path}" for backup in record.external_backups
                 if backup.error is None and (ChangeKind.EXTERNAL, backup.path) not in skip)
    return lines


def needs_write(change: Change) -> bool:
    return change.before is not None and (
        Entry.from_list(change.before).kind != EntryKind.DIR or change.after is None
        or Entry.from_list(change.after).kind != EntryKind.DIR
    )


def mode_detail(change: Change) -> str:
    """For a directory that is still there with other permissions: ``0700 → 0755``, after then before; else empty."""
    if change.before is None or change.after is None:
        return ""
    before, after = Entry.from_list(change.before), Entry.from_list(change.after)
    if before.kind != EntryKind.DIR or after.kind != EntryKind.DIR:
        return ""
    return f"{after.mode & 0o7777:04o} → {before.mode & 0o7777:04o}"


def _names(paths: list[str], limit: int = 3) -> str:
    shown = ", ".join(paths[:limit])
    return shown if len(paths) <= limit else f"{shown} and {len(paths) - limit} more"


def mark_later_changes(
    plan: list[tuple[OperationRecord, PlannedOperation]],
    entries: dict[str, Entry],
    dependency_dirs: list[str],
    envs: dict[str, dict[str, str]],
    whole: set[str],
    observes: Callable[[str], bool] = lambda _path: True,
) -> None:
    """Fill each action's ``overwrites``: what someone changed after the agent that the action overwrites.

    ``plan`` pairs each record with its planned operation, newest first. ``entries``,
    ``dependency_dirs`` and ``envs`` (package lists) describe the workspace now;
    ``whole`` names the environments that go back whole rather than package by package.
    The newest operation on a path or environment left what it should hold now.
    """
    known: set[str] = set()  # Every path the plan's operations changed.
    removed_dirs: dict[str, RevertAction] = {}  # Directories the agent left that the revert deletes whole.
    for record, planned in plan:
        actions = {a.target: a for a in planned.actions if a.kind in _PATH_ACTIONS}
        for change in path_changes(record):
            action = actions.get(change.key)
            if action is None:
                continue
            after = Entry.from_list(change.after) if change.after is not None else None
            if action.kind == ActionKind.DELETE and after is not None and after.kind == EntryKind.DIR:
                removed_dirs.setdefault(change.key, action)
            if change.key in known:
                continue
            known.add(change.key)
            if not observes(change.key):
                action.unchecked = "the directory could not be read"
                continue
            kind = _later(entries.get(change.key), after)
            if kind is not None and not (kind == LaterChange.REMOVED and action.kind == ActionKind.DELETE):
                action.overwrites[change.key] = kind  # A path already gone needs no deleting.
    created_envs = _mark_envs(plan, envs, whole)
    if not removed_dirs:
        return
    for path in sorted(entries.keys() | set(dependency_dirs)):
        if path in known or path in created_envs:
            continue
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        top = next((d for d in _ancestors(path) if d in removed_dirs), None)
        if top is not None and (parent == top or parent in known):  # Only the top of what someone added.
            removed_dirs[top].overwrites[path] = LaterChange.ADDED


_PATH_ACTIONS = (ActionKind.WRITE, ActionKind.DELETE, ActionKind.MODE)


def _later(now: Entry | None, after: Entry | None) -> LaterChange | None:
    if now is None and after is None or now is not None and now.same_content(after):
        return None
    if now is None:
        return LaterChange.REMOVED
    return LaterChange.ADDED if after is None else LaterChange.CHANGED


def _ancestors(path: str) -> list[str]:
    """``a/b/c`` → ``a/b``, ``a``: nearest first."""
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(len(parts) - 1, 0, -1)]


def _mark_envs(
    plan: list[tuple[OperationRecord, PlannedOperation]], envs: dict[str, dict[str, str]], whole: set[str],
) -> set[str]:
    """Mark later package changes on the environment actions; return the environments the plan deletes."""
    touching: dict[str, list[tuple[OperationRecord, PlannedOperation]]] = {}
    for record, planned in plan:
        for env in record.packages_before:
            if _env_action(planned, env) is not None:  # Not already put back by an earlier, partial revert.
                touching.setdefault(env, []).append((record, planned))
    created = set()
    for env, pairs in touching.items():
        oldest_record, oldest = pairs[-1]
        action = _env_action(oldest, env)
        removes = oldest_record.packages_before[env] is None
        if removes:
            created.add(env)
        left = pairs[0][0].packages_after.get(env)
        if left is None:  # Gone after the newest call, or an older record that did not list it.
            continue
        now = envs.get(env)
        if now is None:
            if not removes:
                action.overwrites[env] = LaterChange.REMOVED
            continue
        by_name: dict[str, RevertAction] = {}
        if removes or env in whole:
            by_name = {name: action for name in left.keys() | now.keys()}
        else:  # Each package goes back with the oldest call that changed it.
            for record, planned in pairs:
                by_name.update({name: _env_action(planned, env) for name in package_changes(record, env)})
        for name, target in sorted(by_name.items()):
            before, current = left.get(name), now.get(name)
            if before != current:
                kind = (LaterChange.ADDED if before is None else LaterChange.REMOVED if current is None
                        else LaterChange.CHANGED)
                target.overwrites[f"{env}::{name}"] = kind
    return created


def _env_action(planned: PlannedOperation, env: str) -> RevertAction | None:
    return next((a for a in planned.actions
                 if a.target == env and a.kind in (ActionKind.REMOVE_ENV, ActionKind.RESTORE_ENV)), None)
