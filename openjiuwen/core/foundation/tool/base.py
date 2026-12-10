# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025. All rights reserved.

import inspect
import asyncio
from abc import ABCMeta, abstractmethod
from functools import wraps
from typing import Any, AsyncIterator, Dict, Literal, Type
from typing import TypeVar
from pydantic import BaseModel, ConfigDict, Field

from openjiuwen.core.common import BaseCard
from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.tool.schema import ToolInfo
from openjiuwen.core.foundation.tool.execution_logging import begin_execution, finish_execution

Input = TypeVar('Input', contravariant=True)
Output = TypeVar('Output', contravariant=True)


class ToolBackgroundConfig(BaseModel):
    """Developer policy for the background runtime; never part of the LLM schema."""

    model_config = ConfigDict(validate_assignment=True)
    allow_background: bool = False
    auto_background_after_ms: int | None = Field(default=None, gt=0)
    max_output_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    excerpt_max_chars: int = Field(default=4000, gt=0)
    excerpt_mode: Literal["tail", "head_tail"] = "head_tail"


class ToolCard(BaseCard):
    background: ToolBackgroundConfig = Field(default_factory=ToolBackgroundConfig)
    input_params: Dict[str, Any] | Type[BaseModel] = Field(default_factory=dict)
    properties: Dict[str, Any] = Field(default_factory=dict)
    parallel_safe: bool = Field(
        default=True,
        description=(
            "Whether this tool can safely execute concurrently with other tool "
            "calls emitted in the same assistant turn. Tools that mutate shared "
            "state or external resources should set this to False."
        ),
    )
    stateless: bool = Field(
        default=False,
        description=(
            "Whether the tool holds no per-agent/session state. Stateless tools "
            "(module-level singletons) are shared across agents under their bare "
            "id; stateful tools are owned exclusively by one agent and get an "
            "agent-qualified id at registration."
        ),
    )
    idempotent: bool = Field(
        default=False,
        description=(
            "Whether repeated invocations with the same inputs have no additional "
            "side effects. Non-idempotent tools (write, shell, spawn) are exempt "
            "from outer call-level timeouts and are never retried by resilience rails. "
            "Defaults to False for secure-by-default: new tools must explicitly opt-in "
            "to idempotency."
        ),
    )

    def tool_info(self):
        return ToolInfo(name=self.name, description=self.description, parameters=self.input_params)


class _ToolMeta(ABCMeta):
    def __call__(cls, *args, **kwargs):
        instance = super().__call__(*args, **kwargs)
        from openjiuwen.core.runner import Runner
        from openjiuwen.core.runner.callback.events import ToolCallEvents
        _fw = Runner.callback_framework

        _original_invoke = instance.invoke

        @wraps(_original_invoke)
        async def _lifecycle_invoke(*a, **kw):
            execution = begin_execution(instance, a, kw)
            result = None
            error = None
            if execution is None:
                await _fw.trigger(ToolCallEvents.TOOL_CALL_STARTED,
                                  tool_name=instance.card.name, tool_id=instance.card.id, inputs=(a, kw))
            try:
                if execution is not None:
                    await _fw.trigger(ToolCallEvents.TOOL_CALL_STARTED,
                                      tool_name=instance.card.name, tool_id=instance.card.id, inputs=(a, kw))
                result = await _original_invoke(*a, **kw)
                _success = getattr(result, "success", None)
                if execution is None and _success is True:
                    logger.info(
                        "[Tool] invoke success tool=%s tool_id=%s result=%s",
                        instance.card.name, instance.card.id, result,
                    )
                elif execution is None and _success is False:
                    logger.warning(
                        "[Tool] invoke failed tool=%s tool_id=%s result=%s",
                        instance.card.name, instance.card.id, result,
                    )
                await _fw.trigger(ToolCallEvents.TOOL_CALL_FINISHED,
                                  tool_name=instance.card.name,
                                  tool_id=instance.card.id,
                                  inputs=(a, kw),
                                  result=result)
                return result
            except asyncio.CancelledError as exc:
                error = exc
                raise
            except Exception as e:
                error = e
                if execution is None:
                    logger.warning(
                        "[Tool] invoke error tool=%s tool_id=%s error=%s",
                        instance.card.name, instance.card.id, e,
                    )
                await _fw.trigger(ToolCallEvents.TOOL_CALL_ERROR,
                                  tool_name=instance.card.name,
                                  tool_id=instance.card.id,
                                  error=e)
                raise
            finally:
                finish_execution(execution, result, error)

        instance.invoke = _lifecycle_invoke

        _original_stream = instance.stream

        if inspect.isasyncgenfunction(_original_stream):
            @wraps(_original_stream)
            async def _lifecycle_stream(*a, **kw):
                await _fw.trigger(ToolCallEvents.TOOL_CALL_STARTED,
                                  tool_name=instance.card.name,
                                  tool_id=instance.card.id,
                                  inputs=(a, kw))
                try:
                    async for chunk in _original_stream(*a, **kw):
                        await _fw.trigger(ToolCallEvents.TOOL_RESULT_RECEIVED,
                                          tool_name=instance.card.name,
                                          tool_id=instance.card.id,
                                          inputs=(a, kw),
                                          result=chunk)
                        yield chunk
                    await _fw.trigger(ToolCallEvents.TOOL_CALL_FINISHED,
                                      tool_name=instance.card.name,
                                      tool_id=instance.card.id)
                except Exception as e:
                    await _fw.trigger(ToolCallEvents.TOOL_CALL_ERROR,
                                      tool_name=instance.card.name,
                                      tool_id=instance.card.id,
                                      error=e)
                    raise

            instance.stream = _lifecycle_stream
        _extra = {
            "tool_name": instance.card.name,
            "tool_info": instance.card.tool_info(),
        }
        fn = instance.invoke
        fn = _fw.emit_before(ToolCallEvents.TOOL_INVOKE_INPUT, extra_kwargs=_extra)(fn)
        fn = _fw.transform_io(
            input_event=ToolCallEvents.TOOL_INVOKE_INPUT,
            output_event=ToolCallEvents.TOOL_INVOKE_OUTPUT,
        )(fn)
        fn = _fw.emit_after(ToolCallEvents.TOOL_INVOKE_OUTPUT, extra_kwargs=_extra)(fn)
        instance.invoke = fn

        fn = instance.stream
        fn = _fw.emit_before(ToolCallEvents.TOOL_STREAM_INPUT, extra_kwargs=_extra)(fn)
        fn = _fw.transform_io(
            input_event=ToolCallEvents.TOOL_STREAM_INPUT,
            output_event=ToolCallEvents.TOOL_STREAM_OUTPUT,
        )(fn)
        fn = _fw.emit_after(ToolCallEvents.TOOL_STREAM_OUTPUT, item_key="result", extra_kwargs=_extra)(fn)
        instance.stream = fn
        return instance


class Tool(metaclass=_ToolMeta):
    """tool class that defined the data types and content for LLM modules"""

    def __init__(self, card: ToolCard):
        """Constructs a new tool instance with the given configuration.

        Args:
            card: ToolCard configuration defining tool behavior and parameters

        Note:
            The tool card is stored internally and used for validation and
            metadata purposes throughout the tool's lifecycle.
        """
        if card is None:
            raise build_error(StatusCode.TOOL_CARD_INVALID, card=card, reason="card is None")
        if not card.id:
            raise build_error(StatusCode.TOOL_CARD_INVALID, card=card, reason="card is is None or empty")
        self._card = card

    @property
    def card(self) -> ToolCard:
        return self._card

    def is_parallel_safe(self) -> bool:
        """Return whether this tool may run concurrently with sibling tool calls."""
        return bool(getattr(self.card, "parallel_safe", True))

    @staticmethod
    def render_for_llm(output: Output) -> str:
        """Render a completed execution before generating a bounded notice."""
        data = getattr(output, "data", None)
        if isinstance(data, dict) and "content" in data:
            return str(data["content"] or "")
        if getattr(output, "success", True) is False:
            return str(getattr(output, "error", "") or "")
        return str(output)

    @staticmethod
    def supports_background_execution() -> bool:
        """An opted-in tool may narrow support for its current execution backend."""
        return True

    @abstractmethod
    async def invoke(self, inputs: Input, **kwargs) -> Output:
        """Execute the tool with provided inputs and return final result.

        This method performs complete tool execution in a single call,
        processing all inputs and returning the final output when the
        operation is fully completed.

        Args:
            inputs: Structured input data conforming to the tool's input schema
            **kwargs: Additional execution parameters such as timeout,
                     retry policies, or tool-specific options

        Returns:
            Output: The complete result of tool execution

        """
        pass

    @abstractmethod
    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        """Execute the tool and stream incremental results.

        This method supports long-running operations by yielding partial
        results as they become available, enabling real-time processing
        and progress tracking.

        Args:
            inputs: Structured input data conforming to the tool's input schema
            **kwargs: Additional execution parameters for streaming behavior

        Yields:
            Output: Incremental results during tool execution

        """
        pass
