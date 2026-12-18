# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate one disposable PCS maintenance batch before any publication."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath

from ._workspace_io import (
    atomic_write, direct_subdirectory_count, extended_path, ordinary_page_count, path_exists, snapshot,
)
from .context_guidance import DESCRIPTION_CHARS, DESCRIPTION_TARGET, PAGE_CHARS, brief_page
from .context_levels import document_version
from .context_pipeline import description_prose, knowledge_candidate, retains_managed_sources, split_outline
from .source_markdown import markdown_protected_ranges

_SPACE = 300  # Leave room for the page title and rewritten links.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*(\w*)[^\n]*\n", re.MULTILINE)
_HEADING = re.compile(r"(?m)^ {0,3}#{1,6}\s+(?P<label>[^\n]+)")
_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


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
    root: Path, relative: str, original: str, *, max_parts: int, labels: list[object],
    link_section: Callable[[Path, str, str, str], tuple[str, str, str]],
) -> set[str]:
    base = PurePosixPath(relative)
    description = base.name.casefold() == "description.md"
    text = description_prose(original) if description else original
    title_match = _HEADING.match(text.lstrip())
    body = text.lstrip()[title_match.end():].lstrip("\n") if title_match is not None else text
    heading, body, source_markers = split_outline(text, body, base.stem)
    parts = content_parts(body)
    if not parts or len(parts) > max_parts:
        raise ValueError(f"cannot file all parts within a single folder: {relative}")
    folder = base.parent / ("maintained-description" if description else f"{base.stem}-资料")
    sequence = 1
    while path_exists(root / folder):
        sequence += 1
        folder = base.parent / ("maintained-description" if description else f"{base.stem}-资料")
        folder = folder.with_name(f"{folder.name}-{sequence}")
    created: set[str] = set()
    retained_headings: list[str] = [f"# {_title(heading)}", ""]
    retained_headings.extend(source_markers)
    summary = brief_page(text, "")
    if summary and summary != heading:
        retained_headings.extend(("", f"内容概要：{summary}"))
    retained_headings.extend(("", "原有内容按主题整理如下：", ""))
    for index, part in enumerate(parts):
        part_heading = _HEADING.search(part)
        preferred = labels[index] if index < len(labels) and isinstance(labels[index], str) else ""
        label = _title(preferred or (part_heading.group("label") if part_heading is not None else f"第 {index + 1} 部分"))
        child = (folder / f"part-{index + 1:02d}.md").as_posix()
        rewritten, to_origin, to_detail = link_section(root, part, relative, child)
        backlink = f"\n\n[返回原文导引]({to_origin})\n"
        atomic_write(root / child, (f"# {label}\n\n" + rewritten.rstrip() + backlink).encode("utf-8"))
        retained_headings.append(f"- [{label}]({to_detail})")
        created.add(child)
    index_body = "\n".join(retained_headings) + "\n"
    if len(index_body) > (DESCRIPTION_TARGET if description else PAGE_CHARS):
        raise ValueError(f"the original page cannot keep a bounded navigation entry: {relative}")
    atomic_write(root / relative, index_body.encode("utf-8"))
    return created


def _review_revision(path: str, before: str, after: object) -> str:
    """Only accept a rewrite that retains every source and original content block."""
    if not isinstance(after, str) or not after.strip() or len(after) > PAGE_CHARS:
        raise ValueError(f"review revision is not a bounded Markdown page: {path}")
    if not retains_managed_sources(before, after):
        raise ValueError(f"review revision changed the source identities: {path}")
    start = 0
    for block in (chunk.strip() for chunk in re.split(r"\n[ \t]*\n", before)):
        if block:
            start = after.find(block, start)
            if start < 0:
                raise ValueError(f"review revision would discard original information: {path}")
            start += len(block)
    return after


def apply_plan(
    *, candidate: Path, baseline: Path, live: Path, source_root: Path, directory: str,
    documents: Mapping[str, str], proposal: Mapping[str, object], suggested: Mapping[str, str],
    max_pages: int, max_children: int,
) -> dict:
    """Apply only Agent choices inside the selected directory and known documents."""
    if set(proposal) - {"use_groups", "documents"}:
        raise ValueError("unknown fields in the maintenance plan")
    actions = proposal.get("documents", {})
    use_groups = proposal.get("use_groups", False)
    if not isinstance(actions, dict) or set(actions) - set(documents) or not isinstance(use_groups, bool):
        raise ValueError("maintenance plan mentioned an unselected document")
    knowledge = knowledge_candidate(
        live, source_root, alias_targets={}, max_pages=max_pages, max_children=max_children,
    )
    relocation: dict[str, str] = {}
    if use_groups and suggested:
        knowledge["prepare_regroup"](baseline, suggested, directory)
        mapping = knowledge["expand_regroup"](baseline, suggested)
        moved = knowledge["stage_regroup"](candidate, directory, mapping, relocation)
        knowledge["validate_regroup"](candidate, baseline, moved, relocation)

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
            revision = _review_revision(relative, original, action.get("revision"))
            if relocation:
                revision = knowledge["rebase_revision"](baseline, revision, relative, current, relocation)
            if len(revision) > PAGE_CHARS:
                raise ValueError(f"the rebased revision exceeds the page budget: {relative}")
            atomic_write(candidate / current, revision.encode("utf-8"))
            reviewed.add(current)
        elif kind == "split" and long:
            labels = action.get("labels", [])
            if not isinstance(labels, list):
                raise ValueError(f"part labels must be a list: {relative}")
            before = extended_path(candidate / current).read_text(encoding="utf-8")
            expanded[current] = _split_page(
                candidate, current, before, max_parts=max_pages, labels=labels,
                link_section=knowledge["link_split_section"],
            )
            reviewed.add(current)
        else:
            raise ValueError(f"review action does not match the known issue: {relative}")
    if expanded:
        knowledge["rebuild_scope_navigation"](candidate, directory)
    old = snapshot(baseline)
    new = snapshot(candidate)
    changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    if changed:
        knowledge["validate_maintenance_edits"](candidate, baseline, changed, relocation)
    checked = reviewed | set().union(*expanded.values())
    for path in reviewed:
        origin = next((old_path for old_path, moved_path in relocation.items() if moved_path == path), path)
        before_sources = knowledge["reachable_sources"](baseline, origin)
        after_sources = knowledge["reachable_sources"](candidate, path)
        if not before_sources <= after_sources:
            raise ValueError(f"the new page cannot reach all previous sources: {origin}")
    exceptions = {
        document_version(candidate, path): True
        for path in set().union(*expanded.values())
        if is_long(path, extended_path(candidate / path).read_text(encoding="utf-8"))
    }
    capacity = {}
    for key, counter, upper in (
        ("pages", ordinary_page_count, max_pages),
        ("subdirectories", direct_subdirectory_count, max_children),
    ):
        before_count, after_count = counter(baseline / directory), counter(candidate / directory)
        if before_count != after_count or after_count > upper:
            capacity[key] = {"before": before_count, "after": after_count, "limit": upper}
    return {
        "capacity": capacity, "baseline": old, "changed": changed, "moved": relocation, "reviewed": checked,
        "skipped": untouched, "exceptions": exceptions,
    }
