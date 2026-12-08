"""Persistent task state and legal transitions for presentation optimization."""

import json
import os
import time
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from openjiuwen.rsi.artifact_rsi.ppt_opt.logging import PptLoggingConfig, bind_context, log_event
from openjiuwen.rsi.artifact_rsi.ppt_opt.schema.skills import PptSkillConfig

if TYPE_CHECKING:
    from openjiuwen.rsi.artifact_rsi.ppt_opt.versions import SkillResult


class TaskStatus(str, Enum):
    INIT = "INIT"
    BRIEF_ALIGN = "BRIEF_ALIGN"
    WAIT_USER = "WAIT_USER"
    OUTLINE = "OUTLINE"
    CONTENT = "CONTENT"
    GENERATE = "GENERATE"
    RENDER = "RENDER"
    EVALUATE = "EVALUATE"
    DECIDE = "DECIDE"
    PLAN = "PLAN"
    EXECUTE = "EXECUTE"
    RECOVERY = "RECOVERY"
    COMPLETED = "COMPLETED"
    CONVERGED = "CONVERGED"
    STOPPED = "STOPPED"


class FlowConfig(BaseModel):
    """Immutable limits persisted at task creation."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    max_tokens: int | None = Field(default=None, gt=0, description="Legacy field; task token limits are ignored")
    max_runtime_seconds: float = Field(default=43200, gt=0)
    brief_timeout_seconds: float = Field(default=180, gt=0)
    brief_questionnaire_enabled: bool = False
    quality_target: float = Field(default=85, ge=0, le=100)
    convergence_rounds: int = Field(default=2, ge=1)
    minimum_improvement: float = Field(default=1, ge=0)
    max_retries: int = Field(default=1, ge=0, le=1)
    logging: PptLoggingConfig = Field(default_factory=PptLoggingConfig)
    ppt_skills: PptSkillConfig = Field(default_factory=PptSkillConfig)


class TaskState(BaseModel):
    """Validated lifecycle fields, with additive controller metadata."""

    model_config = ConfigDict(extra="allow")
    schema_version: int = 2
    task_id: str
    status: TaskStatus
    requirement: str
    config: FlowConfig
    current_iteration: int = Field(default=0, ge=0)
    max_iterations: int = Field(default=5, ge=1)
    brief_revision: int = Field(default=0, ge=0)


TERMINAL = {"COMPLETED", "CONVERGED", "STOPPED"}
_NEXT = {
    "INIT": {"BRIEF_ALIGN", "WAIT_USER"},
    "BRIEF_ALIGN": {"WAIT_USER"},
    "WAIT_USER": {"BRIEF_ALIGN", "OUTLINE", "CONTENT", "GENERATE", "RENDER"},
    "OUTLINE": {"WAIT_USER"},
    "CONTENT": {"WAIT_USER"},
    "GENERATE": {"RENDER"},
    "RENDER": {"EVALUATE"},
    "EVALUATE": {"DECIDE"},
    "DECIDE": {"PLAN", "COMPLETED", "CONVERGED"},
    "PLAN": {"EXECUTE"},
    "EXECUTE": {"RENDER"},
    "RECOVERY": {"GENERATE", "RENDER", "EVALUATE", "EXECUTE", "WAIT_USER", "DECIDE", "PLAN"},
}


def task_lock(root: Path) -> FileLock:
    """Share the same nonblocking workspace lock across task entry points."""
    root.mkdir(parents=True, exist_ok=True)
    # The control lock stays outside the top-level files affected by attrib +R.
    lock_dir = root / "budget" if os.name == "nt" else root
    lock_dir.mkdir(parents=True, exist_ok=True)
    return FileLock(str(lock_dir / ".task.lock"), timeout=0)


def write_json(path: Path, value: dict) -> None:
    """Replace one JSON file atomically, also across concurrent readers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_json(root: Path, name: str) -> dict:
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("PPT state path outside workspace")
    return json.loads(path.read_text(encoding="utf-8"))


def load_task(root: Path) -> dict:
    data = load_json(root, "task.json")
    if data.get("schema_version") == 2:
        TaskState.model_validate(data)
    return data


def advance_after_review(
    root: Path, task: dict, config: FlowConfig, *, qualified: bool, check_budget: Callable[[], None],
) -> None:
    """Persist the decision to plan another edit or finish the task."""
    if (root / "cancel.json").exists():
        check_budget()
    if qualified:
        transition(root, task, "COMPLETED", "达到质量目标")
        return
    check_budget()
    if task["current_iteration"] >= task["max_iterations"]:
        transition(root, task, "STOPPED", "达到最大优化轮次")
    elif task["low_gain_rounds"] >= config.convergence_rounds:
        transition(root, task, "CONVERGED", "连续优化收益不足")
    else:
        transition(root, task, "PLAN")


def advance_after_plan(root: Path, task: dict, *, has_edits: bool) -> None:
    """Proceed with an actionable plan or stop at the reviewed version."""
    if has_edits:
        transition(root, task, "EXECUTE")
    else:
        task["inflight"] = None
        transition(root, task, "STOPPED", "未达标且没有可执行的修改")


def record_edit_result(root: Path, task: dict, result: "SkillResult") -> None:
    """Stop after a failed edit or stage the new version for review."""
    if result.status != "success" or result.artifact is None:
        transition(root, task, "STOPPED", f"修改失败：{result.execution.summary}")
        return
    task.update(
        current_iteration=task["current_iteration"] + 1,
        current_artifact=result.artifact.model_dump(),
        pending_edit_plan_id=None,
        inflight=None,
        inflight_index_size=None,
    )


def transition(root: Path, task: dict, status: str, reason: str = "", *, recovered: bool = False) -> None:
    old = task["status"]
    if old != status:
        allowed = _NEXT.get(old, set()) | {"STOPPED", "RECOVERY"}
        if recovered:
            allowed |= _NEXT["RECOVERY"]
        if old in TERMINAL or status not in allowed:
            raise ValueError(f"Illegal PPT transition: {old} -> {status}")
        task.setdefault("history", []).append({"from": old, "to": status, "reason": reason, "at": time.time()})
    task["status"] = TaskStatus(status).value
    task["stop_reason"] = reason or None
    write_json(root / "task.json", task)
    bind_context(
        task_id=task.get("task_id"),
        iteration=task.get("current_iteration"),
        stage=status,
        artifact_id=(task.get("current_artifact") or {}).get("artifact_id"),
    )
    if old != status:
        log_event("state.transition", "任务状态已保存", previous_status=old, status=status, reason=reason)
        if status in TERMINAL:
            log_event(
                "task.end", "任务结束", status=status, reason=reason, best_artifact_id=task.get("best_artifact_id")
            )
