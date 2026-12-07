# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Online consultation policy optimization using a single task's evidence."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
from openjiuwen.core.foundation.llm.schema.message import AssistantMessage
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.harness.moa import skillopt
from openjiuwen.harness.moa.skill_mount import CONSULT_SKILL_FILE


_RECORDS = ('{"type":"assistant","content":"Done with one task"}',)
_EDIT = skillopt.PolicyEdit("early_direction", "check_then_consult")
_JSON_EDIT = json.dumps({"rule": _EDIT.rule, "action": _EDIT.action})


@pytest.fixture
def base_skill() -> str:
    return CONSULT_SKILL_FILE.read_text(encoding="utf-8")


@pytest.fixture
def model() -> Model:
    return Model(
        model_client_config=ModelClientConfig(
            client_provider="OpenAI", api_key="synthetic", api_base="http://localhost:1",
        ),
        model_config=ModelRequestConfig(model="test", max_tokens=1024),
    )


def _read_trajectory() -> AssistantMessage:
    return AssistantMessage(tool_calls=[
        ToolCall(id="read", type="function", name="read_task_trajectory", arguments='{"offset":0}'),
    ])


@pytest.mark.asyncio
async def test_single_task_proposes_and_renders_one_allowed_change(base_skill, model):
    model.invoke = AsyncMock(side_effect=[_read_trajectory(), AssistantMessage(content=_JSON_EDIT)])

    edit = await skillopt.optimize_consultation_skill(base_skill, _RECORDS, model)

    assert edit == _EDIT
    assert model.invoke.await_count == 2
    assert "Done with one task" in str(model.invoke.await_args.kwargs["messages"])
    candidate = skillopt.apply_policy_edit(base_skill, edit)
    assert candidate.count("moa-timing:early_direction") == 1
    assert "Done with one task" not in candidate
    assert skillopt.apply_policy_edit(candidate, edit) == candidate


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [
    "Apply this task-specific strategy everywhere",
    '{"rule":"early_direction","action":"Include the task sentinel"}',
    '{"rule":"early_direction","action":"check_then_consult","body":"extra text"}',
    '{"rule":"early_direction","rule":"before_delivery","action":"consult_first"}',
    "null",
    pytest.param("[" * 1500 + "0" + "]" * 1500, id="excessive-json-nesting"),
])
async def test_invalid_or_empty_suggestions_produce_no_edit(base_skill, model, output):
    model.invoke = AsyncMock(side_effect=[_read_trajectory(), AssistantMessage(content=output)])

    assert await skillopt.optimize_consultation_skill(base_skill, _RECORDS, model) is None


@pytest.mark.asyncio
async def test_candidate_requires_reading_the_trajectory(base_skill, model):
    model.invoke = AsyncMock(return_value=AssistantMessage(content=_JSON_EDIT))

    assert await skillopt.optimize_consultation_skill(base_skill, _RECORDS, model) is None


@pytest.mark.asyncio
async def test_trajectory_pages_preserve_order_and_unicode():
    records = ('{"type":"user","content":"first"}', "中文" * 9000, '{"type":"tool","content":"last"}')
    tool = skillopt._TrajectoryTool(records)
    assert not (await tool.invoke({"offset": 5})).success
    offset = 0
    pages = []
    while offset is not None:
        page = (await tool.invoke({"offset": offset})).data
        assert len(page["text"].encode("utf-8")) <= skillopt._PAGE_BYTES
        pages.append(page["text"])
        offset = page["next_offset"]
    assert tool.fully_read
    assert "".join(pages) == "\n".join(records)


@pytest.mark.asyncio
async def test_timed_out_task_produces_no_edit(base_skill, model, monkeypatch):
    async def blocked_model(**kwargs):
        await asyncio.Event().wait()

    model.invoke = AsyncMock(side_effect=blocked_model)
    monkeypatch.setattr(skillopt, "_TIMEOUT", 0.5)

    assert await skillopt.optimize_consultation_skill(base_skill, _RECORDS, model) is None
    model.invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_out_of_budget_trajectory_never_loads_the_model(base_skill, model):
    model.invoke = AsyncMock()

    assert await skillopt.optimize_consultation_skill(base_skill, ("x" * 256_001,), model) is None
    model.invoke.assert_not_awaited()
