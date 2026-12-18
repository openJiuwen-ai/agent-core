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

from openjiuwen.core.common.exception.errors import BaseError

from ._workspace_io import (
    assert_plain_path, atomic_write, changed_markdown_paths, copy_tree, direct_subdirectory_count,
    extended_path, is_program_description, ordinary_page_count, ordinary_pages, path_is_dir, path_is_file,
    record_relocations, remove_tree_entry, replace_path,
)
from .context_guidance import PAGE_CHARS
from .context_levels import document_version
from .path_safety import is_link_or_reparse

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
        if direct_subdirectory_count(directory):
            raise ValueError("local organization cannot merge a leaf with child directories")
        if any(mapping.get(page.relative_to(root).as_posix()) is None for page in ordinary_pages(directory)):
            raise ValueError("local organization must move every ordinary page when merging a leaf")
        if child.parent != target.parent:
            raise ValueError("a local leaf merge must target a sibling")
    return matched


# A run-local bundle of operations rather than another production service or
# serialized class. Its scratch state is captured below and never persisted.
CollectionPolicy = Mapping[str, Callable[..., Any]]
_Review = tuple[str, bytes, str | None]


def direct_children(directory: Path) -> set[str]:
    if not path_is_dir(directory) or is_link_or_reparse(directory):
        return set()
    return {
        child.name for child in extended_path(directory).iterdir()
        if path_is_dir(directory / child.name) and not is_link_or_reparse(directory / child.name)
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
    from .context_pipeline import collection_review_preserves_outline, knowledge_candidate

    knowledge = knowledge_candidate(final_context, source_root, alias_targets=alias_targets,
                                    max_pages=max_pages, max_children=max_children)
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

    def _collected_directories() -> set[str]:
        changed_paths = changed_markdown_paths(context, start)
        return {relative_parent(path) for path in knowledge["collected_output"](context, changed_paths, source_ids)}

    def scope(scope_paths: Sequence[str]) -> tuple[str, bool]:
        if len(scope_paths) != 1:
            raise ValueError("collection organization takes one explicit local directory at a time")
        scope = knowledge["local_scope"](context, scope_paths[0])
        relative = scope.relative_to(context).as_posix()
        touched = _collected_directories()
        crowded = (
            len(direct_children(scope)) >= max_children
            or ordinary_page_count(scope) >= max_pages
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
                if len(tail) > 1 and tail[0] in needed and path_is_file(baseline / original):
                    return False
        collected = set()
        for child in needed:
            paths = {page.relative_to(root).as_posix() for page in ordinary_pages(directory / child)}
            if knowledge["collected_output"](root, paths, source_ids):
                collected.add(child)
        return first_overflow_permitted(
            directory=relative, checked_scopes=full_scopes_checked, limit=limit,
            before=old, after=new, collected_children=collected,
        )

    def _reviewable() -> dict[str, str]:
        affected = _collected_directories()
        originals: dict[str, str] = {}
        ambiguous = set()
        for starting_path in start:
            original = original_paths.get(starting_path, starting_path)
            final = relocations.get(original, relocations.get(starting_path, starting_path))
            if is_program_description(final) or relative_parent(final) not in affected:
                continue
            if final in originals and originals[final] != original:
                ambiguous.add(final)
            originals[final] = original
        candidates = {}
        for relative, original in originals.items():
            if relative in ambiguous or levels.get(original) not in _LOW_LEVELS:
                continue
            if path_is_file(context / relative):
                candidates[relative] = original
        return candidates

    def review(action: str, path: str | None, replacement: str | None) -> Mapping[str, object]:
        nonlocal review_catalog
        if review_catalog is None:
            review_catalog = _reviewable()
        reviewable = review_catalog
        if action == "list":
            populations: dict[str, int] = {}
            due = [(relative, original) for relative, original in reviewable.items()
                   if original not in approved]
            related = knowledge["collected_output"](context, set(reviewable), source_ids)

            def priority(item: tuple[str, str]) -> tuple[int, int, str]:
                relative, original = item
                parent = relative_parent(relative)
                if parent not in populations:
                    populations[parent] = ordinary_page_count(context / parent)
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
            directory = relative_parent(original)
            if len(extra_directories | {directory}) > EXTRA_DIRECTORIES:
                raise ValueError("the extra directory budget for this collection is exhausted")
            if len(documents | {original}) > EXTRA_DOCUMENTS:
                raise ValueError("the extra document budget for this collection is exhausted")
            physical = context / path
            assert_plain_path(physical)
            with extended_path(physical).open("r", encoding="utf-8", newline="") as stream:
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

        relative, _ = scope(scope_paths)
        roots = [context / relative]
        knowledge["prepare_regroup"](context, mapping, relative)
        original = original_paths.get((PurePosixPath(relative) / "description.md").as_posix())
        directory_key = relative_parent(original) if original is not None else relative
        before_children = len(direct_children(roots[0]))
        before_pages = ordinary_page_count(roots[0])
        budget_available = len(extra_directories | {directory_key}) <= EXTRA_DIRECTORIES
        if not budget_available and before_children <= max_children and before_pages <= max_pages:
            raise ValueError("the extra directory budget for this collection is exhausted")
        expanded = knowledge["expand_regroup"](context, mapping)
        if not expanded:
            return set()

        folder = Path(mkdtemp(prefix="pcs-local-recluster-", dir=context.parent.parent))
        original_tree = folder / "before"
        staged = folder / "candidate"
        preserve_backup = False
        try:
            copy_tree(context, staged)
            mapping_from_before: dict[str, str] = {}
            changed = knowledge["stage_regroup"](staged, relative, expanded, mapping_from_before)
            after_children = len(direct_children(staged / relative))
            after_pages = ordinary_page_count(staged / relative)
            required = (
                before_children > max_children and after_children < before_children
                or before_pages > max_pages and after_pages < before_pages
            )
            if not required and not budget_available:
                raise ValueError("the extra directory budget for this collection is exhausted")
            # Validate the optional regroup before swapping it into the real
            # candidate. A rejected optional operation leaves the primary
            # collection and its earlier tool results exactly as they were.
            knowledge["validate_regroup"](staged, context, changed, mapping_from_before)
            knowledge["validate_regroup_links"](staged, context, changed)

            replace_path(context, original_tree)
            try:
                replace_path(staged, context)
            except BaseException:
                preserve_backup = True
                replace_path(original_tree, context)
                preserve_backup = False
                raise

            record_relocations(relocations, mapping_from_before)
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
                    remove_tree_entry(folder)

    def apply_reviews() -> dict[str, str]:
        """Return eligible version fingerprints; drop rejected edits, not new sources."""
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
                assert_plain_path(path)
                if extended_path(path).read_bytes() != before:
                    continue
                if replacement is not None:
                    previous = before.decode("utf-8")
                    if not collection_review_preserves_outline(previous, replacement):
                        continue
                    expected_sources[relative] = knowledge["reachable_sources"](context, relative)
                    originals[path] = before
                    revisions[path] = replacement.encode("utf-8")
                accepted[relative] = document_version(context, relative)
            except (BaseError, OSError, UnicodeError):
                continue
        if not revisions:
            return accepted

        committed = False
        try:
            for path, body in revisions.items():
                atomic_write(path, body)
            if not knowledge["validate_review_revisions"](context, expected_sources):
                return {name: value for name, value in accepted.items() if name not in expected_sources}
            accepted.update({key: document_version(context, key) for key in expected_sources})
            committed = True
            return accepted
        except (BaseError, OSError, UnicodeError):
            return {key: value for key, value in accepted.items() if key not in expected_sources}
        finally:
            if not committed:
                for path, body in originals.items():
                    atomic_write(path, body)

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
