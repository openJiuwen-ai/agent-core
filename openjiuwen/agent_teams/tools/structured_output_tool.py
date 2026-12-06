# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The structured-output tool an agent calls to return a schema-conforming result.

The harness has no native structured-output / ``response_format`` mechanism, so
an agent that must produce schema-conforming output is given this tool with its
``ToolCard.input_params`` set to the exact JSON Schema the caller requested. The
LLM is instructed to finish by calling ``structured_output`` with the result
object; ``invoke`` validates the arguments against that schema and captures them
for the caller to read back. A schema violation raises, so the error
tool_message flows back to the model for a same-turn correction
(``StructuredOutputFinishRail`` force-finishes only successful calls).

Used by both swarmflow workers/sessions and tiny agents. One instance is
constructed per call (the schema differs each time), so the captured value is
single-use and lives on the instance.
"""
from __future__ import annotations

import json
import math
from typing import Any, AsyncIterator

import jsonschema

from openjiuwen.agent_teams.tools.locales import Translator, make_translator
from openjiuwen.core.foundation.tool import ToolCard, ToolExposure
from openjiuwen.core.foundation.tool.base import Tool
from openjiuwen.core.single_agent.rail.base import (
    AgentCallbackContext,
    AgentRail,
    ToolCallInputs,
)
from openjiuwen.harness.tools.base_tool import ToolOutput

# The tool name the model calls; the ability manager re-qualifies the resource id
# per owner but the card name (what the LLM emits in a tool call) stays this.
_STRUCTURED_OUTPUT_NAME = "structured_output"

# Generic fallback schema used when a caller constructs the tool without one.
# A worker that needs free text never gets this tool at all — the backend only
# attaches it when the engine passed a real schema — but keeping a valid default
# means the ToolCard is always well-formed.
_DEFAULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"result": {"type": "string", "description": "The final result."}},
    "required": ["result"],
}


def _parse_finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"Non-finite JSON number: {value}")
    return number


def _is_array_field(definition: object) -> bool:
    if not isinstance(definition, dict):
        return False
    if definition.get("type") == "array":
        return True
    branches = definition.get("anyOf")
    if not isinstance(branches, list):
        return False
    branch_types = [branch.get("type") if isinstance(branch, dict) else None for branch in branches]
    return branch_types in (["array", "null"], ["null", "array"])


def _decode_array_fields(inputs: dict[str, Any], properties: dict[str, Any]) -> dict[str, list[Any]]:
    arrays: dict[str, list[Any]] = {}
    for name, definition in properties.items():
        value = inputs.get(name)
        if not isinstance(value, str) or not _is_array_field(definition):
            continue
        try:
            decoded = json.loads(value, parse_float=_parse_finite_json_float, parse_constant=_parse_finite_json_float)
        except (ValueError, RecursionError):
            continue
        if isinstance(decoded, list):
            arrays[name] = decoded
    return arrays


class StructuredOutputTool(Tool):
    """A single-use tool that captures a worker's structured result.

    Follows the team tools' conventions: the description is resolved through the
    shared i18n ``Translator`` (``descs/<lang>/common/structured_output.md``) so it
    honours the worker's language, and the requested JSON Schema becomes the
    tool's ``input_params``.

    Args:
        schema_json: The JSON Schema the engine requested for this ``agent()``
            call. Becomes the tool's ``input_params`` so the model's tool-use
            layer constrains the arguments to the schema. ``None`` falls back to
            a generic ``{"result": str}`` schema.
        t: The language-bound translator used to resolve the description. When
            omitted a default (``cn``) translator is created.
        tool_id: Resource-manager id for the tool. Defaults to a stable id; when
            mounted on a harness the ability manager re-qualifies it per owner
            (``structured_output_{owner_id}``), so concurrent workers never
            collide — no per-call id is needed.
    """

    def __init__(
        self,
        schema_json: dict[str, Any] | None,
        t: Translator | None = None,
        *,
        tool_id: str = "swarmflow.structured_output",
    ) -> None:
        translator = t if t is not None else make_translator("cn")
        translator = t if t is not None else make_translator("cn")
        super().__init__(
            ToolCard(
                id=tool_id,
                name="structured_output",
                description=translator("structured_output"),
                # Declared explicitly so progressive tool exposure never defers
                # the submit tool: the model must be able to finish without a
                # tool_search round-trip.
                exposure=ToolExposure.DIRECT,
            )
        )
        self.card.input_params = schema_json or _DEFAULT_SCHEMA
        self.captured: dict[str, Any] | None = None
        self.called: bool = False

    async def invoke(self, inputs: dict[str, Any], **kwargs: Any) -> ToolOutput:
        """Validate the submission against the schema, then capture it.

        If validation fails, try decoding JSON strings in top-level properties
        explicitly typed as arrays or as ``anyOf`` with just array and null
        branches, then validate the result against the original schema.
        A schema violation raises ``jsonschema.ValidationError`` instead of
        acknowledging: the failed call leaves ``captured``/``called`` unset and
        the error tool_message flows back to the model, which can correct and
        resubmit within the same turn.
        """
        schema = self.card.input_params
        try:
            jsonschema.validate(inputs, schema)
        except jsonschema.ValidationError:
            if not isinstance(inputs, dict):
                raise
            arrays = _decode_array_fields(inputs, schema.get("properties", {}))
            if not arrays:
                raise
            inputs = {**inputs, **arrays}
            jsonschema.validate(inputs, schema)
        self.captured = inputs
        self.called = True
        return ToolOutput(success=True, data={"accepted": True})

    async def stream(self, inputs: dict[str, Any], **kwargs: Any) -> AsyncIterator[ToolOutput]:
        """Streaming is not supported; workers call ``invoke`` once."""
        raise NotImplementedError("StructuredOutputTool does not support streaming")


class StructuredOutputFinishRail(AgentRail):
    """End the ReAct round the moment ``structured_output`` is captured.

    A swarmflow turn is "do the work, submit the result via ``structured_output``,
    done". The submission tool's acknowledgement (``{"accepted": True}``) carries
    no "stop now" signal, and the schema-turn prompt forbids a plain-text final
    answer — so a weak model keeps re-emitting the same ``structured_output`` call
    until it happens to stop, burning iterations and tokens.

    This rail makes the terminal action terminal: an ``after_tool_call`` hook
    requests a force-finish as soon as ``structured_output`` is captured (i.e.
    the call succeeded), ending the round deterministically regardless of the
    model. A failed call (e.g. malformed arguments) does NOT force-finish, so
    the error tool_message reaches the model for self-correction. The backend
    reads the result off the :class:`StructuredOutputTool` instance, so the
    force-finish payload itself is irrelevant.
    """

    priority: int = 900

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        """Force-finish the round only when ``structured_output`` succeeded.

        A failed call (e.g. malformed JSON arguments that fail to parse) must
        NOT force-finish: the error tool_message needs to flow back to the
        model so it can self-correct. Force-finishing on failure would swallow
        the error and end the round with no structured result captured.
        """
        inputs = ctx.inputs
        if not isinstance(inputs, ToolCallInputs):
            return
        if inputs.tool_name != _STRUCTURED_OUTPUT_NAME:
            return
        if ctx.exception is not None:
            return
        ctx.request_force_finish({"accepted": True})


__all__ = [
    "StructuredOutputTool",
    "StructuredOutputFinishRail",
]
