# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Assemble the PPT brief agent for new-deck routes."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import yaml

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.rails import AskUserRail
from openjiuwen.rsi.artifact_rsi.ppt_opt.brief.template_route import resolve_template_route_tool
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import budget_model

_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "brief.md"
_ENV_VAR_RE = re.compile(r"\$\{(\w+)}")
_MAX_ITERATIONS = 12


def create_ppt_brief_agent(
    *,
    workspace: str | Path,
    model_config_ref: str | None = None,
    model: Model | None = None,
    questionnaire: bool = False,
) -> Any:
    """Create the agent that confirms a new-deck brief and then stops."""
    resolved = model if model is not None else load_ppt_brief_model(model_config_ref or "")
    resolved = budget_model(resolved)
    work_dir = Path(workspace)
    work_dir.mkdir(parents=True, exist_ok=True)
    return create_deep_agent(
        resolved,
        card=AgentCard(
            name="ppt_brief",
            description="Confirms a brief for a new PPT from a topic, materials, or a template.",
        ),
        system_prompt=(_PROMPT_PATH.with_name("questionnaire.md") if questionnaire else _PROMPT_PATH).read_text(encoding="utf-8"),
        tools=[] if questionnaire else [resolve_template_route_tool],
        rails=[] if questionnaire else [AskUserRail()],
        language="cn",
        enable_task_loop=False,
        restrict_to_work_dir=True,
        max_iterations=_MAX_ITERATIONS,
        workspace=str(work_dir),
    )


def load_ppt_brief_model(model_config_ref: str) -> Model:
    """Load a plain model from YAML or JSON. Values may use ``${ENV}``."""
    if not model_config_ref.strip():
        raise FileNotFoundError("model_config_ref is required")
    path = Path(model_config_ref).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"model config not found: {path}")
    raw = _read_config(path)
    client_data = raw.get("model_client_config")
    if not isinstance(client_data, dict):
        raise ValueError("model_client_config must be a mapping")
    request_data = raw.get("model_request_config")
    if request_data is not None and not isinstance(request_data, dict):
        raise ValueError("model_request_config must be a mapping")
    client = ModelClientConfig.model_validate(_expand_env(client_data))
    request = ModelRequestConfig.model_validate(_expand_env(request_data)) if request_data else None
    return Model(model_client_config=client, model_config=request)


def _read_config(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"model config must be a mapping: {path}")
    return data


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_VAR_RE.sub(lambda match: os.environ.get(match.group(1), ""), value)
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    return value


__all__ = ["create_ppt_brief_agent", "load_ppt_brief_model"]
