"""ReDeck content contract and regression checks."""

import html
import json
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


def content_coverage_gate(report, slide_id):
    content = report["routes"]["content"]
    records = [record for record in content["probes"] if slide_id in record.get("scope_slide_ids", [])]
    from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.coordinator import DEFAULT_PROBES

    expected = set(DEFAULT_PROBES) | {"content.editorial_copy"}
    if len(records) != len(expected) or {record["probe_id"] for record in records} != expected:
        return False, "Full configured content probe coverage is required for content edits"
    for record in records:
        if (
            record["probe_id"] in {"A01", "A02", "A03", "A06", "B01", "C01", "C05"}
            and record["status"] == "skipped"
            and record.get("reason") == "Full-deck probe requires every blueprint slide"
        ):
            continue
        if record["status"] not in {"passed", "failed"}:
            return False, "Content evaluation incomplete or unavailable"
    return True, "All applicable content probes completed"


def scoped_content_findings(report, slide_id=None):
    return [
        issue
        for issue in report["routes"]["content"].get("issues", [])
        if slide_id is None or not issue.get("affected_slides") or slide_id in issue["affected_slides"]
    ]


def content_gate(report, slide_id):
    complete, reason = content_coverage_gate(report, slide_id)
    if not complete:
        return False, reason
    pending = scoped_content_findings(report, slide_id)
    if pending:
        return False, "Content findings remain: " + json.dumps(pending, ensure_ascii=False)
    return True, "All applicable content probes accept this page; skipped deck coverage remains incomplete"


def new_content_findings(before, after, slide_id=None):
    def counts(report):
        return Counter(content_finding_key(issue) for issue in scoped_content_findings(report, slide_id))

    return bool(counts(after) - counts(before))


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
