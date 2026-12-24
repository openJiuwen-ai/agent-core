# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Collect and validate extension skill directories through ``skill.register``.

The host owns the final merge and always keeps its own ``existing_dirs``
unchanged. Extension handlers can only prepend verified directories that stay
inside their package root.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from openjiuwen.core.common.logging import logger
from openjiuwen.core.events.builtins.event_types.skill_register import (
    SKILL_REGISTER,
    SkillDirEntry,
    SkillRegisterInput,
    SkillRegisterOutput,
)
from openjiuwen.core.events.event_next import EventNext
from openjiuwen.core.events.ops import EventHandlerOps
from openjiuwen.core.events.protocol import EventHandler
from openjiuwen.core.events.types import Event

PACKAGE_ORIGIN_PREFIX = "package:"
_UNKNOWN_PACKAGE_ORIGIN = "extension"


def _package_origin(ops: EventHandlerOps | None) -> str:
    metadata = getattr(ops, "package_metadata", None)
    package_id = getattr(metadata, "package_id", None)
    return f"{PACKAGE_ORIGIN_PREFIX}{package_id}" if package_id else _UNKNOWN_PACKAGE_ORIGIN


def _validate_package_dir(package_root: Path, raw_path: str, origin: str) -> Path | None:
    """Resolve ``raw_path`` inside ``package_root`` and require an existing directory."""
    try:
        candidate = Path(raw_path).expanduser()
        target = candidate.resolve() if candidate.is_absolute() else (package_root / candidate).resolve()
    except (OSError, ValueError) as error:
        logger.error("Skipping skill directory %r from %s: resolve failed: %s", raw_path, origin, error)
        return None
    if not target.is_relative_to(package_root):
        logger.error(
            "Skipping skill directory %r from %s: path escapes package root %s",
            raw_path,
            origin,
            package_root,
        )
        return None
    if not target.exists():
        logger.error("Skipping skill directory %r from %s: missing directory", raw_path, origin)
        return None
    if not target.is_dir():
        logger.error("Skipping skill directory %r from %s: path is not a directory", raw_path, origin)
        return None
    return target


def _collect_package_entries(package_root_raw: Any, dirs: tuple[str, ...], origin: str) -> list[SkillDirEntry]:
    """Validate declared relative paths for one extension package."""
    root = Path(package_root_raw).expanduser().resolve()
    entries: list[SkillDirEntry] = []
    for raw_path in dirs:
        target = _validate_package_dir(root, raw_path, origin)
        if target is None:
            continue
        entries.append(SkillDirEntry(path=str(target), package_root=str(root), origin=origin))
    return entries


def _merge_validated_entries(original: list[str], entries: tuple[SkillDirEntry, ...]) -> list[str]:
    """Re-verify every contributed entry and prepend unique ones before ``original``."""
    existing_resolved: set[str] = set()
    for item in original:
        try:
            existing_resolved.add(str(Path(item).expanduser().resolve()))
        except (OSError, ValueError):
            existing_resolved.add(item)

    added: list[str] = []
    added_resolved: set[str] = set()
    for entry in entries:
        if not str(entry.package_root or "").strip():
            logger.error(
                "Skipping skill directory %r from %s: empty package root",
                entry.path,
                entry.origin,
            )
            continue
        try:
            root = Path(entry.package_root).expanduser().resolve()
        except (OSError, ValueError) as error:
            logger.error(
                "Skipping skill directory %r from %s: invalid package root %r: %s",
                entry.path,
                entry.origin,
                entry.package_root,
                error,
            )
            continue
        target = _validate_package_dir(root, entry.path, entry.origin)
        if target is None:
            continue
        resolved = str(target)
        if resolved in existing_resolved or resolved in added_resolved:
            continue
        added_resolved.add(resolved)
        added.append(resolved)
    return [*added, *original]


def skill_register_handler(dirs: Sequence[str]) -> EventHandler:
    """Create a ``skill.register`` handler that contributes package-local directories."""
    if isinstance(dirs, str):
        raise TypeError("dirs must be a sequence of package-relative directory paths")
    declared = tuple(dirs)
    if not all(isinstance(item, str) and item.strip() for item in declared):
        raise TypeError("dirs must contain non-empty directory path strings")

    async def handler(
        event: Event,
        ops: EventHandlerOps | None,
        next_handler: EventNext,
    ) -> SkillRegisterOutput:
        output = await next_handler(event)
        if not isinstance(output, SkillRegisterOutput):
            raise TypeError("skill.register must yield a SkillRegisterOutput")

        origin = _package_origin(ops)
        metadata = getattr(ops, "package_metadata", None)
        package_root = getattr(metadata, "root", None)
        if package_root is None or (isinstance(package_root, str) and not package_root.strip()):
            logger.error("Skipping skill.register from %s: handler has no package root", origin)
            return output
        try:
            added = await asyncio.to_thread(_collect_package_entries, package_root, declared, origin)
        except Exception as error:
            logger.error("Skipping skill.register from %s: %s", origin, error)
            return output
        if not added:
            return output
        return SkillRegisterOutput(dirs=(*added, *output.dirs))

    return handler


async def compose_skill_dirs(
    existing_dirs: Sequence[str],
    *,
    bus: Any,
    language: str,
    mode: str | None = None,
    role: str | None = None,
    session_id: str | None = None,
) -> list[str]:
    """Trigger ``skill.register`` and prepend verified extension dirs before ``existing_dirs``."""
    original = [str(item) for item in existing_dirs if str(item or "").strip()]
    if bus is None:
        return original

    event_input = SkillRegisterInput(
        existing_dirs=tuple(original),
        language=language,
        mode=mode,
        role=role,
        session_id=session_id,
    )
    try:
        result = await bus.trigger(Event(SKILL_REGISTER, event_input))
        if not isinstance(result, SkillRegisterOutput):
            raise TypeError("skill.register must yield a SkillRegisterOutput")
    except Exception as error:
        logger.error("Skipping skill.register: %s", error)
        return original

    if not result.dirs:
        return original
    try:
        return await asyncio.to_thread(_merge_validated_entries, original, result.dirs)
    except Exception as error:
        logger.error("Skipping skill.register merge: %s", error)
        return original


__all__ = [
    "PACKAGE_ORIGIN_PREFIX",
    "compose_skill_dirs",
    "skill_register_handler",
]
