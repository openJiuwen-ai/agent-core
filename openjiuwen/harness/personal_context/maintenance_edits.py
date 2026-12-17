# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate one disposable PCS maintenance batch before any publication."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from . import context_levels
from .context_guidance import DESCRIPTION_CHARS, DESCRIPTION_TARGET, PAGE_CHARS, _brief
from .source_markdown import markdown_protected_ranges

_SPACE = 300  # Leave room for the page title and rewritten links.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*(\w*)[^\n]*\n", re.MULTILINE)
_HEADING = re.compile(r"(?m)^ {0,3}#{1,6}\s+(?P<label>[^\n]+)")
_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


def description_prose(markdown: str) -> str:
    """Retain user prose separately from the program-owned navigation."""
    from . import context_pipeline as pipeline
    from .context_guidance import _END, _START

    for start, end in (
        (pipeline._DIRECTORY_OVERVIEW_START, pipeline._DIRECTORY_OVERVIEW_END),
        (pipeline._ROOT_NAVIGATION_START, pipeline._ROOT_NAVIGATION_END),
        (_START, _END),
    ):
        bounds = pipeline._managed_block_bounds(markdown, start=start, end=end)
        if bounds is not None:
            start_index, end_index = bounds
            markdown = markdown[:start_index] + markdown[end_index:]
    return markdown


def is_long(path: str, markdown: str) -> bool:
    if PurePosixPath(path).name.casefold() == "description.md":
        return len(description_prose(markdown)) > DESCRIPTION_CHARS
    return len(markdown) > PAGE_CHARS


def _block_starts(markdown: str) -> list[int]:
    """Find semantic cuts without crossing fences, code, comments or paragraphs."""
    protected = iter(markdown_protected_ranges(markdown))
    current = next(protected, None)
    cuts = [0]
    for match in re.finditer(r"(?m)^[ \t]*\n|^ {0,3}#{1,6}[ \t]+", markdown):
        offset = match.start()
        while current is not None and current[1] <= offset:
            current = next(protected, None)
        if current is not None and current[0] <= offset < current[1]:
            continue
        cut = match.end() if match.group().endswith("\n") else offset
        if cut and cut != cuts[-1]:
            cuts.append(cut)
    cuts.append(len(markdown))
    return cuts


def _pack(values: list[str], *, limit: int) -> list[str]:
    groups: list[str] = []
    current = ""
    for value in values:
        if current and len(current) + len(value) > limit:
            groups.append(current)
            current = ""
        current += value
    if current:
        groups.append(current)
    return groups


def _split_table(block: str, limit: int) -> list[str]:
    rows = block.strip("\n").splitlines(keepends=True)
    if len(rows) < 3 or "|" not in rows[0] or not _SEPARATOR.fullmatch(rows[1].strip()):
        return []
    # A blank row or a paragraph continuation is not a standalone Markdown table.
    if not all("|" in row and row.strip() for row in rows[2:]):
        return []
    header = "".join(rows[:2])
    if len(header) >= limit:
        return []
    return [header + part for part in _pack(rows[2:], limit=limit - len(header))]


def _split_python(block: str, limit: int) -> list[str]:
    body = block.strip("\n")
    match = _FENCE.match(body)
    if match is None or match.group(2).casefold() not in {"python", "py"}:
        return []
    lines = body[match.end():].splitlines(keepends=True)
    fence = match.group(1)
    if not lines or not re.fullmatch(r"[ \t]*" + re.escape(fence[0]) + "{%d,}[ \t]*" % len(fence), lines[-1]):
        return []
    code = "".join(lines[:-1])
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return []
    starts = [0]
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = min([node.lineno, *(deco.lineno for deco in node.decorator_list)]) - 1
            if first > starts[-1]:
                starts.append(first)
    if len(starts) <= 1:
        return []
    starts.append(len(lines) - 1)
    units = ["".join(lines[a:b]) for a, b in zip(starts[:-1], starts[1:], strict=True)]
    return [
        f"{match.group(0)}{part.rstrip(chr(10))}\n{fence}\n"
        for part in _pack(units, limit=max(1, limit - match.end() - len(fence) - 2))
    ]


def content_parts(markdown: str) -> list[str]:
    limit = PAGE_CHARS - _SPACE
    cuts = _block_starts(markdown)
    blocks = []
    heading = ""
    for start, end in zip(cuts[:-1], cuts[1:], strict=True):
        chunk = markdown[start:end]
        if not chunk.strip():
            heading += chunk
        elif _HEADING.fullmatch(chunk.strip()):
            heading += chunk
        else:
            blocks.append(heading + chunk)
            heading = ""
    if heading.strip():
        blocks.append(heading)
    parts = []
    for block in blocks:
        if len(block) > limit:
            # Titles may precede a fenced block or table. Split the structured
            # content itself while carrying its title into the first part.
            prefix_match = re.match(r"(?m)\A(?: {0,3}#{1,6}[ \t]+[^\n]+\n+(?:[ \t]*\n)*)+", block)
            before = prefix_match.group() if prefix_match is not None else ""
            remainder = block[len(before):]
            allowance = max(1, limit - len(before))
            units = _split_table(remainder, allowance) or _split_python(remainder, allowance)
            if units:
                units[0] = before + units[0]
                parts.extend(part.rstrip("\n") + "\n\n" for part in units)
                continue
        parts.append(block)
    return _pack(parts, limit=limit)


def _title(value: str) -> str:
    return re.sub(r"[\r\n\[\]<>#`]", " ", value).strip()[:110] or "详细内容"


def _split_page(
    root: Path, source_root: Path, relative: str, original: str, *,
    max_parts: int, labels: list[object],
) -> set[str]:
    from . import context_pipeline as pipeline

    base = PurePosixPath(relative)
    description = base.name.casefold() == "description.md"
    text = description_prose(original) if description else original
    heading = pipeline._markdown_heading(text, fallback=base.stem)
    title_match = _HEADING.match(text.lstrip())
    body = text.lstrip()[title_match.end():].lstrip("\n") if title_match is not None else text
    view = pipeline._managed_structure_view(body)
    markers = pipeline._MANAGED_SOURCE_MARKER.finditer(view)
    for match in reversed(list(markers)):
        body = body[:match.start()] + body[match.end():]
    parts = content_parts(body)
    if not parts or len(parts) > max_parts:
        raise ValueError(f"cannot file all parts within a single folder: {relative}")
    folder = base.parent / ("maintained-description" if description else f"{base.stem}-资料")
    sequence = 1
    while pipeline._path_exists(root / folder):
        sequence += 1
        folder = base.parent / ("maintained-description" if description else f"{base.stem}-资料")
        folder = folder.with_name(f"{folder.name}-{sequence}")
    created: set[str] = set()
    retained_headings: list[str] = [f"# {_title(heading)}", ""]
    retained_headings.extend(pipeline._managed_source_comment(source) for source in pipeline._managed_source_ids(text))
    summary = _brief(text, "")
    if summary and summary != heading:
        retained_headings.extend(("", f"内容概要：{summary}"))
    retained_headings.extend(("", "原有内容按主题整理如下：", ""))
    for index, part in enumerate(parts):
        part_heading = _HEADING.search(part)
        preferred = labels[index] if index < len(labels) and isinstance(labels[index], str) else ""
        label = _title(preferred or (part_heading.group("label") if part_heading is not None else f"第 {index + 1} 部分"))
        child = (folder / f"part-{index + 1:02d}.md").as_posix()
        rewritten = pipeline._rewrite_context_markdown_links(
            part, context_root=root, source_root=source_root,
            old_page_relative=relative, new_page_relative=child, mapping={},
        )
        # Preserve Markdown structure and every body byte apart from rebased links.
        if pipeline._top_level_heading_count(rewritten):
            raise ValueError(f"the document has headings that cannot be safely split: {relative}")
        to_origin = pipeline._relative_markdown_target(root / relative, from_directory=(root / child).parent)
        backlink = f"\n\n[返回原文导引]({to_origin})\n"
        pipeline._atomic_write(root / child, (f"# {label}\n\n" + rewritten.rstrip() + backlink).encode("utf-8"))
        to_detail = pipeline._relative_markdown_target(root / child, from_directory=(root / relative).parent)
        retained_headings.append(f"- [{label}]({to_detail})")
        created.add(child)
    index_body = "\n".join(retained_headings) + "\n"
    if len(index_body) > (DESCRIPTION_TARGET if description else PAGE_CHARS):
        raise ValueError(f"the original page cannot keep a bounded navigation entry: {relative}")
    pipeline._atomic_write(root / relative, index_body.encode("utf-8"))
    return created


def _review_replacement(root: Path, path: str, before: str, after: object) -> None:
    """Only accept a rewrite that retains every source and original content block."""
    from . import context_pipeline as pipeline

    if not isinstance(after, str) or not after.strip() or len(after) > PAGE_CHARS:
        raise ValueError(f"review revision is not a bounded Markdown page: {path}")
    if pipeline._managed_source_ids(before) != pipeline._managed_source_ids(after):
        raise ValueError(f"review revision changed the source identities: {path}")
    start = 0
    for block in (chunk.strip() for chunk in re.split(r"\n[ \t]*\n", before)):
        if block:
            start = after.find(block, start)
            if start < 0:
                raise ValueError(f"review revision would discard original information: {path}")
            start += len(block)
    pipeline._atomic_write(root / path, after.encode("utf-8"))


def apply_plan(
    *, candidate: Path, baseline: Path, live: Path, source_root: Path, directory: str,
    documents: Mapping[str, str], proposal: Mapping[str, object], suggested: Mapping[str, str],
    max_pages: int, max_children: int,
) -> dict:
    """Apply only Agent choices inside the selected directory and known documents."""
    from . import context_pipeline as pipeline
    from .collection_governance import preflight_local_moves

    if set(proposal) - {"use_groups", "documents"}:
        raise ValueError("unknown fields in the maintenance plan")
    actions = proposal.get("documents", {})
    use_groups = proposal.get("use_groups", False)
    if not isinstance(actions, dict) or set(actions) - set(documents) or not isinstance(use_groups, bool):
        raise ValueError("maintenance plan mentioned an unselected document")
    relocation: dict[str, str] = {}
    moved = set()
    if use_groups and suggested:
        scopes = [directory]
        pipeline._preflight_agent_recluster_mapping(baseline, suggested, [baseline / directory])
        preflight_local_moves(baseline, suggested, scopes)
        mapping = pipeline._expand_agent_recluster_mapping(baseline, suggested)
        moved = pipeline._apply_context_reclustering(
            candidate, source_root=source_root, mapping=mapping,
            rebuild_roots=[candidate / directory], relocations=relocation,
        )
        pipeline._validate_agent_candidate(
            candidate, baseline=pipeline._snapshot_managed_files(baseline), changed_paths=moved,
            baseline_root=baseline, final_context_root=live, source_root=source_root, alias_targets={},
            baseline_path_by_identity=pipeline._context_page_paths_by_identity(baseline),
            max_pages_per_directory=max_pages, max_subdirectories_per_directory=max_children, relocations=relocation,
        )

    reviewed, expanded, untouched = set(), {}, []
    for relative, original in documents.items():
        action = actions.get(relative, {})
        if not isinstance(action, dict) or set(action) - {"action", "revision", "labels"}:
            raise ValueError(f"invalid review action: {relative}")
        current = relocation.get(relative, relative)
        kind = action.get("action", "skip")
        if kind == "skip":
            untouched.append(relative)
            continue
        long = is_long(relative, original)
        if kind == "approve" and not long:
            reviewed.add(current)
        elif kind == "revise" and not long and PurePosixPath(current).name != "description.md":
            before = pipeline._extended_path(candidate / current).read_text(encoding="utf-8")
            _review_replacement(candidate, current, before, action.get("revision"))
            reviewed.add(current)
        elif kind == "split" and long:
            labels = action.get("labels", [])
            if not isinstance(labels, list):
                raise ValueError(f"part labels must be a list: {relative}")
            before = pipeline._extended_path(candidate / current).read_text(encoding="utf-8")
            expanded[current] = _split_page(
                candidate, source_root, current, before, max_parts=max_pages, labels=labels,
            )
            reviewed.add(current)
        else:
            raise ValueError(f"review action does not match the known issue: {relative}")
    if expanded:
        pipeline._render_context_navigation(
            candidate, affected_directories={candidate / directory}, rebuild_roots=[candidate / directory],
            prune_empty=False,
        )
    old = pipeline._snapshot_managed_files(baseline)
    new = pipeline._snapshot_managed_files(candidate)
    changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    if changed:
        pipeline._validate_candidate(
            candidate, final_context_root=live, source_root=source_root,
            max_pages_per_directory=max_pages, max_subdirectories_per_directory=max_children,
            changed_paths=changed, relocations=relocation, capacity_baseline_root=baseline,
        )
        pipeline._validate_reference_graph(
            candidate, final_context_root=live, source_root=source_root, repairable=False,
            changed_paths=changed, baseline_root=baseline,
        )
    checked = reviewed | set().union(*expanded.values())
    for path in reviewed:
        origin = next((old_path for old_path, moved_path in relocation.items() if moved_path == path), path)
        before_sources = pipeline._source_ids_reachable_from_page(
            baseline, final_context_root=live, source_root=source_root, page_relative=origin, alias_targets=None,
        )
        after_sources = pipeline._source_ids_reachable_from_page(
            candidate, final_context_root=live, source_root=source_root, page_relative=path, alias_targets=None,
        )
        if not before_sources <= after_sources:
            raise ValueError(f"the new page cannot reach all previous sources: {origin}")
    exceptions = {
        context_levels._fingerprint(candidate, path, {}): True
        for path in set().union(*expanded.values())
        if is_long(path, pipeline._extended_path(candidate / path).read_text(encoding="utf-8"))
    }
    capacity = {}
    for key, counter, upper in (
        ("pages", pipeline._directory_ordinary_markdown_count, max_pages),
        ("subdirectories", pipeline._directory_direct_subdirectory_count, max_children),
    ):
        before_count, after_count = counter(baseline / directory), counter(candidate / directory)
        if before_count != after_count or after_count > upper:
            capacity[key] = {"before": before_count, "after": after_count, "limit": upper}
    return {
        "capacity": capacity, "baseline": old, "changed": changed, "moved": relocation, "reviewed": checked,
        "skipped": untouched, "exceptions": exceptions,
    }
