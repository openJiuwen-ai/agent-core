"""Layered report persistence and public exception boundary."""

import json
from functools import wraps
from pathlib import Path

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import BaseError, build_error


def invalid(reason):
    """Create a framework error for an internal evaluation contract violation."""
    return build_error(StatusCode.COMMON_JSON_INPUT_PROCESS_ERROR, error_msg=str(reason))


def public_boundary(function):
    """Translate internal validation and dependency failures into framework errors."""

    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except BaseError:
            raise
        except Exception as error:
            raise build_error(
                StatusCode.COMMON_JSON_EXECUTION_PROCESS_ERROR,
                cause=error,
                error_msg=f"Presentation review {function.__name__}: {error}",
            ) from error

    return wrapped


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, value):
    """Atomically publish a JSON object; never return an unwritten report path."""
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def add_check(report, check_id, status, evidence, slide_ids=()):
    report["checks"].append({"check_id": check_id, "status": status, "evidence": evidence})
    if status == "failed":
        report["issues"].append(
            {
                "probe_id": check_id,
                "severity": "major",
                "affected_slides": list(slide_ids),
                "evidence": {"description": str(evidence)},
            }
        )


def finish(report):
    statuses = [check["status"] for check in report["checks"]]
    report["coverage_complete"] = bool(statuses) and all(
        status in {"passed", "failed", "not_applicable"} for status in statuses
    )
    report["status"] = "failed" if "failed" in statuses else "passed" if report["coverage_complete"] else "incomplete"
    write_json(report["report_path"], report)
    return report
