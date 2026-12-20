# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deterministic offline unit tests for the ReActAgent evidence verification example.

Covers all scenarios specified in Feature Issue #3929:
- Exact per-invocation ID binding under parallel out-of-order tool completions,
- Rejection of substring/cross-call mis-citations (3 vs 13 across stock:1/stock:2),
- Rejection of unknown, failed, and previous-run invocation IDs,
- Verbatim quote verification and numeric matching restricted to the cited quote,
- Exact integer counts vs explicit decimal rounding (98.537% -> 98.54%),
- Strict sign and percent-unit matching,
- Human-review routing without disclosing raw tool observations.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from examples.react_agent.evidence_verification.demo import DemoReActHarness, run_demo
from examples.react_agent.evidence_verification.evidence_checker import (
    EvidenceClaim,
    ToolEvidenceRail,
    verify_evidence_claims,
)
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.rail import (
    AgentCallbackContext,
    AgentCallbackEvent,
    AgentRail,
    InvokeInputs,
    ToolCallInputs,
)


def _tool_ctx(harness: DemoReActHarness, call_id: str, tool_name: str, args: dict) -> AgentCallbackContext:
    return AgentCallbackContext(
        agent=harness,
        inputs=ToolCallInputs(
            tool_call=ToolCall(
                id=call_id,
                type="function",
                name=tool_name,
                arguments=json.dumps(args),
            ),
            tool_name=tool_name,
            tool_args=args,
            react_iteration=1,
        ),
    )


def test_tool_evidence_rail_inherits_agent_rail() -> None:
    evidence_rail = ToolEvidenceRail()
    assert isinstance(evidence_rail, AgentRail)
    callbacks = evidence_rail.get_callbacks()
    assert set(callbacks.keys()) == {
        AgentCallbackEvent.BEFORE_INVOKE,
        AgentCallbackEvent.AFTER_INVOKE,
        AgentCallbackEvent.BEFORE_TOOL_CALL,
        AgentCallbackEvent.AFTER_TOOL_CALL,
        AgentCallbackEvent.ON_TOOL_EXCEPTION,
    }


def test_parallel_out_of_order_calls_and_cross_call_miscitation() -> None:
    async def _run() -> None:
        harness = DemoReActHarness()
        evidence_rail = ToolEvidenceRail()
        await harness.register_rail(evidence_rail)
        try:
            invoke_ctx = AgentCallbackContext(
                agent=harness,
                inputs=InvokeInputs(query="check stock"),
            )
            await invoke_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)

            async def _slow_zone_a(_args: dict) -> str:
                await asyncio.sleep(0.03)
                return "Zone A has 13 items"

            async def _fast_zone_b(_args: dict) -> str:
                await asyncio.sleep(0.005)
                return "Zone B has 3 items"

            await asyncio.gather(
                harness.run_tool(_tool_ctx(harness, "stock:1", "stock", {"zone": "A"}), _slow_zone_a),
                harness.run_tool(_tool_ctx(harness, "stock:2", "stock", {"zone": "B"}), _fast_zone_b),
            )

            # stock:2 finished first, yet stock:1 still maps strictly to Zone A (13 items).
            valid = evidence_rail.verify_claims(
                [
                    EvidenceClaim(source_id="stock:1", fact="Zone A has 13 items"),
                    EvidenceClaim(source_id="stock:2", fact="Zone B has 3 items"),
                ]
            )
            assert valid.needs_review is False
            assert [check.status for check in valid.checks] == ["ok", "ok"]

            # Claiming 3 against stock:1 must fail even though 3 appears in "13" and in stock:2.
            miscited = evidence_rail.verify_claims([EvidenceClaim(source_id="stock:1", fact="Zone A has 3 items")])
            assert miscited.needs_review is True
            assert miscited.checks[0].status == "missing_numbers"
            assert miscited.checks[0].missing == ("3",)

            # Raw observation text must not be disclosed in the serialized review report.
            serialized = json.dumps(miscited.to_dict(), ensure_ascii=False)
            assert "Zone A has 13 items" not in serialized
            assert "Zone B has 3 items" not in serialized

            await invoke_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
        finally:
            await harness.cleanup()

    asyncio.run(_run())


def test_rejects_failed_unknown_and_previous_run_invocations() -> None:
    async def _run() -> None:
        harness = DemoReActHarness()
        evidence_rail = ToolEvidenceRail()
        await harness.register_rail(evidence_rail)
        try:
            # Run 1 records stock:old and drops stock:failed
            run1_ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="run 1"))
            await run1_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)
            await harness.run_tool(
                _tool_ctx(harness, "stock:old", "stock", {"zone": "A"}),
                lambda _args: "Zone A has 13 items",
            )
            with pytest.raises(RuntimeError, match="timeout"):
                await harness.run_tool(
                    _tool_ctx(harness, "stock:failed", "stock", {"zone": "B"}),
                    lambda _args: (_ for _ in ()).throw(RuntimeError("timeout")),
                )

            run1_report = evidence_rail.verify_claims(
                [
                    EvidenceClaim(source_id="stock:old", fact="13 items"),
                    EvidenceClaim(source_id="stock:failed", fact="3 items"),
                    EvidenceClaim(source_id="stock:unknown", fact="5 items"),
                ]
            )
            assert [c.status for c in run1_report.checks] == [
                "ok",
                "unknown_source",
                "unknown_source",
            ]
            await run1_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)

            # Run 2 resets the ledger; citing previous-run stock:old must fail.
            run2_ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="run 2"))
            await run2_ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)
            await harness.run_tool(
                _tool_ctx(harness, "stock:new", "stock", {"zone": "B"}),
                lambda _args: "Zone B has 3 items",
            )
            run2_report = evidence_rail.verify_claims(
                [
                    EvidenceClaim(source_id="stock:old", fact="13 items"),
                    EvidenceClaim(source_id="stock:new", fact="3 items"),
                ]
            )
            assert run2_report.needs_review is True
            assert [c.status for c in run2_report.checks] == ["unknown_source", "ok"]
            await run2_ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
        finally:
            await harness.cleanup()

    asyncio.run(_run())


def test_quote_scoping_exact_counts_rounding_sign_and_percent() -> None:
    observations = {
        "metrics:1": "Efficiency 98.537%; delta -5; batch count 13; backup count 42.",
    }

    # Exact integer + explicit decimal rounding (98.537% -> 98.54%) + matching negative sign
    ok_report = verify_evidence_claims(
        observations,
        [
            EvidenceClaim(
                source_id="metrics:1",
                fact="Efficiency is 98.54% with delta -5 and 13 items.",
                quote="Efficiency 98.537%; delta -5; batch count 13",
            )
        ],
    )
    assert ok_report.needs_review is False
    assert ok_report.checks[0].status == "ok"

    # Numeric check must be restricted to the cited quote (42 is outside the quote)
    outside_quote = verify_evidence_claims(
        observations,
        [
            EvidenceClaim(
                source_id="metrics:1",
                fact="Backup count is 42.",
                quote="batch count 13",
            )
        ],
    )
    assert outside_quote.needs_review is True
    assert outside_quote.checks[0].status == "missing_numbers"
    assert outside_quote.checks[0].missing == ("42",)

    # Absent quote triggers quote_mismatch
    bad_quote = verify_evidence_claims(
        observations,
        [
            EvidenceClaim(
                source_id="metrics:1",
                fact="Batch count is 13.",
                quote="batch count 99",
            )
        ],
    )
    assert bad_quote.checks[0].status == "quote_mismatch"

    # Reject dropped percent sign, flipped sign, and integer rounding of 98.537%
    strict_failures = verify_evidence_claims(
        observations,
        [
            EvidenceClaim(source_id="metrics:1", fact="Efficiency is 98.54."),
            EvidenceClaim(source_id="metrics:1", fact="Delta is 5."),
            EvidenceClaim(source_id="metrics:1", fact="Efficiency is 99%."),
        ],
    )
    assert strict_failures.needs_review is True
    assert [c.status for c in strict_failures.checks] == [
        "missing_numbers",
        "missing_numbers",
        "missing_numbers",
    ]


def test_offline_demo_entrypoint_runs_deterministically() -> None:
    summary = asyncio.run(run_demo())
    assert set(summary["recorded_source_ids"]) == {"stock:1", "stock:2"}
    assert summary["pass_case"]["needs_review"] is False
    assert summary["review_case"]["needs_review"] is True
    assert [c["status"] for c in summary["review_case"]["checks"]] == [
        "missing_numbers",
        "quote_mismatch",
        "unknown_source",
    ]
