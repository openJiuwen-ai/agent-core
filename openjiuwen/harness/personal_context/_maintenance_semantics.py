# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded semantic review of an original page and its declared final details.

Only literal de-duplication and unchanged ordered visible blocks are accepted
without semantic judgment. The independent reviewer examines actual knowledge;
a writer's claim or a source link alone cannot vouch for preserved facts.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence

from markdown_it import MarkdownIt

MAX_INLINE_REVIEW_CHARS = 32 * 1024
_FACETS = ("facts_preserved", "conditions_preserved", "sources_preserved", "no_new_contradictions")


def _inline_text(token) -> str:
    return "".join(
        "\n" if child.type in {"softbreak", "hardbreak"} else child.content
        for child in token.children or []
        if child.type in {"text", "code_inline", "softbreak", "hardbreak"}
    ).strip()


def visible_blocks(markdown: str) -> list[tuple[str, str]]:
    """Preserve ordered visible paragraphs/items, table rows and code blocks.

    Keep document structure and opaque images distinct from factual text.
    Link destinations are compared separately; invisible comments cannot
    serve as evidence. Literal code retains its whitespace.
    """
    blocks = []
    kind = "paragraph"
    cells = None
    list_depth = 0
    for token in MarkdownIt("commonmark", {"html": True}).enable("table").parse(markdown):
        if token.type in {
            "heading_open", "heading_close", "blockquote_open", "blockquote_close",
            "bullet_list_open", "bullet_list_close", "ordered_list_open", "ordered_list_close",
            "list_item_open", "list_item_close", "thead_open", "thead_close", "tbody_open", "tbody_close",
        }:
            blocks.append(("structure", json.dumps(
                [token.type, token.tag, token.level, token.attrs], ensure_ascii=False, sort_keys=True)))
        if token.type == "tr_open":
            cells = []
        elif token.type == "tr_close":
            blocks.append(("table_row", " | ".join(cells or [])))
            cells = None
        elif token.type == "list_item_open":
            list_depth += 1
        elif token.type == "list_item_close":
            list_depth -= 1
        elif token.type == "heading_open":
            kind = "heading"
        elif token.type == "paragraph_open":
            kind = "list_item" if list_depth else "paragraph"
        elif token.type in {"fence", "code_block"}:
            if token.content.strip():
                blocks.append(("structure", token.type + ":" + token.info))
                blocks.append(("code", token.content))
        elif token.type == "inline":
            for child in token.children or []:
                if child.type == "image":
                    # A visible image has independent meaning. Its alt/destination
                    # are not permissible substitutes for a factual textual quote.
                    blocks.append(("opaque_image", json.dumps(
                        [child.content, child.attrs], ensure_ascii=False, sort_keys=True)))
            if any(child.type == "html_inline" and not child.content.startswith("<!--")
                   for child in token.children or []):
                blocks.append(("opaque_html", token.content))
                continue
            text = _inline_text(token)
            if cells is not None:
                cells.append(text)
            elif text:
                blocks.append((kind, text))
        elif token.type == "html_block":
            # Opaque HTML is not eligible final quote evidence. Changes to it
            # still require independent judgment rather than silently dropping it.
            opaque = re.sub(r"<!--.*?-->", "", token.content, flags=re.S).strip()
            if opaque:
                blocks.append(("opaque_html", opaque))
    return blocks



def _link_attribution(markdown: str) -> list[tuple[str, tuple[str, ...]]]:
    """Keep each inline block's actual link destinations attached to its visible text."""
    entries = []
    for token in MarkdownIt("commonmark", {"html": True}).enable("table").parse(markdown):
        if token.type != "inline":
            continue
        links = tuple(
            child.attrGet("href") or "" if child.type == "link_open"
            else json.dumps(["image", child.content, child.attrs], ensure_ascii=False, sort_keys=True)
            for child in token.children or [] if child.type in {"link_open", "image"}
        )
        if links:
            entries.append((_inline_text(token), links))
    return entries


def link_attribution_changed(before: str, finals: Sequence[str]) -> bool:
    """Source-set equality cannot prove that each fact still cites the same source.

    Only an exact duplicate attribution can be removed without independent
    review. Pure structure uses a separate lossless link-relocation validator.
    """
    old = _link_attribution(before)
    new = [entry for body in finals for entry in _link_attribution(body)]
    return list(dict.fromkeys(old)) != list(dict.fromkeys(new)) or bool(Counter(new) - Counter(old))


def _adjacent_runs(blocks):
    runs = []
    for block in blocks:
        if block[0] == "paragraph" and runs and runs[-1][0] == block:
            runs[-1] = (block, runs[-1][1] + 1)
        else:
            runs.append((block, 1))
    return runs


def semantic_changed(before: Sequence[tuple[str, str]], after: Sequence[tuple[str, str]]) -> bool:
    """Only removal of adjacent identical ordinary text blocks can be safe."""
    old, new = _adjacent_runs(before), _adjacent_runs(after)
    return len(old) != len(new) or any(
        old_block != new_block or new_count > old_count
        for (old_block, old_count), (new_block, new_count) in zip(old, new)
    )


def _plain_paragraph_shape(markdown: str):
    """Lossless canonical body plus per-position duplicate counts.

    Only contiguous, byte-identical, top-level plain paragraphs can collapse;
    no embedded images, links, list items, code, quotes, or HTML are removed.
    Preserve every other byte, including whitespace and section boundaries.
    """
    lines = markdown.splitlines(keepends=True)
    tokens = MarkdownIt("commonmark", {"html": True}).enable("table").parse(markdown)
    removed = set()
    runs = {}
    previous = None
    for index, token in enumerate(tokens):
        if token.type != "paragraph_open" or token.level != 0 or token.map is None:
            continue
        inline = tokens[index + 1]
        if inline.type != "inline" or not inline.children or any(
            child.type not in {"text", "softbreak", "hardbreak"} for child in inline.children
        ):
            previous = None
            continue
        start, end = token.map
        text = "".join(lines[start:end]).rstrip("\r\n")
        if previous is not None:
            old_text, old_end, position = previous
            if old_text == text and all(not line.strip() for line in lines[old_end:start]):
                removed.update(range(old_end, end))
                runs[position] += 1
                previous = text, end, position
                continue
        position = start - len(removed)
        runs[position] = 1
        previous = text, end, position
    return "".join(line for index, line in enumerate(lines) if index not in removed), runs


def raw_semantic_changed(before: str, finals: Sequence[str]) -> bool:
    """Conservative guard against structure or opaque-content changes."""
    if len(finals) != 1:
        return True
    if before == finals[0]:
        return False
    old_body, old_runs = _plain_paragraph_shape(before)
    new_body, new_runs = _plain_paragraph_shape(finals[0])
    return old_body != new_body or set(old_runs) != set(new_runs) or any(
        new_runs[key] > old_runs[key] for key in old_runs
    )


def concern_id(original: str) -> str:
    return "semantic:" + original


def _visible_quote(blocks: Sequence[tuple[str, str]], quote: object) -> bool:
    return isinstance(quote, str) and bool(quote.strip()) and any(
        kind not in {"opaque_html", "opaque_image", "structure"} and quote in text for kind, text in blocks
    )


def build_review_groups(*, originals: Mapping[str, str], original_blocks, final_bodies: Mapping[str, str],
                        final_blocks, targets: Mapping[str, Sequence[str]], exceptions: Mapping[str, str],
                        force: set[str], source_changes: set[str], comparison_bodies=None):
    """One semantic concern per original, rather than one witness per sentence.

    Small groups include entire raw Markdown (including source links).
    Oversized groups explicitly require complete paged read of each real file.
    No abbreviated preview is treated as evidence.
    """
    groups = {}
    required_reads = {}
    remaining = MAX_INLINE_REVIEW_CHARS
    for original, body in originals.items():
        paths = list(dict.fromkeys(targets[original]))
        if not paths:
            raise ValueError("maintenance semantic review requires a final knowledge page")
        candidate_blocks = [block for path in paths for block in final_blocks[path]]
        key = concern_id(original)
        exception = exceptions.get(original)
        comparison_original, comparison_finals = (
            comparison_bodies[original] if comparison_bodies is not None
            else (body, [final_bodies[path] for path in paths])
        )
        if not (semantic_changed(original_blocks[original], candidate_blocks) or
                raw_semantic_changed(comparison_original, comparison_finals) or exception or
                key in force or original in source_changes):
            continue
        review = {"id": key, "original_path": original, "final_paths": paths, "length_exception": exception,
                  "requires_complete_read": False}
        content = {"original_markdown": body, "final_markdown": {path: final_bodies[path] for path in paths}}
        raw_size = len(json.dumps(content, ensure_ascii=False))
        if raw_size <= remaining:
            review.update(content)
            remaining -= raw_size
        else:
            review["requires_complete_read"] = True
            required_reads[("baseline", "context/" + original)] = "\n".join(body.splitlines())
            required_reads.update({
                ("candidate", "context/" + path): "\n".join(final_bodies[path].splitlines())
                for path in paths
            })
        groups[key] = review
    return groups, required_reads


def complete_reads(required: Mapping[tuple[str, str], str], reads: Mapping[tuple[str, str], list[tuple[int, int]]]):
    """Actual returned text intervals must cover all non-whitespace evidence."""
    for key, text in required.items():
        end = 0
        for start, stop in sorted(reads.get(key, [])):
            if start < 0 or stop < start or stop > len(text):
                return False
            if start > end and text[end:start].strip():
                return False
            end = max(end, stop)
        if text[end:].strip():
            return False
    return True


def parse_review_response(text: str) -> dict:
    """Decode exactly one review object, including one unambiguous JSON fence."""
    value = text.strip()
    if not value.startswith("{"):
        # Allow exactly one JSON fence, never extract a brace substring or
        # discard prose that could contradict a syntactically valid verdict.
        match = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*",
                             value, re.IGNORECASE | re.DOTALL)
        if match is None or value.count("```") != 2:
            raise ValueError("independent semantic reviewer must return a single JSON object")
        value = match.group(1)

    def unique_pairs(pairs):
        output = {}
        for key, item in pairs:
            if key in output:
                raise ValueError("duplicate independent semantic review JSON key")
            output[key] = item
        return output

    def reject_constant(_):
        raise ValueError("non-JSON independent semantic review value")

    parsed = json.loads(value, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
    if not isinstance(parsed, dict) or set(parsed) != {"checks"}:
        raise ValueError("independent semantic review must return only the checks object")
    return parsed


def _is_json_bool(value: object) -> bool:
    # Only the actual JSON decision values are accepted, never truthy objects or numbers.
    return value is True or value is False


def audit_checks(assessment, groups, final_blocks, *, recheck: bool) -> list[dict]:
    """Fail closed for missing/duplicate/malformed decisions or unrelated proof."""
    checks = assessment.get("checks") if isinstance(assessment, dict) else None
    if not isinstance(checks, list) or any(not isinstance(check, dict) for check in checks):
        raise ValueError("independent semantic review is incomplete")
    ids = [check.get("id") for check in checks]
    if any(not isinstance(key, str) for key in ids) or len(ids) != len(groups) or set(ids) != set(groups):
        raise ValueError("independent semantic review is incomplete")
    failed = []
    for check in checks:
        group = groups[check["id"]]
        reason = check.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("independent semantic review requires a reason")
        if any(not _is_json_bool(check.get(facet)) for facet in _FACETS):
            raise ValueError("independent semantic review requires all fact, condition, source and conflict decisions")
        if not _is_json_bool(check.get("passed")):
            raise ValueError("independent semantic review requires a boolean passed decision")
        if "score" in check and (type(check["score"]) is not int or not 0 <= check["score"] <= 10):
            raise ValueError("independent semantic review score must be an integer from 0 to 10")
        if "exception_justified" in check and not _is_json_bool(check["exception_justified"]):
            raise ValueError("independent semantic review exception decision must be boolean")
        passed = check["passed"] is True and all(check[facet] for facet in _FACETS)
        if group.get("length_exception"):
            passed = passed and check.get("exception_justified") is True
        if recheck:
            score = check.get("score")
            passed = passed and type(score) is int and 5 < score <= 10
        evidence = check.get("evidence")
        if evidence is None:
            evidence = [{"path": check.get("path"), "quote": check.get("quote")}]
        if not isinstance(evidence, list) or any(not isinstance(item, dict) for item in evidence):
            raise ValueError("independent semantic review evidence must be a list")
        allowed = set(group["final_paths"])
        covered = set()
        for item in evidence:
            target, quote = item.get("path"), item.get("quote")
            if isinstance(target, str) and target in allowed and _visible_quote(final_blocks[target], quote):
                covered.add(target)
            elif passed:
                raise ValueError("independent semantic review evidence is not visible in this original's final pages")
        if passed and covered != allowed:
            raise ValueError("independent semantic review must cite every final page in the selected original group")
        if not passed:
            # No hidden original text or raw arbitrary response in status.
            failed.append({"id": check["id"], "passed": False, "reason": reason})
    return failed
