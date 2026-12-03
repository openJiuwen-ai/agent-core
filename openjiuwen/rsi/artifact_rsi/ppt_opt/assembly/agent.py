# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared builder for a PPT agent that has one system prompt and a fixed tool list."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openjiuwen.core.foundation.llm import Model
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.rsi.artifact_rsi.ppt_opt.assembly.model import load_ppt_model
from openjiuwen.rsi.artifact_rsi.ppt_opt.budget import budget_model


def assemble_ppt_agent(
    *,
    name: str,
    description: str,
    system_prompt: str,
    workspace: str | Path,
    max_iterations: int,
    model: Model | None = None,
    model_config_ref: str | None = None,
    tools: list[Any] | None = None,
    rails: list[Any] | None = None,
    restrict_to_work_dir: bool = True,
    subagents: list[Any] | None = None,
    enable_subagent_runtime: bool = False,
) -> Any:
    """Create one deep agent. Callers choose the prompt, tools, and rails."""
    resolved = model if model is not None else load_ppt_model(model_config_ref or "")
    resolved = budget_model(resolved)
    work_dir = Path(workspace)
    work_dir.mkdir(parents=True, exist_ok=True)
    return create_deep_agent(
        resolved,
        card=AgentCard(name=name, description=description),
        system_prompt=system_prompt,
        tools=list(tools or []),
        rails=list(rails or []),
        subagents=subagents,
        enable_subagent_runtime=enable_subagent_runtime,
        language="cn",
        enable_task_loop=False,
        restrict_to_work_dir=restrict_to_work_dir,
        max_iterations=max_iterations,
        workspace=str(work_dir),
    )


__all__ = ["assemble_ppt_agent"]
