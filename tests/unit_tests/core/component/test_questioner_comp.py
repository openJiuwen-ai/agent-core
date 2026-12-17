# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
import os
import time
import unittest
from unittest.mock import patch

import pytest

from openjiuwen.core.context_engine import ContextEngineConfig, ContextEngine
from openjiuwen.core.session import InteractionOutput
from openjiuwen.core.session.agent import Session
from openjiuwen.core.common.constants.constant import INTERACTION
from openjiuwen.core.foundation.llm import ModelConfig, ModelRequestConfig, ModelClientConfig
from openjiuwen.core.workflow import End
from openjiuwen.core.workflow import FieldInfo, QuestionerConfig, QuestionerComponent
from openjiuwen.core.workflow import Start
from openjiuwen.core.workflow import LoopGroup, LoopComponent
from openjiuwen.core.workflow import create_workflow_session
from openjiuwen.core.graph.executable import Input
from openjiuwen.core.session import InteractiveInput
from openjiuwen.core.session import WorkflowSession
from openjiuwen.core.session.stream import TraceSchema, OutputSchema
from openjiuwen.core.foundation.llm import BaseModelInfo
from openjiuwen.core.foundation.prompt import PromptTemplate
from openjiuwen.core.workflow import Workflow, WorkflowExecutionState, WorkflowOutput
from openjiuwen.core.single_agent import create_agent_session

os.environ.setdefault("LLM_SSL_VERIFY", "false")
API_BASE = os.getenv("API_BASE", "mock://api.openai.com/v1")
API_KEY = os.getenv("API_KEY", "sk-fake")
MODEL_NAME = os.getenv("MODEL_NAME", "")
MODEL_PROVIDER = os.getenv("MODEL_PROVIDER", "")


class MockLLMModel:
    pass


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


class TestQuestionComp:
    @pytest.fixture(autouse=True)
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    @staticmethod
    def invoke_workflow(inputs: Input, context: Session, flow: Workflow):
        loop = asyncio.get_event_loop()
        feature = asyncio.ensure_future(flow.invoke(inputs=inputs, session=context.create_workflow_session()))
        loop.run_until_complete(feature)
        return feature.result()

    @staticmethod
    def invoke_workflow_with_workflow_context(inputs: Input, session: WorkflowSession, flow: Workflow):
        loop = asyncio.get_event_loop()
        feature = asyncio.ensure_future(flow.invoke(inputs=inputs, session=session))
        loop.run_until_complete(feature)
        return feature.result()

    @staticmethod
    def _create_context(session_id):
        return Session(session_id=session_id)

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_invoke_questioner_component_in_workflow_initial_ask(self, mock_get_model, mock_init_prompt,
                                                                 mock_llm_inputs,
                                                                 mock_extraction):
        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_init_prompt.return_value = PromptTemplate(name="test", content=mock_prompt_template)
        mock_llm_inputs.return_value = mock_prompt_template
        mock_extraction.return_value = dict(location="hangzhou")

        context = Session(session_id="test")
        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="location", description="地点", required=True),
            FieldInfo(field_name="time", description="时间", required=True, default_value="today")
        ]

        start_component = Start()
        end_component = End({"responseTemplate": "{{location}} | {{time}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"location": "${questioner.location}", "time": "${questioner.time}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})

        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        result = self.invoke_workflow({"query": "查询杭州的天气"}, context, flow)
        assert result == WorkflowOutput(
            result={'response': "hangzhou | today"},
            state=WorkflowExecutionState.COMPLETED)

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_invoke_questioner_component_in_workflow_repeat_ask(self, mock_get_model, mock_llm_inputs,
                                                                mock_extraction):
        """
        测试提问器中断恢复流程
        """
        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_llm_inputs.return_value = mock_prompt_template
        mock_extraction.return_value = dict(location="hangzhou")

        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="location", description="地点", required=True),
            FieldInfo(field_name="time", description="时间", required=True, default_value="today")
        ]

        start_component = Start()
        end_component = End({"responseTemplate": "{{location}} | {{time}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="查询什么城市的天气",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"location": "${questioner.location}", "time": "${questioner.time}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})

        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        session_id = "test_questioner"
        workflow_context = Session(session_id=session_id).create_workflow_session()
        first_question = self.invoke_workflow_with_workflow_context({"query": "你好"}, workflow_context, flow)
        first_question = first_question.result[0] if first_question else dict()
        payload = first_question.payload
        if isinstance(payload, InteractionOutput) and payload.id is not None:
            component_id = payload.id
        else:
            assert False
        user_input = InteractiveInput()
        user_input.update(component_id, "地点是杭州")  # 第一个入参是组件id

        workflow_context = Session(session_id=session_id).create_workflow_session()
        final_result = self.invoke_workflow_with_workflow_context(user_input, workflow_context,
                                                                  flow)  # workflow实例、session id保持一致
        assert final_result.result.get("response") == "hangzhou | today"

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_questioner_ignores_fields_outside_field_names_when_resuming(self, mock_get_model, mock_llm_inputs,
                                                                        mock_extraction):
        """配置外字段不应污染 extracted_key_fields（issue #2459）

        LLM 偶尔会在 JSON 里夹带配置外的键（如 message / prompt）。这些键若被写入
        state.extracted_key_fields，后续轮次的 `len(field_names) > len(extracted)`
        会被幻觉字段凑满而返回 False，此时 question_content 为空，组件直接抛
        [101072]，且脏状态随 checkpoint 持久化，会话无法自愈。
        """
        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_llm_inputs.return_value = mock_prompt_template
        # 三轮提取：第 2 轮夹带 message / prompt 两个配置外字段
        mock_extraction.side_effect = [
            dict(location="hangzhou"),
            dict(location="杭州", message="请提供地点和时间", prompt="请提供时间"),
            dict(date="明天"),
        ]

        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="location", description="地点", required=True),
            FieldInfo(field_name="date", description="日期", required=True),
        ]

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)

        flow.set_start_comp("s", Start(), inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", End({"responseTemplate": "{{location}} | {{date}}"}),
                          inputs_schema={"location": "${questioner.location}", "date": "${questioner.date}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})
        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        def answer(previous, text):
            """用上一轮的交互 id 造一条用户回答，走同一个 session。"""
            payload = previous.result[0].payload
            assert isinstance(payload, InteractionOutput) and payload.id is not None
            user_input = InteractiveInput()
            user_input.update(payload.id, text)
            return user_input

        session_id = "test_questioner_hallucinated_fields"
        workflow_context = Session(session_id=session_id).create_workflow_session()
        first = self.invoke_workflow_with_workflow_context({"query": "查询天气"}, workflow_context, flow)

        # 第 2 轮：LLM 夹带配置外字段。只缺 date，应继续追问而不是结束。
        workflow_context = Session(session_id=session_id).create_workflow_session()
        second = self.invoke_workflow_with_workflow_context(answer(first, "地点是杭州"), workflow_context, flow)
        second_payload = second.result[0].payload
        assert isinstance(second_payload, InteractionOutput)
        assert "日期" in second_payload.value

        # 第 3 轮：修复前这里在进入节点后立即抛 [101072]，因为幻觉字段已把
        # extracted_key_fields 凑满两个。现在应正常发起提取并结束。
        workflow_context = Session(session_id=session_id).create_workflow_session()
        final = self.invoke_workflow_with_workflow_context(answer(second, "日期是明天"), workflow_context, flow)

        assert final.result.get("response") == "杭州 | 明天"
        # 幻觉字段既不进最终输出，也不留在状态里
        output = final.result.get("response")
        assert "请提供" not in str(output)

    @staticmethod
    def test_questioner_state_keeps_only_configured_fields():
        """_update_state_of_key_fields 只收 field_names 白名单内的键"""
        from openjiuwen.core.workflow.components.llm.questioner_comp import (
            QuestionerDirectReplyHandler,
            QuestionerState,
        )

        handler = QuestionerDirectReplyHandler()
        handler.config(QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=[
                FieldInfo(field_name="location", description="地点", required=True),
                FieldInfo(field_name="date", description="日期", required=True),
            ],
            with_chat_history=False,
        ))
        handler.state(QuestionerState())

        handler._update_state_of_key_fields(
            {"location": "杭州", "message": "请提供地点和时间", "prompt": "请提供时间", "date": ""}
        )

        assert handler.get_state().extracted_key_fields == {"location": "杭州"}
        # 配置内字段都还没提取全，仍需要继续提取
        assert handler._need_extract_fields() is True

    @staticmethod
    def test_need_extract_fields_compares_field_names_not_counts():
        """幻觉字段数量凑满也不能让 _need_extract_fields 误判为 False（issue #2459）"""
        from openjiuwen.core.workflow.components.llm.questioner_comp import (
            QuestionerDirectReplyHandler,
            QuestionerState,
        )

        handler = QuestionerDirectReplyHandler()
        handler.config(QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=[
                FieldInfo(field_name="location", description="地点", required=True),
                FieldInfo(field_name="date", description="日期", required=True),
            ],
            with_chat_history=False,
        ))
        # 直接构造被污染的状态，模拟从 checkpoint 反序列化出来的旧会话
        handler.state(QuestionerState(extracted_key_fields={"location": "杭州", "message": "x"}))

        assert handler._need_extract_fields() is True

        # 两个配置内字段都提取到才返回 False
        handler.state(QuestionerState(extracted_key_fields={"location": "杭州", "date": "明天"}))
        assert handler._need_extract_fields() is False

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_stream_questioner_component_in_workflow_initial_ask_with_tracer(self, mock_get_model, mock_init_prompt,
                                                                             mock_llm_inputs, mock_extraction):
        '''
        tracer使用问题记录：
        1. 必须调用workflow、agent的 stream方法，才能获取到tracer的数据帧
        2. workflow组件的输入输出，tracer都已经记录了，组件只需要关注额外的数据
        3. agent用agent_tracer，workflow用workflow_tracer
        4. event有定义，参考handler.py的@trigger_event
        5. on_invoke_data是固定的结构，结构为 dict(on_invoke_data={"on_invoke_data": "extra trace data"})
        6. span只有agent需要
        7. workflow不需要context显式地调用set_tracer
        '''

        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_init_prompt.return_value = PromptTemplate(name="test", content=mock_prompt_template)
        mock_llm_inputs.return_value = mock_prompt_template
        mock_extraction.return_value = dict(location="hangzhou")

        context = Session(session_id="test")
        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="location", description="地点", required=True),
            FieldInfo(field_name="time", description="时间", required=True, default_value="today")
        ]

        start_component = Start()
        end_component = End({"responseTemplate": "{{location}} | {{time}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"location": "${questioner.location}", "time": "${questioner.time}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})

        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        async def _async_stream_workflow_for_tracer(_flow, _inputs, _session, _tracer_chunks):
            async for chunk in flow.stream(_inputs, _session):
                if isinstance(chunk, TraceSchema):
                    _tracer_chunks.append(chunk)

        tracer_chunks = []
        self.loop.run_until_complete(_async_stream_workflow_for_tracer(flow, {"query": "查询杭州的天气"},
                                                                       context.create_workflow_session(),
                                                                       tracer_chunks))
        print(tracer_chunks)

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_questioner_accept_language_zh(self, mock_get_model, mock_init_prompt, mock_llm_inputs, mock_extraction):
        """accept_language='zh' 时，LLM 返回中文 JSON 应正确提取"""
        mock_get_model.return_value = MockLLMModel()
        mock_init_prompt.return_value = PromptTemplate(name="test", content=[])
        mock_llm_inputs.return_value = []
        mock_extraction.return_value = dict(location="北京", date="2025-02-26")

        context = Session(session_id="test")
        flow = Workflow()
        key_fields = [
            FieldInfo(field_name="location", description="地点", required=True),
            FieldInfo(field_name="date", description="日期", required=True, default_value="today"),
        ]
        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
            accept_language="zh",
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)
        flow.set_start_comp("s", Start(), inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", End({"responseTemplate": "{{location}} | {{date}}"}),
                          inputs_schema={"location": "${questioner.location}", "date": "${questioner.date}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})
        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        result = self.invoke_workflow({"query": "查询北京的天气"}, context, flow)
        assert result.result.get("response") is not None
        assert "北京" in result.result["response"]
        assert "2025-02-26" in result.result["response"]

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_questioner_accept_language_en(self, mock_get_model, mock_init_prompt, mock_llm_inputs, mock_extraction):
        """accept_language='en' 时，LLM 返回英文 JSON 应正确提取"""
        mock_get_model.return_value = MockLLMModel()
        mock_init_prompt.return_value = PromptTemplate(name="test", content=[])
        mock_llm_inputs.return_value = []
        mock_extraction.return_value = dict(location="Shanghai", date="2025-02-26")

        context = Session(session_id="test")
        flow = Workflow()
        key_fields = [
            FieldInfo(field_name="location", description="Location", required=True),
            FieldInfo(field_name="date", description="Date", required=True, default_value="today"),
        ]
        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
            accept_language="en",
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)
        flow.set_start_comp("s", Start(), inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", End({"responseTemplate": "{{location}} | {{date}}"}),
                          inputs_schema={"location": "${questioner.location}", "date": "${questioner.date}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})
        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        result = self.invoke_workflow({"query": "What is the weather in Shanghai"}, context, flow)
        assert result.result.get("response") is not None
        assert "Shanghai" in result.result["response"]
        assert "2025-02-26" in result.result["response"]

    @staticmethod
    def test_questioner_format_continue_ask_accept_language():
        """accept_language 应影响 format_continue_ask_question 的输出语言"""
        from openjiuwen.core.workflow.components.llm.questioner_comp import QuestionerUtils

        key_fields = [
            FieldInfo(field_name="location", description="Location", required=True),
            FieldInfo(field_name="date", description="Date", required=True),
        ]
        result_en = QuestionerUtils.format_continue_ask_question(key_fields, accept_language="en")
        result_zh = QuestionerUtils.format_continue_ask_question(key_fields, accept_language="zh")

        assert "Please provide" in result_en
        assert "请您提供" in result_zh

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_questioner_preserves_falsy_extracted_and_default_values(
        self, mock_get_model, mock_init_prompt, mock_llm_inputs, mock_extraction
    ):
        """Falsy valid values (0, 0.0, False) and falsy defaults must not be dropped."""
        mock_get_model.return_value = MockLLMModel()
        mock_init_prompt.return_value = PromptTemplate(name="test", content=[])
        mock_llm_inputs.return_value = []
        mock_extraction.return_value = {"count": 0, "discount": 0.0, "is_vip": False}

        context = Session(session_id="test_falsy_values")
        flow = Workflow()
        key_fields = [
            FieldInfo(field_name="count", description="Count", type="integer", required=True),
            FieldInfo(field_name="discount", description="Discount", type="number", required=True),
            FieldInfo(field_name="is_vip", description="VIP", type="boolean", required=True),
            FieldInfo(field_name="retries", description="Retries", type="integer", required=False, default_value=0),
            FieldInfo(field_name="notify", description="Notify", type="boolean", required=False, default_value=False),
        ]
        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
            accept_language="en",
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)
        flow.set_start_comp("s", Start(), inputs_schema={"query": "${query}"})
        flow.set_end_comp(
            "e",
            End(),
            inputs_schema={
                "count": "${questioner.count}",
                "discount": "${questioner.discount}",
                "is_vip": "${questioner.is_vip}",
                "retries": "${questioner.retries}",
                "notify": "${questioner.notify}",
            },
        )
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})
        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        result = self.invoke_workflow({"query": "zero items, no discount, not vip"}, context, flow)
        assert result.state == WorkflowExecutionState.COMPLETED
        assert result.result == {
            "output": {
                "count": 0,
                "discount": 0.0,
                "is_vip": False,
                "retries": 0,
                "notify": False,
            }
        }

    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    def test_questioner_preserves_literal_string_default_values(
        self, mock_get_model, mock_init_prompt, mock_llm_inputs, mock_extraction
    ):
        """Author-configured string defaults are trusted verbatim: literal
        "None"/" null " defaults must reach state and output instead of being
        dropped as model non-extraction markers (issue #2776, !4437 follow-up)."""
        mock_get_model.return_value = MockLLMModel()
        mock_init_prompt.return_value = PromptTemplate(name="test", content=[])
        mock_llm_inputs.return_value = []
        mock_extraction.return_value = {}

        context = Session(session_id="test_string_defaults")
        flow = Workflow()
        key_fields = [
            FieldInfo(field_name="owner", description="Owner", required=True, default_value="None"),
            FieldInfo(field_name="note", description="Note", required=True, default_value=" null "),
        ]
        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
            accept_language="en",
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)
        flow.set_start_comp("s", Start(), inputs_schema={"query": "${query}"})
        flow.set_end_comp(
            "e",
            End(),
            inputs_schema={
                "owner": "${questioner.owner}",
                "note": "${questioner.note}",
            },
        )
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})
        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        result = self.invoke_workflow({"query": "use the configured defaults"}, context, flow)
        assert result.state == WorkflowExecutionState.COMPLETED
        assert result.result == {"output": {"owner": "None", "note": " null "}}


class TestQuestionerStream:

    @pytest.mark.asyncio
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    async def test_invoke_questioner_component_in_workflow_repeat_ask_with_stream_writer_and_context_engine(
            self,
            mock_get_model,
            mock_llm_inputs,
            mock_extraction):
        """
        测试提问器中断恢复流程
        """
        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_llm_inputs.return_value = mock_prompt_template
        mock_extraction.return_value = dict(time="tomorrow")

        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="location", description="地点", required=True),
            FieldInfo(field_name="time", description="时间", required=True, default_value="today")
        ]

        start_component = Start()
        end_component = End({"responseTemplate": "{{location}} | {{time}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=True
        )
        questioner_component = QuestionerComponent(questioner_comp_config=questioner_config)

        flow.set_start_comp("s", start_component, inputs_schema={"query": "${query}"})
        flow.set_end_comp("e", end_component,
                          inputs_schema={"location": "${questioner.location}", "time": "${questioner.time}"})
        flow.add_workflow_comp("questioner", questioner_component, inputs_schema={"query": "${s.query}"})

        flow.add_connection("s", "questioner")
        flow.add_connection("questioner", "e")

        session_id = "test_questioner"
        config = ContextEngineConfig()
        ce_engine = ContextEngine(config)
        workflow_context = await ce_engine.create_context(context_id="questioner_workflow")
        workflow_session = Session(session_id=session_id).create_workflow_session()
        interaction_output_schema = []
        async for chunk in flow.stream({"query": "你好"}, workflow_session, workflow_context):
            if isinstance(chunk, OutputSchema) and chunk.type == INTERACTION:
                interaction_output_schema.append(chunk)

        mock_extraction.return_value = dict(location="hangzhou")

        if interaction_output_schema:
            user_input = InteractiveInput()
            for item in interaction_output_schema:
                component_id = item.payload.id
                user_input.update(component_id, "杭州")
            workflow_session = Session(session_id=session_id).create_workflow_session()
            async for chunk in flow.stream(user_input, workflow_session, workflow_context):
                print(f"stream output >>> {chunk}")

    @pytest.mark.asyncio
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp."
           "QuestionerDirectReplyHandler._invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    async def test_questioner_state_reset_on_second_workflow_invocation(
            self, mock_get_model, mock_init_prompt, mock_llm_inputs, mock_extraction
    ):
        """
        测试直接调用 Workflow 时，questioner 组件状态在第二次调用时正确重置。
        
        验证场景：
        1. 第一次调用 workflow: 提问 -> 回答"张三" -> 完成
        2. 第二次调用 workflow: 应该重新提问（而不是使用第一次的状态）-> 回答"李四" -> 完成
        3. 验证第二次结果是"李四"，没有残留"张三"
        
        这个测试验证了底层 workflow session 和组件状态管理的正确性，
        不依赖于 WorkflowAgent 层。
        """
        # Mock setup
        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_init_prompt.return_value = PromptTemplate(name="test", content=mock_prompt_template)
        mock_llm_inputs.return_value = mock_prompt_template
        
        # 第一次调用时返回空字典（触发交互），第二次调用返回 "张三"
        mock_extraction.side_effect = [{}, {"name": "张三"}]
        
        # 构建 workflow: start -> questioner -> end
        flow = Workflow()
        
        key_fields = [
            FieldInfo(field_name="name", description="用户姓名", required=True),
        ]
        
        start_component = Start()
        
        end_component = End({"responseTemplate": "{{name}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
        )
        
        questioner_comp = QuestionerComponent(questioner_config)
        
        # 注册组件
        flow.set_start_comp("start", start_component, inputs_schema={"query": "${query}"})
        flow.add_workflow_comp("questioner", questioner_comp, inputs_schema={"query": "${start.query}"})
        flow.set_end_comp("end", end_component, inputs_schema={"name": "${questioner.name}"})
        
        # 连接拓扑
        flow.add_connection("start", "questioner")
        flow.add_connection("questioner", "end")
        
        # ========== 第一次调用 workflow ==========
        session_id = "test_questioner_state_reset"
        workflow_session_1 = Session(session_id=session_id).create_workflow_session()
        
        # 第一次调用：触发中断
        workflow_result_1 = await flow.invoke({"query": "请收集用户信息"}, workflow_session_1)
        
        # 验证：应该触发交互
        assert workflow_result_1.state == WorkflowExecutionState.INPUT_REQUIRED
        component_id_1 = workflow_result_1.result[0].payload.id
        assert component_id_1 == "questioner"
        
        # 第一次回答："张三"（需要创建新的 session）
        workflow_session_1_resume = Session(session_id=session_id).create_workflow_session()
        user_feedback_1 = InteractiveInput()
        user_feedback_1.update(component_id_1, "张三")
        
        workflow_result_2 = await flow.invoke(user_feedback_1, workflow_session_1_resume)
        
        # 验证：第一次应该完成并返回 "张三"
        assert workflow_result_2.state == WorkflowExecutionState.COMPLETED
        response_content_1 = workflow_result_2.result.get("response", "")
        assert "张三" in response_content_1
        print(f"[OK] 第一次调用完成，返回结果: {response_content_1}")
        
        # ========== 第二次调用 workflow（新的 session）==========
        # 重置 mock side_effect：第三次返回空（触发交互），第四次返回 "李四"
        mock_extraction.side_effect = [{}, {"name": "李四"}]
        
        # 使用新的 workflow session
        workflow_session_2 = Session(session_id=session_id).create_workflow_session()
        
        # 第二次调用：应该重新触发中断（而不是使用第一次的状态）
        workflow_result_3 = await flow.invoke({"query": "再次收集用户信息"}, workflow_session_2)
        
        # 关键验证：第二次调用应该再次触发交互（重新提问）
        assert workflow_result_3.state == WorkflowExecutionState.INPUT_REQUIRED, \
            "第二次调用应该重新触发 questioner 提问，而不是直接使用上次的状态"
        component_id_2 = workflow_result_3.result[0].payload.id
        assert component_id_2 == "questioner"
        print(f"[OK] 第二次调用成功触发中断（重新提问）")
        
        # 第二次回答："李四"（需要创建新的 session）
        workflow_session_2_resume = Session(session_id=session_id).create_workflow_session()
        user_feedback_2 = InteractiveInput()
        user_feedback_2.update(component_id_2, "李四")
        
        workflow_result_4 = await flow.invoke(user_feedback_2, workflow_session_2_resume)
        
        # 验证：第二次应该完成并返回 "李四"
        assert workflow_result_4.state == WorkflowExecutionState.COMPLETED
        response_content_2 = workflow_result_4.result.get("response", "")
        assert "李四" in response_content_2
        
        # 关键验证：第二次结果不应该包含第一次的数据
        assert "张三" not in response_content_2, \
            "第二次调用返回的结果不应该包含第一次的数据（张三）"
        
        print(f"[OK] 第二次调用完成，返回结果: {response_content_2}")
        print("✅ 测试通过：Questioner 组件状态在第二次 workflow 调用时正确重置！")
        print("   - 第一次调用：张三 ✓")
        print("   - 第二次调用：李四 ✓（未残留张三）")

    @pytest.mark.asyncio
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._create_llm_instance")
    async def test_questioner_type_conversion_with_multiple_types(self, mock_create_llm):
        """
        Test questioner correctly validates and converts multiple basic data types.

        Scenario:
        - LLM returns string representations for various types
        - string "25" for integer field -> should convert to 25
        - string "98.5" for number field -> should convert to 98.5
        - string "true" for boolean field -> should convert to True
        - "Alice" for string field -> should keep as "Alice"

        This test covers the type validation and conversion logic in _validate_and_convert_fields.
        """
        from unittest.mock import AsyncMock, MagicMock

        # Create mock LLM that returns JSON string with various types
        mock_llm = MagicMock()
        mock_response = MagicMock()
        # LLM returns string representations that need type conversion
        mock_response.content = '''```json
{
    "name": "Alice",
    "age": "25",
    "score": "98.5",
    "is_vip": "true"
}
```'''
        mock_llm.invoke = AsyncMock(return_value=mock_response)
        mock_create_llm.return_value = mock_llm

        # Build workflow: start -> questioner -> end
        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="name", description="User name", type="string", required=True),
            FieldInfo(field_name="age", description="User age", type="integer", required=True),
            FieldInfo(field_name="score", description="User score", type="number", required=True),
            FieldInfo(field_name="is_vip", description="VIP status", type="boolean", required=True),
        ]
        
        start_component = Start()
        
        # Use responseTemplate to output all extracted fields
        end_component = End({"responseTemplate": "name={{name}},age={{age}},score={{score}},is_vip={{is_vip}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
        )

        questioner_comp = QuestionerComponent(questioner_config)

        # Register components
        flow.set_start_comp("start", start_component, inputs_schema={"query": "${query}"})
        flow.add_workflow_comp("questioner", questioner_comp, inputs_schema={"query": "${start.query}"})
        flow.set_end_comp("end", end_component, inputs_schema={
            "name": "${questioner.name}",
            "age": "${questioner.age}",
            "score": "${questioner.score}",
            "is_vip": "${questioner.is_vip}"
        })

        # Connect topology
        flow.add_connection("start", "questioner")
        flow.add_connection("questioner", "end")

        # Execute workflow
        session_id = "test_type_conversion"
        workflow_session = create_agent_session(session_id=session_id).create_workflow_session()

        result = await flow.invoke({"query": "Extract user info with multiple types"}, workflow_session)

        # Verify workflow completed successfully
        assert result.state == WorkflowExecutionState.COMPLETED

        response_content = result.result.get("response", "")
        print(f"[INFO] Response content: {response_content}")

        # Verify all fields are present and correctly converted
        # string field: "Alice" -> "Alice"
        assert "name=Alice" in response_content

        # integer field: "25" -> 25 (converted from string)
        assert "age=25" in response_content

        # number field: "98.5" -> 98.5 (converted from string)
        assert "score=98.5" in response_content

        # boolean field: "true" -> True (converted from string)
        assert "is_vip=True" in response_content

        print("✅ Test passed: Questioner correctly converts multiple basic data types!")
        print("   - string: 'Alice' -> 'Alice' ✓")
        print("   - integer: '25' -> 25 ✓")
        print("   - number: '98.5' -> 98.5 ✓")
        print("   - boolean: 'true' -> True ✓")

    @pytest.mark.asyncio
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._create_llm_instance")
    async def test_questioner_type_validation_failure_triggers_continue_ask(self, mock_create_llm):
        """
        Test that type validation failure triggers continue-ask for required fields.

        Scenario:
        - LLM returns float 3.14 for an integer field "age"
        - Float 3.14 cannot be converted to integer (not a whole number)
        - The "age" field is treated as not extracted
        - Since "age" is required, questioner should trigger continue-ask

        This test verifies that invalid type values are properly rejected
        and the workflow enters INPUT_REQUIRED state to ask user again.
        """
        from unittest.mock import AsyncMock, MagicMock

        # Create mock LLM that returns invalid type for integer field
        mock_llm = MagicMock()
        mock_response = MagicMock()
        # LLM returns float for integer field - this should fail validation
        mock_response.content = '''```json
{
    "name": "Bob",
    "age": 3.14
}
```'''
        mock_llm.invoke = AsyncMock(return_value=mock_response)
        mock_create_llm.return_value = mock_llm

        # Build workflow: start -> questioner -> end
        flow = Workflow()

        key_fields = [
            FieldInfo(field_name="name", description="User name", type="string", required=True),
            FieldInfo(field_name="age", description="User age", type="integer", required=True),
        ]
        
        start_component = Start()
        
        end_component = End({"responseTemplate": "name={{name}},age={{age}}"})

        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=key_fields,
            with_chat_history=False,
        )

        questioner_comp = QuestionerComponent(questioner_config)

        # Register components
        flow.set_start_comp("start", start_component, inputs_schema={"query": "${query}"})
        flow.add_workflow_comp("questioner", questioner_comp, inputs_schema={"query": "${start.query}"})
        flow.set_end_comp("end", end_component, inputs_schema={
            "name": "${questioner.name}",
            "age": "${questioner.age}"
        })

        # Connect topology
        flow.add_connection("start", "questioner")
        flow.add_connection("questioner", "end")

        # Execute workflow
        session_id = "test_type_validation_failure"
        workflow_session = create_agent_session(session_id=session_id).create_workflow_session()

        result = await flow.invoke({"query": "My name is Bob, I am 3.14 years old"}, workflow_session)

        # Verify workflow requires user input because age validation failed
        assert result.state == WorkflowExecutionState.INPUT_REQUIRED, \
            "Workflow should require input because integer field 'age' received float 3.14"

        # Verify the interaction is triggered by questioner component
        component_id = result.result[0].payload.id
        assert component_id == "questioner"

        print("✅ Test passed: Type validation failure correctly triggers continue-ask!")
        print("   - Expected type: integer")
        print("   - LLM returned: 3.14 (float)")
        print("   - Result: Field rejected, workflow asks user again ✓")

    @pytest.mark.asyncio
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler."
           "_invoke_llm_for_extraction")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerDirectReplyHandler._build_llm_inputs")
    @patch("openjiuwen.core.workflow.components.llm.questioner_comp.QuestionerExecutable._init_prompt")
    @patch("openjiuwen.core.foundation.llm.model.Model")
    async def test_loop_with_questioner(self, mock_get_model, mock_init_prompt, mock_llm_inputs, mock_extraction):
        """
        Test workflow with loop component that contains questioner inside
        Name information must be obtained through human-computer interaction
        """
        mock_get_model.return_value = MockLLMModel()
        mock_prompt_template = [
            dict(role="system", content="系统提示词"),
            dict(role="user", content="你是一个AI助手")
        ]
        mock_init_prompt.return_value = PromptTemplate(name="test", content=mock_prompt_template)
        mock_llm_inputs.return_value = mock_prompt_template
        
        # Mock extraction behavior:
        # When questioner is in loop, it may be called multiple times.
        # We simulate LLM extraction results based on user feedback:
        #   Loop 1:
        #     1) First call:  {}               -> cannot extract name, triggers interaction
        #     2) After user feedback "Bob":   {"name": "Bob"}  -> extracts name=Bob
        #   Loop 2:
        #     3) Third call: {}               -> again cannot extract name (second loop starts)
        #     4) After user feedback "Alice": {"name": "Alice"} -> extracts name=Alice
        # Mock results as per user requirement: 1st: {}, 2nd: {"name": "Bob"}, 3rd: {}, 4th: {"name": "Alice"}
        mock_results = [{}, {"name": "Bob"}, {}, {"name": "Alice"}]
        call_count = [0]
        
        def extraction_side_effect(*args, **kwargs):
            result = mock_results[call_count[0]] if call_count[0] < len(mock_results) else {}
            call_count[0] += 1
            return result
        
        mock_extraction.side_effect = extraction_side_effect

        flow = Workflow()
        flow.set_start_comp("start", Start(), inputs_schema={"input_data": "${data}"})
        flow.set_end_comp("end", End(), inputs_schema={"end_out": "${loop}"})

        # Create loop group
        loop_group = LoopGroup()
        
        # Create questioner config
        questioner_config = QuestionerConfig(
            model_config=_create_model_request_config(),
            model_client_config=_create_model_client_config(),
            question_content="",
            extract_fields_from_response=True,
            field_names=[
                FieldInfo(
                    field_name="name",
                    description="用户姓名",
                    type="string",
                    cn_field_name="姓名",
                    required=True
                )
            ],
            max_response=3,
            with_chat_history=False
        )
        
        # Create questioner component
        questioner_component = QuestionerComponent(questioner_config)
        loop_group.add_workflow_comp("questioner", questioner_component, 
                                    inputs_schema={"query": "${start.input_data}"})
        
        loop_group.start_nodes(["questioner"])
        loop_group.end_nodes(["questioner"])

        # Create loop component with specified loop number (2 iterations)
        loop_component = LoopComponent(loop_group, 
                                     output_schema={"questioner_result": "${questioner}"})
        flow.add_workflow_comp("loop", loop_component,
                               inputs_schema={"loop_type": "number", "loop_number": 2})

        # Add connections
        flow.add_connection("start", "loop")
        flow.add_connection("loop", "end")

        inputs = {"data": "测试数据"}
        session_id = "test_loop_with_questioner"
        
        workflow_session_1 = Session(session_id=session_id).create_workflow_session()
        workflow_result_1 = await flow.invoke(inputs, workflow_session_1)
        
        assert workflow_result_1.state == WorkflowExecutionState.INPUT_REQUIRED
        component_id = workflow_result_1.result[0].payload.id
        assert component_id == "loop.questioner" or component_id.endswith(".questioner")
        
        max_attempts = 6
        attempt = 0
        current_result = workflow_result_1
        workflow_result_2 = None
        user_feedbacks = ["Bob", "Alice"]

        while attempt < max_attempts:
            attempt += 1
            assert current_result.state == WorkflowExecutionState.INPUT_REQUIRED, \
                f"Expected INPUT_REQUIRED at attempt {attempt}, got {current_result.state}"
            cur_component_id = current_result.result[0].payload.id
            
            feedback_text = user_feedbacks[attempt - 1] if attempt <= len(user_feedbacks) else user_feedbacks[-1]

            workflow_session_next = Session(session_id=session_id).create_workflow_session()
            user_feedback = InteractiveInput()
            user_feedback.update(cur_component_id, feedback_text)
            next_result = await flow.invoke(user_feedback, workflow_session_next)

            if next_result.state == WorkflowExecutionState.COMPLETED:
                workflow_result_2 = next_result
                break

            assert next_result.state == WorkflowExecutionState.INPUT_REQUIRED, \
                f"Expected INPUT_REQUIRED or COMPLETED after feedback, got {next_result.state}"
            current_result = next_result
        else:
            assert False, f"Workflow did not complete within {max_attempts} interaction attempts"

        assert workflow_result_2.state == WorkflowExecutionState.COMPLETED
        
        end_out = workflow_result_2.result.get('output', {}).get('end_out', {})
        assert isinstance(end_out, dict), f"end_out should be dict, got {type(end_out)}"
        
        questioner_result = end_out.get('questioner_result')
        assert questioner_result is not None, "questioner_result should exist in loop output"
        assert isinstance(questioner_result, list), f"questioner_result should be list, got {type(questioner_result)}"
        assert len(questioner_result) == 2, f"questioner_result should have 2 items, got {len(questioner_result)}"
        
        first_result = questioner_result[0]
        second_result = questioner_result[1]
        assert isinstance(first_result, dict), f"First result should be dict, got {type(first_result)}"
        assert isinstance(second_result, dict), f"Second result should be dict, got {type(second_result)}"
        assert "name" in first_result, f"name should be in first result, got keys: {first_result.keys()}"
        assert "name" in second_result, f"name should be in second result, got keys: {second_result.keys()}"
        assert first_result['name'] == "Bob", f"first name should be 'Bob', got '{first_result['name']}'"
        assert second_result['name'] == "Alice", f"second name should be 'Alice', got '{second_result['name']}'"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["None", " null ", 0, 0.0, False])
async def test_explicit_defaults_survive_initial_and_repeated_extraction(value: object) -> None:
    """Explicit defaults survive model absence markers and state serialization."""
    from unittest.mock import AsyncMock
    from openjiuwen.core.workflow.components.llm.questioner_comp import (
        OutputCache,
        QuestionerDirectReplyHandler,
        QuestionerState,
    )

    config = QuestionerConfig(field_names=[FieldInfo(
        field_name="value", description="Value", required=True, default_value=value,
    )])
    handler = QuestionerDirectReplyHandler().config(config).state(QuestionerState())
    handler._build_llm_inputs = lambda chat_history: []
    handler._invoke_llm_for_extraction = AsyncMock(return_value={"value": "null", "unknown": "invented"})
    output = OutputCache()
    assert not await handler._initial_extract_from_chat_history([], output)
    assert output.key_fields == {"value": value}
    restored = QuestionerState.model_validate(handler.get_state().serialize())
    assert restored.extracted_key_fields == {"value": value}
    handler.state(restored)
    repeated = OutputCache()
    assert not await handler._repeat_extract_from_chat_history([], repeated)
    assert repeated.key_fields == {"value": value}
