# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for AuthoritativeEvidenceRail and EvidenceReceipt/v1 sanitizers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    InvokeInputs,
    ModelCallInputs,
    ToolCallInputs,
)
from openjiuwen.harness.rails.security import (
    AuthoritativeEvidenceConfig,
    AuthoritativeEvidenceRail,
)
from openjiuwen.harness.rails.security.authoritative_evidence_rail import (
    AUTHORITATIVE_ANSWERS_STATE_KEY,
    AUTHORITATIVE_ONLY_INCOMPLETE_REASON,
    RECEIPTS_KEY,
    EvidenceReceiptSpec,
    build_evidence_receipt,
    compose_authoritative_answer,
    format_deterministic_result_note,
    normalize_evidence_status,
    sanitize_evidence_receipts,
    worst_evidence_status,
)


class _DummySession:
    def __init__(self) -> None:
        self.state: dict = {}

    def get_state(self, key: str | None = None):
        if key is None:
            return dict(self.state)
        return self.state.get(key)

    def update_state(self, values: dict) -> None:
        self.state.update(values)


def _make_ctx(query: str, *, session: _DummySession | None = None) -> AgentCallbackContext:
    return AgentCallbackContext(
        agent=cast(Any, object()),
        session=cast(Any, session),
        inputs=InvokeInputs(query=query),
    )


class TestEvidenceReceiptSanitizer:
    """Verify bounded receipt validation, path redaction, and note escaping."""

    def test_status_normalization_and_worst_status(self) -> None:
        assert normalize_evidence_status("COMPLETED") == "success"
        assert normalize_evidence_status("cancelled") == "failed"
        assert normalize_evidence_status("unknown") is None
        assert worst_evidence_status("success", "partial") == "partial"
        assert worst_evidence_status("partial", "failed") == "failed"
        assert worst_evidence_status(None) is None

    def test_sanitize_receipts_enforces_cap_schema_and_path_redaction(self) -> None:
        valid_receipts = [
            build_evidence_receipt(
                EvidenceReceiptSpec(
                    kind="authoritative_result",
                    tool_name="finance_calc C:\\Users\\secret\\key.pem",
                    status="success",
                    evidence_id=f"ev_valid_identifier_{idx:02d}",
                    outcome_code="OK_200",
                    grounding_status="grounded",
                    grounding_warnings=("STALE_CACHE", "invalid-lower"),
                    derived_from=("ev_source_record_01", "bad"),
                    subject={
                        "domain_id": "wealth",
                        "resource": "metric",
                        "key": "/etc/passwd leak",
                    },
                )
            )
            for idx in range(6)
        ]
        invalid = {"contract": "Wrong/v0", "kind": "bad"}
        out = sanitize_evidence_receipts([invalid, *valid_receipts], tool_status="partial")
        assert len(out) == 4
        first = out[0]
        assert first["status"] == "partial"
        assert "[REDACTED_PATH]" in first["tool_name"]
        assert "[REDACTED_PATH]" in first["subject"]["key"]
        assert first["grounding_warnings"] == ["STALE_CACHE"]
        assert first["derived_from"] == ["ev_source_record_01"]

    def test_deterministic_note_escapes_angle_brackets_and_composes_verbatim(self) -> None:
        note = format_deterministic_result_note("NPV = 128.40 <verified>", {"npv": 128.4})
        assert "\\u003cverified\\u003e" in note
        assert "<verified>" not in note

        composed = compose_authoritative_answer(["Verified NPV: 128.40"], "Follow-up commentary.")
        assert composed == "Verified NPV: 128.40\n\nFollow-up commentary."
        assert compose_authoritative_answer(["Verified NPV: 128.40"], composed) == composed

    def test_public_helpers_tolerate_malformed_inputs(self) -> None:
        assert sanitize_evidence_receipts(123) == ()  # type: ignore[arg-type]
        assert sanitize_evidence_receipts("not-a-list") == ()
        assert sanitize_evidence_receipts({"contract": "EvidenceReceipt/v1"}) == ()

        cyclic: dict[str, object] = {}
        cyclic["self"] = cyclic
        cyclic_note = format_deterministic_result_note("Safe fallback", cyclic)
        assert "Safe fallback" in cyclic_note

        assert compose_authoritative_answer("Single string pin", "Extra") == "Single string pin\n\nExtra"
        assert compose_authoritative_answer(None, "Only model") == "Only model"  # type: ignore[arg-type]


class TestAuthoritativeEvidenceRail:
    """Verify anti-hallucination blocking and authoritative answer pinning across hooks."""

    @pytest.mark.asyncio
    async def test_blocks_ungrounded_final_answer_when_required_tool_not_called(self) -> None:
        rail = AuthoritativeEvidenceRail(
            AuthoritativeEvidenceConfig(
                authoritative_tools=frozenset({"sql_query"}),
                require_authoritative_tool=True,
                abstention_message="Refusing ungrounded numeric answer.",
            )
        )
        ctx = _make_ctx("revenue?")
        await rail.before_invoke(ctx)

        # Model calls a tool first -> allowed to proceed to tool execution
        ctx.inputs = ModelCallInputs(response=SimpleNamespace(content="", tool_calls=[{"id": "c1"}]))
        await rail.after_model_call(ctx)
        assert ctx.consume_force_finish() is None

        # Model attempts to finish directly without grounded authoritative evidence -> blocked
        ctx.inputs = ModelCallInputs(response=SimpleNamespace(content="Revenue was 99M", tool_calls=[]))
        await rail.after_model_call(ctx)
        finish = ctx.consume_force_finish()
        assert finish is not None
        assert finish.result["result_type"] == "error"
        assert finish.result["output"] == "Refusing ungrounded numeric answer."

    @pytest.mark.asyncio
    async def test_blocks_when_authoritative_tool_returns_unverified_grounding(self) -> None:
        rail = AuthoritativeEvidenceRail(tool_names=["risk_engine"])
        ctx = _make_ctx("check risk")
        await rail.before_invoke(ctx)

        bad_receipt = build_evidence_receipt(
            EvidenceReceiptSpec(
                kind="authoritative_result",
                tool_name="risk_engine",
                status="success",
                evidence_id="ev_unverified_0001",
                grounding_status="unverified",
            )
        )
        ctx.inputs = ToolCallInputs(
            tool_name="risk_engine",
            tool_result={"status": "success", RECEIPTS_KEY: [bad_receipt]},
        )
        await rail.after_tool_call(ctx)

        ctx.inputs = ModelCallInputs(response=SimpleNamespace(content="Risk is zero!", tool_calls=[]))
        await rail.after_model_call(ctx)
        finish = ctx.consume_force_finish()
        assert finish is not None
        assert finish.result["result_type"] == "error"

    @pytest.mark.asyncio
    async def test_pins_verified_answer_and_attaches_receipts_on_success(self) -> None:
        rail = AuthoritativeEvidenceRail(
            AuthoritativeEvidenceConfig(
                authoritative_tools=frozenset({"solver_tool"}),
                require_authoritative_tool=True,
            )
        )
        session = _DummySession()
        ctx = _make_ctx("optimize schedule and explain", session=session)
        await rail.before_invoke(ctx)

        ok_receipt = build_evidence_receipt(
            EvidenceReceiptSpec(
                kind="authoritative_result",
                tool_name="solver_tool",
                status="success",
                evidence_id="ev_solver_run_20261212",
                grounding_status="grounded",
            )
        )
        ctx.inputs = ToolCallInputs(
            tool_name="solver_tool",
            tool_result={
                "status": "success",
                "pinned_answer": "Optimal cost: 42,500 CNY (Solver v2)",
                RECEIPTS_KEY: [ok_receipt],
            },
        )
        await rail.after_tool_call(ctx)
        assert session.get_state(AUTHORITATIVE_ANSWERS_STATE_KEY) == ["Optimal cost: 42,500 CNY (Solver v2)"]

        ctx.inputs = ModelCallInputs(response=SimpleNamespace(content="Additional deployment notes.", tool_calls=[]))
        await rail.after_model_call(ctx)
        assert ctx.consume_force_finish() is None

        invoke_result = {"output": "Additional deployment notes.", "result_type": "answer"}
        ctx.inputs = InvokeInputs(query="optimize schedule and explain", result=invoke_result)
        await rail.after_invoke(ctx)
        assert invoke_result["output"] == ("Optimal cost: 42,500 CNY (Solver v2)\n\nAdditional deployment notes.")
        assert len(invoke_result[RECEIPTS_KEY]) == 1
        assert invoke_result[RECEIPTS_KEY][0]["evidence_id"] == "ev_solver_run_20261212"

        # Next invoke on the same session must clear stale pinned answers from session state.
        ctx_turn2 = _make_ctx("new turn", session=session)
        await rail.before_invoke(ctx_turn2)
        assert session.get_state(AUTHORITATIVE_ANSWERS_STATE_KEY) == []

    @pytest.mark.asyncio
    async def test_dynamic_add_tool_and_fail_closed_on_missing_or_non_mapping_status(self) -> None:
        rail = AuthoritativeEvidenceRail(
            AuthoritativeEvidenceConfig(require_authoritative_tool=True),
        )
        rail.add_tool("sql_query")
        rail.add_tools(["ledger_lookup"])

        ctx = _make_ctx("balance?")
        await rail.before_invoke(ctx)

        # 1. String tool_result (e.g. error text) must not be treated as grounded success.
        ctx.inputs = ToolCallInputs(tool_name="sql_query", tool_result="Error: connection refused")
        await rail.after_tool_call(ctx)

        ctx.inputs = ModelCallInputs(response=SimpleNamespace(content="Balance is 100", tool_calls=[]))
        await rail.after_model_call(ctx)
        blocked1 = ctx.consume_force_finish()
        assert blocked1 is not None
        assert blocked1.result["result_type"] == "error"

        # 2. Mapping without explicit valid status (e.g. {"error": "timeout"}) also blocks.
        ctx2 = _make_ctx("balance?")
        await rail.before_invoke(ctx2)
        ctx2.inputs = ToolCallInputs(tool_name="ledger_lookup", tool_result={"error": "timeout"})
        await rail.after_tool_call(ctx2)
        ctx2.inputs = ModelCallInputs(response=SimpleNamespace(content="Balance is 100", tool_calls=[]))
        await rail.after_model_call(ctx2)
        assert ctx2.consume_force_finish() is not None

        # 3. Same tool retrying and succeeding recovers and allows final model answer.
        ctx3 = _make_ctx("balance?")
        await rail.before_invoke(ctx3)
        ctx3.inputs = ToolCallInputs(tool_name="sql_query", tool_result={"error": "transient"})
        await rail.after_tool_call(ctx3)
        ctx3.inputs = ToolCallInputs(tool_name="sql_query", tool_result={"status": "success"})
        await rail.after_tool_call(ctx3)
        ctx3.inputs = ModelCallInputs(response=SimpleNamespace(content="Verified balance: 500", tool_calls=[]))
        await rail.after_model_call(ctx3)
        assert ctx3.consume_force_finish() is None

    @pytest.mark.asyncio
    async def test_partial_turn_returns_pinned_authoritative_result_only_when_second_tool_fails(self) -> None:
        rail = AuthoritativeEvidenceRail(tool_names=["solver_tool", "risk_engine"])
        ctx = _make_ctx("solve and check risk")
        await rail.before_invoke(ctx)

        ctx.inputs = ToolCallInputs(
            tool_name="solver_tool",
            tool_result={"status": "success", "pinned_answer": "Verified dispatch plan: 120 MW"},
        )
        await rail.after_tool_call(ctx)

        ctx.inputs = ToolCallInputs(
            tool_name="risk_engine",
            tool_result={"status": "failed", "error": "risk service unreachable"},
        )
        await rail.after_tool_call(ctx)

        ctx.inputs = ModelCallInputs(
            response=SimpleNamespace(content="Risk check passed with 0 alerts!", tool_calls=[])
        )
        await rail.after_model_call(ctx)
        finish = ctx.consume_force_finish()
        assert finish is not None
        assert finish.result["result_type"] == "answer"
        assert finish.result["incomplete_reason"] == AUTHORITATIVE_ONLY_INCOMPLETE_REASON
        assert finish.result["output"] == "Verified dispatch plan: 120 MW"
