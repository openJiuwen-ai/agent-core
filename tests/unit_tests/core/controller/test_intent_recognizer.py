# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import json
import unittest
from unittest.mock import patch

import pytest

from openjiuwen.core.context_engine import ContextEngine
from openjiuwen.core.controller import (
    ControllerConfig,
    InputEvent,
    Intent,
    IntentRecognizer,
    IntentType,
    JsonDataFrame,
    Task,
    TaskManager,
    TaskStatus,
    TextDataFrame,
)
from openjiuwen.core.controller.modules.intent_toolkits import IntentToolkits
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    Model,
    ModelClientConfig,
    ModelRequestConfig,
    ToolCall,
    ToolMessage,
    UsageMetadata,
)
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent import AbilityManager, create_agent_session
from tests.unit_tests.fixtures.mock_llm import (
    create_text_response,
    create_tool_call_response,
    mock_llm_context,
)


class TestIntentRecognizer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Create a mock model and add it to resource manager
        model = Model(
            model_client_config=ModelClientConfig(
                client_provider="OpenAI",
                api_key="API_KEY",
                api_base="API_BASE",
                verify_ssl=False),
            model_config=ModelRequestConfig(model="MODEL_NAME"),
        )
        Runner.resource_mgr.add_model(
            model_id="ds_model",
            model=lambda: model,
        )

        controller_config = ControllerConfig(
            enable_intent_recognition=True,
            intent_llm_id="ds_model"
        )

        self.task_manager = TaskManager(controller_config)
        self.ability_manager = AbilityManager()
        self.context_engine = ContextEngine()

        self.intent_recognizer = IntentRecognizer(
            config=controller_config,
            task_manager=self.task_manager,
            ability_manager=self.ability_manager,
            context_engine=self.context_engine
        )

    async def test_intent_recognizer(self):
        input_events = [
            InputEvent(input_data=[TextDataFrame(text="帮我搜索北京今天天气")]),
            InputEvent(input_data=[TextDataFrame(text="不搜了，改成昨天天气")]),
        ]
        session_id = "session_id"
        session = create_agent_session(session_id=session_id)

        # Mock LLM responses for the first input event
        # First call: create_task tool call
        # Second call: empty response (no tool calls) to end the loop
        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([
                create_tool_call_response(
                    "create_task",
                    json.dumps({
                        "confidence": 0.9,
                        "task_description": "搜索北京今天天气"
                    }, ensure_ascii=False)
                ),
                create_text_response("任务已创建"),  # Empty response to end the loop
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
            assert len(intents) == 1
            assert intents[0].intent_type == IntentType.CREATE_TASK

            await self.task_manager.add_task(
                Task(
                    session_id=session_id,
                    task_id=intents[0].target_task_id,
                    task_type="custom",
                    description=intents[0].target_task_description,
                    priority=1,
                    status=TaskStatus.WORKING,
                )
            )

        # Mock LLM responses for the second input event
        # First call: cancel_task and create_task tool calls (2 intents in one response)
        # Second call: empty response (no tool calls) to end the loop
        with mock_llm_context() as mock_llm:
            # Get the task_id from the first intent for the cancel_task call
            existing_task_id = intents[0].target_task_id
            
            # Create a response with multiple tool calls
            multi_tool_response = AssistantMessage(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_cancel_1",
                        type="function",
                        name="cancel_task",
                        arguments=json.dumps({
                            "confidence": 0.9,
                            "task_id": existing_task_id
                        }, ensure_ascii=False)
                    ),
                    ToolCall(
                        id="call_create_1",
                        type="function",
                        name="create_task",
                        arguments=json.dumps({
                            "confidence": 0.9,
                            "task_description": "搜索北京昨天天气"
                        }, ensure_ascii=False)
                    ),
                ],
                usage_metadata=UsageMetadata(
                    model_name="mock-model",
                    # finish_reason="tool_calls"
                )
            )
            
            mock_llm.set_responses([
                multi_tool_response,
                create_text_response("任务已更新"),  # Empty response to end the loop
            ])

            intents = await self.intent_recognizer.recognize(input_events[1], session)
            assert len(intents) == 2

    async def test_recognize_tolerates_malformed_tool_calls(self):
        """Hallucinated tool names, malformed JSON arguments and stringified
        confidence degrade to skipped calls: the valid intent survives."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="测试容错")])]
        session = create_agent_session(session_id="session_tol")
        with mock_llm_context() as mock_llm:
            bad_name = ToolCall(id="c1", type="function", name="totally_fake_tool", arguments="{}")
            bad_json = ToolCall(id="c2", type="function", name="create_task", arguments='{"confidence": 0.9,')
            good = ToolCall(
                id="c3", type="function", name="create_task",
                arguments=json.dumps({"confidence": "0.9", "task_description": "容错用例"}, ensure_ascii=False)
            )
            response = AssistantMessage(content="", tool_calls=[bad_name, bad_json, good])

            mock_llm.set_responses([
                response,
                create_text_response("done"),
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
            assert len(intents) == 1
            assert intents[0].intent_type == IntentType.CREATE_TASK

    async def test_prepare_tool_call_normalizes_string_confidence(self):
        from types import SimpleNamespace

        received = {}

        async def handler(confidence, task_description):
            received["confidence"] = confidence
            return ("INTENT", "ok")

        tk = SimpleNamespace(
            get_tool_handler=lambda name: handler if name == "create_task" else None
        )
        call = ToolCall(id="c1", type="function", name="create_task",
                        arguments=json.dumps({"confidence": "0.9", "task_description": "x"}))
        resolved, args = IntentRecognizer._prepare_tool_call(tk, call)
        assert resolved is handler
        _, result = await resolved(**args)
        assert result == "ok"
        assert received["confidence"] == 0.9

    async def test_prepare_tool_call_rejects_undeclared_tool_attribute(self):
        """Declared-tool whitelist: a hallucinated name that matches a toolkit
        callable non-tool attribute must not be dispatched."""
        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        call = ToolCall(id="c1", type="function", name="get_openai_tool_schemas", arguments="{}")
        with pytest.raises(ValueError, match="unknown intent tool"):
            IntentRecognizer._prepare_tool_call(tk, call)

    async def test_prepare_tool_call_rejects_bad_json_arguments(self):
        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        call = ToolCall(id="c1", type="function", name="create_task", arguments='{"confidence": ')
        with pytest.raises(ValueError, match="malformed tool arguments"):
            IntentRecognizer._prepare_tool_call(tk, call)

    async def test_prepare_tool_call_rejects_unusable_confidence(self):
        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        call = ToolCall(id="c1", type="function", name="create_task",
                        arguments=json.dumps({"confidence": "abc", "task_description": "x"}))
        with pytest.raises(ValueError, match="confidence is not a number"):
            IntentRecognizer._prepare_tool_call(tk, call)

    async def test_prepare_tool_call_rejects_nonfinite_confidence(self):
        """nan/inf (string or JSON literal) and bool confidences must degrade
        at the dispatch boundary: a non-finite value bypasses the handler's
        threshold comparison and crashes the Intent validator."""
        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        for raw in ('{"confidence": "nan", "task_description": "x"}',
                    '{"confidence": "inf", "task_description": "x"}',
                    '{"confidence": Infinity, "task_description": "x"}',
                    '{"confidence": true, "task_description": "x"}'):
            call = ToolCall(id="c1", type="function", name="create_task", arguments=raw)
            with pytest.raises(ValueError, match="confidence is not a finite number"):
                IntentRecognizer._prepare_tool_call(tk, call)

    async def test_prepare_tool_call_rejects_oversized_int_confidence(self):
        """json.loads yields arbitrarily long integers and math.isfinite
        raises OverflowError (not a ValueError) past the double range: the
        value must degrade as non-numeric noise instead of escaping the
        dispatch boundary and failing the whole round."""
        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        oversized = "1" + "0" * 400
        call = ToolCall(id="c1", type="function", name="create_task",
                        arguments='{"confidence": ' + oversized + ', "task_description": "x"}')
        with pytest.raises(ValueError, match="confidence is not a number"):
            IntentRecognizer._prepare_tool_call(tk, call)

    async def test_recognize_tolerates_oversized_int_confidence(self):
        """Full-chain regression: one tool call with an oversized integer
        confidence degrades as a single skipped call, and a valid call in
        the same round still produces its intent."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="大整数置信度")])]
        session = create_agent_session(session_id="session_big_int")
        oversized = ToolCall(id="cBig", type="function", name="create_task",
                             arguments='{"confidence": ' + ("1" + "0" * 400) + ', "task_description": "x"}')
        good = ToolCall(id="cGood", type="function", name="create_task",
                        arguments=json.dumps({"confidence": 0.9, "task_description": "正常任务"}))
        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([
                AssistantMessage(content="", tool_calls=[oversized, good]),
                create_text_response("done"),
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
        assert len(intents) == 1
        assert intents[0].intent_type == IntentType.CREATE_TASK
        context = self.context_engine.get_context(session_id="session_big_int")
        answered = [m.tool_call_id for m in context.get_messages()
                    if getattr(m, "tool_call_id", None)]
        assert answered == ["cBig", "cGood"]

    async def test_recognize_all_calls_degraded_returns_unknown_intent(self):
        """When every tool call of the round fails, recognize() must surface a
        clarification intent instead of returning []: an empty list makes
        handle_input's gather() run empty and silently drops the user input."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="全坏兜底测试")])]
        session = create_agent_session(session_id="session_all_bad")
        with mock_llm_context() as mock_llm:
            bad_name = ToolCall(id="c1", type="function", name="totally_fake_tool", arguments="{}")
            bad_json = ToolCall(id="c2", type="function", name="create_task", arguments='{"confidence": 0.9,')
            bad_conf = ToolCall(id="c3", type="function", name="create_task",
                                arguments=json.dumps({"confidence": "abc", "task_description": "x"}))
            response = AssistantMessage(content="", tool_calls=[bad_name, bad_json, bad_conf])

            mock_llm.set_responses([
                response,
                create_text_response("done"),
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
            assert len(intents) == 1
            assert intents[0].intent_type == IntentType.UNKNOWN_TASK
            assert intents[0].confidence == 0.0
            assert intents[0].clarification_prompt

    async def test_recognize_stops_at_max_tool_rounds(self):
        """A model that keeps repeating bad tool calls must not loop forever:
        recognize() stops after the round cap instead of growing the context
        and hanging the input event coroutine."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="轮次上限测试")])]
        session = create_agent_session(session_id="session_round_cap")
        with mock_llm_context() as mock_llm:
            looping = []
            for i in range(10):
                looping.append(AssistantMessage(content="", tool_calls=[
                    ToolCall(id=f"c{i}", type="function", name="totally_fake_tool", arguments="{}")
                ]))

            mock_llm.set_responses(looping)

            intents = await self.intent_recognizer.recognize(input_events[0], session)
            # initial invoke + one re-invoke per round, capped at 5 rounds
            assert mock_llm.call_count == 6
            assert len(intents) == 1
            assert intents[0].intent_type == IntentType.UNKNOWN_TASK
            # the pending tool_calls of the capped round are answered, so the
            # context keeps tool_call/tool_result pairs consistent
            context = self.context_engine.get_context(session_id="session_round_cap")
            answered = [m.tool_call_id for m in context.get_messages()
                        if getattr(m, "tool_call_id", None)]
            assert answered[-1] == "c5"

    async def test_recognize_degrades_intent_validation_error(self):
        """Parseable arguments that fail Intent validation (pydantic coercion)
        degrade the single call and trigger the unknown-intent fallback."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="参数形态噪声")])]
        session = create_agent_session(session_id="session_val_noise")
        with mock_llm_context() as mock_llm:
            bad_shape = ToolCall(id="c1", type="function", name="create_dependent_task",
                                 arguments=json.dumps({
                                     "confidence": 0.9, "task_description": "x",
                                     "dependent_task_ids": "t1"}, ensure_ascii=False))
            mock_llm.set_responses([
                AssistantMessage(content="", tool_calls=[bad_shape]),
                create_text_response("done"),
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
            assert len(intents) == 1
            assert intents[0].intent_type == IntentType.UNKNOWN_TASK

    async def test_recognize_degrades_intent_field_validation_error(self):
        """The Intent field validator raises build_error (BaseError), not
        pydantic ValidationError: an empty required field must still degrade
        the single call instead of propagating out of recognize()."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="字段校验噪声")])]
        session = create_agent_session(session_id="session_field_noise")
        with mock_llm_context() as mock_llm:
            empty_desc = ToolCall(id="c1", type="function", name="create_task",
                                  arguments=json.dumps({"confidence": 0.9, "task_description": ""}))
            mock_llm.set_responses([
                AssistantMessage(content="", tool_calls=[empty_desc]),
                create_text_response("done"),
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
            assert len(intents) == 1
            assert intents[0].intent_type == IntentType.UNKNOWN_TASK

    async def test_recognize_handler_failure_propagates(self):
        """A handler-internal failure is not LLM output noise: it must
        propagate instead of being degraded away, after the tool_call is
        answered so the context stays consistent."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="handler 故障上抛")])]
        session = create_agent_session(session_id="session_handler_fail")
        call = ToolCall(id="cH", type="function", name="create_task",
                        arguments=json.dumps({"confidence": 0.9, "task_description": "x"}))

        async def boom(self, **kwargs):
            raise ValueError("handler internal failure")

        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([AssistantMessage(content="", tool_calls=[call])])
            with patch.object(IntentToolkits, "create_task", boom):
                with pytest.raises(ValueError, match="handler internal failure"):
                    await self.intent_recognizer.recognize(input_events[0], session)
        context = self.context_engine.get_context(session_id="session_handler_fail")
        answered = [m.tool_call_id for m in context.get_messages()
                    if getattr(m, "tool_call_id", None)]
        assert answered == ["cH"]

    async def test_prepare_tool_call_rejects_signature_mismatch(self):
        """Argument-name noise fails the signature bind at the dispatch
        boundary: a hallucinated keyword degrades as ValueError without
        executing the handler, so handler-internal TypeErrors stay genuine
        defects instead of sharing the degradable classification."""
        executed = []

        async def spy(self, confidence, task_description):
            executed.append(True)
            return await IntentToolkits.create_task(self, confidence, task_description)

        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        call = ToolCall(id="c1", type="function", name="create_task",
                        arguments=json.dumps({"confidence": 0.9, "task_description": "x", "hallucinated": 1}))
        with patch.object(IntentToolkits, "create_task", spy):
            with pytest.raises(ValueError, match="do not match the handler signature"):
                IntentRecognizer._prepare_tool_call(tk, call)
        assert executed == []

    async def test_recognize_propagates_handler_internal_type_error(self):
        """A TypeError raised INSIDE a bound handler is a genuine defect, not
        LLM output noise: it must propagate instead of being degraded away,
        after the tool_call is answered so the context stays consistent."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="内部 TypeError 上抛")])]
        session = create_agent_session(session_id="session_type_err")
        call = ToolCall(id="cT", type="function", name="create_task",
                        arguments=json.dumps({"confidence": 0.9, "task_description": "x"}))

        async def boom(self, confidence, task_description):
            raise TypeError("handler internal None + str")

        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([AssistantMessage(content="", tool_calls=[call])])
            with patch.object(IntentToolkits, "create_task", boom):
                with pytest.raises(TypeError, match="handler internal"):
                    await self.intent_recognizer.recognize(input_events[0], session)
        context = self.context_engine.get_context(session_id="session_type_err")
        answered = [m.tool_call_id for m in context.get_messages()
                    if getattr(m, "tool_call_id", None)]
        assert answered == ["cT"]

    async def test_recognize_propagates_and_pairs_remaining_tool_calls(self):
        """When a non-noise handler failure propagates, the remaining tool
        calls of the same round must still get paired ToolMessages: the
        assistant message is already in the context and the next provider
        call rejects unpaired tool_call ids."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="上抛补配对")])]
        session = create_agent_session(session_id="session_raise_pair")
        first = ToolCall(id="cF", type="function", name="create_task",
                         arguments=json.dumps({"confidence": 0.9, "task_description": "x"}))
        second = ToolCall(id="cS", type="function", name="create_task",
                          arguments=json.dumps({"confidence": 0.9, "task_description": "y"}))

        async def boom(self, confidence, task_description):
            raise ValueError("handler internal failure")

        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([AssistantMessage(content="", tool_calls=[first, second])])
            with patch.object(IntentToolkits, "create_task", boom):
                with pytest.raises(ValueError, match="handler internal failure"):
                    await self.intent_recognizer.recognize(input_events[0], session)
        context = self.context_engine.get_context(session_id="session_raise_pair")
        answered = [m.tool_call_id for m in context.get_messages()
                    if getattr(m, "tool_call_id", None)]
        assert answered == ["cF", "cS"]

    async def test_recognize_degrades_tool_call_with_none_id(self):
        """A tool_call without an id must still degrade cleanly: the paired
        ToolMessage needs a non-empty str id and the tolerance path must not
        raise a pydantic ValidationError of its own."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="None id 降级")])]
        session = create_agent_session(session_id="session_none_id")
        no_id = ToolCall(id=None, type="function", name="totally_fake_tool", arguments="{}")
        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([
                AssistantMessage(content="", tool_calls=[no_id]),
                create_text_response("done"),
            ])

            intents = await self.intent_recognizer.recognize(input_events[0], session)
        assert len(intents) == 1
        assert intents[0].intent_type == IntentType.UNKNOWN_TASK
        context = self.context_engine.get_context(session_id="session_none_id")
        answered = [m.tool_call_id for m in context.get_messages()
                    if getattr(m, "tool_call_id", None)]
        assert len(answered) == 1
        assert answered[0]

    async def test_create_task_schema_matches_handler_signature(self):
        """Every parameter the create_task schema advertises must be accepted
        by the handler signature: a declared-but-unbound keyword makes the
        signature bind fail and degrades a perfectly clear create-task
        request to UNKNOWN_TASK."""
        import inspect

        tk = IntentToolkits(event=None, confidence_threshold=0.5)
        schemas = tk.get_openai_tool_schemas()
        props = next(s["function"]["parameters"]["properties"]
                     for s in schemas if s["function"]["name"] == "create_task")
        handler = tk.get_tool_handler("create_task")
        for name in props:
            assert name in inspect.signature(handler).parameters, name

    async def test_get_openai_tool_schemas_respects_choices(self):
        """A non-empty choices list must select exactly the requested
        schemas: unknown names are dropped instead of raising, duplicates
        collapse, and order follows the caller's choices — otherwise
        intent_type_list config would silently expose the full tool set."""
        tk = IntentToolkits(event=None, confidence_threshold=0.5)

        full = tk.get_openai_tool_schemas()
        full_names = [s["function"]["name"] for s in full]
        assert len(full_names) == len(set(full_names))

        picked = tk.get_openai_tool_schemas(["create_task", "bogus_name", "create_task"])
        picked_names = [s["function"]["name"] for s in picked]
        assert picked_names == ["create_task"], picked_names

        assert [s["function"]["name"] for s in tk.get_openai_tool_schemas([])] == full_names

        assert len(tk.get_openai_tool_schemas(self._intent_type_list())) == 5

    @staticmethod
    def _intent_type_list():
        from openjiuwen.core.controller.config import ControllerConfig
        return ControllerConfig().intent_type_list

    async def test_followup_invoke_passes_intent_type_list(self):
        """The follow-up invoke after a tool-call round must receive the
        configured intent_type_list too: an argument-less
        get_openai_tool_schemas() call would silently re-expose the full
        tool set from the second provider call onwards."""
        input_events = [InputEvent(input_data=[TextDataFrame(text="帮我创建一个任务")])]
        session = create_agent_session(session_id="session_followup_tools")
        with mock_llm_context() as mock_llm:
            mock_llm.set_responses([
                create_tool_call_response(
                    "create_task",
                    json.dumps({"confidence": 0.9, "task_description": "搜索北京今天天气"}),
                ),
                create_text_response("done"),
            ])
            await self.intent_recognizer.recognize(input_events[0], session)
            assert mock_llm.call_count == 2
            followup_names = sorted(
                s["function"]["name"] for s in mock_llm.tools_history[1]
            )
            assert followup_names == sorted(self._intent_type_list()), followup_names

    @unittest.skip("LLM API required")
    async def test_real_case(self):

        input_events = [
            InputEvent(input_data=[TextDataFrame(text="帮我搜索北京今天天气")]),
            InputEvent(input_data=[TextDataFrame(text="不搜了，改成昨天天气")]),
        ]
        session_id = "session_id"
        session = create_agent_session(session_id=session_id)

        intents = await self.intent_recognizer.recognize(input_events[0], session)
        assert intents[0].intent_type == IntentType.CREATE_TASK
        await self.task_manager.add_task(
            Task(
                session_id=session_id,
                task_id=intents[0].target_task_id,
                task_type="custom",
                description=intents[0].target_task_description,
                priority=1,
                status=TaskStatus.WORKING,
            )
        )

        # Mock LLM responses for the second input event
        intents = await self.intent_recognizer.recognize(input_events[1], session)

    async def test_continue_task_intent_skips_missing_context(self):
        """CONTINUE_TASK reads contexts synchronously and skips missing ones
        instead of awaiting a sync call and crashing on None. Tasks store the
        full pool key "<session_id>_<task_id>", so the prefix-stripping branch
        runs on the miss path too, and no frame is appended when nothing hits."""
        session = create_agent_session(session_id="continue-ctx-missing")
        task_id = "task-with-dead-context"
        pool_key = f"{session.get_session_id()}_{task_id}"
        await self.task_manager.add_task(Task(
            session_id=session.get_session_id(),
            task_id=task_id,
            task_type="custom",
            description="old task",
            priority=1,
            context_id=pool_key,
            status=TaskStatus.WORKING,
        ))
        event = InputEvent(input_data=[TextDataFrame(text="continue please")])
        intent = Intent(
            intent_type=IntentType.CONTINUE_TASK,
            event=event,
            target_task_id="continued-task",
            target_task_description="continued",
            depend_task_id=[task_id],
        )

        from openjiuwen.core.controller.modules.intent_recognizer import EventHandlerWithIntentRecognition
        handler = EventHandlerWithIntentRecognition()
        handler._config = ControllerConfig(enable_intent_recognition=True)
        handler._task_manager = self.task_manager
        handler._context_engine = self.context_engine
        handler._ability_manager = self.ability_manager
        await handler._process_continue_task_intent(intent, session)

        assert not [f for f in event.input_data if isinstance(f, JsonDataFrame)]

    async def test_continue_task_intent_skips_tasks_without_context_id(self):
        """Task.context_id is Optional[str]: a dependency task created by an
        external or legacy path without one must be skipped, not crash the
        whole turn with AttributeError on None."""
        session = create_agent_session(session_id="continue-ctx-null")
        task_id = "task-without-context"
        await self.task_manager.add_task(Task(
            session_id=session.get_session_id(),
            task_id=task_id,
            task_type="custom",
            description="old task",
            priority=1,
            context_id=None,
            status=TaskStatus.WORKING,
        ))
        event = InputEvent(input_data=[TextDataFrame(text="continue please")])
        intent = Intent(
            intent_type=IntentType.CONTINUE_TASK,
            event=event,
            target_task_id="continued-task",
            target_task_description="continued",
            depend_task_id=[task_id],
        )

        from openjiuwen.core.controller.modules.intent_recognizer import EventHandlerWithIntentRecognition
        handler = EventHandlerWithIntentRecognition()
        handler._config = ControllerConfig(enable_intent_recognition=True)
        handler._task_manager = self.task_manager
        handler._context_engine = self.context_engine
        handler._ability_manager = self.ability_manager
        await handler._process_continue_task_intent(intent, session)

        assert not [f for f in event.input_data if isinstance(f, JsonDataFrame)]

    async def test_continue_task_intent_collects_existing_context_messages(self):
        session = create_agent_session(session_id="continue-ctx-existing")
        session_id = session.get_session_id()
        task_id = "task-with-context"
        # Production tasks store the full context-engine pool key
        # "<session_id>_<task_id>"; the handler must strip the session prefix
        # before get_context, so create the context under the short task id.
        pool_key = f"{session_id}_{task_id}"
        await self.context_engine.create_context(
            task_id,
            session,
            history_messages=[AssistantMessage(content="old answer")],
        )
        await self.task_manager.add_task(Task(
            session_id=session_id,
            task_id=task_id,
            task_type="custom",
            description="old task",
            priority=1,
            context_id=pool_key,
            status=TaskStatus.WORKING,
        ))
        event = InputEvent(input_data=[TextDataFrame(text="continue please")])
        intent = Intent(
            intent_type=IntentType.CONTINUE_TASK,
            event=event,
            target_task_id="continued-task",
            target_task_description="continued",
            depend_task_id=[task_id],
        )

        from openjiuwen.core.controller.modules.intent_recognizer import EventHandlerWithIntentRecognition
        handler = EventHandlerWithIntentRecognition()
        handler._config = ControllerConfig(enable_intent_recognition=True)
        handler._task_manager = self.task_manager
        handler._context_engine = self.context_engine
        handler._ability_manager = self.ability_manager
        await handler._process_continue_task_intent(intent, session)

        frames = [f for f in event.input_data
                  if isinstance(f, JsonDataFrame) and pool_key in getattr(f, "data", {})]
        assert len(frames) == 1
        assert frames[0].data[pool_key]