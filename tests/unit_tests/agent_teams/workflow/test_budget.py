# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Swarmflow token budget: ledger, engine gates, and the harness-stopping rail.

The budget is only worth anything if it binds *inside* an agent's loop, so these
cover both halves: the engine refusing to start another ``agent()`` once the
ledger is dry, and :class:`SwarmflowBudgetRail` billing real usage off the model
response and force-finishing the round that crosses the ceiling.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import pytest

from openjiuwen.agent_teams.messager import Messager
from openjiuwen.agent_teams.rails.team_context import get_swarmflow_budget, inject_team_handles
from openjiuwen.agent_teams.schema.blueprint import TeamAgentSpec
from openjiuwen.agent_teams.schema.build_context import BuildContext
from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
from openjiuwen.agent_teams.tools.team import TeamBackend
from openjiuwen.agent_teams.tools.tool_factory import create_team_tools
from openjiuwen.agent_teams.workflow.backends.budget_rail import SwarmflowBudgetRail
from openjiuwen.agent_teams.workflow.engine import primitives as _p
from openjiuwen.agent_teams.workflow.engine import run_workflow, runner
from openjiuwen.agent_teams.workflow.engine.backends.base import AgentBackend, AgentResult
from openjiuwen.agent_teams.workflow.engine.budget import BudgetLedger
from openjiuwen.agent_teams.workflow.engine.errors import BudgetExhausted
from openjiuwen.agent_teams.workflow.engine.journal import Journal
from openjiuwen.agent_teams.workflow.engine.progress import ProgressKind
from openjiuwen.agent_teams.workflow.engine.runtime import Runtime
from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UsageMetadata
from openjiuwen.core.single_agent.rail.base import ModelCallInputs

_SCRIPT = '''
from swarmflow import agent

META = {"name": "burn", "description": "burn tokens", "phases": []}

async def run(args):
    out = []
    for i in range(5):
        out.append(await agent(f"task {i}", label=f"a{i}"))
    return out
'''

_POLLING_SCRIPT = '''
from swarmflow import agent, budget

META = {
    "name": "poll",
    "description": "wind down on remaining()",
    "phases": [],
    "workflow_token_limit": 100,
}

async def run(args):
    done = 0
    while budget.remaining() > 30:
        await agent("task", label="a")
        done += 1
    return {"done": done, "spent": budget.spent(), "remaining": budget.remaining()}
'''

# Declares a per-run ceiling; pairs with _DualLedgerBackend below to exercise
# the per-run gate + the ``<journal>.budget`` sidecar lifecycle.
_LIMIT_SCRIPT = '''
from swarmflow import agent

META = {
    "name": "limit",
    "description": "declared per-run ceiling",
    "phases": [],
    "workflow_token_limit": 100,
}

async def run(args):
    for i in range(5):
        await agent(f"task {i}", label=f"a{i}")
    return "done"
'''

# The "redesigned" relaunch: same META name (same journal stem), fewer and
# differently-keyed calls, so nothing replays from run 1's cache.
_REDESIGNED_SCRIPT = '''
from swarmflow import agent

META = {
    "name": "limit",
    "description": "declared per-run ceiling",
    "phases": [],
    "workflow_token_limit": 100,
}

async def run(args):
    for i in range(2):
        await agent(f"cheap {i}", label=f"b{i}")
    return "done"
'''


def _write(tmp_path, src: str) -> str:
    path = tmp_path / "flow.py"
    path.write_text(src, encoding="utf-8")
    return str(path)


class _FixedCostBackend(AgentBackend):
    """Bills a fixed number of tokens per call, like a real backend's rail would."""

    def __init__(self, cost: int) -> None:
        super().__init__()
        self._cost = cost
        self.calls = 0

    async def run(
        self, prompt: str, opts: dict, schema_json: dict | None, *, call_key: str | None = None
    ) -> AgentResult:
        self.calls += 1
        self.budget.add(self._cost)
        return AgentResult(text=f"ran {opts.get('label')}", tokens=self._cost)


class _DualLedgerBackend(_FixedCostBackend):
    """Also bills the per-run ledger, like the real backend fanning rails out to both.

    The base class only bills the session ledger, which is enough for the
    session-gate tests; exercising the per-run gate (and its sidecar) needs a
    backend that reports each call to ``workflow_budget`` too — exactly what
    ``AgentBackend.bind_workflow_budget`` documents as the real backends' job.
    """

    async def run(
        self, prompt: str, opts: dict, schema_json: dict | None, *, call_key: str | None = None
    ) -> AgentResult:
        self.calls += 1
        self.budget.add(self._cost)
        if self.workflow_budget is not None:
            self.workflow_budget.add(self._cost)
        return AgentResult(text=f"ran {opts.get('label')}", tokens=self._cost)


# ---------------------------------------------------------------- ledger


def test_ledger_counts_and_reports_exhaustion():
    """spent/remaining/exhausted track the ceiling; remaining clamps at 0."""
    ledger = BudgetLedger(total=100)
    assert (ledger.spent, ledger.remaining(), ledger.exhausted) == (0, 100, False)

    ledger.add(60)
    assert (ledger.spent, ledger.remaining(), ledger.exhausted) == (60, 40, False)

    # Overshoot: the call that crosses the line is only billed once it returns.
    ledger.add(60)
    assert ledger.spent == 120
    assert ledger.remaining() == 0  # clamped, never negative
    assert ledger.exhausted


def test_ledger_without_total_is_unbounded_but_still_counts():
    """No ceiling: never exhausted, remaining is None, spent still accrues."""
    ledger = BudgetLedger()
    ledger.add(10_000)
    assert ledger.spent == 10_000
    assert ledger.remaining() is None
    assert not ledger.exhausted


def test_ledger_ignores_non_positive_reports():
    """A provider reporting 0 (or nothing) must not move the ledger."""
    ledger = BudgetLedger(total=10)
    ledger.add(0)
    ledger.add(-5)
    assert ledger.spent == 0


# ---------------------------------------------------------------- engine gate


def test_agent_gate_stops_the_run_once_the_ledger_is_dry(tmp_path):
    """agent() raises BudgetExhausted rather than starting call 4 of 5.

    30 per call against a ceiling of 100: calls 1-3 fit (90), the 4th finds the
    ledger short of the line but *not* under it... so it runs and lands on 120,
    and the 5th is refused.
    """
    backend = _FixedCostBackend(cost=30)
    with pytest.raises(BudgetExhausted):
        asyncio.run(
            run_workflow(
                _write(tmp_path, _SCRIPT),
                backend=backend,
                budget=BudgetLedger(total=100),
            )
        )
    assert backend.calls == 4  # the 5th never started


def test_run_without_a_budget_is_unbounded(tmp_path):
    """No ledger: every call runs and the script completes."""
    backend = _FixedCostBackend(cost=10_000)
    result = asyncio.run(run_workflow(_write(tmp_path, _SCRIPT), backend=backend))
    assert backend.calls == 5
    assert len(result) == 5


def test_script_can_wind_down_on_remaining_before_the_gate_fires(tmp_path):
    """A script polling remaining() finishes normally — the gate is only a backstop.

    ``budget.*`` reads the per-run ledger, so the script declares its
    ``workflow_token_limit`` and the backend must report each call to that
    ledger (``_DualLedgerBackend``) — only production rails bill both.
    """
    backend = _DualLedgerBackend(cost=20)
    result = asyncio.run(
        run_workflow(
            _write(tmp_path, _POLLING_SCRIPT),
            backend=backend,
            budget=BudgetLedger(total=100),
        )
    )
    # Stops once remaining() <= 30, i.e. after 4 calls (80 spent, 20 left).
    assert result == {"done": 4, "spent": 80, "remaining": 20}


def test_backend_is_bound_to_the_run_ledger(tmp_path):
    """run_workflow hands the backend the ledger it will be judged against."""
    backend = _FixedCostBackend(cost=5)
    ledger = BudgetLedger(total=1_000)
    asyncio.run(run_workflow(_write(tmp_path, _SCRIPT), backend=backend, budget=ledger))
    assert backend.budget is ledger
    assert ledger.spent == 25  # 5 calls x 5, billed by the backend


def test_mock_backend_bills_the_ledger(tmp_path):
    """The default offline backend feeds budget.* too, so tests can drive it."""
    ledger = BudgetLedger(total=1_000_000)
    asyncio.run(run_workflow(_write(tmp_path, _SCRIPT), budget=ledger))
    assert ledger.spent > 0


# ---------------------------------------------------------------- journal seal / resume


def _seal_record(journal_path: str, run_id: str) -> dict | None:
    """Load the journal and find the seal record for ``run_id``."""
    j = asyncio.run(Journal.load(journal_path, wal_path=f"{journal_path}.wal"))
    return j.find_run_record(run_id, "seal")


def _pause_record(journal_path: str, run_id: str) -> dict | None:
    """Load the journal and find the pause record for ``run_id``."""
    j = asyncio.run(Journal.load(journal_path, wal_path=f"{journal_path}.wal"))
    return j.find_run_record(run_id, "pause")


def test_completed_run_writes_a_seal_record(tmp_path):
    """A run that finishes normally writes a seal record (terminal_status=completed)."""
    journal = str(tmp_path / "j.jsonl")
    script = tmp_path / "flow.py"
    script.write_text(_LIMIT_SCRIPT, encoding="utf-8")

    backend = _DualLedgerBackend(cost=10)  # 5 x 10 = 50, under the 100 ceiling
    run_id = "run-A"
    asyncio.run(run_workflow(str(script), backend=backend, journal_path=journal, run_id=run_id))

    seal = _seal_record(journal, run_id)
    assert seal is not None
    assert seal["terminal_status"] == "completed"
    assert seal["final_spent"] == 50


def test_workflow_budget_hit_writes_pause_and_resume_rebills(tmp_path):
    """A workflow (per-run) ceiling hit is a pause, not a terminal seal.

    Run 1 hits the per-run limit (scope="workflow") → pause record (not seal),
    resumable by editing the script. Run 2 resumes the SAME run_id with a cheaper
    script: the changed prompts miss the cache and rebill from zero, so the
    redesigned script completes instead of re-hitting the stale tally.
    """
    journal = str(tmp_path / "j.jsonl")
    expensive = tmp_path / "expensive.py"
    expensive.write_text(_LIMIT_SCRIPT, encoding="utf-8")
    cheap = tmp_path / "cheap.py"
    cheap.write_text(_REDESIGNED_SCRIPT, encoding="utf-8")
    run_id = "run-1"

    # Run 1: calls 1-4 land (120 >= 100), call 5 is refused by the gate.
    backend = _DualLedgerBackend(cost=30)
    with pytest.raises(BudgetExhausted):
        asyncio.run(run_workflow(str(expensive), backend=backend, journal_path=journal, run_id=run_id))
    assert backend.calls == 4
    assert _pause_record(journal, run_id) is not None          # workflow hit → pause
    assert _pause_record(journal, run_id)["pause_reason"] == "workflow_budget_exhausted"
    assert _seal_record(journal, run_id) is None               # NOT sealed

    # Run 2 (same run_id, cheaper script): prompts changed → cache miss → rebill from zero.
    backend2 = _DualLedgerBackend(cost=30)
    asyncio.run(run_workflow(str(cheap), backend=backend2, journal_path=journal, resume=journal, run_id=run_id))
    assert backend2.calls == 2  # both miss, rebilled from zero (60 < 100 → completes)
    assert _seal_record(journal, run_id) is not None           # completed → seal


def test_session_budget_hit_writes_seal(tmp_path):
    """A session (team-wide) ceiling hit is terminal: seal, not pause.

    The session ceiling cannot be recovered by editing the script, so the run is
    sealed (terminal) rather than pausable.
    """
    journal = str(tmp_path / "j.jsonl")
    script = tmp_path / "flow.py"
    script.write_text(_LIMIT_SCRIPT, encoding="utf-8")  # has workflow_token_limit=100
    run_id = "run-s"

    # Session ledger already exhausted → the very first gate raises scope="session".
    session_ledger = BudgetLedger(total=100, spent=100)
    backend = _DualLedgerBackend(cost=30)
    with pytest.raises(BudgetExhausted):
        asyncio.run(run_workflow(
            str(script), backend=backend, journal_path=journal, budget=session_ledger, run_id=run_id,
        ))
    assert _seal_record(journal, run_id) is not None           # session hit → seal
    assert _pause_record(journal, run_id) is None              # NOT pausable


def test_resume_rebuilds_spent_from_cache_hits(tmp_path):
    """Same run_id resume re-bills the per-run ledger by replaying cache hits.

    Run 1 completes 5 agents (cost=10 each, spent=50). Run 2 with the SAME
    run_id replays all 5 as cache hits — each adds its stored token back, so the
    ledger is rebuilt to spent=50 without a single backend call, not restored
    from a stale snapshot (there is none).
    """
    journal = str(tmp_path / "j.jsonl")
    script = tmp_path / "flow.py"
    script.write_text(_LIMIT_SCRIPT, encoding="utf-8")
    run_id = "run-R"

    backend1 = _DualLedgerBackend(cost=10)  # 5 x 10 = 50
    asyncio.run(run_workflow(str(script), backend=backend1, journal_path=journal, run_id=run_id))
    assert backend1.calls == 5

    # Run 2, same run_id → every agent is a cache hit, rebilled from its record.
    backend2 = _DualLedgerBackend(cost=10)
    asyncio.run(run_workflow(str(script), backend=backend2, journal_path=journal, resume=journal, run_id=run_id))
    assert backend2.calls == 0  # all 5 replayed from cache
    seal = _seal_record(journal, run_id)
    assert seal["final_spent"] == 50  # rebuilt 5 x 10 from cache-hit tokens


# ---------------------------------------------------------------- rail


@dataclass
class _FakeCtx:
    """Minimal AgentCallbackContext stand-in recording force-finish requests."""

    inputs: Any = None
    finish: dict | None = None

    def request_force_finish(self, result: dict) -> None:
        self.finish = result


def _response(total: int = 0, *, inputs: int = 0, outputs: int = 0) -> AssistantMessage:
    return AssistantMessage(
        content="hi",
        usage_metadata=UsageMetadata(
            input_tokens=inputs,
            output_tokens=outputs,
            total_tokens=total,
        ),
    )


def _ctx(response: Any) -> Any:
    return _FakeCtx(inputs=ModelCallInputs(response=response))


def test_rail_bills_real_usage_from_the_model_response():
    """Tokens come off usage_metadata — the provider's own count."""
    ledger = BudgetLedger(total=1_000)
    rail = SwarmflowBudgetRail(ledger)

    asyncio.run(rail.after_model_call(_ctx(_response(total=120))))

    assert ledger.spent == 120
    assert rail.call_tokens == 120


def test_rail_falls_back_to_the_input_output_split():
    """total_tokens absent: sum the split rather than report nothing."""
    ledger = BudgetLedger(total=1_000)
    rail = SwarmflowBudgetRail(ledger)

    asyncio.run(rail.after_model_call(_ctx(_response(inputs=70, outputs=30))))

    assert ledger.spent == 100


def test_rail_reports_nothing_when_the_provider_reports_no_usage():
    """No usage_metadata: bill 0 rather than guess from prompt length."""
    ledger = BudgetLedger(total=1_000)
    rail = SwarmflowBudgetRail(ledger)

    asyncio.run(rail.after_model_call(_ctx(AssistantMessage(content="hi"))))
    asyncio.run(rail.after_model_call(_ctx(None)))

    assert ledger.spent == 0
    assert rail.call_tokens == 0


def test_rail_force_finishes_the_round_that_crosses_the_ceiling():
    """The agent that empties the pot is stopped where it stands."""
    ledger = BudgetLedger(total=100)
    rail = SwarmflowBudgetRail(ledger)

    ctx = _ctx(_response(total=40))
    asyncio.run(rail.after_model_call(ctx))
    assert ctx.finish is None  # 40/100 — keep going

    ctx = _ctx(_response(total=70))
    asyncio.run(rail.after_model_call(ctx))
    assert ctx.finish is not None  # 110/100 — stop
    assert "budget exhausted" in ctx.finish["reason"]


def test_rail_refuses_a_call_the_run_cannot_pay_for():
    """before_model_call stops an agent drained by a *sibling* mid-loop."""
    ledger = BudgetLedger(total=100)
    rail = SwarmflowBudgetRail(ledger)

    ctx = _ctx(None)
    asyncio.run(rail.before_model_call(ctx))
    assert ctx.finish is None

    ledger.add(100)  # another worker burns the shared budget
    ctx = _ctx(None)
    asyncio.run(rail.before_model_call(ctx))
    assert ctx.finish is not None


def test_rail_never_stops_an_unbounded_run():
    """No ceiling configured: bill, but never force-finish."""
    ledger = BudgetLedger()
    rail = SwarmflowBudgetRail(ledger)

    ctx = _ctx(_response(total=10_000_000))
    asyncio.run(rail.after_model_call(ctx))

    assert ledger.spent == 10_000_000
    assert ctx.finish is None


def test_rails_sharing_a_ledger_see_each_others_spend():
    """Concurrent workers draw down one pool, not a ceiling each."""
    ledger = BudgetLedger(total=100)
    a = SwarmflowBudgetRail(ledger)
    b = SwarmflowBudgetRail(ledger)

    asyncio.run(a.after_model_call(_ctx(_response(total=60))))
    ctx = _ctx(_response(total=60))
    asyncio.run(b.after_model_call(ctx))

    assert ledger.spent == 120
    assert a.call_tokens == 60 and b.call_tokens == 60  # attribution stays per-agent
    assert ctx.finish is not None


# ---------------------------------------------------------------- spec wiring


def _spec(budget: int | None) -> TeamAgentSpec:
    return TeamAgentSpec(
        team_name="t",
        enable_swarmflow=True,
        swarmflow_budget=budget,
        agents={"leader": DeepAgentSpec()},
    )


@pytest.mark.parametrize("budget", [0, -1])
def test_spec_rejects_a_ceiling_with_no_headroom(budget):
    """A non-positive budget would fail every run identically — catch it early."""
    with pytest.raises(BaseError, match="swarmflow_budget must be >= 1"):
        _spec(budget)._validate_swarmflow_budget()


@pytest.mark.parametrize("budget", [1, 12_000, None])
def test_spec_accepts_a_positive_or_absent_ceiling(budget):
    """A real ceiling, or None for unbounded."""
    _spec(budget)._validate_swarmflow_budget()  # does not raise


def test_ledger_reaches_the_swarmflow_tool_through_the_handle_chain():
    """swarmflow_budget travels extras -> create_team_tools -> the tool itself.

    The chain is what makes the ceiling configurable at all; a break anywhere in
    it leaves the tool silently unbounded, which no other test would catch.
    """
    ledger = BudgetLedger(total=12_000)

    context = BuildContext()
    inject_team_handles(context.extras, swarmflow_budget=ledger)
    assert get_swarmflow_budget(context) is ledger

    tools = create_team_tools(
        role="leader",
        agent_team=TeamBackend(
            team_name="t",
            member_name="team_leader",
            is_leader=True,
            db=AsyncMock(),
            messager=AsyncMock(spec=Messager),
        ),
        swarmflow_model_resolver=lambda name: None,
        swarmflow_budget=ledger,
    )

    swarmflow = next(t for t in tools if t.card.name == "swarmflow")
    assert swarmflow._budget is ledger


# ---------------------------------------------------------------------------
# _exec_loaded — BudgetExhausted terminal
# ---------------------------------------------------------------------------


class _Sink:
    def __init__(self):
        self.events = []

    def __call__(self, ev):
        self.events.append(ev)


class _Loaded:
    meta = {"name": "credit-review", "description": None, "phases": None}


@pytest.mark.asyncio
async def test_session_budget_exhausted_emits_stopped_with_budget(monkeypatch):
    led = BudgetLedger(total=500000, spent=500000)  # exhausted session ledger
    sink = _Sink()
    rt = Runtime(backend=None, journal=None, budget=led)
    rt.progress_sink = sink

    async def boom(loaded, args):
        raise BudgetExhausted("session token budget exhausted: 500000/500000")

    monkeypatch.setattr(runner, "_invoke_loaded", boom)
    with pytest.raises(BudgetExhausted):
        await runner._exec_loaded(_Loaded(), rt)

    # Session ceiling hit is STOPPED (not recoverable by script edit).
    stopped = [e for e in sink.events if e.kind == ProgressKind.WORKFLOW_STOPPED]
    assert len(stopped) == 1
    ev = stopped[0]
    assert ev.budget is not None
    assert ev.budget["exhausted"] is True
    assert ev.budget["spent"] == 500000
    assert ev.budget["remaining"] == 0
    assert ev.budget_exhausted_scope == "session"


@pytest.mark.asyncio
async def test_dry_ledger_with_normal_return_is_a_failure(monkeypatch):
    """A force-finished run must not report WORKFLOW_COMPLETED.

    The rail drains a ledger by force-finishing in-flight agents, so the script
    can simply return — no entry gate ever fires (the last agent blew the
    ceiling and there is no next ``agent()`` to stop). Such a return is an
    overrun, not a completion: it must surface as WORKFLOW_FAILED with the
    exhausted scope, exactly like the gate path, or the UI shows "workflow
    completed" over a truncated run.
    """
    wf_led = BudgetLedger(total=500, spent=600)  # dry per-run ledger
    sink = _Sink()
    rt = Runtime(backend=None, journal=None, budget=BudgetLedger(),
                 workflow_budget=wf_led)
    rt.progress_sink = sink

    async def partial(loaded, args):
        return "partial (force-finished) result"

    monkeypatch.setattr(runner, "_invoke_loaded", partial)
    with pytest.raises(BudgetExhausted) as ei:
        await runner._exec_loaded(_Loaded(), rt)

    assert ei.value.scope == "workflow"
    kinds = [e.kind for e in sink.events]
    assert ProgressKind.WORKFLOW_COMPLETED not in kinds
    failed = [e for e in sink.events if e.kind == ProgressKind.WORKFLOW_FAILED]
    assert len(failed) == 1
    assert failed[0].budget_exhausted_scope == "workflow"
    assert failed[0].workflow_budget is not None
    assert failed[0].workflow_budget["exhausted"] is True


# ---------------------------------------------------------------------------
# Emitter + _BackendCallResult + _attempt_calls token threading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_agent_completed_carries_tokens_and_budget():
    sink = _Sink()
    rt = Runtime(backend=None, journal=None, budget=BudgetLedger(total=500000, spent=412340))
    rt.progress_sink = sink
    _p._emit_agent_completed(
        rt, {"phase": "review", "label": "analyst"}, "ok",
        agent_id="k1", tokens=12700, budget_snapshot=_p._budget_snapshot(rt.budget),
    )
    ev = sink.events[-1]
    assert ev.kind == ProgressKind.AGENT_COMPLETED
    assert ev.tokens == 12700
    assert ev.budget["spent"] == 412340
    assert ev.budget["exhausted"] is False


@pytest.mark.asyncio
async def test_emit_agent_completed_carries_reported_model():
    sink = _Sink()
    rt = Runtime(backend=None, journal=None, budget=BudgetLedger())
    rt.progress_sink = sink
    _p._emit_agent_completed(
        rt, {"phase": "review", "label": "analyst"}, "ok",
        agent_id="k1", model="GLM-5.3",
    )
    ev = sink.events[-1]
    assert ev.kind == ProgressKind.AGENT_COMPLETED
    assert ev.model == "GLM-5.3"


@pytest.mark.asyncio
async def test_emit_agent_failed_carries_tokens_and_budget():
    sink = _Sink()
    rt = Runtime(backend=None, journal=None, budget=BudgetLedger(total=100, spent=100))
    rt.progress_sink = sink
    _p._emit_agent_failed(
        rt, {"phase": "review", "label": "analyst"}, "boom",
        agent_id="k1", tokens=50, budget_snapshot=_p._budget_snapshot(rt.budget),
    )
    ev = sink.events[-1]
    assert ev.kind == ProgressKind.AGENT_FAILED
    assert ev.tokens == 50
    assert ev.budget["exhausted"] is True


def test_backend_call_result_has_tokens_field():
    r = _p._BackendCallResult(result="x", succeeded=True, raw_text="x", tokens=999)
    assert r.tokens == 999
    r_default = _p._BackendCallResult()
    assert r_default.tokens is None


@pytest.mark.asyncio
async def test_attempt_calls_threads_tokens_on_success():
    class _Res:
        skipped = False
        text = "hello"
        structured = None
        tokens = 4321
        cache_tokens = None
        input_tokens = None
        output_tokens = None

    async def make_call(feedback=None):
        return _Res()

    rt = Runtime(backend=None, journal=None, budget=BudgetLedger())
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)
    assert out.succeeded is True
    assert out.result == "hello"
    assert out.tokens == 4321


@pytest.mark.asyncio
async def test_attempt_calls_threads_model_on_success():
    class _Res:
        skipped = False
        text = "hello"
        structured = None
        tokens = 4321
        cache_tokens = None
        input_tokens = None
        output_tokens = None
        model = "GLM-5.3"

    async def make_call(feedback=None):
        return _Res()

    rt = Runtime(backend=None, journal=None, budget=BudgetLedger())
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)
    assert out.succeeded is True
    assert out.model == "GLM-5.3"


@pytest.mark.asyncio
async def test_attempt_calls_skipped_branch_keeps_tokens_none():
    class _Res:
        skipped = True
        text = ""
        structured = None
        tokens = 0  # not meaningful on a skip
        cache_tokens = None

    async def make_call(feedback=None):
        return _Res()

    rt = Runtime(backend=None, journal=None, budget=BudgetLedger())
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)
    assert out.succeeded is False
    assert out.tokens is None
    assert out.attempts == 1  # skipped short-circuits on the first attempt


# ---------------------------------------------------------------------------
# _attempt_calls: budget fail-fast (no retry on a drained ledger)
# ---------------------------------------------------------------------------


class _BackendErr(Exception):
    """Backend error carrying tokens, mirroring BackendError.tokens."""

    def __init__(self, msg: str, tokens: int = 0, model: str | None = None) -> None:
        super().__init__(msg)
        self.tokens = tokens
        self.model = model


@pytest.mark.asyncio
async def test_attempt_calls_fail_fast_on_workflow_budget_exhaustion():
    """A failed attempt that drains the per-run ledger must not retry.

    The rail force-finishes the call (not an exception); the backend then raises,
    and the retry loop sees the ledger dry. A retry could only fail again — the
    budget never refunds — so the loop short-circuits with the same
    ``"workflow token budget exhausted: X/Y"`` message the entry gate raises,
    carrying the real attempt count (1, not retries+1).
    """
    calls = 0

    async def make_call(feedback=None):
        nonlocal calls
        calls += 1
        raise _BackendErr("model failed", tokens=40)

    wf_led = BudgetLedger(total=100, spent=100)  # dry per-run ledger
    rt = Runtime(backend=None, journal=None, budget=BudgetLedger(), workflow_budget=wf_led)
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)

    assert calls == 1  # no retry despite rt.retries == 2
    assert out.succeeded is False
    assert out.attempts == 1
    assert out.tokens == 40  # the one burned attempt's cost is attributed
    assert out.error_detail == "workflow token budget exhausted: 100/100"


@pytest.mark.asyncio
async def test_attempt_calls_fail_fast_on_session_budget_exhaustion():
    """Session ledger dry -> same fail-fast, session-scoped message wins."""
    calls = 0

    async def make_call(feedback=None):
        nonlocal calls
        calls += 1
        raise _BackendErr("boom", tokens=5)

    sess_led = BudgetLedger(total=500, spent=500)
    rt = Runtime(backend=None, journal=None, budget=sess_led)
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)

    assert calls == 1
    assert out.succeeded is False
    assert out.attempts == 1
    assert out.error_detail == "session token budget exhausted: 500/500"


@pytest.mark.asyncio
async def test_attempt_calls_retries_when_budget_still_has_headroom():
    """A failed attempt on a ledger with headroom still retries to exhaustion.

    Confirms the fail-fast guard does not fire prematurely: only a *drained*
    ledger short-circuits, not any backend error. Retries run out -> attempts ==
    retries + 1, and the error_detail is the backend's, not a budget message.
    """
    calls = 0

    async def make_call(feedback=None):
        nonlocal calls
        calls += 1
        raise _BackendErr(f"try {calls}")

    rt = Runtime(backend=None, journal=None, budget=BudgetLedger(total=10_000))
    rt.retry_backoff_s = 0.0
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)

    assert calls == 3  # 1 + rt.retries (2)
    assert out.succeeded is False
    assert out.attempts == 3
    assert out.error_detail == "try 3"  # last attempt's error, not a budget msg


@pytest.mark.asyncio
async def test_attempt_calls_feeds_validation_error_to_next_attempt():
    """A schema-validation failure is retried with the error, not blind.

    The next attempt's prompt must carry the validator's error so a model that
    misread the schema (e.g. missing required 'q_id' inside array items) can
    self-correct instead of repeating the same submission until attempts run
    out.
    """
    seen: list[str | None] = []

    async def make_call(feedback=None):
        seen.append(feedback)
        if len(seen) == 1:
            return AgentResult(text="t", structured={"answers": [{"answer": "x"}]})
        return AgentResult(text="t", structured={"answers": [{"q_id": "q1", "answer": "x"}]})

    rt = Runtime(backend=None, journal=None, budget=BudgetLedger(total=10_000))
    schema = {
        "type": "object",
        "required": ["answers"],
        "properties": {
            "answers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["q_id", "answer"],
                    "properties": {"q_id": {"type": "string"}, "answer": {"type": "string"}},
                },
            }
        },
    }
    out = await _p._attempt_calls(rt, {"label": "t"}, schema, None, make_call)

    assert out.succeeded is True
    assert out.result == {"answers": [{"q_id": "q1", "answer": "x"}]}
    assert seen[0] is None
    assert "q_id" in (seen[1] or "")


# ---------------------------------------------------------------------------
# agent() failure message: actual attempt count (not the static retries+1)
# ---------------------------------------------------------------------------

def _failure_message(label: str, call_result: _p._BackendCallResult) -> str:
    """Mirror the inline message builder in ``agent()`` (primitives.py:607-611).

    ``_attempt_calls`` returns the real ``attempts``; ``agent()`` formats it
    into the AGENT_FAILED text. This re-applies the same 3-line rule so a
    fail-fast (attempts=1) does not claim 'failed after N attempts'.
    """
    msg = f"agent {label!r} failed"
    if call_result.attempts is not None and call_result.attempts > 1:
        msg = f"{msg} after {call_result.attempts} attempts"
    if call_result.error_detail:
        msg = f"{msg}: {call_result.error_detail}"
    return msg


def test_failure_message_omits_attempts_when_single_attempt():
    """A budget fail-fast / skip (attempts=1) reads 'failed: <detail>' — no suffix."""
    r = _p._BackendCallResult(succeeded=False, error_detail="workflow token budget exhausted: 100/100", attempts=1)
    assert _failure_message("x", r) == "agent 'x' failed: workflow token budget exhausted: 100/100"


def test_failure_message_counts_real_attempts_when_retried():
    """Retries-then-fail surfaces the real count: 'failed after 2 attempts: <detail>'."""
    r = _p._BackendCallResult(succeeded=False, error_detail="always fails", attempts=2)
    assert _failure_message("x", r) == "agent 'x' failed after 2 attempts: always fails"


def test_budget_rail_bill_credits_both_ledgers_after_the_fact():
    """External members report usage at turn end; bill() must reach the same two ledgers."""
    from openjiuwen.agent_teams.workflow.backends.budget_rail import SwarmflowBudgetRail
    from openjiuwen.agent_teams.workflow.engine.budget import BudgetLedger

    session = BudgetLedger(total=1000)
    workflow = BudgetLedger(total=500)
    rail = SwarmflowBudgetRail(session, workflow_budget=workflow)

    rail.bill(300)
    rail.bill(0)
    rail.bill(-5)

    assert rail.call_tokens == 300
    assert session.spent == 300
    assert workflow.spent == 300


def test_budget_rail_bill_carries_the_usage_split():
    """The input/output/cache split rides along so external turns report it too."""
    from openjiuwen.agent_teams.workflow.backends.budget_rail import SwarmflowBudgetRail
    from openjiuwen.agent_teams.workflow.engine.budget import BudgetLedger

    rail = SwarmflowBudgetRail(BudgetLedger(total=1_000_000))

    rail.bill(11571, input_tokens=10970, output_tokens=601, cache_tokens=10624)
    rail.bill(50)  # totals-only report (unreported split) leaves the counters intact

    assert rail.call_tokens == 11621
    assert rail.call_input_tokens == 10970
    assert rail.call_output_tokens == 601
    assert rail.call_cache_tokens == 10624


# ---------------------------------------------------------------------------
# Post-gate budget re-check under cap=1 parallel queueing (#4036)
# ---------------------------------------------------------------------------

_PARALLEL_QUEUE_SCRIPT = '''
from swarmflow import agent, parallel

META = {"name": "queue-agent", "description": "cap=1 queued budget check", "phases": []}

async def run(args):
    return await parallel([lambda: agent("A"), lambda: agent("B"), lambda: agent("C")])
'''

_PARALLEL_SESSION_QUEUE_SCRIPT = '''
from swarmflow import agent_session, parallel

META = {"name": "queue-session", "description": "cap=1 queued session budget check", "phases": []}

async def run(args):
    async def turn(name):
        sess = agent_session(label=name)
        return await sess.send(name)
    return await parallel([lambda: turn("A"), lambda: turn("B"), lambda: turn("C")])
'''


class _YieldingDualBudgetBackend(AgentBackend):
    """Yields once so sibling parallel branches queue on gate.acquire() before billing."""

    def __init__(self, cost: int = 10) -> None:
        super().__init__()
        self._cost = cost
        self.started: list[str] = []
        self.opened: list[str] = []

    async def run(
        self, prompt: str, opts: dict, schema_json: dict | None, *, call_key: str | None = None
    ) -> AgentResult:
        self.started.append(prompt)
        await asyncio.sleep(0)
        self.budget.add(self._cost)
        if self.workflow_budget is not None:
            self.workflow_budget.add(self._cost)
        return AgentResult(text=f"ok:{prompt}", tokens=self._cost)

    async def ensure_member_name(self, *, kind: str, opts: dict) -> str:
        """Reserve a deterministic fake member name for stateful session tests."""
        return f"member-{opts.get('label') or kind}"

    async def open_session(self, **kwargs: Any) -> str:
        """Record session opening and return a synthetic session id."""
        opts = kwargs.get("opts") or {}
        sid = f"sid-{len(self.opened)}"
        self.opened.append(opts.get("label") or sid)
        return sid

    async def send_turn(self, *args: Any, **kwargs: Any) -> AgentResult:
        """Yield once so sibling sessions queue on the gate, then bill both ledgers."""
        prompt = args[1] if len(args) > 1 else kwargs["prompt"]
        self.started.append(prompt)
        await asyncio.sleep(0)
        self.budget.add(self._cost)
        if self.workflow_budget is not None:
            self.workflow_budget.add(self._cost)
        return AgentResult(text=f"ok:{prompt}", tokens=self._cost)

    async def close_session(self, session_id: str) -> None:
        """No-op session teardown for test backend."""


def test_parallel_cap_one_stops_queued_agents_after_budget_exhausted(tmp_path):
    """Queued parallel agent() calls must re-check budget after acquiring the gate,
    and the completed first call must still persist to the journal/WAL."""
    journal = str(tmp_path / "queue_agent.jsonl")
    backend = _YieldingDualBudgetBackend(cost=10)
    ledger = BudgetLedger(total=10)
    with pytest.raises(BudgetExhausted) as exc_info:
        asyncio.run(
            run_workflow(
                _write(tmp_path, _PARALLEL_QUEUE_SCRIPT),
                backend=backend,
                cap=1,
                workflow_budget=ledger,
                journal_path=journal,
                run_id="run-queue-agent",
            )
        )
    assert exc_info.value.scope == "workflow"
    assert backend.started == ["A"]
    assert ledger.spent == 10
    loaded = asyncio.run(Journal.load(journal, wal_path=f"{journal}.wal"))
    call_records = [rec for rec in loaded.prior.values() if rec.get("kind") == "str"]
    assert len(call_records) == 1
    assert call_records[0]["result"] == "ok:A"


def test_parallel_cap_one_stops_queued_agent_sessions_after_budget_exhausted(tmp_path):
    """Queued parallel agent_session.send() turns must re-check budget after gate.acquire()
    before opening a new backend session or running send_turn, preserving completed WAL."""
    journal = str(tmp_path / "queue_sess.jsonl")
    backend = _YieldingDualBudgetBackend(cost=10)
    ledger = BudgetLedger(total=10)
    with pytest.raises(BudgetExhausted) as exc_info:
        asyncio.run(
            run_workflow(
                _write(tmp_path, _PARALLEL_SESSION_QUEUE_SCRIPT),
                backend=backend,
                cap=1,
                workflow_budget=ledger,
                journal_path=journal,
                run_id="run-queue-session",
            )
        )
    assert exc_info.value.scope == "workflow"
    assert backend.opened == ["A"]
    assert backend.started == ["A"]
    assert ledger.spent == 10
    loaded = asyncio.run(Journal.load(journal, wal_path=f"{journal}.wal"))
    call_records = [rec for rec in loaded.prior.values() if rec.get("kind") == "str"]
    assert len(call_records) == 1
    assert call_records[0]["result"] == "ok:A"
