"""Host-side interactions; schedule advance() again at brief_deadline."""

from pathlib import Path
from typing import Any

from openjiuwen.rsi.artifact_rsi.ppt_opt import FlowConfig, PptLoggingConfig, confirm_brief, revise_brief
from openjiuwen.rsi.artifact_rsi.ppt_opt.flow import FlowResult, run_rounds


async def advance(workspace: Path, model: Any, evaluator_model: str) -> FlowResult:
    """Return a candidate for display or advance the confirmed automatic loop."""
    return await run_rounds(
        "制作一份 Agent 技术汇报 PPT",
        workspace=workspace,
        model=model,
        model_name=evaluator_model,
        rounds=5,
        # Flow events append to workspace/logs/pipeline.log. Enable console only
        # for interactive debugging; SDK output settings remain host-owned.
        config=FlowConfig(max_runtime_seconds=43200, logging=PptLoggingConfig(console=False)),
    )


async def user_confirm(workspace: Path, revision: int, model: Any, evaluator_model: str) -> FlowResult:
    confirm_brief(workspace, revision)
    return await advance(workspace, model, evaluator_model)


async def user_revise(
    workspace: Path,
    revision: int,
    feedback: str,
    model: Any,
    evaluator_model: str,
) -> FlowResult:
    revise_brief(workspace, revision, feedback)
    return await advance(workspace, model, evaluator_model)
