# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression: sub-agent resume must keep InteractiveInput on runtime args."""
import json

from openjiuwen.core.foundation.llm.schema.tool_call import (
    ToolCall,
    serialize_tool_call_arguments,
)
from openjiuwen.core.session.interaction.interactive_input import InteractiveInput
from openjiuwen.core.single_agent.interrupt.handler import ToolInterruptHandler


def test_build_sub_agent_resume_keeps_interactive_input_on_arguments_dict():
    tc = ToolCall(
        id="call-sub",
        type="function",
        name="research_agent",
        arguments='{"goal": "dig", "query": "first turn"}',
    )
    resume = InteractiveInput()
    resume.update("ask-1", "user answer")

    out = ToolInterruptHandler._build_sub_agent_resume_tool_call(tc, resume)

    assert isinstance(out.arguments, dict)
    assert out.arguments["goal"] == "dig"
    assert out.arguments["query"] is resume
    assert isinstance(out.arguments["query"], InteractiveInput)


def test_ability_persist_boundary_keeps_carrier_out_of_history_string():
    """AbilityManager persist path must not default=str InteractiveInput."""
    resume = InteractiveInput()
    resume.update("ask-1", "user answer")
    runtime = {"goal": "dig", "query": resume}

    persisted = serialize_tool_call_arguments(runtime)
    parsed = json.loads(persisted)
    assert parsed == {"goal": "dig"}
    # Runtime dict used for execute is unchanged.
    assert runtime["query"] is resume
