"""Retire published pages whose local-file sources have been removed."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path

from openjiuwen.core.common.exception.errors import BaseError

from ._publication import commit_publication
from .config import PersonalContextFetchServiceConfig
from .context_capacity import _markdown_sizes, _prepare_capacity_candidate, _remove_retired_links
from .context_levels import read_levels
from .context_pipeline import (
    _assert_no_symlinks,
    _atomic_write,
    _cancel_safe_to_thread,
    _changed_context_paths,
    _copy_tree,
    _extended_path,
    _is_program_description,
    _snapshot_managed_files,
    _source_ids_reachable_from_page,
)
from .context_usage import _fingerprint, _load_usage, context_update_lock, publish_with_usage, usage_lock
from .source_metadata import _SOURCE_ID, read_source_metadata


def _configured_root(config: PersonalContextFetchServiceConfig) -> Path:
    return Path(str(config.source["root_dir"])).expanduser().resolve()


def local_root_identity(config: PersonalContextFetchServiceConfig) -> tuple[Path, int, int] | None:
    """Return the physical directory identity used to fence a completed scan."""
    try:
        root = _configured_root(config)
        if root.is_dir():
            info = root.stat()
            return root, info.st_dev, info.st_ino
    except (OSError, RuntimeError):
        pass
    return None


def _missing(path: Path) -> bool:
    try:
        _extended_path(path).lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _local_sources(
    source_root: Path,
    selects: Callable[[Path, str], bool],
) -> dict[str, Path]:
    _assert_no_symlinks(source_root)
    sources: dict[str, Path] = {}
    for file in source_root.glob("src_*.md"):
        if not _SOURCE_ID.fullmatch(file.stem):
            continue
        metadata = read_source_metadata(file)
        if metadata["provider"] != "local_files":
            continue
        path = Path(str(metadata["locator"]))
        if path.is_absolute() and selects(path, str(metadata["service"])):
            sources[file.stem] = path
    return sources


def _generated_pages(
    home: Path,
    root: Path,
    source_root: Path,
    source_ids: set[str],
    levels: dict[str, str],
    sizes: dict[str, int],
) -> tuple[set[str], dict[str, str]]:
    """Identify exclusively sourced pages and stale citations on shared pages."""
    usage = _load_usage(home)["pages"]
    removed: set[str] = set()
    changed: dict[str, str] = {}
    retired_links = {f"../source-meta/{source_id}.md" for source_id in source_ids}
    for relative in sizes:
        if _is_program_description(relative) or levels.get(relative) not in {"rules", "balanced", "agent"}:
            continue
        record = usage.get(relative)
        if not record or not record["present"] or record["mtime_baseline"]:
            continue
        markdown = _extended_path(root / relative).read_text(encoding="utf-8")
        generated_fingerprint = record.get("published_fingerprint", record["fingerprint"])
        if generated_fingerprint != _fingerprint(root, relative, {}, markdown=markdown):
            continue
        try:
            reachable = _source_ids_reachable_from_page(root, source_root=source_root, page_relative=relative)
        except BaseError:
            continue  # Uncertain or legacy provenance cannot authorize deletion.
        if reachable and reachable <= source_ids:
            removed.add(relative)
        elif reachable & source_ids:
            updated = _remove_retired_links(markdown, relative, retired_links)
            if updated != markdown:
                changed[relative] = updated
    return removed, changed


def _publish_cleanup(
    home: Path,
    root: Path,
    source_root: Path,
    source_ids: set[str],
    cursor: tuple[str, bytes] | None,
) -> int:
    sizes = _markdown_sizes(root)
    levels = read_levels(home)
    removed, uncited = _generated_pages(home, root, source_root, source_ids, levels, sizes)
    if not removed and not uncited:
        if cursor is not None:
            _atomic_write(home / cursor[0], cursor[1])
        return 0
    baseline = _snapshot_managed_files(root)
    with tempfile.TemporaryDirectory(prefix="context-source-cleanup-", dir=home / "state") as temporary:
        candidate = Path(temporary) / "context"
        _copy_tree(root, candidate)
        for relative, markdown in uncited.items():
            _atomic_write(candidate / relative, markdown.encode("utf-8"))
        if removed:
            navigation = Path(temporary) / "navigation"
            replacements, deleted_paths = _prepare_capacity_candidate(
                candidate,
                navigation,
                removed,
                sizes,
                affected_topics_only=True,
            )
            for relative in replacements:
                _atomic_write(candidate / relative, _extended_path(navigation / relative).read_bytes())
            for relative in deleted_paths:
                _extended_path(candidate / relative).unlink(missing_ok=True)
        changed_paths = _changed_context_paths(candidate, baseline)
        with usage_lock(home).acquire(timeout=0.5):
            commit_publication(
                home,
                changed_paths=changed_paths,
                cursor=cursor,
                track_usage=True,
                levels={relative: level for relative, level in levels.items() if (candidate / relative).is_file()},
                publish=lambda: publish_with_usage(home, candidate, {}, usage_lock_held=True),
            )
    return len(removed)


async def reconcile_missing_local_pages(
    home: Path,
    config: PersonalContextFetchServiceConfig,
    scanned_root: tuple[Path, int, int],
    cursor_for: Callable[[set[str]], tuple[str, bytes]],
) -> tuple[set[str], int]:
    """Reconcile proven absences after a complete scan, including an empty scan."""
    source_root = home / "workspace" / "source-meta"

    def missing_sources() -> dict[str, Path]:
        if local_root_identity(config) != scanned_root:
            return {}
        return _local_sources(source_root, lambda path, _: path.is_relative_to(scanned_root[0]) and _missing(path))

    def reconcile() -> tuple[set[str], int]:
        sources = missing_sources()
        if not sources or local_root_identity(config) != scanned_root:
            return set(), 0
        locators = {os.path.normcase(str(path)) for path in sources.values()}
        count = _publish_cleanup(
            home,
            home / "workspace" / "context",
            source_root,
            set(sources),
            cursor_for(locators),
        )
        return locators, count

    if not await _cancel_safe_to_thread(missing_sources):
        return set(), 0
    async with context_update_lock(home):
        return await _cancel_safe_to_thread(reconcile)


async def cleanup_deleted_local_service(
    home: Path,
    service: PersonalContextFetchServiceConfig,
    remaining: Iterable[PersonalContextFetchServiceConfig],
) -> None:
    """Keep overlapping sources eligible for collection after a service is removed."""

    def cleanup() -> None:
        root = _configured_root(service)
        other_roots = {
            other.service_id: _configured_root(other)
            for other in remaining
            if other.provider == "local_files" and other.service_id != service.service_id
        }
        source_root = home / "workspace" / "source-meta"
        sources = _local_sources(
            source_root,
            lambda path, owner: (
                (owner == service.service_id or path.is_relative_to(root))
                and owner not in other_roots
                and not any(path.is_relative_to(other_root) for other_root in other_roots.values())
            ),
        )
        if sources:
            _publish_cleanup(home, home / "workspace" / "context", source_root, set(sources), None)

    async with context_update_lock(home):
        await _cancel_safe_to_thread(cleanup)
