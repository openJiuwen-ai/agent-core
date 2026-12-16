import os
import unittest

import pytest
import sys
import types
from unittest.mock import Mock, AsyncMock, patch

from openjiuwen.core.workflow import BranchRouter, WorkflowCard
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    ModelConfig,
    ModelRequestConfig,
    ModelClientConfig,
    UserMessage,
)
from openjiuwen.core.workflow import End
from openjiuwen.core.workflow import IntentDetectionCompConfig, \
    IntentDetectionComponent
from openjiuwen.core.workflow import Start
from openjiuwen.core.context_engine import ContextEngineConfig, ContextEngine
from openjiuwen.core.session import NodeSession, WorkflowSession
from openjiuwen.core.session.node import Session
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.foundation.llm import BaseModelInfo
from openjiuwen.core.workflow import Workflow
from openjiuwen.core.workflow.components.llm.intent_detection_comp import IntentDetectionExecutable

fake_base = types.ModuleType("base")
fake_base.logger = Mock()

sys.modules["openjiuwen.core.common.logging.base"] = fake_base

API_BASE = os.getenv("API_BASE", "mock://api.openai.com/v1")
API_KEY = os.getenv("API_KEY", "sk-fake")
MODEL_NAME = os.getenv("MODEL_NAME", "")
MODEL_PROVIDER = os.getenv("MODEL_PROVIDER", "")
os.environ["LLM_SSL_VERIFY"] = "false"

# ------------------------------------------------


def _create_model_request_config() -> ModelRequestConfig:
    """创建模型配置"""
    return ModelRequestConfig(
        model="gpt-3.5-turbo",
        temperature=0.7,
        top_p=0.9
    )


def _create_model_client_config() -> ModelClientConfig:
    """创建模型配置"""
    return ModelClientConfig(
        client_provider="OpenAI",
        api_key="sk-fake",
        api_base="https://api.openai.com/v1",
        timeout=30,
        max_retries=3,
        verify_ssl=False
    )


@pytest.fixture
def fake_ctx():
    return Session(NodeSession(WorkflowSession(), "test-id"))


@pytest.fixture
def fake_model_config() -> ModelConfig:
    return ModelConfig(
        model_provider="openai",
        model_info=Mock(
            api_key="sk-fake",
            api_base="https://api.openai.com/v1",
            model_name="gpt-3.5-turbo",
            temperature=0,
            top_p=1,
            streaming=False,
            timeout=30,
            max_tokens=None,
            stop=None
        ),
    )


@pytest.fixture
def fake_config(fake_model_config) -> IntentDetectionCompConfig:
    return IntentDetectionCompConfig(
        user_prompt="请判断用户意图",
        category_name_list=["name1", "name2", "name3"],
        model_config=_create_model_request_config(),
        model_client_config=_create_model_client_config()
    )


class TestIntentDetectionExecutableInvoke:
    @pytest.mark.asyncio
    async def test_invoke_success(self, fake_ctx, fake_config):
        """LLM 正常返回合法 JSON 时的路径"""
        llm_mock = AsyncMock()
        llm_mock.invoke.return_value = Mock(content='{"class": "分类2", "reason": "ok"}')

        with patch.object(IntentDetectionExecutable, "_create_llm_instance", return_value=llm_mock):
            exe = IntentDetectionExecutable(fake_config)
            exe.set_router(BranchRouter())
            output = await exe.invoke({"query": "你好"}, fake_ctx, context=Mock())
            print(output)
            # 3. 断言
            assert output["category_name"] == "name2"
            llm_mock.invoke.assert_called_once()

    @pytest.mark.asyncio
    async def test_invoke_success_accept_language_en(self, fake_ctx):
        """accept_language='en' 时，LLM 返回 Category2 应正确解析"""
        config = IntentDetectionCompConfig(
            user_prompt="Determine user intent",
            category_name_list=["weather", "travel", "other"],
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            accept_language="en",
        )
        llm_mock = AsyncMock()
        llm_mock.invoke.return_value = Mock(
            content='{"class": "Category2", "reason": "User asks about travel"}'
        )

        with patch.object(IntentDetectionExecutable, "_create_llm_instance", return_value=llm_mock):
            exe = IntentDetectionExecutable(config)
            exe.set_router(BranchRouter())
            output = await exe.invoke({"query": "I want to travel"}, fake_ctx, context=Mock())

        assert output["category_name"] == "travel"
        assert output["classification_id"] == 2

    @pytest.mark.asyncio
    async def test_invoke_success_accept_language_en_case_insensitive(self, fake_ctx):
        """accept_language='en' 时，category1 应能匹配 Category1"""
        config = IntentDetectionCompConfig(
            user_prompt="Determine user intent",
            category_name_list=["weather"],
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            accept_language="en",
        )
        llm_mock = AsyncMock()
        llm_mock.invoke.return_value = Mock(
            content='{"class": "category1", "reason": "weather query"}'
        )

        with patch.object(IntentDetectionExecutable, "_create_llm_instance", return_value=llm_mock):
            exe = IntentDetectionExecutable(config)
            exe.set_router(BranchRouter())
            output = await exe.invoke({"query": "What is the weather"}, fake_ctx, context=Mock())

        assert output["category_name"] == "weather"
        assert output["classification_id"] == 1

    @pytest.mark.asyncio
    async def test_invoke_uses_completed_history_before_writing_current_turn(self, fake_ctx):
        """Current user input must not appear in the current-turn chat history."""
        config = IntentDetectionCompConfig(
            user_prompt="Determine user intent",
            category_name_list=["weather", "travel"],
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            enable_history=True,
            accept_language="en",
        )
        llm_mock = AsyncMock()
        llm_mock.invoke.return_value = Mock(
            content='{"class": "Category2", "reason": "travel intent"}'
        )

        class ContextWindow:
            def __init__(self, messages):
                self._messages = list(messages)

            def get_messages(self):
                return list(self._messages)

        class RecordingContext:
            def __init__(self):
                self._messages = [
                    UserMessage(content="previous weather query"),
                    AssistantMessage(content='{"class": "Category1", "reason": "previous"}'),
                ]

            async def get_context_window(self, dialogue_round=None):
                return ContextWindow(self._messages)

            async def add_messages(self, messages):
                self._messages.extend(messages)
                return self._messages

            def get_messages(self):
                return list(self._messages)

        context = RecordingContext()
        with patch.object(IntentDetectionExecutable, "_create_llm_instance", return_value=llm_mock):
            exe = IntentDetectionExecutable(config)
            exe.set_router(BranchRouter())
            output = await exe.invoke({"query": "current travel query"}, fake_ctx, context=context)

        llm_messages = llm_mock.invoke.call_args.kwargs["messages"]
        user_prompt = next(message.content for message in llm_messages if message.role == "user")
        history_part = user_prompt.split("Current input:", 1)[0]

        assert output["classification_id"] == 2
        assert "previous weather query" in history_part
        assert "current travel query" not in history_part
        assert [message.content for message in context.get_messages()] == [
            "previous weather query",
            '{"class": "Category1", "reason": "previous"}',
            "current travel query",
            '{"class": "Category2", "reason": "travel intent"}',
        ]

    def test_reusing_config_does_not_mutate_category_name_list(self):
        """Repeated executable creation must not prepend default category onto shared config."""
        config = IntentDetectionCompConfig(
            user_prompt="Determine user intent",
            category_name_list=["weather", "travel"],
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            accept_language="en",
        )
        comp = IntentDetectionComponent(config)
        exe1 = comp.to_executable()
        exe2 = comp.to_executable()

        assert config.category_name_list == ["weather", "travel"]
        out1 = exe1._parse_detection_result('{"class": "Category1", "reason": "ok"}')
        out2 = exe2._parse_detection_result('{"class": "Category1", "reason": "ok"}')
        assert out1["classification_id"] == 1
        assert out1["category_name"] == "weather"
        assert out2["classification_id"] == 1
        assert out2["category_name"] == "weather"

    def test_non_string_class_in_llm_output_falls_back_to_default(self):
        """Non-string class values in LLM JSON output must fall back instead of raising AttributeError."""
        config = IntentDetectionCompConfig(
            user_prompt="Determine user intent",
            category_name_list=["weather", "travel"],
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            accept_language="en",
        )
        exe = IntentDetectionExecutable(config)
        out = exe._parse_detection_result('{"class": 1, "reason": "numeric class"}')
        assert out["classification_id"] == 0
        assert out["category_name"] == "Default intent"


class TestIntentDetectionComponent:
    @unittest.skip("skip system test")
    @pytest.mark.asyncio
    async def test_start_intent_end_stream(self):
        id = "intent_stream"
        version = "1.0"
        name = "intent"
        flow = Workflow(card=WorkflowCard(name=name, id=id, version=version))

        start_component = Start()
        end_component = End({"responseTemplate": "{{output}}"})

        model_config = ModelConfig(model_provider=MODEL_PROVIDER,
                                   model_info=BaseModelInfo(
                                       model=MODEL_NAME,
                                       api_base=API_BASE,
                                       api_key=API_KEY,
                                       temperature=0.7,
                                       top_p=0.9,
                                       timeout=30  # 添加超时设置
                                   ))


        config = IntentDetectionCompConfig(
            user_prompt="请判断用户意图",
            category_name_list=["查询某地的景点", "查询某地天气"],
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config()
        )
        intent_component = IntentDetectionComponent(config)
        intent_component.add_branch("${intent.classification_id} == 0", ["end"], "默认分支")
        intent_component.add_branch("${intent.classification_id} == 1", ["end"], "查询景点分支")
        intent_component.add_branch("${intent.classification_id} == 2", ["end"], "查询天气分支")

        flow.set_start_comp(
            "start",
            start_component,
            inputs_schema={"query": "${query}"},
        )
        flow.set_end_comp("end", end_component,
                          inputs_schema={"output": "${intent.category_name}"})
        flow.add_workflow_comp(
            "intent",
            intent_component,
            inputs_schema={"query": "${start.query}"},
        )

        flow.add_connection("start", "intent")

        session_id = "test_intent_detection"
        config = ContextEngineConfig()
        ce_engine = ContextEngine(config)
        workflow_context = await ce_engine.create_context(context_id="intent_detection_workflow")
        workflow_session = create_agent_session(session_id=session_id).create_workflow_session()
        async for chunk in flow.stream({"query": "我的意图是查询景点"}, workflow_session, workflow_context):
            print(chunk)
