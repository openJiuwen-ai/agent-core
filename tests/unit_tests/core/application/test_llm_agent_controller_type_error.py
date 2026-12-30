# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the controller_type check in LLMAgent."""

import pytest

from openjiuwen.core.application.llm_agent.llm_agent import LLMAgent, create_llm_agent_config
from openjiuwen.core.common.constants.enums import ControllerType
from openjiuwen.core.foundation.llm import BaseModelInfo, ModelConfig


def test_controller_type_error_names_the_actual_type():
    config = create_llm_agent_config(
        agent_id="agent",
        agent_version="1.0",
        description="test agent",
        workflows=[],
        plugins=[],
        model=ModelConfig(
            model_provider="OpenAI",
            model_info=BaseModelInfo(model="mock-model", api_base="https://mock.api", api_key="mock-key"),
        ),
        prompt_template=[{"role": "system", "content": "hi"}],
    )
    config.controller_type = ControllerType.WorkflowController

    with pytest.raises(NotImplementedError) as excinfo:
        LLMAgent(config)

    assert str(excinfo.value) == (
        f"LLMAgent requires ReActController, got {ControllerType.WorkflowController}"
    )
