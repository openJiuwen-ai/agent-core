# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Sandbox-derived processing levels, committed with the corresponding files."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

LEVELS = frozenset({"rules", "balanced", "agent", "unknown"})
LEGACY_LEVELS_MARKER = "state/context-levels-baseline-v1"


def _path(home: Path) -> Path:
    from .context_usage import _state_path

    return _state_path(home, "context_levels.json")


def read_levels(home: Path) -> dict[str, str]:
    from .context_pipeline import _validated_relative_path

    path = _path(home)
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("invalid Context processing level table")
    for relative, level in value.items():
        _validated_relative_path(relative, name="Context processing level path")
        if not relative.casefold().endswith(".md") or level not in LEVELS:
            raise ValueError("invalid Context processing level record")
    return value


def write_levels(home: Path, value: Mapping[str, str]) -> None:
    from .context_pipeline import _atomic_write

    _atomic_write(_path(home), (json.dumps(dict(value), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))


def _fingerprint(root: Path, relative: str, relocations: Mapping[str, str]) -> str:
    from .context_pipeline import (
        _DIRECTORY_OVERVIEW_END, _DIRECTORY_OVERVIEW_START,
        _ROOT_NAVIGATION_END, _ROOT_NAVIGATION_START, _extended_path, _managed_block_bounds,
    )
    from .context_usage import _fingerprint as body_fingerprint

    markdown = _extended_path(root / relative).read_text(encoding="utf-8")
    if PurePosixPath(relative).name.casefold() == "description.md":
        for start, end in (
            (_DIRECTORY_OVERVIEW_START, _DIRECTORY_OVERVIEW_END),
            (_ROOT_NAVIGATION_START, _ROOT_NAVIGATION_END),
        ):
            bounds = _managed_block_bounds(markdown, start=start, end=end)
            if bounds is not None:
                begin, finish = bounds
                markdown = markdown[:begin] + markdown[finish:]
        markdown = re.sub(r"(?m)^- 呈现(?:版本|签名)：.*\n?", "", markdown)
    return body_fingerprint(root, relative, relocations, markdown=markdown)


def document_version(root: Path, relative: str) -> str:
    """The currently readable version, without applying a relocation plan."""
    return _fingerprint(root, relative, {})


def fingerprints(root: Path, relocations: Mapping[str, str] | None = None) -> dict[str, str]:
    from .context_pipeline import _assert_no_symlinks, _path_is_file, _walk_tree_paths

    _assert_no_symlinks(root)
    result = {}
    for path in _walk_tree_paths(root):
        if _path_is_file(path) and path.suffix.casefold() == ".md":
            relative = path.relative_to(root).as_posix()
            result[relative] = _fingerprint(root, relative, relocations or {})
    return result


def sandbox_levels(
    baseline: Path, candidate: Path, *, level: str,
    relocations: Mapping[str, str], overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Attribute only actual sandbox edits; reads and equivalent moves do nothing."""
    before = fingerprints(baseline, relocations)
    after = fingerprints(candidate)
    old_by_new = {new: old for old, new in relocations.items()}
    grouped: set[str] = set()
    if level == "agent":
        for old, new in relocations.items():
            old_description = str(PurePosixPath(old).parent / "description.md")
            new_description = str(PurePosixPath(new).parent / "description.md")
            if relocations.get(old_description, old_description) != new_description:
                grouped.update((relocations.get(old_description, old_description), new_description))
        changed_groups = set()
        for relative in grouped:
            previous_relative = old_by_new.get(relative, relative)
            if previous_relative not in before or relative not in after:
                continue
            if (baseline / previous_relative).read_bytes() != (candidate / relative).read_bytes():
                changed_groups.add(relative)
        grouped = changed_groups
    return {
        relative: (overrides or {}).get(relative, level)
        for relative, fingerprint in after.items()
        if fingerprint != before.get(old_by_new.get(relative, relative)) or relative in grouped
    }


def publication_levels(
    home: Path, candidate: Path, *, relocations: Mapping[str, str],
    sandbox_values: Mapping[str, str], sandbox_fingerprints: Mapping[str, str],
    reviewed_versions: Mapping[str, str] | None = None,
    legacy_paths: set[str] | None = None,
) -> dict[str, str]:
    """Read the latest table under the publication lock after three-way merging."""
    current = read_levels(home)
    after = fingerprints(candidate)
    old_by_new = {new: old for old, new in relocations.items()}
    result = {}
    for relative, fingerprint in after.items():
        original = old_by_new.get(relative, relative)
        previous = current.get(original, "unknown")
        if previous == "unknown" and legacy_paths is not None and original in legacy_paths:
            previous = "agent"
        if fingerprint == sandbox_fingerprints.get(relative) and relative in sandbox_values:
            result[relative] = sandbox_values[relative]
        elif fingerprint == (reviewed_versions or {}).get(relative) and previous in {"rules", "balanced"}:
            result[relative] = "agent"
        else:
            result[relative] = previous
    return result


def remove_levels(home: Path, relatives: set[str]) -> None:
    """Remove a retirement batch without scanning the remaining knowledge tree."""
    if not _path(home).exists():
        return
    values = read_levels(home)
    if relatives.intersection(values):
        write_levels(home, {path: level for path, level in values.items() if path not in relatives})
