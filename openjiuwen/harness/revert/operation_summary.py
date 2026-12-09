# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Describe the recoverable effects and gaps of a recorded tool operation."""

from __future__ import annotations

from openjiuwen.harness.revert.dependencies import shown_version
from openjiuwen.harness.revert.manifest import Entry, EntryKind
from openjiuwen.harness.revert.models import Change, ChangeKind, Obj, OperationRecord
from openjiuwen.harness.revert.reasons import OTHER_SESSION_INSIDE, PROCESS_UNAVAILABLE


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
