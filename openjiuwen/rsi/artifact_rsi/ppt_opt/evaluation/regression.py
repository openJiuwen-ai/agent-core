"""ReDeck content contract and regression checks."""

import html
import re
from collections import Counter
from typing import NamedTuple


def normalized(text):
    return " ".join(html.unescape(text).split())


def tokens(text):
    return Counter(re.findall(r"\w+|[^\w\s]", normalized(text)))


def rendered_edit_matches(before, after, contract):
    before_tokens = tokens(" ".join(item.get("text_content", "") for item in before["objects"]))
    after_tokens = tokens(" ".join(item.get("text_content", "") for item in after["objects"]))
    expected = before_tokens.copy()
    expected.subtract(contract["removed_tokens"])
    if any(count < 0 for count in expected.values()):
        return False
    expected.update(contract["added_tokens"])
    return +expected == after_tokens


class _ContentFindingKey(NamedTuple):
    probe: str | None
    issue_type: str | None
    slide_ids: tuple[int, ...]
    target: str
    source: str
    expected: str
    fallback: str


def content_finding_key(issue):
    evidence = issue.get("evidence") or {}
    detail = issue.get("fix_detail") or {}
    refs = tuple(sorted(evidence.get("object_refs") or [])) if isinstance(evidence, dict) else ()
    source_refs = tuple(sorted(evidence.get("source_refs") or [])) if isinstance(evidence, dict) else ()
    observed = evidence.get("observed_text", "") if isinstance(evidence, dict) else ""
    target = refs or normalized(observed or detail.get("target_location", "")).casefold()
    expected = normalized(detail.get("correct_content", "")).casefold()
    source = source_refs or normalized(detail.get("source_ref", "")).casefold()
    fallback = (
        ""
        if target
        else normalized(evidence.get("description", "") if isinstance(evidence, dict) else evidence).casefold()
    )
    return _ContentFindingKey(
        issue.get("probe_id") or issue.get("rubric_id"),
        issue.get("issue_type"),
        tuple(sorted(issue.get("affected_slides") or [])),
        target,
        source,
        expected,
        fallback,
    )
