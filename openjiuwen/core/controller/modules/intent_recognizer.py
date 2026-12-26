# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.


"""Intent recognition module.

This module implements event handling based on intent recognition, including:

- IntentRecognizer: recognizes user intent from input events.
- EventHandlerWithIntentRecognition: event handler that routes logic by
  recognized intent.

Workflow:
    1. Receive an input event.
    2. Use ``IntentRecognizer`` to recognize intent.
    3. Call the corresponding handler method based on intent type.

Supported intent types (see ``IntentType`` for details):
- CREATE_TASK
- PAUSE_TASK
- RESUME_TASK
- CONTINUE_TASK
- SUPPLEMENT_TASK
- CANCEL_TASK
- MODIFY_TASK
- SWITCH_TASK
- UNKNOWN_TASK
"""
import asyncio
import inspect
import json
import math
from typing import List
from uuid import uuid4

from pydantic import ValidationError

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ExecutionError, build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.context_engine import ContextEngine
from openjiuwen.core.controller import (
    DataFrame,
    FileDataFrame,
    IntentType,
    JsonDataFrame,
    Task,
    TaskStatus,
    TextDataFrame,
)
from openjiuwen.core.controller.base import ControllerConfig
from openjiuwen.core.controller.modules.event_handler import EventHandler, EventHandlerInput
from openjiuwen.core.controller.modules.intent_toolkits import IntentToolkits
from openjiuwen.core.controller.modules.task_manager import TaskFilter, TaskManager
from openjiuwen.core.controller.schema import Intent
from openjiuwen.core.controller.schema.event import (
    Event,
    InputEvent,
    TaskCompletionEvent,
    TaskFailedEvent,
    TaskInteractionEvent,
)
from openjiuwen.core.foundation.llm import SystemMessage, ToolMessage, UserMessage
from openjiuwen.core.session.agent import Session
from openjiuwen.core.single_agent.ability_manager import AbilityManager


class IntentRecognizer:
    """意图识别器

    负责识别用户输入中的意图，将事件转换为Intent对象。
    """
    def __init__(
            self,
            config: ControllerConfig,
            task_manager: TaskManager,
            ability_manager: AbilityManager,
            context_engine: ContextEngine
    ):
        """初始化意图识别器

        Args:
            config: 控制器配置
            task_manager: 任务管理器
            ability_manager: 能力包
            context_engine: 上下文引擎
        """
        self._config = config
        self._task_manager = task_manager
        self._context_engine = context_engine
        self._ability_manager = ability_manager

        self._system_message = SystemMessage(content="""# 角色
你是一个任务管理助手，专门使用工具创建和管理任务。你的核心理念是：**任何用户请求都可以转化为一个任务**，并由任务管理器处理。

# 核心原则
1. **任务化一切**：对于任何用户请求（包括信息查询、事务处理、提醒等），你的第一反应不是直接执行或拒绝，而是思考如何将它创建为一个任务。
2. **透明管理**：如果任务需要外部能力（如天气API），你仍然创建它，并明确告知用户任务的状态。

# 工作流程
1. **解析请求**：理解用户想做什么。
2. **任务操作**：使用工具创建一个对应的任务或修改已有任务。
3. **永远不拒绝**：不声称“超出能力范围”，而是告知用户任务会由其他执行器处理。

# 任务目标
- 根据用户输入，**总是优先创建对应的任务**。
- 使用工具进行任务操作（创建、更新、列表、删除）。
- 只有纯粹闲聊或问候时不调用工具。
""")

        self._user_prompt_template = """你当前拥有的任务有：
{task_descriptions}

当前用户的输入为：
{query}

请根据你当前的任务和用户输入，进行合适的任务操作。
"""

    async def _prepare_user_message(self, query):
        tasks = await self._task_manager.get_task()
        task_prompt = []
        if tasks:
            for task in tasks:
                task_prompt.append(
                    f"## Task id: {task.task_id}\n### Task description: {task.description}\nStatus: {task.status}\n")
        else:
            task_prompt.append("无")
        task_prompt = "\n".join(task_prompt)

        prompt = self._user_prompt_template.format(
            task_descriptions=task_prompt,
            query=query
        )
        return UserMessage(content=prompt)

    async def recognize(self, event: Event, session: Session) -> List[Intent]:
        """识别意图

        Args:
            event: 输入事件
            session: 会话对象

        Returns:
            Intent: 识别出的意图对象
        """

        context = self._context_engine.get_context(session_id=session.get_session_id())
        if not context:
            context = await self._context_engine.create_context(session=session)

        if not isinstance(event, InputEvent):
            raise ValueError

        inputs: List[DataFrame] = event.input_data
        texts = [df for df in inputs if isinstance(df, TextDataFrame)]
        files = [df for df in inputs if isinstance(df, FileDataFrame)]
        jsons = [df for df in inputs if isinstance(df, JsonDataFrame)]

        if files or jsons:
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg="Inputs with files or jsons are not supported for intent recognition."
            )

        if len(texts) > 1:
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg="Multiple inputs are not supported for intent recognition."
            )

        from openjiuwen.core.runner import Runner
        model = await Runner.resource_mgr.get_model(
            model_id=self._config.intent_llm_id,
            session=session,
            identity={"agent_id": "core.intent_recognizer", "agent_name": "core.intent_recognizer"},
        )
        user_message = await self._prepare_user_message(query=texts[0].text)
        await context.add_messages(user_message)
        toolkits = IntentToolkits(event, self._config.intent_confidence_threshold)
        max_message_len = 50
        response = await model.invoke(
            messages=[self._system_message] + context.get_messages(size=max_message_len),
            tools=toolkits.get_openai_tool_schemas(self._config.intent_type_list)
        )
        await context.add_messages(response)

        intents = []
        degraded = 0
        max_tool_rounds = 5
        tool_rounds = 0
        while True:
            if not response.tool_calls:
                break
            if tool_rounds >= max_tool_rounds:
                # A model that keeps repeating bad tool calls would otherwise
                # loop forever, appending messages to the context every round.
                # Stop after the cap: the pending tool_calls still need paired
                # ToolMessages or the next provider call rejects the unpaired
                # ids, and they count as degraded so the empty-result fallback
                # below still fires.
                logger.warning(
                    "Intent recognition stopped after %d tool rounds", max_tool_rounds
                )
                for pending_call in response.tool_calls:
                    await self._degrade_tool_call(
                        context, pending_call,
                        f"intent recognition stopped after {max_tool_rounds} tool rounds",
                    )
                    degraded += 1
                break
            tool_rounds += 1
            for call_index, tool_call in enumerate(response.tool_calls):
                try:
                    handler, args = self._prepare_tool_call(toolkits, tool_call)
                except ValueError as e:
                    # LLM output noise caught at the dispatch boundary:
                    # hallucinated tool name, malformed JSON arguments,
                    # non-object arguments or an unusable confidence value.
                    await self._degrade_tool_call(context, tool_call, e)
                    degraded += 1
                    continue
                try:
                    intent, result = await handler(**args)
                except Exception as e:
                    if self._is_intent_validation_noise(e):
                        # Argument-shape noise raised while turning parseable
                        # arguments into an Intent: pydantic coercion
                        # failures, unusable field values rejected by the
                        # Intent field validator (build_error with
                        # AGENT_CONTROLLER_RUNTIME_ERROR), unexpected
                        # keyword arguments. Same single-call degradation as
                        # the dispatch boundary.
                        await self._degrade_tool_call(context, tool_call, e)
                        degraded += 1
                        continue
                    # Any other handler-internal failure is not LLM output
                    # noise: answer the tool_call to keep the context
                    # consistent, then propagate instead of masking a
                    # genuine defect as a degraded call.
                    logger.error(
                        "Intent tool handler failed: %s (tool=%s)",
                        e, tool_call.name,
                    )
                    await context.add_messages(ToolMessage(
                        tool_call_id=self._paired_tool_call_id(tool_call),
                        content=json.dumps({"error": str(e)}, ensure_ascii=False),
                    ))
                    # Remaining calls of this round never run: answer them
                    # too, or the next provider call rejects the unpaired
                    # ids left in the just-added assistant message.
                    for pending_call in response.tool_calls[call_index + 1:]:
                        await self._degrade_tool_call(
                            context, pending_call,
                            f"not executed: tool call {tool_call.name} "
                            f"failed with {e}",
                        )
                    raise
                intents.append(intent)
                await context.add_messages(ToolMessage(
                    tool_call_id=self._paired_tool_call_id(tool_call),
                    content=result
                ))
            response = await model.invoke(
                messages=[self._system_message] + context.get_messages(size=max_message_len),
                tools=toolkits.get_openai_tool_schemas(self._config.intent_type_list)
            )
            await context.add_messages(response)

        if not intents and degraded:
            # Every tool call of the round failed: an empty result would make
            # handle_input's gather() run empty and silently drop the user
            # input (a false success). Surface a clarification request instead,
            # mirroring the low-confidence fallback in IntentToolkits.
            intents.append(Intent(
                intent_type=IntentType.UNKNOWN_TASK,
                event=event,
                confidence=0.0,
                clarification_prompt="Sorry, I couldn't understand your meaning. "
                                     "Please clarify whether you want to create a new "
                                     "task or modify an existing one.",
            ))

        return intents

    @staticmethod
    def _prepare_tool_call(toolkits, tool_call) -> tuple:
        """Resolve the declared handler and normalized arguments for one
        model tool call.

        The tool name is matched against the toolkit's declared tools rather
        than instance attributes, so a hallucinated name cannot invoke
        toolkit internals. The confidence value is normalized to a finite
        float inside the schema range before the handler sees it. Raises
        ValueError for LLM output noise (unknown tool name, malformed JSON,
        non-object arguments, unusable confidence); the returned handler is
        invoked outside the degrading except so genuine handler failures
        keep their own semantics.
        """
        handler = toolkits.get_tool_handler(tool_call.name)
        if handler is None:
            raise ValueError(f"unknown intent tool: {tool_call.name}")
        try:
            args = json.loads(tool_call.arguments)
        except (json.JSONDecodeError, TypeError) as e:
            raise ValueError(f"malformed tool arguments JSON: {e}") from e
        if not isinstance(args, dict):
            raise ValueError("tool arguments must decode to a JSON object")
        if "confidence" in args:
            raw_confidence = args["confidence"]
            if isinstance(raw_confidence, bool):
                raise ValueError(
                    f"confidence is not a finite number in [0.0, 1.0]: {raw_confidence!r}"
                )
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError, OverflowError) as e:
                # OverflowError: json.loads yields arbitrarily long integers
                # and math.isfinite/float() overflow the double range. The
                # value must degrade like any other non-numeric noise
                # instead of escaping the ValueError boundary and failing
                # the whole round.
                raise ValueError(f"confidence is not a number: {raw_confidence!r}") from e
            if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
                raise ValueError(
                    f"confidence is not a finite number in [0.0, 1.0]: {raw_confidence!r}"
                )
            args["confidence"] = confidence
        try:
            inspect.signature(handler).bind(**args)
        except TypeError as e:
            # Argument-name/count noise caught before the handler runs: a
            # hallucinated keyword or a missing required one fails the bind
            # without executing the handler. TypeErrors raised INSIDE a
            # bound handler are genuine defects and must keep propagating,
            # so they are not part of the degradable-noise classification.
            raise ValueError(
                f"intent tool arguments do not match the handler signature: {e}"
            ) from e
        return handler, args

    @staticmethod
    def _is_intent_validation_noise(error: Exception) -> bool:
        """Classify one failed handler call as degradable LLM output noise.

        Degradable: pydantic ValidationError raised while turning parseable
        arguments into an Intent, and the Intent field validator's
        build_error (AGENT_CONTROLLER_RUNTIME_ERROR, an ExecutionError — the
        validator does not raise pydantic ValidationError). Argument-name
        noise never reaches here: it fails the signature bind inside
        _prepare_tool_call and degrades as ValueError. BaseError or a bare
        TypeError from inside the handler keeps the propagate path so a
        genuine defect is not masked as a degraded call.
        """
        if isinstance(error, ValidationError):
            return True
        return (isinstance(error, ExecutionError)
                and error.status == StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR)

    @staticmethod
    def _paired_tool_call_id(tool_call) -> str:
        """Return a non-empty tool_call_id for the paired ToolMessage.

        A degraded model may emit tool_call.id=None while ToolMessage
        requires a str: synthesize a unique id so the tolerance paths do
        not raise a pydantic ValidationError of their own.
        """
        return tool_call.id or f"intent-{uuid4().hex[:12]}"

    @staticmethod
    async def _degrade_tool_call(context, tool_call, error) -> None:
        """Answer one failed tool_call with an error ToolMessage.

        The assistant message carrying the tool_call ids is already in the
        context; leaving them unanswered makes the next provider call reject
        the unpaired ids, so every skipped call gets a paired tool result.
        """
        logger.warning(
            "Intent tool call failed and was skipped: %s (tool=%s)",
            error, tool_call.name,
        )
        await context.add_messages(ToolMessage(
            tool_call_id=IntentRecognizer._paired_tool_call_id(tool_call),
            content=json.dumps({"error": str(error)}, ensure_ascii=False),
        ))


class EventHandlerWithIntentRecognition(EventHandler):
    """基于意图识别的事件处理器

    在EventHandler的基础上增加意图识别功能，根据识别出的意图调用相应的处理方法。
    """

    def __init__(self):
        super().__init__()
        self.recognizer = IntentRecognizer(
            self._config,
            self.task_manager,
            self.ability_manager,
            self.context_engine
        )

    async def handle_input(self, inputs: EventHandlerInput):
        """处理输入事件

        识别输入意图，并调用相应方法处理意图，可重写。

        Args:
            inputs: 事件处理器输入
        """
        intents = await self.recognizer.recognize(inputs.event, inputs.session)
        tasks = []
        for intent in intents:
            if intent.intent_type == IntentType.CREATE_TASK:
                tasks.append(asyncio.create_task(self._process_create_task_intent(intent, inputs.session)))
            elif intent.intent_type == IntentType.PAUSE_TASK:
                tasks.append(asyncio.create_task(self._process_pause_task_intent(intent, inputs.session)))
            elif intent.intent_type == IntentType.RESUME_TASK:
                tasks.append(asyncio.create_task(self._process_resume_task_intent(intent, inputs.session)))
            elif intent.intent_type == IntentType.CONTINUE_TASK:
                tasks.append(asyncio.create_task(self._process_continue_task_intent(intent, inputs.session)))
            elif intent.intent_type == IntentType.SUPPLEMENT_TASK:
                tasks.append(asyncio.create_task(self._process_supplement_task_intent(intent, inputs.session)))
            elif intent.intent_type == IntentType.CANCEL_TASK:
                tasks.append(asyncio.create_task(self._process_cancel_task_intent(intent, inputs.session)))
            elif intent.intent_type == IntentType.MODIFY_TASK:
                tasks.append(asyncio.create_task(self._process_modify_task_intent(intent, inputs.session)))
            else:
                tasks.append(asyncio.create_task(self._process_unknown_task_intent(intent, inputs.session)))
        return await asyncio.gather(*tasks)

    async def handle_task_interaction(self, inputs: EventHandlerInput):
        """处理任务交互事件

        将interaction直接抛出给用户，可重写。

        Args:
            inputs: 事件处理器输入
        """
        if not isinstance(inputs.event, TaskInteractionEvent):
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input Event has to be type of TaskInteractionEvent, not {type(inputs.event)}"
            )
        await inputs.session.write_stream({
                "interaction": inputs.event.interaction
            })

    async def handle_task_completion(self, inputs: EventHandlerInput):
        """处理任务完成事件

        将任务完成信息抛出给用户，可重写。

        Args:
            inputs: 事件处理器输入
        """
        if not isinstance(inputs.event, TaskCompletionEvent):
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input Event has to be type of TaskCompletionEvent, not {type(inputs.event)}"
            )
        await inputs.session.write_stream({
                "result": inputs.event.task_result
            })

    async def handle_task_failed(self, inputs: EventHandlerInput):
        """处理任务失败事件

        将错误信息抛出给用户，可重写。

        Args:
            inputs: 事件处理器输入
        """
        if not isinstance(inputs.event, TaskFailedEvent):
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input Event has to be type of TaskFailedEvent, not {type(inputs.event)}"
            )
        await inputs.session.write_stream({
                "error_message": inputs.event.error_message
            })

    async def _process_create_task_intent(self, intent: Intent, session: Session) -> None:
        """Create a task, generating one shared task/context identity if omitted.

        Args:
            intent: Task creation intent with an optional target task id.
            session: Session
        """
        task_id = intent.target_task_id or uuid4().hex
        task = Task(
            session_id=session.get_session_id(),
            task_id=task_id,
            task_type="default_task_type",
            description=intent.target_task_description,
            priority=1,
            context_id=f"{session.get_session_id()}_{task_id}",
            inputs=[intent.event] if isinstance(intent.event, InputEvent) else None,
            status=TaskStatus.SUBMITTED,
            error_message=None,
            metadata=intent.metadata,
        )
        await self.task_manager.add_task(task)

    async def _process_pause_task_intent(self, intent: Intent, session: Session):
        """处理暂停任务意图

        调用 task_scheduler 的 pause_task 方法打断目标任务。

        Args:
            intent: 意图
            session: Session
        """
        await self.task_scheduler.pause_task(intent.target_task_id)

    async def _reject_missing_task(self, intent: Intent, session: Session, action: str):
        """Log and surface a missing target task instead of crashing or silently dropping.

        The target task id comes from LLM intent recognition and may reference a
        nonexistent or already pruned task. Report it to the user so the turn does
        not end with an unexplained no-op.

        Args:
            intent: Intent whose target task id does not resolve to any task
            session: Session
            action: Short name of the requested operation used in the user message
        """
        logger.warning(
            "Target task %s for %s intent not found; skipping the request",
            intent.target_task_id, intent.intent_type.value,
        )
        await session.write_stream({
            "error_message": f"Task {intent.target_task_id} not found; the {action} request was skipped."
        })

    async def _process_resume_task_intent(self, intent: Intent, session: Session):
        """处理恢复任务意图

        将要恢复的任务的状态置为 submitted。

        Args:
            intent: 意图
            session: Session
        """
        tasks = await self.task_manager.get_task(TaskFilter(task_id=intent.target_task_id))
        if not tasks:
            await self._reject_missing_task(intent, session, "resume")
            return
        task = tasks[0]
        if task.status == TaskStatus.PAUSED:
            task.status = TaskStatus.SUBMITTED
            await self.task_manager.update_task(task)

    async def _process_continue_task_intent(self, intent: Intent, session: Session):
        """处理接续任务意图

        Args:
            intent: 意图
            session: Session
        """
        if not isinstance(intent.event, InputEvent):
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input Event has to be type of InputEvent, not {type(intent.event)}"
            )
        previous_events = []
        context_ids = []
        for task_id in intent.depend_task_id:
            old_tasks = await self.task_manager.get_task(TaskFilter(task_id=task_id))
            if old_tasks:
                previous_events.extend(old_tasks[0].inputs or [])
                context_id = old_tasks[0].context_id
                if context_id:
                    context_ids.append(context_id)
        context_messages = {}
        session_id = session.get_session_id()
        for context_id in context_ids:
            # Task.context_id stores the full pool key "<session_id>_<task_id>",
            # while get_context expects the session-scoped short id and rebuilds
            # the full key itself. The schema declares Optional[str], so tasks
            # created by external or legacy paths may carry no context id:
            # skip them instead of crashing the whole turn.
            if not context_id:
                continue
            prefix = f"{session_id}_"
            short_id = context_id
            if short_id.startswith(prefix):
                short_id = short_id[len(prefix):]
            context = self._context_engine.get_context(short_id, session_id)
            if context is None:
                continue
            context_messages[context_id] = context.get_messages()
        event: InputEvent = intent.event
        if context_messages:
            event.input_data.append(JsonDataFrame(data=context_messages))
        previous_events.append(event)
        task = Task(
            session_id=session.get_session_id(),
            task_id=intent.target_task_id,
            task_type="default_task_type",
            description=intent.target_task_description,
            priority=1,
            context_id=f"{session.get_session_id()}_{intent.target_task_id}",
            inputs=previous_events,
            status=TaskStatus.SUBMITTED,
            error_message=None,
            metadata=intent.metadata,
        )
        await self.task_manager.add_task(task)

    async def _process_supplement_task_intent(self, intent: Intent, session: Session):
        """处理补充任务意图

        Args:
            intent: 意图
            session: Session
        """
        if intent.intent_type != IntentType.SUPPLEMENT_TASK:
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input Event has to be type of SUPPLEMENT_TASK, not {type(intent.event)}"
            )

        tasks = await self.task_manager.get_task(TaskFilter(task_id=intent.target_task_id))
        if not tasks:
            await self._reject_missing_task(intent, session, "supplement")
            return
        task = tasks[0]
        await self.task_scheduler.pause_task(intent.target_task_id)
        task.description += "\n\n任务补充信息:\n{}".format(intent.supplementary_info)
        task.status = TaskStatus.SUBMITTED
        await self.task_manager.update_task(task)

    async def _process_cancel_task_intent(self, intent: Intent, session: Session):
        """处理取消任务意图

        调用 task_scheduler 的 cancel_task 方法取消目标任务。

        Args:
            intent: 意图
            session: Session
        """
        if intent.intent_type != IntentType.CANCEL_TASK:
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input event has to be type of CANCEL_TASK, not {type(intent.event)}"
            )

        await self.task_scheduler.cancel_task(intent.target_task_id)

    async def _process_modify_task_intent(self, intent: Intent, session: Session):
        """处理修改任务意图

        修改目标任务后，将其状态置为 submitted。

        取消与重提交之间存在两个必须处理的交互：

        1. cancel_task 会等待被取消的执行体收尾，收尾逻辑看到 store 中没有
           SUBMITTED/WORKING 任务时，会向会话流写出 ``last_chunk=True`` 的
           完成信号——早于重提交的任务开始输出，按 last_chunk 收尾的调用方会
           丢弃后半段输出。因此取消时携带 skip_completion_signal 压制该信号，
           由重提交后的任务正常收尾时再发。
        2. 回写不能复用取消前的深拷贝快照整条覆盖 store 记录：取消路径会更新
           状态等字段，旧快照会把它们打回。取消后重取当前记录，只追加真正要
           改动的字段。

        Args:
            intent: 意图
            session: Session
        """
        if intent.intent_type != IntentType.MODIFY_TASK:
            raise build_error(
                status=StatusCode.AGENT_CONTROLLER_RUNTIME_ERROR,
                error_msg=f"Input Event has to be type of InputEvent, not {type(intent.event)}"
            )
        tasks = await self.task_manager.get_task(TaskFilter(task_id=intent.target_task_id))
        if not tasks:
            await self._reject_missing_task(intent, session, "modify")
            return
        await self.task_scheduler.cancel_task(
            intent.target_task_id, skip_completion_signal=True
        )
        # Re-fetch the live record: cancel_task mutated the store (status and
        # possibly other fields); writing back the pre-cancel snapshot would
        # revert them.
        tasks = await self.task_manager.get_task(TaskFilter(task_id=intent.target_task_id))
        if not tasks:
            # The task was pruned while being cancelled (history limit); there
            # is nothing left to modify.
            await self._reject_missing_task(intent, session, "modify")
            return
        task = tasks[0]
        task.description = intent.target_task_description
        if not isinstance(task.inputs, list):
            task.inputs = [intent.event]
        else:
            task.inputs.append(intent.event)
        task.status = TaskStatus.SUBMITTED
        await self.task_manager.update_task(task)

    async def _process_unknown_task_intent(self, intent: Intent, session: Session):
        """处理未知任务意图

        返回 Intent 的 clarification_prompt 字段给用户。

        Args:
            intent: 意图
            session: Session
        """
        if intent.intent_type != IntentType.UNKNOWN_TASK:
            raise ValueError
        await session.write_stream({
                "clarification_prompt": intent.clarification_prompt
            })
