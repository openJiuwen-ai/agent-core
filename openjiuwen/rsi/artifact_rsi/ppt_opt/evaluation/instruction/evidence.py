"""Validate judge evidence against the actual rendered scope."""

import base64
import json
from pathlib import Path
from typing import Any

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import observation_ids
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import invalid


def judge_content(requirement, requirements, snapshots, source_text):
    data = {
        "requirement": requirement.model_dump(),
        "all_user_requirements": [item.model_dump() for item in requirements],
        "pages": [
            {
                "slide_id": page["slide_id"],
                "title": page["title"],
                "objects": page["objects"],
                "reading_view": page.get("reading_view", {}),
            }
            for page in snapshots
        ],
        "source_materials": source_text,
    }
    text = json.dumps(data, ensure_ascii=False)
    if requirement.category not in {"visual_quality", "style"}:
        return text
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for page in snapshots:
        content.append({"type": "text", "text": f"Rendered slide {page['slide_id']}"})
        encoded = base64.b64encode(Path(page["png"]).read_bytes()).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}})
    return content


def validate_evidence(decision, requirement, snapshots):
    if decision.requirement_id != requirement.requirement_id:
        raise invalid("Judge returned a different requirement_id")
    ids = {page["slide_id"] for page in snapshots}
    evidence = decision.evidence
    for values in (evidence.inspected_slide_ids, evidence.affected_slides, evidence.image_slide_ids):
        if len(values) != len(set(values)) or not set(values) <= ids:
            raise invalid("Judge evidence contains duplicate or out-of-scope slides")
    if set(evidence.inspected_slide_ids) != ids:
        raise invalid("Judge must account for every supplied scoped slide")
    references = observation_ids(snapshots)
    affected = set(evidence.affected_slides) or ids
    allowed = set().union(*(references[sid] for sid in affected))
    if len(evidence.object_refs) != len(set(evidence.object_refs)) or not set(evidence.object_refs) <= allowed:
        raise invalid("Judge object_refs must refer to actual in-scope page objects")
    if evidence.image_slide_ids and requirement.category not in {"visual_quality", "style"}:
        raise invalid("Text-only judges cannot claim image evidence")
    if decision.status == "passed" and requirement.category not in {"visual_quality", "style"}:
        if not evidence.object_refs:
            raise invalid("A positive textual compliance conclusion requires actual object evidence")
    if decision.status == "failed":
        if decision.finding_type == "uncertain":
            raise invalid("Uncertain observations must not be declared failed")
        if decision.finding_type != "missing_content" and not (evidence.object_refs or evidence.image_slide_ids):
            raise invalid("A confirmed local violation needs object or image evidence")
        if not decision.suggestion.strip():
            raise invalid("A confirmed violation needs a correction suggestion")
    if requirement.category in {"visual_quality", "style"} and decision.status != "incomplete":
        if not evidence.image_slide_ids:
            raise invalid("Visual and style conclusions require actual image evidence")
