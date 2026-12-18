# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded, source-backed entry guidance shared by all organization profiles."""

from __future__ import annotations

import hashlib
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable
from urllib.parse import quote, unquote, urlsplit

from filelock import FileLock

from openjiuwen.core.common.logging import logger
from openjiuwen.harness.personal_context.source_metadata import normalize_source_locator

PAGE_CHARS = 16384
DESCRIPTION_CHARS = 4096
DESCRIPTION_TARGET = 2048
_START = "<!-- personal-context:guidance:start -->"
_END = "<!-- personal-context:guidance:end -->"


def _source_target(target: Path, root: Path) -> str | None:
    if (target.parent == root.parent / "source-meta" and target.suffix == ".md"
            and re.fullmatch(r"src_[0-9a-f]{32}", target.stem)):
        return target.stem
    return None


def prune_guidance(markdown: str, directory: Path, root: Path) -> str:
    """Discard generated rows whose pages were deleted, never restore their bodies."""
    from .context_pipeline import _managed_block_bounds, _MARKDOWN_LINK_TOKEN, _split_markdown_destination

    bounds = _managed_block_bounds(markdown, start=_START, end=_END)
    if bounds is None:
        return markdown
    rows = []
    for line in markdown[bounds[0]:bounds[1]].splitlines():
        valid = True
        for match in _MARKDOWN_LINK_TOKEN.finditer(line):
            split = _split_markdown_destination(match.group(1))
            if split is None:
                valid = False
                break
            parsed = urlsplit(split[0])
            target = Path(os.path.abspath(directory / unquote(parsed.path)))
            # Source-metadata locators are rebased to the formal tree during
            # validation. They are not body paths retired by capacity cleanup.
            if _source_target(target, root) and not parsed.scheme and not parsed.netloc:
                continue
            if parsed.scheme or not target.is_relative_to(root) or not target.is_file():
                valid = False
                break
        if valid:
            rows.append(line)
    return markdown[:bounds[0]] + "\n".join(rows) + markdown[bounds[1]:]


def _excerpt(text: str, budget: int) -> str:
    """Prefer whole lines and close a retained fence inside the same budget."""
    if len(text) <= budget:
        return text
    prefix = text[:max(0, budget - 16)]
    boundary = prefix.rfind("\n")
    if boundary >= len(prefix) // 2:
        prefix = prefix[:boundary]
    else:
        prefix = re.sub(r"\[[^\]\n]*(?:\]\([^\n]*)?$", "", prefix)
    opened = None
    for fence in re.findall(r"(?m)^ {0,3}(`{3,}|~{3,})", prefix):
        if opened is None:
            opened = fence
        elif fence[0] == opened[0] and len(fence) >= len(opened):
            opened = None
    if opened is not None and len(prefix) + len(opened) + 1 > budget:
        prefix = prefix[:prefix.rfind(opened)].rstrip()
        opened = None
    return prefix.rstrip() + ("\n" + opened if opened else "")


def _source_notice(original_ref: str) -> str:
    locator = normalize_source_locator(original_ref) if original_ref else ""
    if PureWindowsPath(locator).is_absolute():
        locator = PureWindowsPath(locator).as_uri()
    elif PurePosixPath(locator).is_absolute():
        locator = PurePosixPath(locator).as_uri()
    address = quote(locator, safe=":/\\?#=&%+@._~-", encoding="utf-8")
    source = f"[读取原始资料](<{address}>)" if address else "原始资料位置尚未提供"
    return f"> 本页内容已截断，需要后续内容时请访问原始资料。\n\n{source}\n\n"


def source_page(title: str, marker: str, summary: str, markdown: str, original_ref: str,
                *, source_metadata: Path | None = None) -> str:
    """Bound new Rules/Balanced pages without truncating their source inputs."""
    full = f"# {title}\n\n{marker}\n\n## 摘要\n\n{summary}\n\n## 正文\n\n{markdown}\n"
    if len(full) <= PAGE_CHARS:
        return full
    if source_metadata is not None:
        from .source_metadata import read_source_metadata

        original_ref = str(read_source_metadata(source_metadata)["locator"])
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    header = (
        f"# {_excerpt(title, 256)}\n\n{marker}\n"
        f"<!-- personal-context-original-hash: {digest} -->\n\n"
        f"{_source_notice(original_ref)}"
        f"## 摘要\n\n{_excerpt(summary, 1024)}\n\n## 正文\n\n"
    )
    # Never shorten the locator into a broken source entry.
    if len(header) >= PAGE_CHARS:
        logger.warning("PersonalContext page budget deferred because its source entry exceeds the budget")
        return full
    return header + _excerpt(markdown, PAGE_CHARS - len(header) - 1) + "\n"


def bound_generated_pages(root: Path, changed_paths: set[str], documents: dict[str, dict],
                          *, source_root: Path) -> set[str]:
    """Include resolved source/related links in the budget of newly generated pages."""
    from .context_pipeline import (
        _SOURCE_LINKS_START, _SOURCE_LINKS_END, _RELATED_START, _RELATED_END,
        _TOPIC_LINKS_START, _TOPIC_LINKS_END, _managed_block_bounds, _managed_source_ids, _atomic_write,
    )

    changed = set()
    for relative in changed_paths:
        page = root / relative
        if page.name == "description.md" or page.suffix.casefold() != ".md" or not page.is_file():
            continue
        if page.stat().st_size <= PAGE_CHARS:
            continue
        text = page.read_text(encoding="utf-8")
        sources = _managed_source_ids(text)
        if len(text) <= PAGE_CHARS or len(sources) != 1 or sources[0] not in documents:
            continue
        body_heading = re.search(r"(?m)^## 正文\s*\n", text)
        if body_heading is None:
            continue
        header, body = text[:body_heading.end()], text[body_heading.end():]
        footer = []
        for start, end in ((_SOURCE_LINKS_START, _SOURCE_LINKS_END), (_RELATED_START, _RELATED_END),
                           (_TOPIC_LINKS_START, _TOPIC_LINKS_END)):
            bounds = _managed_block_bounds(body, start=start, end=end)
            if bounds:
                footer.append(body[bounds[0]:bounds[1]].strip())
                body = body[:bounds[0]] + body[bounds[1]:]
        document = documents[sources[0]]
        if "personal-context-original-hash:" not in header:
            from .source_metadata import read_source_metadata

            original_ref = str(read_source_metadata(source_root / f"{sources[0]}.md")["locator"])
            digest = hashlib.sha256(str(document.get("markdown", "")).encode("utf-8")).hexdigest()
            title, _, rest = header.partition("\n")
            header = (title + "\n\n" + _source_notice(original_ref) +
                      f"<!-- personal-context-original-hash: {digest} -->\n" + rest)
        suffix = "\n\n" + "\n\n".join(footer) + "\n"
        if len(header) + len(suffix) >= PAGE_CHARS:
            logger.warning("PersonalContext page budget deferred because its source links exceed the budget")
            continue
        updated = header + _excerpt(body, PAGE_CHARS - len(header) - len(suffix)) + suffix
        _atomic_write(page, updated.encode("utf-8"))
        changed.add(relative)
    return changed


def _without_blocks(text: str, blocks: tuple) -> str:
    from .context_pipeline import _managed_block_bounds

    for start, end in blocks:
        bounds = _managed_block_bounds(text, start=start, end=end)
        if bounds:
            text = text[:bounds[0]] + text[bounds[1]:]
    return text.strip()


def brief_page(text: str, fallback: str) -> str:
    """Select a short overview from existing prose without making new claims."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    summary = re.search(r"(?s)## 摘要\s*\n(.+?)(?:\n## |$)", text)
    body = summary.group(1) if summary else text
    lines = [line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#")]
    brief = next((line for line in lines if not line.startswith(("- [", "[", ">"))), fallback)
    brief = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", brief)
    return re.sub(r"[\[\]<>]", "", brief)[:60]


def _usage(home: Path) -> dict:
    from .context_usage import _load_usage

    try:
        return _load_usage(home)["pages"]
    except Exception as exc:
        logger.warning("PersonalContext guidance usage unavailable (%s)", type(exc).__name__)
        return {}


def _visit_count(record: dict, today: date | None = None) -> int:
    today = today or datetime.now(timezone.utc).astimezone().date()
    cutoff = (today - timedelta(days=29)).isoformat()
    visits = record.get("visits", {})
    if not isinstance(visits, dict):
        return 0
    return sum(len({key for key in ids if isinstance(key, str)}) for day, ids in visits.items()
               if isinstance(day, str) and cutoff <= day <= today.isoformat() and isinstance(ids, list))


def recent_visits(home: Path) -> Callable[[str], int]:
    """Read one usage snapshot and score paths as they are visited."""
    records = _usage(home)
    return lambda relative: _visit_count(records.get(relative, {}))


def guidance_marker_pair() -> tuple[str, str]:
    """Identify just the program-owned navigation block in a description."""
    return _START, _END


def _entry(root: Path, page: Path, records: dict) -> dict:
    from .context_pipeline import _managed_source_ids, _markdown_heading
    from .context_usage import _fingerprint
    from .path_safety import assert_existing_chain_is_plain
    from .source_markdown import markdown_reference_text

    if not Path(os.path.abspath(page)).is_relative_to(root):
        raise ValueError("guidance evidence escaped Context")
    assert_existing_chain_is_plain(page, stop=root)
    text = page.read_text(encoding="utf-8")
    relative = page.relative_to(root).as_posix()
    record = records.get(relative, {})
    fingerprint = _fingerprint(root, relative, {}, markdown=text)
    valid = record.get("fingerprint") == fingerprint
    markers = _managed_source_ids(text)
    if not markers:
        markers = re.findall(r"(?:source-meta/|\[\[ref:)(src_[0-9a-f]{32})", markdown_reference_text(text))
    return {
        "path": page, "relative": relative, "title": _markdown_heading(text, fallback=page.stem),
        "brief": brief_page(text, page.stem), "sources": tuple(dict.fromkeys(markers)) or (relative,),
        "fingerprint": fingerprint,
        "legacy": "<!-- personal-context:legacy-description -->" in text,
        "updated": record["updated_at"] if valid else page.stat().st_mtime,
        "reads": _visit_count(record) if valid else 0,
        "last_read": (record.get("last_read_at") or 0) if valid else 0,
    }


def _row(entry: dict, directory: Path, *, details: bool = False) -> str:
    from .context_pipeline import _markdown_label, _markdown_link_target

    relative = Path(os.path.relpath(entry["path"], directory)).as_posix()
    link = f"[{_markdown_label(entry['title'][:48])}]({_markdown_link_target(relative)})"
    if not details:
        return f"- {link}"
    detail = (" 来源已更新，需核对原文。" if entry.get("source_changed") else f" 可查阅{entry['brief']}")
    return f"- {link}{detail}"


def _rows(entries: list[dict], directory: Path, budget: int, *, details: bool = False) -> str:
    chosen = []
    for entry in entries:
        row = _row(entry, directory, details=details)
        if len("\n".join([*chosen, row])) <= budget:
            chosen.append(row)
    return "\n".join(chosen)


def _common(entries: list[dict], directory: Path) -> str:
    used = sorted((item for item in entries if item["reads"]),
                  key=lambda item: (-item["last_read"], -item["reads"], item["relative"]))
    return _rows(used, directory, 120) or "尚无足够阅读记录。"


def _previous_fingerprint(entry: dict, baseline_root: Path) -> str | None:
    from .context_usage import _fingerprint

    if "previous_fingerprint" not in entry:
        page = baseline_root / entry["relative"]
        entry["previous_fingerprint"] = (
            _fingerprint(baseline_root, entry["relative"], {}) if page.is_file() else None
        )
    return entry["previous_fingerprint"]


def _preserved_rows(original: str, previous: str, section: str, directory: Path,
                    entries: list[dict], baseline_root: Path | None, root: Path,
                    changed_sources: set[str], source_root: Path | None = None) -> list[str]:
    """Retain a guidance row only while every referenced body is still current."""
    from .context_pipeline import _MARKDOWN_LINK_TOKEN, _split_markdown_destination

    match = re.search(rf"(?ms)^## {section}\s*\n(.*?)(?=^## |{re.escape(_END)}|\Z)", original)
    if match is None:
        return []
    rows = []
    for line in match.group(1).splitlines():
        links = list(_MARKDOWN_LINK_TOKEN.finditer(line))
        if not line.startswith("- ") or not links:
            continue
        dependencies = []
        for link in links:
            split = _split_markdown_destination(link.group(1))
            parsed = urlsplit(split[0]) if split else None
            if parsed is None:
                break
            if parsed.scheme or parsed.netloc or not parsed.path:
                break
            target = Path(os.path.abspath(directory / unquote(parsed.path)))
            source_id = _source_target(target, root)
            if source_id is not None:
                from .source_metadata import read_source_metadata

                metadata = (source_root or root.parent / "source-meta") / f"{source_id}.md"
                if not metadata.is_file():
                    break
                read_source_metadata(metadata)
                dependencies.append({"sources": (source_id,), "relative": None})
                continue
            linked = []
            for item in entries:
                if item["path"] == target:
                    linked.append(item)
                elif target.name == "description.md" and item["path"].is_relative_to(target.parent):
                    linked.append(item)
            if not target.is_relative_to(root) or not target.is_file() or not linked:
                break
            dependencies.extend(linked)
        else:
            # A newly written model row is based on the current candidate. An
            # inherited row must also pass all of its old evidence checks.
            if baseline_root is not None and line in previous.splitlines():
                if any((item["relative"] is not None and
                        _previous_fingerprint(item, baseline_root) != item["fingerprint"]) or
                       changed_sources.intersection(item["sources"]) for item in dependencies):
                    continue
            rows.append(line)
    return rows


def _withdraw_stale_rows(prose: str, previous: str, directory: Path, entries: list[dict],
                         baseline_root: Path | None, root: Path, changed_sources: set[str],
                         source_root: Path) -> tuple[str, str]:
    """Move obsolete legacy assertions out of the live entry, retaining their history."""
    if baseline_root is None:
        return prose, ""
    from .context_pipeline import _MARKDOWN_INLINE_LINK, _split_markdown_destination

    def historical_link(match):
        split = _split_markdown_destination(match.group(2))
        parsed = urlsplit(split[0]) if split else None
        if parsed is None:
            return match.group(0)
        if parsed.scheme or parsed.netloc or not parsed.path:
            return match.group(0)
        target = Path(os.path.abspath(directory / unquote(parsed.path)))
        return match.group(0) if target.is_file() or _source_target(target, root) else match.group(1)

    stale = []
    for section in ("阅读路线", "重要信息"):
        match = re.search(rf"(?ms)^## {section}\s*\n(.*?)(?=^## |\Z)", prose)
        if match is None:
            continue
        valid = _preserved_rows(prose, previous, section, directory, entries, baseline_root, root,
                                changed_sources, source_root)
        stale.extend(line for line in match.group(1).splitlines()
                     if line.startswith("- ") and "](" in line and line in previous.splitlines() and line not in valid)
    return ("\n".join(line for line in prose.splitlines() if line not in stale),
            _MARKDOWN_INLINE_LINK.sub(historical_link, "\n".join(stale)))


def _guidance(entries: list[dict], directory: Path, *, source_root: Path | None = None,
              original: str = "", previous: str = "", baseline_root: Path | None = None,
              root: Path | None = None, changed_sources: set[str] | None = None) -> str:
    recent = sorted((item for item in entries if not item["legacy"]),
                    key=lambda item: (-item["updated"], item["relative"]))
    updates, sources = [], set()
    for item in recent:
        for source in item["sources"]:
            if source in sources:
                continue
            sources.add(source)
            title = item["title"]
            if source_root is not None and re.fullmatch(r"src_[0-9a-f]{32}", source):
                from .source_metadata import read_source_metadata

                metadata_path = source_root / f"{source}.md"
                if metadata_path.is_file():
                    try:
                        title = str(read_source_metadata(metadata_path)["title"])
                    except Exception as exc:
                        logger.warning("PersonalContext guidance source title unavailable (%s)", type(exc).__name__)
            updates.append({**item, "title": title})
    # Prefer overview/method/comparison pages as representative starting points.
    # Recency is a separate section, rather than the definition of importance.
    important = sorted(recent, key=lambda item: (
        -bool(re.search(r"概览|指南|方案|方法|基础|入门|对比|综述", item["title"])),
        -item["reads"], -item["updated"], item["relative"],
    ))
    routes, topics = [], set()
    for item in important:
        topic = item["path"].relative_to(directory).parts[0]
        if topic not in topics:
            routes.append(item)
            topics.add(topic)
    # Use current page evidence, never an old unsupported business conclusion.
    # Unchanged entries keep the same wording, including Balanced summaries.
    themes = "、".join(dict.fromkeys(item["path"].relative_to(directory).parts[0] for item in recent[:3]))

    def semantic_rows(section, selected, budget):
        retained = _preserved_rows(original, previous, section, directory, entries, baseline_root,
                                   root or directory, changed_sources or set(), source_root)
        generated = _rows(selected, directory, budget, details=True).splitlines()
        chosen = []
        for row in dict.fromkeys([*retained, *generated]):
            if len("\n".join([*chosen, row])) <= budget:
                chosen.append(row)
        return "\n".join(chosen)

    return (
        f"{_START}\n## 知识范围\n\n{themes[:80] or directory.name}相关资料。\n\n"
        f"## 阅读路线\n\n{semantic_rows('阅读路线', routes[:3], 260) or '从末节目录逐层查找，或使用 pcs_search 搜索。'}\n\n"
        f"## 重要信息\n\n{semantic_rows('重要信息', important[:2], 160) or '资料尚在整理。'}\n\n"
        f"## 常用资料\n\n{_common(entries, directory)}\n\n"
        f"## 最近更新\n\n{_rows(updates, directory, 120) or '暂无资料更新。'}\n{_END}"
    )


def _migrate(root: Path, prose: str, source_root: Path, max_subdirectories: int | None) -> dict[Path, str]:
    from .context_pipeline import (
        _directory_accepts_new_subdirectory, _rewrite_context_markdown_links,
        _ROOT_NAVIGATION_START, _ROOT_NAVIGATION_END,
    )

    digest = hashlib.sha256(prose.encode("utf-8")).hexdigest()[:8]
    parents = [root, *sorted(path for path in root.iterdir() if path.is_dir())]
    parent = next((path for path in parents
                   if _directory_accepts_new_subdirectory(path, max_subdirectories=max_subdirectories)), None)
    if parent is None:
        raise ValueError("no room for legacy description details")
    directory = parent / f"入口说明-{digest}"
    if directory.exists():
        raise ValueError("legacy description destination already exists")
    page = directory / "说明详情.md"
    text = _rewrite_context_markdown_links(
        prose, context_root=root, source_root=source_root, old_page_relative="description.md",
        new_page_relative=page.relative_to(root).as_posix(), mapping={},
    )
    return {
        page: "# 入口说明详情\n\n<!-- personal-context:legacy-description -->\n\n" + text + "\n",
        directory / "description.md": (
            "# 入口说明\n\n" + _guidance([], directory) + "\n\n以下保留整理前的说明，当前资料以知识页为准。\n\n"
            f"{_ROOT_NAVIGATION_START}\n## 目录导航\n\n- [说明详情](说明详情.md)\n{_ROOT_NAVIGATION_END}\n"
        ),
    }


def _plan(root: Path, originals: dict[Path, str], *, home: Path, source_root: Path,
          changed_paths: set[str] | None, unchanged: bool, max_subdirectories: int | None,
          baseline_root: Path | None, changed_source_ids: set[str]) -> tuple[dict[Path, str], str | None]:
    from .context_pipeline import (
        _DIRECTORY_OVERVIEW_START, _DIRECTORY_OVERVIEW_END, _ROOT_NAVIGATION_START, _ROOT_NAVIGATION_END,
        _managed_block_bounds, _walk_tree_paths, _path_is_file, _is_program_description,
        _rewrite_context_markdown_links,
    )

    records, entries, plan = _usage(home), None, {}
    changed_sources = set(changed_source_ids)
    withdrawn = []
    root_parts, migrated_detail = None, None
    for description, original in sorted(originals.items()):
        if changed_paths is not None and description.parent != root and not unchanged:
            if not any((root / name).is_relative_to(description.parent) for name in changed_paths):
                continue
        bounds = _managed_block_bounds(original, start=_ROOT_NAVIGATION_START, end=_ROOT_NAVIGATION_END)
        if bounds is None:
            children = []
            for child in sorted(description.parent.iterdir()):
                target = child / "description.md" if child.is_dir() else child
                if target == description or not target.is_file() or target.suffix.casefold() != ".md":
                    continue
                children.append(_row({"path": target, "title": child.stem}, description.parent))
            links = f"{_ROOT_NAVIGATION_START}\n## 目录导航\n\n" + "\n".join(children) + f"\n{_ROOT_NAVIGATION_END}"
        else:
            links = original[bounds[0]:bounds[1]].strip()
        prose = _without_blocks(original, ((_ROOT_NAVIGATION_START, _ROOT_NAVIGATION_END), (_START, _END)))
        existing = _managed_block_bounds(original, start=_START, end=_END)
        if unchanged and existing:
            guide = original[existing[0]:existing[1]]
            used = []
            for relative, record in records.items():
                page = root / relative
                if not record.get("present") or not _visit_count(record):
                    continue
                if Path(os.path.abspath(page)).is_relative_to(description.parent) and page.is_file():
                    used.append(_entry(root, page, records))
            guide = re.sub(r"(?s)## 常用资料\n.*?(?=## 最近更新)",
                           lambda _match: f"## 常用资料\n\n{_common(used, description.parent)}\n\n", guide, count=1)
        else:
            if entries is None:
                entries = []
                for page in _walk_tree_paths(root):
                    if page.suffix.casefold() == ".md" and _path_is_file(page) and not _is_program_description(page):
                        entries.append(_entry(root, page, records))
                if baseline_root is not None:
                    for item in entries:
                        if changed_paths is not None and item["relative"] not in changed_paths:
                            continue
                        if _previous_fingerprint(item, baseline_root) != item["fingerprint"]:
                            changed_sources.update(item["sources"])
                    for item in entries:
                        item["source_changed"] = (
                            bool(changed_sources.intersection(item["sources"]))
                            and _previous_fingerprint(item, baseline_root) == item["fingerprint"]
                        )
            previous = ""
            if baseline_root is not None:
                baseline_description = baseline_root / description.relative_to(root)
                if baseline_description.is_file():
                    previous = baseline_description.read_text(encoding="utf-8")
            guide = _guidance([item for item in entries if item["path"].is_relative_to(description.parent)],
                              description.parent, source_root=source_root, original=original, previous=previous,
                              baseline_root=baseline_root, root=root, changed_sources=changed_sources)
            prose, stale = _withdraw_stale_rows(prose, previous, description.parent, entries,
                                                baseline_root, root, changed_sources, source_root)
            if stale:
                withdrawn.append(_rewrite_context_markdown_links(
                    stale, context_root=root, source_root=source_root,
                    old_page_relative=description.relative_to(root).as_posix(),
                    new_page_relative="description.md", mapping={},
                ))
        heading, _, remainder = prose.partition("\n")
        front = f"{heading}\n\n{guide}\n\n{remainder.strip()}".strip()
        if description.parent == root:
            root_parts = heading, guide, prose, links, front
        updated = front.rstrip() + "\n\n" + links + "\n"
        if updated != original:
            plan[description] = updated
    if root_parts is not None and (len(root_parts[4]) > DESCRIPTION_CHARS or withdrawn):
        heading, guide, prose, links, _front = root_parts
        unique = _without_blocks(prose, ((_DIRECTORY_OVERVIEW_START, _DIRECTORY_OVERVIEW_END),))
        # The old entry inherited source provenance through its navigation.
        # Keep that same evidence available after moving its unique prose.
        unique += "\n\n" + links
        if withdrawn:
            unique += "\n\n## 已撤下的旧导引\n\n以下内容的依据已变化，不再作为当前结论。\n\n" + "\n\n".join(withdrawn)
        additions = _migrate(root, unique, source_root, max_subdirectories)
        page = next(iter(additions))
        migrated_detail = page.relative_to(root).as_posix()
        child_description, parent = page.parent / "description.md", page.parent.parent
        row = _row({"path": child_description, "title": "入口说明"}, parent)
        if parent == root:
            links = links.replace(_ROOT_NAVIGATION_END, row + "\n" + _ROOT_NAVIGATION_END)
        else:
            target = parent / "description.md"
            plan[target] = plan.get(target, originals[target]).replace(
                _ROOT_NAVIGATION_END, row + "\n" + _ROOT_NAVIGATION_END,
            )
        detail = _row({"path": page, "title": "入口说明详情"}, root)
        links = links.replace(_ROOT_NAVIGATION_END, detail + "\n" + _ROOT_NAVIGATION_END)
        front = f"{heading}\n\n{guide}\n\n{detail}"
        if len(front) > DESCRIPTION_TARGET:
            raise ValueError("root guidance exceeds its target budget")
        plan.update(additions)
        plan[root / "description.md"] = front + "\n\n" + links + "\n"
    return plan, migrated_detail


def _apply(root: Path, plan: dict[Path, str], expected: dict[Path, bytes | None],
           cancelled: Callable[[], bool] | None = None) -> set[str]:
    from .context_pipeline import _atomic_write

    created, written = [], []
    try:
        # Publish dependencies before the entry. Roll back auxiliary changes on
        # a controlled I/O failure, keeping the normal candidate intact.
        for path in sorted(plan, key=lambda item: (item == root / "description.md", -len(item.parts), str(item))):
            if cancelled is not None and cancelled():
                raise InterruptedError("guidance refresh cancelled")
            if not path.parent.exists():
                path.parent.mkdir()
                created.append(path.parent)
            _atomic_write(path, plan[path].encode("utf-8"))
            written.append(path)
    except Exception:
        restored = True
        for path in reversed(written):
            if expected[path] is not None:
                try:
                    _atomic_write(path, expected[path])
                except OSError:
                    restored = False
        # If a prior description could not be restored, retain its dependencies
        # instead of turning a recoverable auxiliary error into a broken link.
        if restored:
            for path in reversed(written):
                if expected[path] is None:
                    path.unlink(missing_ok=True)
            for directory in reversed(created):
                directory.rmdir()
        raise
    return {path.relative_to(root).as_posix() for path in plan}


def refresh_guidance(root: Path, *, home: Path, source_root: Path, changed_paths: set[str] | None = None,
                     unchanged: bool = False, max_subdirectories: int | None = None,
                     published: bool = False, cancelled: Callable[[], bool] | None = None,
                     baseline_root: Path | None = None, changed_source_ids: set[str] | None = None,
                     sandbox_levels: dict[str, str] | None = None, root_level: str | None = None,
                     root_fingerprint: str | None = None) -> set[str]:
    """Prepare first; no-change presentation never waits for another publisher."""
    from .context_pipeline import (
        _assert_no_symlinks, _assert_path_chain_no_symlinks, _walk_tree_paths, _is_program_description, _path_is_file,
    )
    from .context_usage import _state_path
    from .context_graph import _MAX_GRAPH_FILE_BYTES

    if not root.is_dir():
        return set()
    if cancelled is not None and cancelled():
        return set()
    _assert_path_chain_no_symlinks(root)
    root_description = root / "description.md"
    reuse_guidance = published and unchanged and root_description.is_file()
    if reuse_guidance and _START.encode() in root_description.read_bytes():
        # A no-change round needs only the root and ancestors of observed reads.
        # Do not enumerate every body just to retain the same entry and links.
        descriptions = {root_description}
        for relative, record in _usage(home).items():
            if not record.get("present") or not _visit_count(record):
                continue
            parent = Path(os.path.abspath(root / relative)).parent
            while parent.is_relative_to(root):
                if (parent / "description.md").is_file():
                    descriptions.add(parent / "description.md")
                if parent == root:
                    break
                parent = parent.parent
        for path in descriptions:
            _assert_path_chain_no_symlinks(path)
    else:
        _assert_no_symlinks(root)
        descriptions = {path for path in _walk_tree_paths(root)
                        if _is_program_description(path) and _path_is_file(path)}
    originals = {path: path.read_bytes() for path in descriptions}
    plan, migrated_detail = _plan(root, {path: data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                        for path, data in originals.items()}, home=home,
                 source_root=source_root, changed_paths=changed_paths, unchanged=unchanged,
                 max_subdirectories=max_subdirectories, baseline_root=baseline_root,
                 changed_source_ids=changed_source_ids or set())
    if any(len(text.encode("utf-8")) > _MAX_GRAPH_FILE_BYTES for text in plan.values()):
        raise ValueError("guidance page exceeds the reader safety limit")
    expected = {path: originals.get(path) for path in plan}
    if not plan:
        return set()
    if cancelled is not None and cancelled():
        return set()
    from .context_levels import read_levels

    def inherited_levels(values: dict[str, str]) -> dict[str, str]:
        return {
            migrated_detail: values.get("description.md", "unknown"),
            (Path(migrated_detail).parent / "description.md").as_posix(): "rules",
        }

    if not published:
        updates = {}
        if migrated_detail is not None and sandbox_levels is not None:
            from .context_levels import _fingerprint

            inherited = root_level or sandbox_levels.get("description.md")
            current_fingerprint = _fingerprint(root, "description.md", {})
            if inherited is None or (root_fingerprint is not None and current_fingerprint != root_fingerprint):
                live_root = home / "workspace" / "context"
                inherited = "unknown"
                if (live_root / "description.md").is_file():
                    if current_fingerprint == _fingerprint(live_root, "description.md", {}):
                        inherited = read_levels(home).get("description.md", "unknown")
            updates = inherited_levels({"description.md": inherited})
        changed = _apply(root, plan, expected, cancelled)
        if sandbox_levels is not None:
            sandbox_levels.update(updates)
        return changed
    with FileLock(_state_path(home, "context_update.lock"), timeout=0).acquire(timeout=0):
        if ((cancelled is not None and cancelled())
                or (home / "state" / "context-publication").exists()):
            return set()
        current = {path: path.read_bytes() for path in originals if path.is_file()}
        if originals != current or any(path.exists() for path, data in expected.items() if data is None):
            return set()
        if migrated_detail is None:
            return _apply(root, plan, expected, cancelled)
        from ._publication import commit_publication

        values = read_levels(home)
        values.update(inherited_levels(values))
        changed = {path.relative_to(root).as_posix() for path in plan}
        # Reuse the publication journal without including the already committed
        # source cursor. Failure restores only this optional migration.
        commit_publication(home, changed_paths=changed, levels=values,
                           publish=lambda: _apply(root, plan, expected, cancelled))
        return changed


def try_refresh_guidance(root: Path, **kwargs) -> set[str]:
    """Optional presentation cannot veto a successful collection checkpoint."""
    try:
        return refresh_guidance(root, **kwargs)
    except Exception as exc:
        logger.warning("PersonalContext guidance deferred (%s)", type(exc).__name__)
        return set()
