# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run-local contracts for opportunistic organization during Agent collection.

This state is not a maintenance queue or another execution loop. The existing
Agent can use it after placing new material; only the normal publication commits
content and levels. Never persist planning/approval evidence across runs.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from .context_guidance import PAGE_CHARS

EXTRA_DIRECTORIES = 2
EXTRA_DOCUMENTS = 10
_LOW_LEVELS = frozenset({"rules", "balanced"})


def first_subdirectory_overflow_limit(limit: int) -> int:
    """20% of the configured limit, rounded up; never of the latest count."""
    return limit + (limit + 4) // 5


def _local_moves(mapping: Mapping[str, str], scope_paths: Sequence[str]) -> set[str]:
    """Return the precise scopes of a local mapping, or reject it before IO.

    Ordinary direct pages and whole direct child directories can be moved.
    Moving pages from within a direct child is only allowed as a whole-leaf
    merge (confirmed against the filesystem by preflight_local_moves).
    """
    scopes = tuple(PurePosixPath(path) for path in scope_paths)
    matched = set()
    for old, new in mapping.items():
        before, after = PurePosixPath(old), PurePosixPath(new)
        enclosing = [scope for scope in scopes if scope in before.parents]
        if not enclosing:
            raise ValueError("local organization source is outside the requested scope")
        scope = max(enclosing, key=lambda p: len(p.parts))
        walk = before.relative_to(scope)
        if scope not in after.parents or len(after.relative_to(scope).parts) > 2:
            raise ValueError("local organization target must stay within the same directory and its direct children")
        if len(walk.parts) > 1:
            direct_page = len(walk.parts) == 2 and before.suffix.casefold() == ".md"
            peer_page = direct_page and len(after.relative_to(scope).parts) == 2 and before.parent != after.parent
            if not peer_page:
                raise ValueError("local organization cannot rewrite a descendant's directory structure")
        matched.add(scope.as_posix())
    return matched


def preflight_local_moves(root: Path, mapping: Mapping[str, str], scopes: Sequence[str]) -> set[str]:
    """Only a complete leaf may relinquish its description to a sibling."""
    from .context_pipeline import _directory_direct_subdirectory_count, _context_ordinary_pages

    matched = _local_moves(mapping, scopes)
    roots = {PurePosixPath(scope) for scope in matched}
    merge_children: dict[PurePosixPath, PurePosixPath] = {}
    for old, new in mapping.items():
        before = PurePosixPath(old)
        if before.parent in roots:
            continue
        target = PurePosixPath(new).parent
        if merge_children.setdefault(before.parent, target) != target:
            raise ValueError("a local leaf merge must have one sibling target")
    for child, target in merge_children.items():
        directory = root / child
        if _directory_direct_subdirectory_count(directory):
            raise ValueError("local organization cannot merge a leaf with child directories")
        if any(mapping.get(page.relative_to(root).as_posix()) is None for page in _context_ordinary_pages(directory)):
            raise ValueError("local organization must move every ordinary page when merging a leaf")
        if child.parent != target.parent:
            raise ValueError("a local leaf merge must target a sibling")
    return matched


# A run-local bundle of operations rather than another production service or
# serialized class. Its scratch state is captured below and never persisted.
CollectionPolicy = Mapping[str, Callable[..., Any]]
_Review = tuple[str, bytes, str | None]


def direct_children(directory: Path) -> set[str]:
    from .context_pipeline import _extended_path, _path_is_dir
    from .file_tools import _path_is_link_or_reparse

    if not _path_is_dir(directory) or _path_is_link_or_reparse(directory):
        return set()
    return {
        child.name for child in _extended_path(directory).iterdir()
        if _path_is_dir(directory / child.name) and not _path_is_link_or_reparse(directory / child.name)
    }


def projected_direct_children(scope: str, before: set[str], mapping: Mapping[str, str]) -> set[str]:
    """Project the planner's direct whole-directory or page targets."""
    root = PurePosixPath(scope)
    result = set(before)
    for original in mapping:
        old = PurePosixPath(original)
        if old.parent == root and old.suffix.casefold() != ".md":
            result.discard(old.name)
    for original, destination in mapping.items():
        target = PurePosixPath(destination).relative_to(root)
        if len(target.parts) > 1 or PurePosixPath(original).suffix.casefold() != ".md":
            result.add(target.parts[0])
    return result


def relative_parent(path: str) -> str:
    return PurePosixPath(path).parent.as_posix()


def first_overflow_permitted(
    *,
    directory: str,
    checked_scopes: set[str],
    limit: int,
    before: set[str],
    after: set[str],
    collected_children: set[str],
) -> bool:
    """No borrowing between directories or rolling growth across collections."""
    return (
        directory in checked_scopes
        and len(before) <= limit < len(after) <= first_subdirectory_overflow_limit(limit)
        and before <= after
        and (after - before) <= collected_children
    )


def collection_policy(
    context: Path,
    *,
    start: Mapping[str, tuple[int, str]],
    original_paths: Mapping[str, str],
    relocations: dict[str, str],
    levels: Mapping[str, str],
    final_context: Path,
    source_root: Path,
    source_ids: set[str],
    alias_targets: Mapping[str, str] | None,
    max_pages: int,
    max_children: int,
) -> CollectionPolicy:
    """Build a single collection's scoped organizer; there is no new execution loop."""
    extra_directories: set[str] = set()
    documents: set[str] = set()
    full_scopes_checked: set[str] = set()
    reads: dict[str, _Review] = {}
    approved: dict[str, _Review] = {}
    review_catalog: dict[str, str] | None = None

    def reset_attempt() -> None:
        """Discard abandoned proofs, not the work already charged to this collection."""
        nonlocal review_catalog
        review_catalog = None
        full_scopes_checked.clear()
        reads.clear()
        approved.clear()

    def restore_capacity_evidence(evidence: set[str]) -> None:
        full_scopes_checked.clear()
        full_scopes_checked.update(evidence)
        # Completed candidates may be restored after an interrupted repair.
        # Optional review decisions from the abandoned state never follow it.
        reads.clear()
        approved.clear()

    def collected_pages(root: Path, paths: set[str]) -> set[str]:
        """Recognize only actual ordinary output with this run's provenance."""
        from .context_pipeline import (
            _is_program_description, _path_is_file, _source_ids_reachable_from_page,
        )
        from openjiuwen.core.common.exception.errors import BaseError

        results = set()
        for relative in sorted(paths):
            if _is_program_description(relative) or not _path_is_file(root / relative):
                continue
            try:
                sources = _source_ids_reachable_from_page(
                    root, final_context_root=final_context, source_root=source_root,
                    page_relative=relative, alias_targets=alias_targets,
                    result_pages=paths, allow_missing_body=True,
                )
            except (BaseError, OSError, UnicodeError):
                # Main integrity validation owns errors in ordinary outputs.
                continue
            if sources & source_ids:
                results.add(relative)
        return results

    def _collected_directories() -> set[str]:
        from .context_pipeline import _changed_context_paths

        return {
            relative_parent(path) for path in collected_pages(
                context, _changed_context_paths(context, start),
            )
        }

    def scope(scope_paths: Sequence[str]) -> tuple[str, bool]:
        from .context_pipeline import _agent_recluster_scope_roots, _directory_ordinary_markdown_count

        if len(scope_paths) != 1:
            raise ValueError("collection organization takes one explicit local directory at a time")
        scope = _agent_recluster_scope_roots(context, scope_paths)[0]
        relative = scope.relative_to(context).as_posix()
        touched = _collected_directories()
        crowded = (
            len(direct_children(scope)) >= max_children
            or _directory_ordinary_markdown_count(scope) >= max_pages
        )
        if relative in touched:
            return relative, crowded
        if crowded and any(PurePosixPath(relative) in PurePosixPath(path).parents for path in touched):
            return relative, True
        raise ValueError("local organization is limited to this collection's actual topic paths")

    def check_first_overflow(
        root: Path, directory: Path, *, baseline: Path,
        baseline_directory: str, limit: int, moved: Mapping[str, str] | None,
    ) -> bool:
        from .context_pipeline import _context_ordinary_pages, _path_is_file

        relative = directory.relative_to(root).as_posix()
        if relative not in full_scopes_checked or relative != (baseline_directory or "."):
            return False
        old = direct_children(baseline / relative)
        new = direct_children(directory)
        # A moved old directory is not a new topic. Every extra child must
        # contain newly collected material, and not contain relocated old pages.
        parts = PurePosixPath(relative)
        needed = new - old
        for original, destination in (moved or {}).items():
            path = PurePosixPath(destination)
            if parts in path.parents:
                tail = path.relative_to(parts).parts
                if len(tail) > 1 and tail[0] in needed and _path_is_file(baseline / original):
                    return False
        collected = set()
        for child in needed:
            paths = {page.relative_to(root).as_posix() for page in _context_ordinary_pages(directory / child)}
            if collected_pages(root, paths):
                collected.add(child)
        return first_overflow_permitted(
            directory=relative, checked_scopes=full_scopes_checked, limit=limit,
            before=old, after=new, collected_children=collected,
        )

    def _reviewable() -> dict[str, str]:
        from .context_pipeline import _is_program_description, _path_is_file

        affected = _collected_directories()
        originals: dict[str, str] = {}
        ambiguous = set()
        for starting_path in start:
            original = original_paths.get(starting_path, starting_path)
            final = relocations.get(original, relocations.get(starting_path, starting_path))
            if _is_program_description(final) or relative_parent(final) not in affected:
                continue
            if final in originals and originals[final] != original:
                ambiguous.add(final)
            originals[final] = original
        return {
            relative: original for relative, original in originals.items()
            if relative not in ambiguous and levels.get(original) in _LOW_LEVELS
            and _path_is_file(context / relative)
        }

    def review(action: str, path: str | None, replacement: str | None) -> Mapping[str, object]:
        nonlocal review_catalog
        if review_catalog is None:
            review_catalog = _reviewable()
        reviewable = review_catalog
        if action == "list":
            from .context_pipeline import _directory_ordinary_markdown_count

            populations: dict[str, int] = {}
            due = [(relative, original) for relative, original in reviewable.items()
                   if original not in approved]
            related = collected_pages(context, set(reviewable))

            def priority(item: tuple[str, str]) -> tuple[int, int, str]:
                relative, original = item
                parent = relative_parent(relative)
                if parent not in populations:
                    populations[parent] = _directory_ordinary_markdown_count(context / parent)
                return (-(populations[parent] >= max_pages), -(relative in related), original)

            return {
                "pages": [relative for relative, _ in sorted(due, key=priority)[:EXTRA_DOCUMENTS]],
                "remaining_pages": EXTRA_DOCUMENTS - len(documents),
                "remaining_directories": EXTRA_DIRECTORIES - len(extra_directories),
            }
        if path is None or path not in reviewable:
            raise ValueError("choose a direct low-level page from the affected collection directories")
        original = reviewable[path]
        if action == "read":
            from .context_pipeline import _assert_path_chain_no_symlinks, _extended_path

            directory = relative_parent(original)
            if len(extra_directories | {directory}) > EXTRA_DIRECTORIES:
                raise ValueError("the extra directory budget for this collection is exhausted")
            if len(documents | {original}) > EXTRA_DOCUMENTS:
                raise ValueError("the extra document budget for this collection is exhausted")
            physical = context / path
            _assert_path_chain_no_symlinks(physical)
            with _extended_path(physical).open("r", encoding="utf-8", newline="") as stream:
                body = stream.read(PAGE_CHARS + 1)
            if len(body) > PAGE_CHARS:
                raise ValueError("this page needs independent long-document maintenance")
            documents.add(original)
            extra_directories.add(directory)
            reads[original] = (path, body.encode("utf-8"), None)
            approved.pop(original, None)
            return {"path": path, "markdown": body}
        if action not in {"approve", "revise"}:
            raise ValueError("choose list, read, approve, or revise")
        previous = reads.get(original)
        if previous is None or previous[0] != path:
            raise ValueError("read this version with review_context before approving it")
        if action == "revise":
            if replacement is None or not replacement.strip() or len(replacement) > PAGE_CHARS:
                raise ValueError("a revised page must be non-empty and fit the normal page budget")
        approved[original] = (path, previous[1], replacement if action == "revise" else None)
        return {"path": path, "pending_validation": True}

    def apply_local(mapping: Mapping[str, str], scope_paths: Sequence[str]) -> set[str]:
        """Use a private scratch candidate so a rejected regroup keeps normal output."""
        nonlocal review_catalog
        from contextlib import suppress
        from tempfile import mkdtemp

        from . import context_pipeline as pipeline

        relative, _ = scope(scope_paths)
        roots = [context / relative]
        pipeline._preflight_agent_recluster_mapping(context, mapping, roots)
        preflight_local_moves(context, mapping, [relative])
        original = original_paths.get((PurePosixPath(relative) / "description.md").as_posix())
        directory_key = relative_parent(original) if original is not None else relative
        before_children = len(direct_children(roots[0]))
        before_pages = pipeline._directory_ordinary_markdown_count(roots[0])
        budget_available = len(extra_directories | {directory_key}) <= EXTRA_DIRECTORIES
        if not budget_available and before_children <= max_children and before_pages <= max_pages:
            raise ValueError("the extra directory budget for this collection is exhausted")
        expanded = pipeline._expand_agent_recluster_mapping(context, mapping)
        if not expanded:
            return set()

        folder = Path(mkdtemp(prefix="pcs-local-recluster-", dir=context.parent.parent))
        original_tree = folder / "before"
        staged = folder / "candidate"
        preserve_backup = False
        try:
            pipeline._copy_tree(context, staged)
            mapping_from_before: dict[str, str] = {}
            changed = pipeline._apply_context_reclustering(
                staged, source_root=source_root, mapping=expanded,
                rebuild_roots=[staged / relative], relocations=mapping_from_before,
            )
            after_children = len(direct_children(staged / relative))
            after_pages = pipeline._directory_ordinary_markdown_count(staged / relative)
            required = (
                before_children > max_children and after_children < before_children
                or before_pages > max_pages and after_pages < before_pages
            )
            if not required and not budget_available:
                raise ValueError("the extra directory budget for this collection is exhausted")
            # Validate the optional regroup before swapping it into the real
            # candidate. A rejected optional operation leaves the primary
            # collection and its earlier tool results exactly as they were.
            pipeline._validate_agent_candidate(
                staged, baseline=pipeline._snapshot_managed_files(context),
                changed_paths=changed, baseline_root=context,
                final_context_root=final_context, source_root=source_root,
                alias_targets=alias_targets,
                baseline_path_by_identity=pipeline._context_page_paths_by_identity(context),
                max_pages_per_directory=max_pages,
                max_subdirectories_per_directory=max_children,
                relocations=mapping_from_before,
            )
            pipeline._validate_reference_graph(
                staged, final_context_root=final_context, source_root=source_root,
                alias_targets=alias_targets, repairable=True, changed_paths=changed,
                baseline_root=context, integrity_only=True,
            )

            pipeline._replace_path(context, original_tree)
            try:
                pipeline._replace_path(staged, context)
            except BaseException:
                preserve_backup = True
                pipeline._replace_path(original_tree, context)
                preserve_backup = False
                raise

            pipeline._record_context_relocations(relocations, mapping_from_before)
            if not required:
                extra_directories.add(directory_key)
            review_catalog = None
            full_scopes_checked.discard(relative)
            return changed
        finally:
            if not preserve_backup:
                # Cleanup is maintenance; it cannot invalidate an applied
                # regroup or leave its relocation evidence out of sync.
                with suppress(OSError):
                    pipeline._remove_tree_entry(folder)
    def apply_reviews() -> dict[str, str]:
        """Return eligible version fingerprints; drop rejected edits, not new sources."""
        from . import context_pipeline as pipeline
        from .context_levels import _fingerprint
        from openjiuwen.core.common.exception.errors import BaseError

        if not approved:
            return {}
        try:
            eligible = _reviewable()
        except (BaseError, OSError, UnicodeError):
            return {}
        accepted: dict[str, str] = {}
        originals = {}
        expected_sources = {}
        revisions = {}
        for original, (relative, before, replacement) in approved.items():
            if eligible.get(relative) != original:
                continue
            path = context / relative
            try:
                pipeline._assert_path_chain_no_symlinks(path)
                if pipeline._extended_path(path).read_bytes() != before:
                    continue
                if replacement is not None:
                    previous = before.decode("utf-8")
                    if (
                        pipeline._top_level_heading_count(replacement) != 1
                        or pipeline._MANAGED_SOURCE_MARKER.findall(previous)
                        != pipeline._MANAGED_SOURCE_MARKER.findall(replacement)
                        or pipeline._markdown_heading(previous, fallback="")
                        != pipeline._markdown_heading(replacement, fallback="")
                    ):
                        continue
                    expected_sources[relative] = pipeline._source_ids_reachable_from_page(
                        context, final_context_root=final_context, source_root=source_root,
                        page_relative=relative, alias_targets=alias_targets,
                    )
                    originals[path] = before
                    revisions[path] = replacement.encode("utf-8")
                accepted[relative] = _fingerprint(context, relative, {})
            except (BaseError, OSError, UnicodeError):
                continue
        if not revisions:
            return accepted

        committed = False
        try:
            for path, body in revisions.items():
                pipeline._atomic_write(path, body)
            pipeline._validate_agent_pages(context, sorted(expected_sources))
            pipeline._validate_reference_graph(
                context, final_context_root=final_context, source_root=source_root,
                repairable=False, changed_paths=set(expected_sources),
            )
            for key, expected in expected_sources.items():
                after = pipeline._source_ids_reachable_from_page(
                    context, final_context_root=final_context, source_root=source_root,
                    page_relative=key, alias_targets=alias_targets,
                )
                if not expected <= after:
                    return {name: value for name, value in accepted.items() if name not in expected_sources}
            accepted.update({key: _fingerprint(context, key, {}) for key in expected_sources})
            committed = True
            return accepted
        except (BaseError, OSError, UnicodeError):
            return {key: value for key, value in accepted.items() if key not in expected_sources}
        finally:
            if not committed:
                for path, body in originals.items():
                    pipeline._atomic_write(path, body)


    return {
        "scope": scope,
        "record_full_scope_check": full_scopes_checked.add,
        "check_first_overflow": check_first_overflow,
        "apply_local": apply_local,
        "review": review,
        "apply_reviews": apply_reviews,
        "discard_reviews": approved.clear,
        "reset_attempt": reset_attempt,
        "snapshot_capacity_evidence": full_scopes_checked.copy,
        "restore_capacity_evidence": restore_capacity_evidence,
    }
