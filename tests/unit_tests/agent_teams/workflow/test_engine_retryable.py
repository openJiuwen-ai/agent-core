# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Task-3 engine plumbing: ``BackendError.retryable`` + the ``_build_opts`` whitelist.

A ``retryable=False`` backend error (e.g. a third-party model-option rule
violation) must execute exactly once: ``_attempt_calls`` fails fast with a
failed result (carrying the message + tokens) before the retry accounting,
so ``agent()`` emits ONE ``AGENT_FAILED`` and returns ``None`` instead of
re-raising (which would otherwise be swallowed by ``parallel()`` or escalate
to run-level ``WORKFLOW_FAILED`` on a direct call).
Default errors keep the existing retry/feedback behaviour untouched.
``_build_opts`` accepts the two new third-party tuning keys (``builtin_model`` /
``effort``) and still rejects an unknown key.
"""
from __future__ import annotations

import asyncio

import pytest

from openjiuwen.agent_teams.workflow.engine import primitives as _p
from openjiuwen.agent_teams.workflow.engine.budget import BudgetLedger
from openjiuwen.agent_teams.workflow.engine.errors import BackendError, EngineError
from openjiuwen.agent_teams.workflow.engine.journal import Journal
from openjiuwen.agent_teams.workflow.engine.runtime import Runtime


def _rt() -> Runtime:
    return Runtime(backend=None, journal=None, budget=BudgetLedger(total=10_000))


class _Sink:
    def __init__(self):
        self.events = []

    def __call__(self, ev):
        self.events.append(ev)


class _BoomBackend:
    """Fake ``AgentBackend`` whose ``run`` always raises a fixed error."""

    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    async def run(self, prompt, opts, json_schema, *, call_key=None):
        self.calls += 1
        raise self.exc


@pytest.mark.asyncio
async def test_attempt_calls_fails_fast_on_non_retryable_backend_error():
    """A ``retryable=False`` BackendError is invoked exactly once, no propagation.

    ``_attempt_calls`` returns a failed ``_BackendCallResult`` carrying the error
    message + tokens instead of raising, so ``agent()`` can emit a single
    ``AGENT_FAILED`` and resolve to ``None``.
    """
    calls = 0
    boom = BackendError("boom", tokens=7, retryable=False)

    async def make_call(feedback=None):
        nonlocal calls
        calls += 1
        raise boom

    out = await _p._attempt_calls(_rt(), {"label": "t"}, None, None, make_call)
    assert calls == 1                 # no retry despite rt.retries == 2
    assert out.succeeded is False
    assert out.error_detail == "boom" # the same message, tokens intact
    assert out.tokens == 7


@pytest.mark.asyncio
async def test_agent_non_retryable_error_emits_single_agent_failed():
    """Full ``agent()`` path: a non-retryable backend error fails once, returns None.

    The backend runs exactly once, a single ``AGENT_FAILED`` progress event
    carries the error copy, and ``agent()`` resolves to ``None`` — so a
    ``parallel()`` branch wrapper sees a plain ``None`` and a direct call does
    not escalate to run-level ``WORKFLOW_FAILED``.
    """
    boom = BackendError(
        "model 'X' is not in the team model pool; retry can only fail again",
        retryable=False,
    )
    backend = _BoomBackend(boom)
    sink = _Sink()
    rt = Runtime(backend=backend, journal=Journal(), budget=BudgetLedger(total=10_000))
    rt.progress_sink = sink
    token = _p._rt.set(rt)
    try:
        out = await _p.agent("hi", label="t")
    finally:
        _p._rt.reset(token)

    assert out is None
    assert backend.calls == 1
    failed = [e for e in sink.events if e.kind == _p.ProgressKind.AGENT_FAILED]
    assert len(failed) == 1
    assert "model 'X' is not in the team model pool" in failed[0].message


@pytest.mark.asyncio
async def test_attempt_calls_retries_default_backend_error():
    """A default (retryable=True) BackendError still retries to ``rt.retries + 1``."""
    calls = 0

    async def make_call(feedback=None):
        nonlocal calls
        calls += 1
        raise BackendError(f"try {calls}")

    rt = _rt()  # rt.retries == 2
    rt.retry_backoff_s = 0.0  # exercise retry accounting without the wait
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)
    assert calls == 3                 # 1 + rt.retries (2)
    assert out.succeeded is False
    assert out.attempts == 3
    assert out.error_detail == "try 3"


class _OkAgentResult:
    """Minimal backend success: no schema, no tokens."""

    skipped = False
    text = "ok"
    structured = None
    tokens = None
    cache_tokens = None
    input_tokens = None
    output_tokens = None


@pytest.mark.asyncio
async def test_attempt_calls_human_turn_is_exempt_from_outer_timeout():
    """A human turn's ``timeout`` option is the person-wait limit by contract,
    not the attempt limit: the outer wrap would bill the person's answer time
    to the classify/format segment and turn a slow reply into a retryable
    failure that re-asks the person (the repeated-popup root cause)."""
    async def slow_call(feedback=None):
        await asyncio.sleep(0.15)
        return _OkAgentResult()

    out = await _p._attempt_calls(
        _rt(), {"label": "h", "timeout": 0.05}, None, None, slow_call, is_human=True,
    )
    assert out.succeeded is True
    assert out.result == "ok"


@pytest.mark.asyncio
async def test_attempt_calls_timeout_log_carries_injected_reason():
    """py3.11 bare ``TimeoutError`` str is empty; the attempt log must print
    the injected ``last_err`` text so the failure reason is diagnosable."""
    async def make_call(feedback=None):
        raise TimeoutError()

    rt = _rt()
    rt.retry_backoff_s = 0.0
    logged: list[str] = []
    rt.log_sink = logged.append
    out = await _p._attempt_calls(rt, {"label": "t", "timeout": 5}, None, None, make_call)
    assert out.succeeded is False
    assert out.error_detail == "timed out after 5s"
    assert any("timed out after 5s" in line for line in logged)


# ---------------------------------------------------------------------------
# _build_opts whitelist
# ---------------------------------------------------------------------------

def test_build_opts_accepts_third_party_keys():
    rt = _rt()
    opts = _p._build_opts(rt, {}, {"builtin_model": "gpt-5-codex", "effort": "high"})
    assert opts["builtin_model"] == "gpt-5-codex"
    assert opts["effort"] == "high"
    # None values are still stripped (byte-compatible native opts).
    assert _p._build_opts(rt, {}, {"builtin_model": None, "effort": None}) == {}


def test_build_opts_still_rejects_unknown_key():
    rt = _rt()
    with pytest.raises(EngineError):
        _p._build_opts(rt, {}, {"not_a_knob": 1})


@pytest.mark.asyncio
async def test_attempt_calls_backend_error_retry_backs_off_exponentially():
    """Backend failures wait before retrying: the delay doubles per attempt."""
    times: list[float] = []

    async def make_call(feedback=None):
        times.append(asyncio.get_running_loop().time())
        raise BackendError(f"transient {len(times)}")

    rt = _rt()
    rt.retry_backoff_s = 0.05
    rt.retry_max_backoff_s = 1.0
    rt.retry_jitter = 0.0
    out = await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)

    assert out.attempts == 3
    assert len(times) == 3
    first_gap = times[1] - times[0]
    second_gap = times[2] - times[1]
    assert first_gap >= 0.035
    assert second_gap >= 0.07
    assert second_gap > first_gap


@pytest.mark.asyncio
async def test_attempt_calls_retry_backoff_option_can_disable_wait():
    """Per-call ``options={'retry_backoff_s': 0}`` retries without sleeping."""
    calls = 0

    async def make_call(feedback=None):
        nonlocal calls
        calls += 1
        raise BackendError(f"try {calls}")

    rt = _rt()
    rt.retry_backoff_s = 5.0
    started = asyncio.get_running_loop().time()
    out = await _p._attempt_calls(
        rt, {"label": "t", "retry_backoff_s": 0}, None, None, make_call
    )
    elapsed = asyncio.get_running_loop().time() - started

    assert calls == 3
    assert out.attempts == 3
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_attempt_calls_backoff_wakes_promptly_on_abort():
    """A pause/stop during backoff wakes the wait instead of sleeping it out."""
    from openjiuwen.agent_teams.workflow.engine.errors import WorkflowAborted
    from openjiuwen.agent_teams.workflow.engine.runtime import AbortSignal

    ev = AbortSignal()
    rt = _rt()
    rt.abort_event = ev
    rt.retry_backoff_s = 5.0
    rt.retry_max_backoff_s = 5.0
    rt.retry_jitter = 0.0

    async def make_call(feedback=None):
        ev.set(reason="pause")
        raise BackendError("backend boom")

    started = asyncio.get_running_loop().time()
    with pytest.raises(WorkflowAborted) as exc_info:
        await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)
    elapsed = asyncio.get_running_loop().time() - started

    assert exc_info.value.reason == "pause"
    assert elapsed < 0.5


@pytest.mark.asyncio
async def test_wait_retry_backoff_times_out_normally_with_idle_abort_signal():
    """An idle abort signal waits out the normal timeout instead of hanging."""
    from openjiuwen.agent_teams.workflow.engine.runtime import AbortSignal

    rt = _rt()
    rt.abort_event = AbortSignal()
    started = asyncio.get_running_loop().time()
    await _p._wait_retry_backoff(rt, 0.05)
    elapsed = asyncio.get_running_loop().time() - started

    assert 0.04 <= elapsed < 1.0


@pytest.mark.asyncio
async def test_attempt_calls_backoff_wakes_mid_wait_on_abort():
    """Setting the abort signal during the wait interrupts it promptly."""
    from openjiuwen.agent_teams.workflow.engine.errors import WorkflowAborted
    from openjiuwen.agent_teams.workflow.engine.runtime import AbortSignal

    ev = AbortSignal()
    rt = _rt()
    rt.abort_event = ev
    rt.retry_backoff_s = 5.0
    rt.retry_max_backoff_s = 5.0
    rt.retry_jitter = 0.0

    async def make_call(feedback=None):
        raise BackendError("backend boom")

    async def abort_during_wait():
        await asyncio.sleep(0.05)
        ev.set(reason="stop")

    trigger = asyncio.create_task(abort_during_wait())
    started = asyncio.get_running_loop().time()
    try:
        with pytest.raises(WorkflowAborted) as exc_info:
            await _p._attempt_calls(rt, {"label": "t"}, None, None, make_call)
    finally:
        await trigger
    elapsed = asyncio.get_running_loop().time() - started

    assert exc_info.value.reason == "stop"
    assert 0.04 <= elapsed < 1.0


@pytest.mark.asyncio
async def test_attempt_calls_schema_validation_retry_does_not_back_off():
    """Schema feedback retries stay immediate even when backend backoff is set."""
    from openjiuwen.agent_teams.workflow.engine.backends.base import AgentResult

    seen = 0

    async def make_call(feedback=None):
        nonlocal seen
        seen += 1
        if seen == 1:
            return AgentResult(text="t", structured={"answers": "not-a-list"})
        return AgentResult(
            text="t",
            structured={"answers": [{"q_id": "q1", "answer": "x"}]},
        )

    rt = _rt()
    rt.retry_backoff_s = 5.0
    rt.retry_jitter = 0.0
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
    started = asyncio.get_running_loop().time()
    out = await _p._attempt_calls(rt, {"label": "t"}, schema, None, make_call)
    elapsed = asyncio.get_running_loop().time() - started

    assert out.succeeded is True
    assert seen == 2
    assert elapsed < 0.5
