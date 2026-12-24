# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline runnable example for host-side tool-call evidence verification.

Demonstrates how ``ToolEvidenceRail`` captures individual tool invocations by
call ID through openJiuwen's ``AgentCallbackManager`` / ``@rail`` lifecycle
and flags cross-call numeric mis-citations for human review—without requiring
external LLM credentials.

Run from the repository root::

    python examples/react_agent/evidence_verification/demo.py
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Dict

# Allow running directly as ``python examples/react_agent/evidence_verification/demo.py``.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from examples.react_agent.evidence_verification.evidence_checker import (  # noqa: E402
    EvidenceClaim,
    ToolEvidenceRail,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall  # noqa: E402
from openjiuwen.core.single_agent.agent_callback_manager import AgentCallbackManager  # noqa: E402
from openjiuwen.core.single_agent.rail import (  # noqa: E402
    AgentCallbackContext,
    AgentCallbackEvent,
    AgentRail,
    InvokeInputs,
    ToolCallInputs,
)
from openjiuwen.core.single_agent.rail import rail as rail_decorator  # noqa: E402

INVENTORY_DB: Dict[str, str] = {
    "A": "Zone A has 13 items (availability 98.537%).",
    "B": "Zone B has 3 items (availability 100%).",
}


class DemoReActHarness:
    """Minimal offline harness exercising openJiuwen's real @rail callback chain."""

    def __init__(self) -> None:
        self.agent_id = f"evidence_demo_{uuid.uuid4().hex[:8]}"
        self.agent_callback_manager = AgentCallbackManager(self.agent_id)

    async def register_rail(self, rail_instance: AgentRail) -> None:
        await self.agent_callback_manager.register_rail(rail_instance, self)

    async def cleanup(self) -> None:
        await self.agent_callback_manager.clear()

    @rail_decorator(
        before=AgentCallbackEvent.BEFORE_TOOL_CALL,
        after=AgentCallbackEvent.AFTER_TOOL_CALL,
        on_exception=AgentCallbackEvent.ON_TOOL_EXCEPTION,
    )
    async def run_tool(
        self,
        ctx: AgentCallbackContext,
        handler: Callable[[Dict[str, Any]], Any],
    ) -> Any:
        assert isinstance(ctx.inputs, ToolCallInputs)
        result = handler(ctx.inputs.tool_args or {})
        if inspect.isawaitable(result):
            result = await result
        ctx.inputs.tool_result = result
        return result


async def _lookup_stock(args: Dict[str, Any]) -> str:
    zone = str(args["zone"])
    # Simulate out-of-order parallel completion: Zone B finishes before Zone A.
    await asyncio.sleep(0.03 if zone == "A" else 0.005)
    return INVENTORY_DB[zone]


async def run_demo() -> Dict[str, Any]:
    """Run deterministic pass and mis-citation review scenarios offline."""
    harness = DemoReActHarness()
    evidence_rail = ToolEvidenceRail()
    await harness.register_rail(evidence_rail)
    try:
        invoke_ctx = AgentCallbackContext(
            agent=harness,
            inputs=InvokeInputs(query="Compare inventory in Zone A and Zone B"),
        )
        await invoke_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

        async def _call_stock(call_id: str, zone: str) -> None:
            tool_ctx = AgentCallbackContext(
                agent=harness,
                inputs=ToolCallInputs(
                    tool_call=ToolCall(
                        id=call_id,
                        type="function",
                        name="lookup_stock",
                        arguments=json.dumps({"zone": zone}),
                    ),
                    tool_name="lookup_stock",
                    tool_args={"zone": zone},
                    react_iteration=1,
                ),
            )
            await harness.run_tool(tool_ctx, _lookup_stock)

        # Execute both tool calls concurrently; stock:2 finishes before stock:1.
        await asyncio.gather(
            _call_stock("stock:1", "A"),
            _call_stock("stock:2", "B"),
        )

        # Keep the completed observations on the host, separate from model inputs.
        snapshot = evidence_rail.snapshot()
        await invoke_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)

        # 1) Supported claims (exact counts + allowed decimal rounding 98.537% -> 98.54%)
        pass_report = evidence_rail.verify_claims(
            [
                EvidenceClaim(
                    source_id="stock:1",
                    fact="Zone A has 13 items at 98.54% availability.",
                    quote="Zone A has 13 items (availability 98.537%).",
                ),
                EvidenceClaim(
                    source_id="stock:2",
                    fact="Zone B has 3 items.",
                    quote="Zone B has 3 items",
                ),
            ],
            snapshot=snapshot,
        )

        # 2) Cross-call mis-citation: claims "3 items" while citing stock:1 (which says 13)
        review_report = evidence_rail.verify_claims(
            [
                EvidenceClaim(
                    source_id="stock:1",
                    fact="Zone A has 3 items.",
                ),
                EvidenceClaim(
                    source_id="stock:1",
                    fact="Zone A has 13 items.",
                    quote="Zone A has 99 items",
                ),
                EvidenceClaim(
                    source_id="stock:99",
                    fact="Zone C has 5 items.",
                ),
            ],
            snapshot=snapshot,
        )

        return {
            "recorded_source_ids": list(evidence_rail.recorded_source_ids(snapshot=snapshot)),
            "pass_case": pass_report.to_dict(),
            "review_case": review_report.to_dict(),
        }
    finally:
        await harness.cleanup()


def main() -> int:
    summary = asyncio.run(run_demo())
    sys.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
