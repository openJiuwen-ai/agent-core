"""Snapshot-bound deterministic spatial probes."""

import copy
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.contracts import digest, summarize_records
from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.snapshot import file_hash

SPATIAL_CHECKS = {
    "overflow": "overflow_roles",
    "text_clip": "clipped_roles",
    "table_cell_overflow": "table_cell_overflow_details",
    "text_collision": "text_collision_details",
    "graphic_text_collision": "graphic_text_collision_details",
    "connector_rule_collision": "connector_rule_collision_details",
    "connector_occlusion": "connector_occlusion_details",
    "graphic_text_clearance": "graphic_text_clearance_details",
    "text_clearance": "text_clearance_details",
    "text_association": "text_association_details",
    "low_contrast": "low_contrast_details",
    "gradient_violation": "gradient_roles",
    "source_asset_issue": "source_asset_issue_details",
}
SPATIAL_PROBES = tuple(f"spatial.{name}" for name in SPATIAL_CHECKS)


def spatial_records(validity, slide_id):
    records = []
    for name, details_key in SPATIAL_CHECKS.items():
        probe_id = f"spatial.{name}"
        count = validity.get(f"{name}_count", 0)
        issues = []
        if count:
            remediation = {
                "source_asset_issue": "source_review",
                "gradient_violation": "style_review",
            }.get(name, "spatial_repair")
            issues.append(
                {
                    "probe_id": probe_id,
                    "route": "spatial",
                    "issue_type": name,
                    "severity": "major",
                    "count": count,
                    "affected_slides": [slide_id],
                    "evidence": {
                        "description": f"{count} measured {name} finding(s)",
                        "details": validity.get(details_key, []),
                    },
                    "remediation": remediation,
                }
            )
        records.append({
            "probe_id": probe_id,
            "route": "spatial",
            "scope_slide_ids": [slide_id],
            "requires_source": False,
            "requires_vision": False,
            "execution": "executed",
            "status": "failed" if issues else "passed",
            "issues": issues,
        })
    return records


def _spatial_input_hash(page, policy):
    return digest(
        {
            "html": page["html_sha256"],
            "png": page["png_sha256"],
            "validity": page["validity"],
            "policy": policy,
        }
    )


def summarize(records):
    complete = bool(records) and all(record["status"] in {"passed", "failed"} for record in records)
    return summarize_records(records, complete)


def spatial_route(pages, baseline=None):
    previous = (baseline or {}).get("pages", {})
    policy = [file_hash(Path(__file__).with_name(name)) for name in ("probes.py", "spatial.py", "constraints.py")]
    results = {}
    for page in pages:
        slide_id = page["slide_id"]
        input_hash = _spatial_input_hash(page, policy)
        cached = previous.get(str(slide_id))
        cache_matches_input = cached and cached.get("input_sha256") == input_hash
        if (
            cache_matches_input
            and tuple(record.get("probe_id") for record in cached.get("probes", [])) == SPATIAL_PROBES
            and all(record["status"] in {"passed", "failed"} for record in cached["probes"])
        ):
            result = {
                "validity": page["validity"],
                "probes": copy.deepcopy(cached["probes"]),
                "input_sha256": input_hash,
            }
            for record in result["probes"]:
                record.update(
                    execution="reused", reused_from=(baseline or {}).get("report_path", "selected spatial draft")
                )
        else:
            records = spatial_records(page["validity"], slide_id)
            for record in records:
                record["input_sha256"] = input_hash
            result = {"validity": page["validity"], "probes": records, "input_sha256": input_hash}
        results[str(slide_id)] = result
    return {**summarize([record for result in results.values() for record in result["probes"]]), "pages": results}
