"""Persistent task state and legal transitions for presentation optimization."""

import json
import os
import time
from enum import Enum
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class TaskStatus(str, Enum):
    INIT = "INIT"
    BRIEF_ALIGN = "BRIEF_ALIGN"
    WAIT_USER = "WAIT_USER"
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
    quality_target: float = Field(default=85, ge=0, le=100)
    convergence_rounds: int = Field(default=2, ge=1)
    minimum_improvement: float = Field(default=1, ge=0)
    max_retries: int = Field(default=1, ge=0, le=1)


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
    "WAIT_USER": {"BRIEF_ALIGN", "GENERATE", "RENDER"},
    "GENERATE": {"RENDER"},
    "RENDER": {"EVALUATE"},
    "EVALUATE": {"DECIDE"},
    "DECIDE": {"PLAN", "COMPLETED", "CONVERGED"},
    "PLAN": {"EXECUTE"},
    "EXECUTE": {"RENDER"},
    "RECOVERY": {"GENERATE", "RENDER", "EVALUATE", "EXECUTE", "WAIT_USER", "DECIDE", "PLAN"},
}


def write_json(path: Path, value: dict) -> None:
    """Replace one JSON file atomically, also across concurrent readers."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_task(root: Path) -> dict:
    data = json.loads((root / "task.json").read_text(encoding="utf-8"))
    if data.get("schema_version") == 2:
        TaskState.model_validate(data)
    return data


def transition(root: Path, task: dict, status: str, reason: str = "") -> None:
    old = task["status"]
    if old != status:
        if old in TERMINAL or (status not in {"STOPPED", "RECOVERY"} and status not in _NEXT.get(old, set())):
            raise ValueError(f"Illegal PPT transition: {old} -> {status}")
        task.setdefault("history", []).append({"from": old, "to": status, "reason": reason, "at": time.time()})
    task["status"] = TaskStatus(status).value
    task["stop_reason"] = reason or None
    write_json(root / "task.json", task)
