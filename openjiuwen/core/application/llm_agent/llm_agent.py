# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2025. All rights reserved
"""LLMAgent - ReAct style Agent based on ControllerAgent"""
import asyncio
import datetime
from datetime import timezone
from typing import Dict, List, Any, AsyncIterator, Optional, Callable
from uuid import uuid4

from openjiuwen.core.common.constants import constant as const
from openjiuwen.core.common.constants.enums import ControllerType
from openjiuwen.core.runner import Runner
from openjiuwen.core.session import with_session
from openjiuwen.core.session.agent import create_agent_session
from openjiuwen.core.single_agent import AgentCard, Session
from openjiuwen.core.single_agent.legacy import (
    ControllerAgent,
    PluginSchema,
    LegacyReActAgentConfig as ReActAgentConfig,
    WorkflowSchema,
)
from openjiuwen.core.application.llm_agent.llm_controller import LLMController
from openjiuwen.core.common.logging import logger
from openjiuwen.core.memory.long_term_memory import LongTermMemory
from openjiuwen.core.session.stream import OutputSchema
from openjiuwen.core.foundation.llm import ModelConfig, UserMessage, AssistantMessage
from openjiuwen.core.foundation.tool import Tool
from openjiuwen.core.workflow import Workflow


def create_llm_agent_config(agent_id: str,
                            agent_version: str,
                            description: str,
                            workflows: List[WorkflowSchema],
                            plugins: List[PluginSchema],
                            model: ModelConfig,
                            prompt_template: List[Dict],
                            tools: Optional[List[str]] = None):
    """Create LLM Agent configuration - backward compatible factory function"""
    if tools is None:
        tools = []
    config = ReActAgentConfig(id=agent_id,
                              version=agent_version,
                              description=description,
                              workflows=workflows,
                              plugins=plugins,
                              model=model,
                              prompt_template=prompt_template,
                              tools=tools)
    return config


def create_llm_agent(agent_config: ReActAgentConfig,
                     workflows: List[Workflow] = None,
                     tools: List[Tool] = None):
    """Create LLM Agent - backward compatible factory function"""
    agent = LLMAgent(agent_config)
    agent.add_workflows(workflows)
    agent.add_tools(tools or [])
    return agent


def _memory_log_task_exception(task: asyncio.Task) -> None:
    task_name = task.get_name()
    try:
        task.result()
        logger.info("add memory task [%s] completed successfully", task_name)
    except asyncio.CancelledError:
        logger.warning("add memory task: [%s] cancelled", task_name)
    except Exception as e:
        logger.exception("add memory task: [%s] failed: %s", task_name, e)


def ensure_conversation_id(inputs: Dict) -> Dict:
    """Give every invocation its own conversation id unless the caller passed one.

    A fixed default id made unrelated invocations share one session, so one
    caller's context and history showed up in the next caller's answer.
    """
    if inputs.get("conversation_id"):
        return inputs
    return dict(inputs, conversation_id=f"session_{uuid4().hex}")


def _expose_conversation_id(result: Any, conversation_id: str) -> bool:
    """Tell the caller which temporary conversation an interruption is waiting on.

    An interaction output means the controller saved resumable state for this
    conversation. The generated id is attached to each interaction payload as
    ``conversation_id`` so the caller can pass it back to resume. Returns
    whether ``result`` is such an interruption.
    """
    items = result if isinstance(result, (list, tuple)) else [result]
    interrupted = False
    for item in items:
        if not (isinstance(item, OutputSchema) and item.type == const.INTERACTION):
            continue
        interrupted = True
        if isinstance(item.payload, dict):
            item.payload.setdefault("conversation_id", conversation_id)
    return interrupted


def _extract_answer_output(result) -> str:
    """Extract answer type output from result, return empty string if not matching"""
    if not (hasattr(result, 'payload') and isinstance(result.payload, dict)):
        return ""
    payload = result.payload
    if payload.get("result_type") == 'answer' and isinstance(payload.get("output"), str):
        return payload.get("output")
    return ""


def _convert_response_to_message(result) -> AssistantMessage | None:
    assistant_message = None
    if isinstance(result, OutputSchema) and result.type == "answer" and isinstance(result.payload, dict):
        response = result.payload.get("output")
        if response and isinstance(response, str):
            assistant_message = AssistantMessage(content=response)
    elif (isinstance(result, dict) and result.get("result_type") == 'answer'
          and isinstance(result.get("output"), str)):
        assistant_message = AssistantMessage(content=result.get("output"))
    elif isinstance(result, str):
        assistant_message = AssistantMessage(content=result)
    return assistant_message


class LLMAgent(ControllerAgent):
    """LLM Agent - ReAct style Agent based on new architecture

    Core features:
    1. Inherits ControllerAgent, holds LLMController
    2. Uses message queue pattern to process messages
    3. Supports LLM reasoning to generate task plans
    4. Supports multi-round conversations and task execution
    """

    def __init__(self, agent_config: ReActAgentConfig):
        """Initialize LLMAgent

        Args:
            agent_config: ReAct Agent configuration
        """
        # Validate controller_type
        if agent_config.controller_type != ControllerType.ReActController:
            raise NotImplementedError(
                f"LLMAgent requires ReActController, "
                "got {agent_config.controller_type}"
            )

        # Initialize base class (pass controller)
        super().__init__(agent_config, controller=None)
        self._long_term_memory_instance = LongTermMemory()
        self._memory_scope_id = agent_config.memory_scope_id
        self._enable_memory = (self._memory_scope_id and (agent_config.agent_memory_config.enable_long_term_mem
                                                          or len(agent_config.agent_memory_config.mem_variables)))
        self._memory_agent_config = agent_config.agent_memory_config

        self.controller = LLMController(
            config=agent_config,
            context_engine=self.context_engine,
        )

    async def _release_ephemeral_conversation(self, conversation_id: str) -> None:
        """Drop everything a generated conversation id created for one call.

        Called from ``finally``: one failing step must neither skip the rest
        nor replace the error that ended the call. The steps run in their own
        shielded task, so a cancellation raised while they are awaiting does
        not cut the remaining steps off.
        """
        await asyncio.shield(self._release_ephemeral_steps(conversation_id))

    async def _release_ephemeral_steps(self, conversation_id: str) -> None:
        # Each step is passed as a thunk so that a failure raised while
        # resolving or calling it is caught as well.
        await self._release_step(
            "controller subscription", lambda: self.controller.cleanup_conversation(conversation_id)
        )
        await self._release_step("context pool", lambda: self.context_engine.clear_context(session_id=conversation_id))
        await self._release_step("checkpoint", lambda: Runner.release(conversation_id))
        # ``_inner_stream`` subscribes ``<session id>write_stream`` when memory is
        # on; the event name carries the generated id, so it has to go too.
        await self._release_step(
            "write_stream callbacks",
            lambda: Runner.callback_framework.unregister_event(f"{conversation_id}write_stream"),
        )

    @staticmethod
    async def _release_step(label: str, release) -> None:
        try:
            await release()
        except Exception:  # noqa: BLE001
            logger.warning("Failed to release %s for a temporary conversation", label, exc_info=True)

    async def invoke(self, inputs: Dict, session: Session = None) -> Dict:
        """Synchronous call - fully delegate to controller

        Args:
            inputs: Input data, contains query and conversation_id
            session: Session instance (optional)

        Note:
            Without a conversation_id the call runs in its own temporary
            conversation and leaves no state behind; pass one to continue a
            conversation across calls. If the call stops for user input, the
            interaction output's payload carries the generated conversation id
            as ``conversation_id``; pass it back in ``inputs`` to resume.

        Returns:
            Execution result
        """
        created_session_id = None
        if session is None:
            provided_conversation_id = inputs.get("conversation_id")
            inputs = ensure_conversation_id(inputs)
            if not provided_conversation_id:
                created_session_id = inputs["conversation_id"]

        # Fully delegate to ControllerAgent implementation
        interrupted = False
        try:
            result = await super().invoke(inputs, session)
            if created_session_id is not None:
                interrupted = _expose_conversation_id(result, created_session_id)
        finally:
            if created_session_id is not None and not interrupted:
                await self._release_ephemeral_conversation(created_session_id)

        # A temporary conversation disappears at the end of the call, so memory
        # written under its id could never be read back.
        if self._enable_memory and created_session_id is None:
            # Async write AI result message memory
            agent_memory_task = asyncio.create_task(self._write_messages_to_memory(inputs, result, session))
            agent_memory_task.set_name("invoke_add_memory_task")
            agent_memory_task.add_done_callback(_memory_log_task_exception)
        return result

    async def stream(self, inputs: Dict, session: Session = None) -> AsyncIterator[Any]:
        """Streaming invocation - Fully delegate to controller

        Args:
            inputs: Input data
            session: Session instance (if None, auto create)

        Note:
            Without a conversation_id the call runs in its own temporary
            conversation and leaves no state behind; pass one to continue a
            conversation across calls. If the call stops for user input, the
            interaction chunk's payload carries the generated conversation id
            as ``conversation_id``; pass it back in ``inputs`` to resume.

        Yields:
            Streaming output
        """
        if not self.controller:
            raise RuntimeError(
                f"{self.__class__.__name__} has no controller, "
                "subclass should create controller before invocation"
            )

        # If session not provided, create one
        created_session_id = None
        if session is None:
            provided_conversation_id = inputs.get("conversation_id")
            inputs = ensure_conversation_id(inputs)
            session_id = inputs["conversation_id"]
            if not provided_conversation_id:
                created_session_id = session_id
            agent_session = create_agent_session(session_id=session_id,
                                                 card=AgentCard(id=self.agent_config.id, name=self.agent_config.id,
                                                                description=self.agent_config.description))
            await agent_session.pre_run(inputs=inputs)
            need_cleanup = True
            own_stream = True  # Own stream lifecycle
        else:
            agent_session = session
            need_cleanup = False
            own_stream = False  # External owns stream lifecycle

            # Sync agent's tools to external session
            # When external session is provided, agent's tools need to be registered
            if self._tools:
                tools_to_add = [(tool.name, tool) for tool in self._tools]
                Runner.resource_mgr.add_tool(tool=tools_to_add, tag=self.agent_config.id)
            # Sync agent's workflows to external session
            # When external session is provided, agent's workflows need to be registered
        inner = self._inner_stream(inputs=inputs, session=agent_session, need_cleanup=need_cleanup,
                                   own_stream=own_stream, ephemeral=created_session_id is not None)
        interrupted = False
        try:
            async for chunk in inner:
                if created_session_id is not None and _expose_conversation_id(chunk, created_session_id):
                    interrupted = True
                yield chunk
        finally:
            # The inner generator owns the background task; closing it waits for
            # that task before the temporary session is torn down.
            try:
                await inner.aclose()
            except Exception:  # noqa: BLE001
                logger.warning("Failed to close the stream of a temporary conversation", exc_info=True)
            if created_session_id is not None and not interrupted:
                await self._release_ephemeral_conversation(created_session_id)


    @with_session()
    async def _inner_stream(self, inputs, session, need_cleanup, own_stream, ephemeral=False):
        # Store final result for send_to_agent
        event_name = session.get_session_id() + "write_stream"
        final_result_holder = {"result": None}

        await self.context_engine.create_context(session=session)
        result_for_memory_list = []
        # A temporary conversation is released at the end of the call, so any
        # memory written under its id could never be read back.
        keep_memory = self._enable_memory and not ephemeral
        if keep_memory:
            # Register callback for write_stream event if callback provided
            @Runner.callback_framework.on(event_name)
            async def collect_stream(data):
                result_for_memory_list.append(_extract_answer_output(data))

        # Fully delegate to controller
        async def stream_process():
            try:
                result = await self.controller.invoke(inputs, session)
                final_result_holder["result"] = result
                if keep_memory:
                    await self._write_memory(inputs, result_for_memory_list, session)
            finally:
                if need_cleanup:
                    await session.close_stream()
                    await session.commit()

        task = asyncio.create_task(stream_process())

        if own_stream:
            stream_iter = session.stream_iterator()
            try:
                async for result in stream_iter:
                    yield result
            except Exception:
                try:
                    async for _chunk in stream_iter:
                        logger.debug("Consuming remaining stream message after exception")
                except Exception as drain_err:
                    logger.debug(f"Error while consuming remaining stream messages: {drain_err}")
                raise
            finally:
                await task
        else:
            await task

        # When own_stream = False, yield final result to send_to_agent
        # This allows send_to_agent to get actual single_agent return value
        if not own_stream and final_result_holder["result"] is not None:
            res = final_result_holder["result"]
            if isinstance(res, list):
                for item in res:
                    yield item
            else:
                yield res

    async def _write_memory(self, inputs, result_for_memory_list, session):
        # Async write AI result message memory
        result_for_memory = ''.join(result_for_memory_list[:-1])
        agent_memory_task = asyncio.create_task(
            self._write_messages_to_memory(inputs, result_for_memory, session))
        agent_memory_task.set_name("stream_add_memory_task")
        agent_memory_task.add_done_callback(_memory_log_task_exception)
        await agent_memory_task

    def set_prompt_template(self, prompt_template: List[Dict]):
        self.agent_config.prompt_template = prompt_template
        self._config_wrapper.set_agent_config(self.agent_config)
        self._config = self._config_wrapper
        self.controller.set_llm_controller_prompt_template(prompt_template)

    async def _write_messages_to_memory(self, inputs, result=None, session=None):
        user_id = inputs.get("user_id")
        session_id = session.get_session_id() if session else inputs.get("conversation_id", "default_session")

        if not user_id or not self._long_term_memory_instance:
            return
        message_list = []
        # Add user message
        if not isinstance(inputs, dict):
            logger.warning(f"Unexpected inputs in write_messages_to_memory: {inputs}")
            return
        query = inputs.get("query")
        if query is not None and isinstance(query, str):
            user_message = UserMessage(content=query)
            if user_message and user_message.content != "":
                message_list.append(user_message)
        # Add AI response message if exist
        if result is not None:
            assistant_message = _convert_response_to_message(result)
            if assistant_message is not None and assistant_message.content != "":
                message_list.append(assistant_message)

        try:
            await self._long_term_memory_instance.add_messages(
                user_id=user_id,
                scope_id=self._memory_scope_id,
                session_id=session_id,
                messages=message_list,
                timestamp=datetime.datetime.now(tz=timezone.utc).astimezone(),
                agent_config=self._memory_agent_config,
            )
        except Exception as e:
            logger.error(
                f"Add memory failed: {e}"
            )
