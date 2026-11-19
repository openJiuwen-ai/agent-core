# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read pptx-craft's template branch and drop the build command."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from openjiuwen.core.foundation.tool import tool
from openjiuwen.rsi.artifact_rsi.ppt_opt.locations import relay_skill_dir

_KEEP = ("branch", "reason", "warnings", "packDir", "sourcePath")


def _resolver_script() -> Path:
    return relay_skill_dir() / "scripts" / "resolve-template-route.mjs"


def resolve_template_route(pack_dir: str = "", source_path: str = "") -> dict:
    """Return the template branch for a pack directory and/or a source pptx.

    The underlying script also prints a ``next`` build command. That command
    is removed here so the brief step cannot start fill, adapt, or asset prep.
    """
    pack = _absolute_or_empty(pack_dir)
    source = _absolute_or_empty(source_path)
    if pack is None or source is None:
        return {"branch": "error", "reason": "path_not_absolute", "warnings": []}
    if not pack and not source:
        return {"branch": "error", "reason": "missing_template_source", "warnings": []}
    script = _resolver_script()
    if not script.is_file():
        return {"branch": "error", "reason": "resolver_missing", "warnings": [str(script)]}

    command = ["node", str(script)]
    if pack:
        command.extend(["--pack", pack])
    if source:
        command.extend(["--source", source])
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    payload = _parse_stdout(completed.stdout)
    if payload is None:
        detail = (completed.stderr or completed.stdout or "resolver failed").strip()
        return {"branch": "error", "reason": "resolver_failed", "warnings": [detail]}
    result = {key: payload.get(key) for key in _KEEP}
    warnings = result.get("warnings")
    result["warnings"] = warnings if isinstance(warnings, list) else []
    return result


def _absolute_or_empty(value: str) -> str | None:
    text = value.strip()
    if not text:
        return ""
    path = Path(text)
    if not path.is_absolute():
        return None
    return str(path)


def _parse_stdout(stdout: str) -> dict | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return data


resolve_template_route_tool = tool(
    resolve_template_route,
    name="resolve_template_route",
    description=(
        "判定模板源分支。传入模板目录绝对路径、原始 pptx 绝对路径，或两者。"
        "只返回 branch、reason、warnings 和路径。不要根据结果执行构建。"
    ),
)
