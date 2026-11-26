"""Keep instruction findings separate from visual and content quality issues."""

import json
from copy import deepcopy
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.reporting import write_json


def summarize(requirements, results):
    issues = []
    for requirement, result in zip(requirements, results):
        if result["status"] == "failed":
            issues.append(
                {
                    "issue_id": f"instruction:{requirement.requirement_id}",
                    "requirement_id": requirement.requirement_id,
                    "category": requirement.category,
                    "enforcement": requirement.enforcement,
                    "blocking": requirement.enforcement == "hard",
                    "description": result["reason"],
                    "suggestion": result.get("suggestion", ""),
                    "evidence": result["evidence"],
                }
            )
    complete = len(results) == len(requirements) and all(r["status"] in {"passed", "failed"} for r in results)
    blocking = any(issue["blocking"] for issue in issues)
    return {
        "status": "failed" if blocking else "passed" if complete else "incomplete",
        "coverage_complete": complete,
        "requirement_results": results,
        "instruction_issues": issues,
    }


def combine_reports(quality, instruction, directory):
    """Publish a 1.1 summary while preserving the complete original quality report."""
    directory = Path(directory)
    preserved = deepcopy(quality)
    preserved["report_path"] = str((directory / "quality_report.json").resolve())
    write_json(preserved["report_path"], preserved)
    summary = deepcopy(quality)
    complete = quality["coverage_complete"] and instruction["coverage_complete"]
    failed = quality["status"] == "failed" or instruction["status"] == "failed"
    summary.update(
        schema_version="1.1",
        quality_status=quality["status"],
        quality_coverage_complete=quality["coverage_complete"],
        quality_report_path=preserved["report_path"],
        instruction_status=instruction["status"],
        instruction_report_path=instruction["report_path"],
        instruction_issues=instruction["instruction_issues"],
        requirements_sha256=instruction["requirements_sha256"],
        status="failed" if failed else "passed" if complete else "incomplete",
        coverage_complete=complete,
        report_path=str((directory / "report.json").resolve()),
    )
    write_json(summary["report_path"], summary)
    return summary


def instruction_report(content, workspace):
    path = content.get("instruction_report_path")
    if not path or not Path(path).resolve().is_relative_to(workspace.resolve()):
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {**data, "report_path": str(Path(path).resolve())}
