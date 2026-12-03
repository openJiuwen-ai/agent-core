# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Script-owned request and artifact ids. The agent does not assign these."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

_INDEX = "artifact_index.json"
_ARTIFACT_URI = "artifact://"
_VERSION_RE = re.compile(r"v(\d+)$", re.IGNORECASE)
_PPT_RE = re.compile(r"^ppt-v(\d+)$", re.IGNORECASE)


@dataclass(frozen=True)
class AssignedArtifact:
    artifact_id: str
    version: str
    file_uri: str
    note: str = ""


def assign_artifact(
    workspace: Path,
    *,
    operation: str,
    plan_id: str = "",
    artifact_id: str | None = None,
    version: str | None = None,
) -> AssignedArtifact:
    """Pick the next free ppt version. An existing success is never reused.

    ``operation`` and ``plan_id`` identify the run for callers. They do not choose the number.
    """
    _ = (operation, plan_id)
    taken = _taken(workspace)
    if artifact_id or version:
        chosen_id, chosen_version = _explicit(artifact_id, version)
    else:
        chosen_id, chosen_version = _preferred(_load(workspace)["next_version"])
    note = ""
    if chosen_id in taken:
        previous = chosen_id
        number = _ppt_number(previous)
        start = number + 1 if number is not None else int(_load(workspace)["next_version"])
        chosen_id, chosen_version = _first_free(taken, start)
        note = f"{previous} 已登记，改用 {chosen_id}"
    return AssignedArtifact(
        artifact_id=chosen_id,
        version=chosen_version,
        file_uri=f"artifact://{chosen_id}",
        note=note,
    )


def commit_run(
    workspace: Path,
    *,
    request_id: str,
    operation: str,
    status: str,
    artifact_id: str = "",
    version: str = "",
    file_uri: str = "",
    plan_id: str = "",
) -> None:
    """Append one run. Only a success advances the version counter."""
    data = _load(workspace)
    success = status == "success"
    data["runs"].append(
        {
            "request_id": request_id,
            "operation": operation,
            "status": status,
            "plan_id": plan_id,
            "artifact_id": artifact_id if success else "",
            "version": version if success else "",
            "file_uri": file_uri if success else "",
        }
    )
    if success:
        number = _ppt_number(artifact_id)
        if number is not None:
            data["next_version"] = max(int(data["next_version"]), number + 1)
    _save(workspace, data)


def resolve_artifact(workspace: str | Path, file_uri: str) -> Path:
    """Map ``artifact://ppt-v3`` back to the stored pptx."""
    if not file_uri.startswith(_ARTIFACT_URI):
        raise ValueError("file_uri must start with artifact://")
    return _artifact_file(Path(workspace), file_uri[len(_ARTIFACT_URI):])


def _preferred(next_version: int) -> tuple[str, str]:
    """Number the deck from the index. A plan id is not a version."""
    return f"ppt-v{next_version}", f"V{next_version}"


def _explicit(artifact_id: str | None, version: str | None) -> tuple[str, str]:
    if artifact_id and version:
        return artifact_id.strip(), version.strip()
    if artifact_id:
        number = _ppt_number(artifact_id.strip())
        derived = f"V{number}" if number is not None else artifact_id.strip()
        return artifact_id.strip(), derived
    if version is None:
        raise ValueError("version is required")
    match = _VERSION_RE.search(version.strip())
    if match is None:
        raise ValueError("version must look like V3")
    return f"ppt-v{match.group(1)}", f"V{match.group(1)}"


def _first_free(taken: set[str], start: int) -> tuple[str, str]:
    number = start
    while f"ppt-v{number}" in taken:
        number += 1
    return f"ppt-v{number}", f"V{number}"


def _taken(workspace: Path) -> set[str]:
    return {item["artifact_id"] for item in _load(workspace)["runs"] if item.get("artifact_id")}


def _ppt_number(artifact_id: str) -> int | None:
    match = _PPT_RE.match(artifact_id.strip())
    if match is None:
        return None
    return int(match.group(1))


def _load(workspace: Path) -> dict:
    path = workspace / _INDEX
    if not path.is_file():
        return {"next_version": 0, "runs": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("next_version", 0)
    data.setdefault("runs", [])
    return data


def _save(workspace: Path, data: dict) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    path = workspace / _INDEX
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _artifact_file(workspace: Path, artifact_id: str) -> Path:
    return workspace / "artifacts" / f"{_safe_id(artifact_id)}.pptx"


def _safe_id(artifact_id: str) -> str:
    text = artifact_id.strip()
    if not text or text in {".", ".."} or any(separator in text for separator in ("/", "\\")):
        raise ValueError("artifact_id must be a single name")
    return text


__all__ = ["AssignedArtifact", "assign_artifact", "commit_run", "resolve_artifact"]
