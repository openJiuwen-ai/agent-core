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

            a_started = asyncio.Event()
            b_finished = asyncio.Event()
            completed = []

            async def _slow_zone_a(_args: dict) -> str:
                a_started.set()
                await b_finished.wait()
                return "Zone A has 13 items"

            async def _fast_zone_b(_args: dict) -> str:
                await a_started.wait()
                return "Zone B has 3 items"

            async def _call(call_id, zone, handler):
                await harness.run_tool(_tool_ctx(harness, call_id, "stock", {"zone": zone}), handler)
                completed.append(call_id)
                if zone == "B":
                    b_finished.set()

            await asyncio.wait_for(
                asyncio.gather(_call("stock:1", "A", _slow_zone_a), _call("stock:2", "B", _fast_zone_b)),
                timeout=5,
            )
            assert completed == ["stock:2", "stock:1"]
            assert evidence_rail.recorded_source_ids() == tuple(completed)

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


class _RetryOnce(AgentRail):
    async def on_tool_exception(self, ctx: AgentCallbackContext) -> None:
        if ctx.retry_attempt == 0:
            ctx.request_retry()


@pytest.mark.parametrize("call_id", ["explicit", ""])
def test_rail_retry_records_only_the_success_under_the_original_id(call_id: str) -> None:
    async def _run() -> None:
        harness = DemoReActHarness()
        evidence = ToolEvidenceRail()
        await harness.register_rail(evidence)
        await harness.register_rail(_RetryOnce())
        try:
            invoke = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="stock"))
            await invoke.fire(AgentCallbackEvent.BEFORE_INVOKE)
            tool = _tool_ctx(harness, call_id, "stock", {})
            attempts = []

            def flaky(_args):
                attempts.append(tool.retry_attempt)
                if len(attempts) == 1:
                    tool.inputs.tool_result = "13 items"
                    raise TimeoutError("partial response")
                return "3 items"

            await harness.run_tool(tool, flaky)
            assert attempts == [0, 1]
            source = call_id or "stock:1"
            assert evidence.snapshot() == {source: "3 items"}
            report = evidence.verify_claims([EvidenceClaim(source, "3 items"), EvidenceClaim(source, "13 items")])
            assert [check.status for check in report.checks] == ["ok", "missing_numbers"]
            await invoke.fire(AgentCallbackEvent.AFTER_INVOKE)
        finally:
            await harness.cleanup()

    asyncio.run(_run())


def test_exhausted_retry_does_not_release_the_id_for_an_independent_call() -> None:
    async def _run() -> None:
        harness = DemoReActHarness()
        evidence = ToolEvidenceRail()
        await harness.register_rail(evidence)
        await harness.register_rail(_RetryOnce())
        try:
            invoke = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="stock"))
            await invoke.fire(AgentCallbackEvent.BEFORE_INVOKE)
            failed = _tool_ctx(harness, "shared", "stock", {})

            def fail(_args):
                failed.inputs.tool_result = "13 items"
                raise TimeoutError("partial response")

            with pytest.raises(TimeoutError, match="partial response"):
                await harness.run_tool(failed, fail)
            assert failed.retry_attempt == 1
            assert not evidence.snapshot()
            other = _tool_ctx(harness, "shared", "stock", {})
            await harness.run_tool(other, lambda _args: "3 items")
            assert evidence.verify_claims([EvidenceClaim("shared", "3 items")]).checks[0].status == "unknown_source"
            await invoke.fire(AgentCallbackEvent.AFTER_INVOKE)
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


def test_malformed_claims_keep_valid_siblings_and_require_review() -> None:
    claims = [
        {"tool": "a", "fact": "13"},
        {"source_id": "a"},
        {"source_id": "a", "fact": "13", "quote": 123},
        {"source_id": [], "fact": "13"},
        None,
        EvidenceClaim("a", "13", " "),
        EvidenceClaim("a", "13"),
    ]
    report = verify_evidence_claims({"a": "13 items"}, claims)
    assert report.needs_review
    assert [c.status for c in report.checks] == ["ok"] + ["invalid_claim"] * 5 + ["ok"]
    assert [c.index for c in report.checks] == list(range(len(claims)))
    assert "13 items" not in json.dumps(report.to_dict())


def test_empty_claims_cannot_pass_vacuously() -> None:
    assert verify_evidence_claims({}, []).to_dict() == {"needs_review": True, "checks": []}


@pytest.mark.parametrize("text", ["rack3", "3AB", "x_3", "v1.3.2", "3.14.15", "1,23,3", "X-3"])
def test_identifier_fragments_do_not_support_counts(text) -> None:
    result = verify_evidence_claims({"a": text}, [EvidenceClaim("a", "3 items")])
    assert result.checks[0].status == "missing_numbers"


@pytest.mark.parametrize(
    "text, quote",
    [("13 items", "3 items"), ("-3", "3"), ("3%", "3"), ("3.5", "3"), ("3e2", "3"), ("rack3", "3")],
)
def test_quote_cannot_cut_out_a_numeric_fragment(text, quote) -> None:
    result = verify_evidence_claims({"a": text}, [EvidenceClaim("a", "3", quote)])
    assert result.needs_review


def test_numeric_boundaries_preserve_supported_formats() -> None:
    text = "库存3件, total 1,234.5; delta −.5％; ratio 3e-2; rate 4%."
    claims = [EvidenceClaim("a", "3, 1234.5, -0.5%, 0.03, 4%")]
    assert not verify_evidence_claims({"a": text}, claims).needs_review
    assert not verify_evidence_claims({"a": "13 items, 3 items"}, [EvidenceClaim("a", "3", "3 items")]).needs_review


def test_duplicate_ids_are_ambiguous_in_either_completion_order() -> None:
    async def _run(reverse):
        rail = ToolEvidenceRail()
        harness = DemoReActHarness()
        ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="stock"))
        await rail.before_invoke(ctx)
        calls = [_tool_ctx(harness, "stock:1", "stock", {}) for _ in range(2)]
        for call, count in zip(calls, ("13", "3")):
            await rail.before_tool_call(call)
            call.inputs.tool_result = count
        for call in reversed(calls) if reverse else calls:
            await rail.after_tool_call(call)
        assert rail.recorded_source_ids() == ()
        for fact in ("13", "3"):
            assert rail.verify_claims([EvidenceClaim("stock:1", fact)]).needs_review
        await rail.after_invoke(ctx)

    asyncio.run(_run(False))
    asyncio.run(_run(True))


def test_finished_run_is_not_an_implicit_source() -> None:
    async def _run():
        rail = ToolEvidenceRail()
        harness = DemoReActHarness()
        ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="stock"))
        await rail.before_invoke(ctx)
        tool = _tool_ctx(harness, "stock:1", "stock", {})
        await rail.before_tool_call(tool)
        tool.inputs.tool_result = "13"
        await rail.after_tool_call(tool)
        await rail.after_invoke(ctx)
        assert rail.recorded_source_ids() == ()
        assert rail.verify_claims([EvidenceClaim("stock:1", "13")]).checks[0].status == "unknown_source"

    asyncio.run(_run())


def test_overlapping_runs_retain_independent_host_snapshots() -> None:
    async def _run():
        harness = DemoReActHarness()
        rail = ToolEvidenceRail()
        await harness.register_rail(rail)
        start = asyncio.Event()

        async def _one(zone, count):
            ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query=zone))
            await ctx.fire(AgentCallbackEvent.BEFORE_INVOKE)
            if zone == "A":
                await start.wait()
            else:
                start.set()
            await harness.run_tool(_tool_ctx(harness, "stock:1", "stock", {}), lambda args: count)
            snapshot = rail.snapshot()
            await ctx.fire(AgentCallbackEvent.AFTER_INVOKE)
            assert ctx.extra[rail.config.extra_key] == {"recorded_source_ids": ["stock:1"], "recorded_count": 1}
            return snapshot

        try:
            first, second = await asyncio.gather(_one("A", "13"), _one("B", "3"))
            claim = [EvidenceClaim("stock:1", "3")]
            assert rail.verify_claims(claim, snapshot=first).needs_review
            assert not rail.verify_claims(claim, snapshot=second).needs_review
            assert rail.verify_claims(claim).needs_review
            with pytest.raises(TypeError):
                first["stock:1"] = "3"
        finally:
            await harness.cleanup()

    asyncio.run(_run())


def test_repeated_quotes_do_not_pool_partial_matches() -> None:
    # Neither occurrence of "3 and 4" contains BOTH numbers as whole tokens.
    result = verify_evidence_claims(
        {"a": "13 and 4; 3 and 45"}, [EvidenceClaim("a", "3 and 4", "3 and 4")]
    )
    assert result.needs_review


def test_duplicate_after_completion_and_fallback_id_collision() -> None:
    async def _run():
        rail = ToolEvidenceRail()
        harness = DemoReActHarness()
        ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="stock"))
        await rail.before_invoke(ctx)
        for call_id, count in (("stock:1", "13"), ("", "8"), ("stock:1", "3")):
            tool = _tool_ctx(harness, call_id, "stock", {})
            await rail.before_tool_call(tool)
            tool.inputs.tool_result = count
            await rail.after_tool_call(tool)
        assert rail.recorded_source_ids() == ("stock:2",)
        assert not rail.verify_claims([EvidenceClaim("stock:2", "8")]).needs_review
        assert rail.verify_claims([EvidenceClaim("stock:1", "13")]).needs_review
        await rail.after_invoke(ctx)

    asyncio.run(_run())


def test_late_callback_cannot_reopen_a_closed_invocation() -> None:
    async def _run():
        rail = ToolEvidenceRail()
        harness = DemoReActHarness()
        ctx = AgentCallbackContext(agent=harness, inputs=InvokeInputs(query="stock"))
        await rail.before_invoke(ctx)
        done = asyncio.Event()

        async def _late():
            await done.wait()
            tool = _tool_ctx(harness, "old", "stock", {})
            await rail.before_tool_call(tool)
            tool.inputs.tool_result = "8"
            await rail.after_tool_call(tool)
            assert rail.recorded_source_ids() == ()

        task = asyncio.create_task(_late())
        await rail.after_invoke(ctx)
        done.set()
        await task

    asyncio.run(_run())
