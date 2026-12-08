"""Checkpoint recovery for Windows read-only failures during PPT editing."""

import os
import stat
import time
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import load_json, load_task, write_json
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.report import EvaluationReport
from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import resolve_artifact

_MARKER = "budget/readonly_recovery.json"
_WORKSPACE_FILES = (
    ".task.lock", "artifact_index.json", "brief.json", "content.json",
    "issue_list.json", "outline.json", "stage_thought.txt", "task.json",
)


class ReadonlyEditError(RuntimeError):
    """A confirmed read-only failure while writing an edit checkpoint."""


def _readonly(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    if not stat.S_ISREG(info.st_mode) or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Invalid recovery file: {path.name}")
    return bool(attrs & stat.FILE_ATTRIBUTE_READONLY)


def readonly_edit_error(root: Path, task: dict, exc: Exception) -> bool:
    if os.name != "nt" or task.get("inflight") != "modify" or not isinstance(exc, PermissionError):
        return False
    target = exc.filename2 or exc.filename
    if not target:
        return False
    path = Path(target)
    try:
        return path.parent == root and path.name in _WORKSPACE_FILES and _readonly(path)
    except (OSError, ValueError):
        return False


def _is_pptx(path: Path) -> bool:
    try:
        with ZipFile(path) as archive:
            return "ppt/presentation.xml" in archive.namelist()
    except (OSError, BadZipFile):
        return False


def record_readonly_edit_failure(root: Path, task: dict) -> None:
    marker = load_json(root, _MARKER) if (root / _MARKER).exists() else {}
    marker["iteration"] = task["current_iteration"]
    write_json(root / _MARKER, marker)


def edit_checkpoint(root: Path, task: dict) -> dict | None:
    if task.get("status") not in {"PLAN", "EXECUTE", "RECOVERY"} or task.get("inflight") != "modify":
        raise ValueError("No resumable edit checkpoint")
    iteration = task["current_iteration"]
    if iteration >= task["max_iterations"] or (root / "cancel.json").exists():
        raise ValueError("Task cancelled or no remaining iterations")
    budget = load_json(root, "budget/ledger.json")
    used = budget["used_runtime_seconds"]
    if budget.get("active_since") is not None:
        used += max(0, time.time() - budget["active_since"])
    if used >= budget["max_runtime_seconds"]:
        raise ValueError("Task time budget exhausted")

    accepted = task["accepted_artifact"]
    artifact_id = accepted["artifact_id"]
    report = EvaluationReport.model_validate(load_json(root, task["accepted_report_path"]))
    if (
        (task.get("current_artifact") or {}).get("artifact_id") != artifact_id
        or report.artifact_id != artifact_id
        or not _is_pptx(resolve_artifact(root, accepted["file_uri"]))
    ):
        raise ValueError("Accepted artifact does not match the checkpoint")
    runs = load_json(root, "artifact_index.json")["runs"]
    if not any(item.get("status") == "success" and item.get("artifact_id") == artifact_id
               and item.get("file_uri") == accepted["file_uri"] for item in runs):
        raise ValueError("Accepted artifact missing from index")
    review_dir = root / "rounds" / str(task.get("review_offset", 0) + iteration + 1)
    if review_dir.resolve() != review_dir:
        raise ValueError("Invalid review checkpoint directory")
    fence = task.get("inflight_index_size")
    if fence is None:
        selection = load_json(review_dir, "selection.json")
        trial_id = EvaluationReport.model_validate(load_json(root, selection["last_trial_report"])).artifact_id
        matches = [i for i, run in enumerate(runs) if run.get("artifact_id") == trial_id]
        if len(matches) != 1:
            raise ValueError("Cannot identify the pre-edit artifact index")
        fence = matches[0] + 1
    if not isinstance(fence, int) or not 0 <= fence <= len(runs):
        raise ValueError("Invalid artifact index checkpoint")
    committed = [run for run in runs[fence:] if run.get("status") == "success"]
    if not committed:
        return None
    if len(committed) != 1 or committed[0].get("operation") != "modify":
        raise ValueError("Ambiguous committed edit")
    artifact = committed[0]
    if not _is_pptx(resolve_artifact(root, artifact["file_uri"])):
        raise ValueError("Committed edit is unreadable")
    return artifact


def _failure_marker(root, task, failure_reason):
    if os.name != "nt":
        raise ValueError("Read-only edit recovery requires Windows")
    marker = load_json(root, _MARKER) if (root / _MARKER).exists() else {}
    if marker.get("iteration") == task["current_iteration"]:
        return marker
    separator = chr(92)
    reason = failure_reason.replace(separator * 2, separator).casefold()
    if "[winerror 5]" not in reason:
        raise ValueError("No matching read-only failure for the saved edit")
    # ``readonly_edit_error`` accepts any workspace file, so accept the same set here.
    for name in _WORKSPACE_FILES:
        target = str(root / name).casefold()
        if not reason.endswith((f"'{target}'", f'"{target}"')):
            continue
        try:
            if _readonly(root / name):
                return marker
        except (OSError, ValueError):
            continue
    raise ValueError("No matching read-only failure for the saved edit")


def can_resume_readonly_edit(root: Path, failure_reason: str) -> bool:
    try:
        task = load_task(root)
        _failure_marker(root, task, failure_reason)
        edit_checkpoint(root, task)
        return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def prepare_readonly_edit(root: Path, task: dict, mode: str, failure_reason: str) -> None:
    if mode not in {"automatic", "manual"}:
        raise ValueError(f"Invalid read-only recovery mode: {mode}")
    marker = _failure_marker(root, task, failure_reason)
    committed = edit_checkpoint(root, task)
    if mode == "automatic" and marker.get("automatic_used"):
        raise ValueError("Automatic recovery already attempted")
    marker.update(
        iteration=task["current_iteration"],
        automatic_used=mode == "automatic" or marker.get("automatic_used", False),
    )
    write_json(root / _MARKER, marker)
    affected = [root / name for name in _WORKSPACE_FILES if _readonly(root / name)]
    for path in affected:
        path.chmod(stat.S_IWRITE | stat.S_IREAD)
    review = root / "rounds" / str(task.get("review_offset", 0) + task["current_iteration"] + 1)
    repair_status = review / "repair_status.json"
    plan_path = review / "edit_plan.json"
    if committed is None:
        repair_status.unlink(missing_ok=True)
        if task.get("pending_edit_plan_id") is None:
            plan_path.unlink(missing_ok=True)
    else:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.issue_list import note_repair
        from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.pipeline import load_edit_plan
        from openjiuwen.rsi.artifact_rsi.ppt_opt.html_pages import page_files

        if plan_path.is_file():
            slides = {edit.target.slide for edit in load_edit_plan(plan_path).edits}
            original = resolve_artifact(root, task["accepted_artifact"]["file_uri"])
            task["pending_target_slides"] = (
                sorted(page_files(original.with_suffix("") / "pages")) if None in slides else sorted(slides)
            )
        note_repair(root, repair_status)
        task["current_artifact"] = {key: committed[key] for key in ("artifact_id", "version", "file_uri")}
        task["current_iteration"] += 1
    task.update(inflight=None, inflight_index_size=None, pending_edit_plan_id=None)
    task["status"] = "RENDER" if committed else "PLAN"
    task["stop_reason"] = None
    write_json(root / "task.json", task)
