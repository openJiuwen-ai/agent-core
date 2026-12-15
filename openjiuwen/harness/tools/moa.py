# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""On-demand reference consultation using the trusted MoA model window."""

from __future__ import annotations

from typing import Any, AsyncIterator

from openjiuwen.core.foundation.tool import Tool, ToolExposure
from openjiuwen.harness.moa.config import MoAConfig
from openjiuwen.harness.moa.consultation import prepare_reference
from openjiuwen.harness.moa.state import active_moa
from openjiuwen.harness.prompts.tools import ToolCardBuildOptions, build_tool_card
from openjiuwen.harness.prompts.tools.moa import CONSULT_TOOL
from openjiuwen.harness.tools.base_tool import ToolOutput
from openjiuwen.harness.prompts.moa import render_reference_proposals


class ConsultReferenceModels(Tool):
    """Optional specific question; the rail supplies the trusted model window."""

    def __init__(self, config: MoAConfig, language: str = "cn") -> None:
        card = build_tool_card(
            CONSULT_TOOL,
            CONSULT_TOOL,
            language=language,
            options=ToolCardBuildOptions(parallel_safe=False, idempotent=False),
        )
        card.exposure = ToolExposure.DIRECT
        super().__init__(card)
        self._config = config

    async def invoke(self, inputs: dict[str, Any], **kwargs: Any) -> ToolOutput:  # type: ignore[override]
        del kwargs
        state = active_moa.get()
        unavailable = not isinstance(inputs, dict)
        if not unavailable:
            unavailable = bool(set(inputs) - {"question"}) or (
                "question" in inputs and not isinstance(inputs["question"], str)
            )
        if state is not None:
            unavailable = unavailable or state.closed or not state.baseline
        if state is None or unavailable:
            return ToolOutput(success=False, error="Consultation is unavailable for this call.")
        if state.completed_turns < 1:
            return ToolOutput(success=False, error="Complete one primary-model turn before consulting.")
        if state.consultation_rejection:
            return ToolOutput(success=False, error=state.consultation_rejection)
        target = (state.active_key[0], state.active_key[1] + 1) if state.active_key is not None else None
        result = await prepare_reference(
            self._config, state, state.baseline, target, delivery="tool", question=inputs.get("question"),
        )
        if result is None:
            return ToolOutput(success=False, error="Reference-call budget exhausted.")
        if not result.accepted:
            return ToolOutput(success=False, error="Consultation no longer applies to the active task.")
        data = {
            "reference_count": len(self._config.reference_models), "success_count": result.success_count,
            "retained_count": len(result.sources), "outcome": result.outcome,
            "failure_stages": list(result.failure_stages),
        }
        if self._config.persist_reference_proposals:
            data["content"] = (
                render_reference_proposals(
                    ((source.index, source.text) for source in result.sources), self._config.max_advice_chars,
                ) if result.sources else ""
            )
            data["proposal_batch_id"] = result.delivery_id
        error = None
        if result.outcome == "unavailable":
            stages = ", ".join(result.failure_stages)
            error = f"Reference consultation unavailable; failed stages: {stages}."
        return ToolOutput(success=result.outcome != "unavailable", data=data, error=error)

    def render_for_llm(self, output: ToolOutput) -> str:
        """Keep outcome and counts in the text actually read by the primary model."""
        data = output.data
        if not isinstance(data, dict) or "outcome" not in data:
            return super().render_for_llm(output)
        outcome = data["outcome"]
        stages = data["failure_stages"]
        if not output.success:
            header = "Reference consultation is unavailable."
        elif stages:
            header = "Reference consultation completed with partial results."
        else:
            header = "Reference consultation completed successfully."
        lines = [
            header,
            f"Reference models consulted: {data['reference_count']}. Retained proposals: {data['retained_count']}.",
        ]
        if outcome == "filtered_out":
            lines.append(f"Received {data['success_count']} proposal(s); none passed the quality filter.")
        elif outcome == "no_candidates":
            lines.append("No reference content was returned.")
        else:
            lines.append(f"Received {data['success_count']} non-empty reference proposal(s).")
        if stages:
            names = {"reference": "reference generation", "scoring": "proposal scoring"}
            lines.append("Failed stage(s): " + ", ".join(names.get(stage, "unknown") for stage in stages) + ".")
        if outcome in ("no_candidates", "filtered_out"):
            lines.extend([
                "This is a normal outcome. Continue the original task using the existing context.",
                "Do not retry or investigate configuration solely because no proposals were retained.",
            ])
        elif outcome == "unavailable":
            lines.extend([
                "No new reference advice is available. Continue the original task using the existing context.",
                "Reference advice is optional; this failure does not block the original task.",
                "Do not repeat an unchanged consultation solely to obtain a proposal.",
            ])
        else:
            lines.append(
                "Use only proposals actually visible in the current context; do not retry to collect every reference."
            )
            if not self._config.persist_reference_proposals:
                lines.append("Retained proposals are eligible for temporary delivery on the next model request.")
        content = data.get("content")
        if content:
            lines.extend(["", content])
        return "\n".join(lines)

    async def stream(  # type: ignore[override]
        self, inputs: dict[str, Any], **kwargs: Any
    ) -> AsyncIterator[ToolOutput]:
        yield await self.invoke(inputs, **kwargs)
