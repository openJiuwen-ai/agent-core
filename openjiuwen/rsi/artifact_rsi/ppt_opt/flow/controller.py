"""User confirmation, revision and cancellation endpoints for PPT tasks."""

import time
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import log_event, task_entry
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow.state import load_task, task_lock, transition, write_json


@task_entry
def confirm_brief(workspace: str | Path, revision: int) -> dict:
    """Confirm exactly the displayed revision; call run_rounds to continue."""
    root = Path(workspace)
    with task_lock(root):
        task = load_task(root)
        _waiting(task, revision)
        task["brief_confirmation"] = {"revision": revision, "source": "user", "at": time.time()}
        write_json(root / "task.json", task)
        log_event("brief.confirmed", "用户已确认 Brief", revision=revision, source="user")
        return task


@task_entry
def revise_brief(workspace: str | Path, revision: int, feedback: str) -> dict:
    """Queue a revision request (or answer a clarification) for the next run."""
    if not feedback.strip():
        raise ValueError("feedback is required")
    root = Path(workspace)
    with task_lock(root):
        task = load_task(root)
        _waiting(task, revision, clarification=True)
        task["brief_feedback"] = feedback.strip()
        task.setdefault("brief_feedback_history", []).append(feedback.strip())
        task["brief_confirmation"] = None
        task["brief_deadline"] = None
        transition(root, task, "BRIEF_ALIGN", "用户修订 Brief")
        log_event("brief.revision_requested", "已接收 Brief 修订请求", revision=revision)
        return task


@task_entry
def cancel_task(workspace: str | Path) -> None:
    """Request cancellation, including while a task is running."""
    root = Path(workspace)
    load_task(root)
    write_json(root / "cancel.json", {"at": time.time()})
    log_event("task.cancel_requested", "已请求终止任务")


def _waiting(task, revision, clarification=False):
    if task["status"] != "WAIT_USER" or task.get("brief_confirmation"):
        raise ValueError("Brief 已确认或任务不在等待阶段，不支持后续内容反馈")
    if revision != task.get("brief_revision", 0):
        raise ValueError("Brief revision 已过期")
    if not clarification and task.get("wait_reason") != "brief_confirmation":
        raise ValueError("关键输入尚未补齐")
