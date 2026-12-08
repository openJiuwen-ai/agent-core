"""Read the PPT execution analysis from the durable task budget."""

from collections import defaultdict
import json
from pathlib import Path


def read_analysis(directory: Path) -> dict | None:
    try:
        data = json.loads((directory / "ledger.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    attempts = data.get("analysis_attempts")
    if attempts is None:
        return None

    calls = defaultdict(list)
    for call in data.get("calls", {}).values():
        calls[call.get("attempt_id")].append(call.get("tokens"))
    preparation = defaultdict(list)
    for key, attempt in attempts.items():
        if attempt["kind"] == "evaluation_preparation":
            preparation[attempt["parent_id"]].append((key, attempt))
    rows = {}
    for key, attempt in attempts.items():
        kind = attempt["kind"]
        if kind == "evaluation_preparation":
            continue
        duration = attempt.get("elapsed_seconds")
        spans = preparation[key]
        if spans:
            prep_duration = _preparation_duration([span for _, span in spans])
            if duration is not None and prep_duration is not None:
                duration = max(0, duration - prep_duration)
            else:
                duration = None
            prep_calls = [tokens for child, _ in spans for tokens in calls[child]]
            prep_status = _status([span["status"] for _, span in spans])
            _append(rows, attempt, "evaluation_preparation", key, prep_duration, prep_calls, prep_status)
        status = attempt["status"]
        if attempt.get("result_status") == "failed":
            status = "failed"
        _append(rows, attempt, kind, key, duration, calls[key], status, attempt.get("output_artifact_id"))

    total = data.get("used_tokens", 0)
    usage_complete = data.get("complete") is True and all(
        call.get("status") == "done" for call in data.get("calls", {}).values()
    )
    rendered = []
    offset = _review_offset(directory.parent)
    for row in rows.values():
        row["duration_seconds"] = _duration([attempt["duration_seconds"] for attempt in row["attempts"]])
        row.update(_usage(row.pop("calls")))
        if row["kind"] in {"evaluate", "evaluation_preparation"} and row["iteration"] is not None:
            selected = _selected_artifact(directory.parent, offset + row["iteration"] + 1)
            if selected:
                row["selection_status"] = "accepted" if selected == row["artifact_id"] else "not_accepted"
        rendered.append(row)
    return {
        "schema_version": 1,
        "total_tokens": total,
        "total_duration_seconds": data.get("used_runtime_seconds"),
        "token_status": "recorded" if usage_complete else ("partial" if total else "unavailable"),
        "unassigned_tokens": max(0, total - sum(row["tokens"] or 0 for row in rendered)),
        "stages": rendered,
    }


def _review_offset(root: Path) -> int:
    """Resumed tasks restart iteration numbers while ``rounds`` keeps counting."""
    try:
        offset = json.loads((root / "task.json").read_text(encoding="utf-8")).get("review_offset", 0)
    except (OSError, ValueError, AttributeError, TypeError):
        return 0
    return offset if isinstance(offset, int) and offset >= 0 else 0


def _selected_artifact(root: Path, round_number: int) -> str | None:
    try:
        decision = json.loads((root / "rounds" / str(round_number) / "selection.json").read_text(encoding="utf-8"))
        return decision["artifact"]["artifact_id"]
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _preparation_duration(spans):
    if any(span.get("elapsed_seconds") is None for span in spans):
        return None
    elapsed = 0.0
    covered_until = float("-inf")
    for span in sorted(spans, key=lambda item: item["started"]):
        start = span["started"]
        end = start + span["elapsed_seconds"]
        elapsed += max(0.0, end - max(start, covered_until))
        covered_until = max(covered_until, end)
    return elapsed


def _duration(durations):
    return None if any(value is None for value in durations) else sum(durations)


def _status(statuses):
    for status in ("interrupted", "failed"):
        if status in statuses:
            return status
    return "completed"


def _usage(calls):
    known = [value for value in calls if isinstance(value, int) and value >= 0]
    if len(known) == len(calls):
        return {"tokens": sum(known), "token_status": "recorded"}
    return {"tokens": sum(known) if known else None, "token_status": "partial" if known else "unavailable"}


def _append(rows, attempt, kind, key, duration, calls, status, output_artifact_id=None):
    iteration = attempt["iteration"]
    artifact_id = attempt["artifact_id"]
    row = rows.setdefault((kind, iteration, artifact_id), {
        "kind": kind, "iteration": iteration, "artifact_id": artifact_id, "attempts": [], "calls": [],
    })
    if status == "interrupted" and not calls:
        calls = [None]
    row["calls"].extend(calls)
    if output_artifact_id:
        row["output_artifact_id"] = output_artifact_id
    usage = _usage(calls)
    row["attempts"].append({
        "id": key, "status": status, "output_artifact_id": output_artifact_id,
        "duration_seconds": duration, **usage,
    })
