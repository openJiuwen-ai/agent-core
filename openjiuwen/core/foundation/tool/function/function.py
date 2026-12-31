# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
import inspect
from functools import wraps
from typing import Any, AsyncIterator, Callable

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.utils.schema_utils import SchemaUtils
from openjiuwen.core.foundation.tool.base import Tool, ToolCard, Input, Output
from openjiuwen.core.runner.callback import trigger
from openjiuwen.core.runner.callback.events import ToolCallEvents


def support_args_param(arg_param_name: str, parameters, func: Callable) -> Callable:
    @wraps(func)
    def wrapper(**kwargs):
        if arg_param_name in kwargs:
            params_dict = kwargs
            positional_args = []
            keyword_args = {}
            args_list = params_dict.get(arg_param_name, [])
            used_params = set()
            positional_open = True
            for i, (param_name, param) in enumerate(parameters.items()):
                if param.kind == inspect.Parameter.VAR_POSITIONAL:
                    used_params.add(param_name)
                    continue
                if param.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                  inspect.Parameter.POSITIONAL_OR_KEYWORD):
                    if positional_open and param_name in params_dict:
                        used_params.add(param_name)
                        positional_args.append(params_dict[param_name])
                    elif positional_open and param.default != inspect.Parameter.empty:
                        positional_args.append(param.default)
                    else:
                        positional_open = False
                        if param_name in params_dict and param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD:
                            used_params.add(param_name)
                            keyword_args[param_name] = params_dict[param_name]
                elif param_name in params_dict and param.kind is not inspect.Parameter.KEYWORD_ONLY:
                    used_params.add(param_name)
                    keyword_args[param_name] = params_dict[param_name]
            if len(used_params) < len(params_dict):
                for param_name, param in params_dict.items():
                    if param_name not in used_params:
                        keyword_args[param_name] = param
            if positional_open:
                positional_args.extend(args_list)
            return func(*positional_args, **keyword_args)
        return func(**kwargs)

    return wrapper


class LocalFunction(Tool):
    def __init__(self, card: ToolCard, func: Callable, *, render: Callable[[Any], str] | None = None):
        """Wrap a plain function as a tool.

        Args:
            card: Tool metadata card.
            func: The function executed by ``invoke`` / ``stream``.
            render: Optional renderer producing the model-facing text of a
                result, used instead of the default ``Tool.render_for_llm``.
                Lets function-backed tools customize rendering without a
                subclass.
        """
        super().__init__(card)
        if func is None:
            raise build_error(StatusCode.TOOL_LOCAL_FUNCTION_FUNC_NOT_SUPPORTED, card=self._card)
        self._render = render
        # The function as written, before any *args adaptation below. Exposed as
        # ``func`` so tests and registries can reach the real callable instead of
        # the private ``_func``, which may be a wrapper (see ``support_args_param``).
        self._raw_func = func

        sig = inspect.signature(func)
        parameters = sig.parameters
        args_names = [p.name for p in parameters.values() if p.kind == inspect.Parameter.VAR_POSITIONAL]
        arg_param_name = None
        if args_names:
            arg_param_name = args_names[0]
        if args_names:
            self._func = support_args_param(arg_param_name, parameters, func)
        else:
            self._func = func

    @property
    def name(self) -> str:
        """The tool's name, as registered and sent to the model.

        Same value as ``card.name``, so callers do not have to reach through the
        card for the one field they almost always want.

        Declared here rather than on ``Tool`` on purpose: ``Tool`` is a public
        base class and subclasses legitimately assign ``self.name = ...`` in
        their own constructors (``tests/unit_tests/core/session/tracer/``
        ``test_decorator.py``'s ``MockTool`` does). A read-only property up there
        turns that assignment into ``AttributeError``, and one with a setter
        would write through to ``card.name``, silently changing the name the
        tracer reports.
        """
        return self._card.name

    @property
    def func(self) -> Callable:
        """The decorated function, unchanged.

        Call this when you want the plain Python function — unit-testing tool
        logic, or reading ``__name__``/``__doc__`` — rather than going through
        ``invoke``, which validates inputs against the schema and fires the tool
        lifecycle callbacks. It is always the original callable, even when the
        tool takes ``*args`` and ``_func`` is an adaptation wrapper.
        """
        return self._raw_func

    async def invoke(self, inputs: Input, **kwargs) -> Output:
        if self.card.input_params is not None:
            await trigger(
                ToolCallEvents.TOOL_PARSE_STARTED,
                tool_name=self.card.name, tool_id=self.card.id,
                raw_inputs=inputs, schema=self._card.input_params)
            inputs = SchemaUtils.format_with_schema(inputs,
                                                    self._card.input_params,
                                                    skip_none_value=kwargs.get("skip_none_value", False),
                                                    skip_validate=kwargs.get("skip_inputs_validate", False))
            await trigger(
                ToolCallEvents.TOOL_PARSE_FINISHED,
                tool_name=self.card.name, tool_id=self.card.id,
                formatted_inputs=inputs)
        if inspect.isgeneratorfunction(self._raw_func) or inspect.isasyncgenfunction(self._raw_func):
            raise build_error(StatusCode.TOOL_LOCAL_FUNCTION_EXECUTION_ERROR, method="invoke",
                              reason="func can not be generator", card=self._card)
        if inspect.iscoroutinefunction(self._raw_func):
            res = await self._func(**inputs)
        else:
            res = self._func(**inputs)
        return res

    def render_for_llm(self, output: Any) -> str:
        if self._render is None:
            return super().render_for_llm(output)
        return self._render(output)

    async def stream(self, inputs: Input, **kwargs) -> AsyncIterator[Output]:
        if self.card.input_params is not None:
            await trigger(
                ToolCallEvents.TOOL_PARSE_STARTED,
                tool_name=self.card.name, tool_id=self.card.id,
                raw_inputs=inputs, schema=self._card.input_params)
            inputs = SchemaUtils.format_with_schema(inputs, self._card.input_params,
                                                    skip_none_value=kwargs.get("skip_none_value", False),
                                                    skip_validate=kwargs.get("skip_inputs_validate"))
            await trigger(
                ToolCallEvents.TOOL_PARSE_FINISHED,
                tool_name=self.card.name, tool_id=self.card.id,
                formatted_inputs=inputs)
        if inspect.isasyncgenfunction(self._raw_func):
            async for item in self._func(**inputs):
                yield item
        elif inspect.isgeneratorfunction(self._raw_func):
            for item in self._func(**inputs):
                yield item
        else:
            raise build_error(StatusCode.TOOL_LOCAL_FUNCTION_EXECUTION_ERROR, method="stream",
                              reason="func is not generator", card=self._card)
