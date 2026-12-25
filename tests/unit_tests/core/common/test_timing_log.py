# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
from datetime import datetime
from unittest.mock import Mock

import pytest

from openjiuwen.core.common import timing_log
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, InvokeInputs, ModelCallInputs, RunContext
from openjiuwen.extensions.observability.span_context import set_current_request_id


def test_disabled_and_unavailable_logger(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(timing_log, "logger", logger)
    monkeypatch.delenv("PERF_TIMING_LOGS_ENABLED", raising=False)
    timing_log.emit_timing("model_round_start")
    logger.info.assert_not_called()
    monkeypatch.setenv("PERF_TIMING_LOGS_ENABLED", "true")
    logger.info.side_effect = RuntimeError("logger unavailable")
    timing_log.emit_timing("model_round_start")
    logger.info.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_requests_and_reused_task(monkeypatch):
    rows = []
    logger = Mock()
    logger.info.side_effect = lambda fmt, *args: rows.append(fmt % args)
    monkeypatch.setattr(timing_log, "logger", logger)
    monkeypatch.setenv("PERF_TIMING_LOGS_ENABLED", "true")

    async def run(rid):
        set_current_request_id("previous")
        context = RunContext(extra={"request_id": rid, "raw_query": "private"})
        ctx = AgentCallbackContext(agent=None, inputs=InvokeInputs(query="", run_context=context))
        timing_log.emit_timing("deepagent_invoke_start", ctx=ctx, conversation_id=rid)
        set_current_request_id(rid)
        await asyncio.sleep(0)
        ctx.inputs = ModelCallInputs(messages=[], react_iteration=2)
        timing_log.emit_timing("model_round_start", ctx=ctx, agent_id=rid)
        timing_log.emit_timing("reactagent_body_done", ctx=ctx, agent_id=rid)

    await asyncio.gather(run("a"), run("b"))
    assert len(rows) == 6
    for row in rows:
        prefix, *pairs = row.split()
        assert prefix == "[TIMING-V2]"
        fields = dict(pair.split("=", 1) for pair in pairs)
        assert fields["request_id"] == fields.get("agent_id", fields.get("conversation_id"))
        assert fields["request_id"] in {"a", "b"}
        if fields["event"] == "model_round_start":
            assert fields["turn"] == "2"
        else:
            assert "turn" not in fields
        assert "private" not in row and "duration_ms" not in row
        datetime.strptime(fields["timestamp"], "%Y-%m-%dT%H:%M:%S.%fZ")
